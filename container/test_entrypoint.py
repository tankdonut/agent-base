#!/usr/bin/env python3
"""Self-contained unittest suite for container/entrypoint.py.

Ports the grow-agent/trade-agent config fast-path matrices to the generic module and
locks the spec-driven behaviour: first-boot sequence, config/mcp/plugin
reconciliation, gh auth, content-seeding semantics, the post-startup memory
ladder (force/incremental/skip, degraded detection, retry), fork/supervise
handoff with graceful-shutdown drain (SIGTERM/SIGINT forwarding, pgid
drain, grace expiry, second-signal force), --validate-spec mode,
fixture-project boots, and the secrets canary (resolved values never reach
logs).

Runs directly with no pytest dependency:

    python3 -m unittest discover -s container -p "test_entrypoint.py" -v

Importing entrypoint must not trigger boot side effects: main() is guarded
by ``if __name__ == "__main__":`` and the only import-time statement is an
os.environ.pop of OPENCLAW_HOME (inert in a test process).

Every test runs HOME-isolated in a TemporaryDirectory ({data} is
Path.home()/".openclaw") with AGENT_SPEC_PATH/AGENT_AUTOMATIONS_DIR pointed
into it, SEED_BASE patched, seed_automations.main mocked, and subprocess.run
captured — no real openclaw is ever spawned.
"""

from __future__ import annotations

import ast
import copy
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import entrypoint
import spec
from spec import SPEC_VERSION_SUPPORTED

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures"

MINIMAL_SPEC: dict[str, object] = {
    "specVersion": 1,
    "agent": {"name": "t-agent"},
    "setup": {"auth_choice": "zai-coding-global"},
    "model": {"fallback": "zai/glm-5.3-flash"},
    "automations": {"model": "zai/glm-5.3-flash"},
    "config": [
        {"path": "channels.telegram.dmPolicy", "value": "allowlist"},
        # Guarded literal: exercises if_env skip/apply without making the
        # spec unloadable when the var is absent (templates resolve at load
        # time regardless of guards — see the templated variant below).
        {
            "path": "agents.defaults.heartbeat.target",
            "value": "telegram",
            "if_env": ["TELEGRAM_CHAT_ID"],
        },
    ],
}

GROW_AGENT_ENV = {
    "TELEGRAM_ALLOWED_USERS": "111, 222",
    "TELEGRAM_CHAT_ID": "-100123",
    "AC_INFINITY_EMAIL": "grower@example.com",
    "AC_INFINITY_PASSWORD": "ac-secret",
    "AGENT_GIT_TOKEN": "ghp-grow-agent-token",
    "ZAI_API_KEY": "zai-key",
}

TRADE_AGENT_ENV = {
    "TELEGRAM_CHAT_ID": "-100999",
    "ALPHAVANTAGE_API_KEY": "av-key",
    "LUNARCRUSH_API_KEY": "lc-key",
    "DATABASE_URL": "postgres://db/trade",
    "ZAI_API_KEY": "zai-key",
}


class ChildExited(Exception):
    """Raised by the fake os._exit so the child branch stops like the real one."""


class ModuleImportSafety(unittest.TestCase):
    def test_main_guarded_by_name_main(self) -> None:
        source = Path(entrypoint.__file__).read_text(encoding="utf-8")
        self.assertIn('if __name__ == "__main__":', source)

    def test_import_exposes_main_without_booting(self) -> None:
        # Reaching this assertion proves the module import above did not
        # spawn or supervise the gateway (supervise() would still be running).
        self.assertTrue(callable(entrypoint.main))

    def test_openclaw_home_popped_at_import(self) -> None:
        import importlib

        with mock.patch.dict(os.environ, {"OPENCLAW_HOME": "/tmp/x"}):
            importlib.reload(entrypoint)
            self.assertNotIn("OPENCLAW_HOME", os.environ)

    def test_only_standard_agent_env_names_are_consulted(self) -> None:
        tree = ast.parse(Path(entrypoint.__file__).read_text(encoding="utf-8"))
        consulted: list[str] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                consulted.append(node.args[0].value)
        for consulted_name in consulted:
            self.assertFalse(
                consulted_name.startswith("TELEGRAM_"),
                f"legacy env name consulted: {consulted_name}",
            )
        for standard in (
            "AGENT_SPEC_PATH",
            "AGENT_MANAGE_CONFIG",
            "AGENT_SKIP_SEED",
            "AGENT_MEMORY_REINDEX",
            "AGENT_GIT_TOKEN",
            "AGENT_SHUTDOWN_GRACE",
        ):
            self.assertIn(standard, consulted)


class DockerfileContract(unittest.TestCase):
    """Supply chain: the base image FROM is digest-pinned — upstream tags
    are mutable, and rebuilds must not silently pick up new bits."""

    def test_from_is_digest_pinned(self) -> None:
        dockerfile = (REPO_ROOT / "container" / "Dockerfile").read_text(encoding="utf-8")
        from_lines = [line for line in dockerfile.splitlines() if line.startswith("FROM")]
        self.assertTrue(from_lines, "no FROM instruction found")
        for line in from_lines:
            self.assertRegex(line, r"@sha256:[0-9a-f]{64}(\s|$)")


class EntrypointTestCase(unittest.TestCase):
    """HOME-isolated harness: spec + automations + seeds in a tmpdir,
    subprocess.run captured, seed_automations.main mocked."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.data = self.home / ".openclaw"
        self.seed_base = self.home / "seed-base"
        self.automations = self.home / "automations"
        self.seed_base.mkdir()
        self._write_default_automation(self.automations)

        self.calls: list[list[str]] = []
        self.stdin_inputs: list[str] = []
        self.automation_argv: list[list[str]] = []
        self.handler: Callable[[list[str]], subprocess.CompletedProcess[str]] = self._ok

        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", ""),
            "AGENT_SPEC_PATH": str(self._write_spec(MINIMAL_SPEC)),
            "AGENT_AUTOMATIONS_DIR": str(self.automations),
            "ZAI_API_KEY": "zai-key",
        }
        env_patcher = mock.patch.dict(os.environ, env, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        seed_patcher = mock.patch.object(entrypoint, "SEED_BASE", self.seed_base)
        seed_patcher.start()
        self.addCleanup(seed_patcher.stop)

        run_patcher = mock.patch("subprocess.run", self._capture_run)
        run_patcher.start()
        self.addCleanup(run_patcher.stop)

        automation_patcher = mock.patch.object(
            entrypoint.seed_automations,
            "main",
            side_effect=lambda argv: self.automation_argv.append(list(argv)),
        )
        automation_patcher.start()
        self.addCleanup(automation_patcher.stop)

        entrypoint.config_reconcile_stats.update({"applied": 0, "skipped": 0})

    @staticmethod
    def _ok(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        stdout = '{"findings":[]}' if cmd[:2] == ["openclaw", "doctor"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    def _write_doctor_marker(self, content: str) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "doctor-disabled-skills").write_text(content, encoding="utf-8")

    def _capture_run(
        self, cmd: list[str] | tuple[str, ...], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        self.calls.append(cmd_list)
        input_data = kwargs.get("input")
        if isinstance(input_data, str):
            self.stdin_inputs.append(input_data)
        return self.handler(cmd_list)

    def _write_spec(self, spec: object) -> Path:
        path = self.home / "spec.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        return path

    @staticmethod
    def _write_default_automation(directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "heartbeat.md").write_text(
            "---\nname: heartbeat\nevery: 15m\ndeliver: no-deliver\n---\nPing.\n",
            encoding="utf-8",
        )

    # --- assertion helpers ---

    def calls_with(self, *prefix: str) -> list[list[str]]:
        wanted = list(prefix)
        return [c for c in self.calls if c[: len(wanted)] == wanted]

    def has_call(self, *prefix: str) -> bool:
        return bool(self.calls_with(*prefix))

    def index_of(self, *prefix: str) -> int:
        wanted = list(prefix)
        for i, call in enumerate(self.calls):
            if call[: len(wanted)] == wanted:
                return i
        raise AssertionError(f"no call with prefix {wanted} in {self.calls}")

    def write_openclaw_config(self, payload: str) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "openclaw.json").write_text(payload, encoding="utf-8")

    def capture(self, func: Callable[[], object]) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            func()
        return out.getvalue(), err.getvalue()

    def load_default_spec(self) -> entrypoint.Spec:
        return entrypoint.load_agent_spec(os.environ)

    def load_spec_with(
        self, spec: object, env_extra: dict[str, str] | None = None
    ) -> entrypoint.Spec:
        path = self._write_spec(spec)
        env = dict(os.environ)
        env["AGENT_SPEC_PATH"] = str(path)
        env.update(env_extra or {})
        return entrypoint.load_agent_spec(env)

    def boot(self, argv: list[str] | None = None) -> SimpleNamespace:
        """Run main() on the parent path (fork -> child pid) with supervise captured."""
        argv = ["openclaw", "gateway"] if argv is None else argv
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(os, "fork", return_value=1234) as fork_mock,
            mock.patch.object(entrypoint, "supervise", return_value=0) as supervise_mock,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = entrypoint.main(argv)
        return SimpleNamespace(
            code=code,
            stdout=out.getvalue(),
            stderr=err.getvalue(),
            fork=fork_mock,
            supervise=supervise_mock,
        )

    def boot_child(self, argv: list[str] | None = None) -> SimpleNamespace:
        """Run main() on the child path (fork -> 0); os._exit raises ChildExited."""
        argv = ["openclaw", "gateway"] if argv is None else argv
        exit_codes: list[int] = []

        def fake_exit(code: int) -> None:
            exit_codes.append(code)
            raise ChildExited

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(os, "fork", return_value=0),
            mock.patch.object(os, "_exit", side_effect=fake_exit),
            mock.patch.object(entrypoint, "supervise", return_value=0) as supervise_mock,
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(ChildExited),
        ):
            entrypoint.main(argv)
        return SimpleNamespace(
            stdout=out.getvalue(),
            stderr=err.getvalue(),
            exit_codes=exit_codes,
            supervise=supervise_mock,
        )


class ConfigSetSkipMatrix(EntrypointTestCase):
    """Ported from grow-agent/trade-agent: config_set only shells out when the stored
    value actually differs; missing/malformed/ambiguous shapes hit the CLI."""

    def call(self, key: str, value: str, *extra: str) -> tuple[str, str]:
        return self.capture(lambda: entrypoint.config_set(key, value, *extra))

    def assert_skipped(self) -> None:
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertEqual({"applied": 0, "skipped": 1}, entrypoint.config_reconcile_stats)

    def assert_applied(self, *expected: str) -> None:
        self.assertEqual(
            [["openclaw", "config", "set", *expected]],
            self.calls_with("openclaw", "config", "set"),
        )
        self.assertEqual({"applied": 1, "skipped": 0}, entrypoint.config_reconcile_stats)

    def test_matching_string_value_skips_cli(self) -> None:
        self.write_openclaw_config('{"channels": {"telegram": {"dmPolicy": "allowlist"}}}')
        self.call("channels.telegram.dmPolicy", "allowlist")
        self.assert_skipped()

    def test_differing_string_value_calls_cli(self) -> None:
        self.write_openclaw_config('{"channels": {"telegram": {"dmPolicy": "allowlist"}}}')
        self.call("channels.telegram.dmPolicy", "denyall")
        self.assert_applied("channels.telegram.dmPolicy", "denyall")

    def test_missing_key_calls_cli(self) -> None:
        self.write_openclaw_config('{"channels": {}}')
        self.call("channels.telegram.dmPolicy", "allowlist")
        self.assert_applied("channels.telegram.dmPolicy", "allowlist")

    def test_matching_strict_json_structure_skips_cli(self) -> None:
        targets = [{"channel": "telegram", "to": "-100200", "threadId": "7"}]
        self.write_openclaw_config(json.dumps({"approvals": {"plugin": {"targets": targets}}}))
        self.call("approvals.plugin.targets", json.dumps(targets), "--strict-json")
        self.assert_skipped()

    def test_strict_json_string_value_skips_cli(self) -> None:
        self.write_openclaw_config('{"agents": {"defaults": {"heartbeat": {"to": "-100200"}}}}')
        self.call("agents.defaults.heartbeat.to", '"-100200"', "--strict-json")
        self.assert_skipped()

    def test_coerced_bool_storage_skips_cli(self) -> None:
        # The CLI stores bare "true" as boolean true — that still matches.
        self.write_openclaw_config('{"audit": {"enabled": true}}')
        self.call("audit.enabled", "true")
        self.assert_skipped()

    def test_coerced_number_storage_skips_cli(self) -> None:
        self.write_openclaw_config('{"channels": {"telegram": {"mediaMaxMb": 20}}}')
        self.call("channels.telegram.mediaMaxMb", "20")
        self.assert_skipped()

    def test_number_one_is_not_boolean_true(self) -> None:
        # True == 1 in Python; the bool guard must treat it as drift.
        self.write_openclaw_config('{"audit": {"enabled": 1}}')
        self.call("audit.enabled", "true")
        self.assert_applied("audit.enabled", "true")

    def test_missing_config_file_calls_cli(self) -> None:
        self.assertFalse((self.data / "openclaw.json").exists())
        self.call("audit.enabled", "true")
        self.assert_applied("audit.enabled", "true")

    def test_malformed_config_file_calls_cli(self) -> None:
        self.write_openclaw_config('{"audit": "not closed')
        self.call("audit.enabled", "true")
        self.assert_applied("audit.enabled", "true")

    def test_unparseable_strict_json_calls_cli(self) -> None:
        self.write_openclaw_config('{"audit": {"enabled": true}}')
        self.call("audit.enabled", "{oops", "--strict-json")
        self.assert_applied("audit.enabled", "{oops", "--strict-json")

    def test_failed_set_warns_with_key_but_never_value(self) -> None:
        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        self.handler = failing
        _out, err = self.call("audit.enabled", "true")
        self.assertIn("config set failed: audit.enabled", err)
        self.assertNotIn("true", err.split("config set failed: audit.enabled", 1)[1])

    def test_non_dict_config_calls_cli(self) -> None:
        self.write_openclaw_config('["not", "a", "dict"]')
        self.call("audit.enabled", "true")
        self.assert_applied("audit.enabled", "true")

    def test_nested_path_through_non_dict_segment(self) -> None:
        self.write_openclaw_config('{"agents": {"defaults": "flat"}}')
        self.call("agents.defaults.utilityModel", "zai/glm-5.3-flash")
        self.assert_applied("agents.defaults.utilityModel", "zai/glm-5.3-flash")


class ConfigMergeMatrix(EntrypointTestCase):
    """merge-flagged entries union with the stored list: items added outside
    the spec (doctor allowlist expansions, operator edits) survive reconcile
    instead of being reverted to the exact spec value."""

    def call(self, key: str, items: list) -> tuple[str, str]:
        return self.capture(lambda: entrypoint.config_merge_list(key, items))

    def assert_skipped(self) -> None:
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertEqual({"applied": 0, "skipped": 1}, entrypoint.config_reconcile_stats)

    def assert_applied(self, key: str, value: object) -> None:
        self.assertEqual(
            [["openclaw", "config", "set", key, json.dumps(value), "--strict-json"]],
            self.calls_with("openclaw", "config", "set"),
        )
        self.assertEqual({"applied": 1, "skipped": 0}, entrypoint.config_reconcile_stats)

    def test_missing_key_writes_spec_items(self) -> None:
        self.write_openclaw_config('{"plugins": {}}')
        self.call("plugins.allow", ["grow-approval-gate", "llama-cpp"])
        self.assert_applied("plugins.allow", ["grow-approval-gate", "llama-cpp"])

    def test_missing_items_union_preserves_current_order(self) -> None:
        self.write_openclaw_config('{"plugins": {"allow": ["llama-cpp", "memory-core"]}}')
        self.call("plugins.allow", ["grow-approval-gate", "llama-cpp"])
        self.assert_applied("plugins.allow", ["llama-cpp", "memory-core", "grow-approval-gate"])

    def test_superset_skips_cli(self) -> None:
        self.write_openclaw_config(
            '{"plugins": {"allow": ["grow-approval-gate", "llama-cpp", "memory-core"]}}'
        )
        self.call("plugins.allow", ["grow-approval-gate", "llama-cpp"])
        self.assert_skipped()

    def test_exact_match_skips_cli(self) -> None:
        self.write_openclaw_config('{"plugins": {"allow": ["a", "b"]}}')
        self.call("plugins.allow", ["a", "b"])
        self.assert_skipped()

    def test_non_list_current_converges_to_spec(self) -> None:
        self.write_openclaw_config('{"plugins": {"allow": "wildcard"}}')
        self.call("plugins.allow", ["a", "b"])
        self.assert_applied("plugins.allow", ["a", "b"])

    def test_missing_config_file_writes_spec_items(self) -> None:
        self.assertFalse((self.data / "openclaw.json").exists())
        self.call("plugins.allow", ["a", "b"])
        self.assert_applied("plugins.allow", ["a", "b"])

    def test_malformed_config_file_writes_spec_items(self) -> None:
        self.write_openclaw_config('{"plugins": "not closed')
        self.call("plugins.allow", ["a", "b"])
        self.assert_applied("plugins.allow", ["a", "b"])

    def test_failed_write_warns_with_key_but_never_value(self) -> None:
        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        self.handler = failing
        _out, err = self.call("plugins.allow", ["secret-plugin"])
        self.assertIn("config set failed: plugins.allow", err)

    def test_reconcile_applies_merge_entry_as_union(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["config"] = [
            {
                "path": "plugins.allow",
                "value": ["grow-approval-gate", "llama-cpp"],
                "merge": True,
            }
        ]
        spec = self.load_spec_with(spec_doc)
        self.write_openclaw_config('{"plugins": {"allow": ["llama-cpp", "memory-core"]}}')
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "plugins.allow",
                    json.dumps(["llama-cpp", "memory-core", "grow-approval-gate"]),
                    "--strict-json",
                ],
                [
                    "openclaw",
                    "config",
                    "set",
                    "tools.deny",
                    json.dumps(list(entrypoint.TOOLS_DENY_DEFAULT)),
                    "--strict-json",
                ],
                ["openclaw", "config", "set", "gateway.bind", "lan"],
            ],
            self.calls_with("openclaw", "config", "set"),
        )

    def test_reconcile_skips_merge_entry_when_guard_unsatisfied(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["config"] = [
            {
                "path": "plugins.allow",
                "value": ["a"],
                "merge": True,
                "if_env": ["TELEGRAM_CHAT_ID"],
            }
        ]
        spec = self.load_spec_with(spec_doc)
        out, _err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertIn("skipped (if_env unsatisfied: plugins.allow)", out)
        allow_calls = [
            c for c in self.calls_with("openclaw", "config", "set") if c[3] == "plugins.allow"
        ]
        self.assertEqual([], allow_calls)


class FirstBootSequence(EntrypointTestCase):
    SETUP_CMD = [
        "openclaw",
        "setup",
        "--non-interactive",
        "--accept-risk",
        "--auth-choice",
        "zai-coding-global",
        "--skip-channels",
        "--skip-skills",
        "--skip-daemon",
        "--skip-ui",
        "--skip-health",
        "--skip-search",
    ]

    def test_first_boot_runs_setup_fallback_channels_llama_in_order(self) -> None:
        spec = copy.deepcopy(MINIMAL_SPEC)
        spec["channels"] = [{"type": "telegram"}, {"type": "discord", "use_env": False}]
        self._write_spec(spec)

        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            # 2099.12.31 is deliberately synthetic — the runtime version is
            # arbitrary input here, never a claim about the image's pin.
            if cmd[:2] == ["openclaw", "--version"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="openclaw 2099.12.31\n", stderr=""
                )
            return self._ok(cmd)

        self.handler = handler
        result = self.boot()
        self.assertEqual(0, result.code)
        self.assertEqual(self.SETUP_CMD, self.calls[0])
        self.assertEqual(
            ["openclaw", "models", "fallbacks", "add", "zai/glm-5.3-flash"], self.calls[1]
        )
        self.assertEqual(
            ["openclaw", "channels", "add", "--channel", "telegram", "--use-env"], self.calls[2]
        )
        self.assertEqual(["openclaw", "channels", "add", "--channel", "discord"], self.calls[3])
        self.assertEqual(["openclaw", "--version"], self.calls[4])
        self.assertEqual(
            ["openclaw", "plugins", "install", "@openclaw/llama-cpp-provider@2099.12.31"],
            self.calls[5],
        )

    def test_llama_cpp_falls_back_when_runtime_build_not_installable(self) -> None:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "--version"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="openclaw 2099.12.30\n", stderr=""
                )
            if cmd[-1] == "@openclaw/llama-cpp-provider@2099.12.30":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no such build")
            return self._ok(cmd)

        self.handler = handler
        self._write_spec(MINIMAL_SPEC)
        result = self.boot()
        self.assertEqual(0, result.code)
        self.assertLess(
            self.index_of(
                "openclaw", "plugins", "install", "@openclaw/llama-cpp-provider@2099.12.30"
            ),
            self.index_of("openclaw", "plugins", "install", "@openclaw/llama-cpp-provider"),
        )

    def test_llama_cpp_unpinned_when_runtime_version_unreadable(self) -> None:
        # Default handler: --version exits 0 with no parsable version.
        self._write_spec(MINIMAL_SPEC)
        result = self.boot()
        self.assertEqual(0, result.code)
        installs = self.calls_with("openclaw", "plugins", "install")
        self.assertEqual(
            [["openclaw", "plugins", "install", "@openclaw/llama-cpp-provider"]], installs
        )

    def test_auth_choice_and_fallback_come_from_spec(self) -> None:
        spec = copy.deepcopy(MINIMAL_SPEC)
        spec["setup"] = {"auth_choice": "zai-coding-cn"}
        spec["model"] = {"fallback": "zai/glm-5.3-flash"}
        self._write_spec(spec)
        self.boot()
        self.assertIn("--auth-choice", self.calls[0])
        self.assertIn("zai-coding-cn", self.calls[0])
        self.assertEqual(
            ["openclaw", "models", "fallbacks", "add", "zai/glm-5.3-flash"], self.calls[1]
        )

    def test_warm_boot_skips_first_boot_entirely(self) -> None:
        self.write_openclaw_config("{}")
        self.boot()
        self.assertFalse(self.has_call("openclaw", "setup"))
        self.assertFalse(self.has_call("openclaw", "models", "fallbacks"))
        self.assertFalse(self.has_call("openclaw", "channels", "add"))
        self.assertFalse(self.has_call("openclaw", "plugins", "install", "@openclaw/llama"))


class FirstBootEnvGate(EntrypointTestCase):
    """A failed first-boot setup must abort cleanly (named env var, exit 1,
    no traceback) instead of crash-looping on an unhandled exception."""

    def _zai_spec(self) -> entrypoint.Spec:
        return entrypoint.Spec(
            agent_name="t-agent",
            auth_choice="zai-coding-global",
            model_fallback="zai/glm-5.3-flash",
            automations_model="zai/glm-5.3-flash",
        )

    def test_setup_failure_aborts_cleanly_naming_env_var(self) -> None:
        def failing_setup(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "setup"]:
                raise subprocess.CalledProcessError(1, cmd)
            return self._ok(cmd)

        self.handler = failing_setup
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, redirect_stderr(err):
            entrypoint.first_boot_setup(self._zai_spec())
        self.assertEqual(1, ctx.exception.code)
        self.assertIn("first-boot setup failed (exit 1)", err.getvalue())
        self.assertIn("ZAI_API_KEY", err.getvalue())
        # The value never appears — only the var name (secrets discipline).
        self.assertNotIn("zai-key", err.getvalue())

    def test_setup_failure_for_non_zai_auth_aborts_without_env_hint(self) -> None:
        def failing_setup(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "setup"]:
                raise subprocess.CalledProcessError(2, cmd)
            return self._ok(cmd)

        self.handler = failing_setup
        spec = entrypoint.Spec(
            agent_name="t-agent",
            auth_choice="manual",
            model_fallback="zai/glm-5.3-flash",
            automations_model="zai/glm-5.3-flash",
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, redirect_stderr(err):
            entrypoint.first_boot_setup(spec)
        self.assertEqual(1, ctx.exception.code)
        self.assertIn("first-boot setup failed (exit 2)", err.getvalue())
        self.assertNotIn("ZAI_API_KEY", err.getvalue())

    def test_channel_add_failure_aborts_cleanly(self) -> None:
        # openclaw 2026.10+ rejects --use-env adds when the credential env
        # var is absent; that must abort the boot like a setup failure.
        def failing_channel(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "channels", "add"]:
                raise subprocess.CalledProcessError(1, cmd)
            return self._ok(cmd)

        self.handler = failing_channel
        boot_spec = entrypoint.Spec(
            agent_name="t-agent",
            auth_choice="zai-coding-global",
            model_fallback="zai/glm-5.3-flash",
            automations_model="zai/glm-5.3-flash",
            channels=[spec.Channel(type="telegram")],
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, redirect_stderr(err):
            entrypoint.first_boot_setup(boot_spec)
        self.assertEqual(1, ctx.exception.code)
        self.assertIn("channel add 'telegram' failed (exit 1)", err.getvalue())

    def test_boot_without_zai_api_key_aborts_at_load(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("ZAI_API_KEY", None)
            with self.assertRaises(entrypoint.SpecError) as ctx:
                self.boot()
        self.assertIn("ZAI_API_KEY", str(ctx.exception))
        self.assertIn("setup.auth_choice", str(ctx.exception))


class ReconcileConfigPhases(EntrypointTestCase):
    def test_guarded_entry_skipped_with_log_when_env_missing(self) -> None:
        spec = self.load_default_spec()
        self.assertNotIn("TELEGRAM_CHAT_ID", os.environ)
        out, err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual("", err)
        self.assertIn("skipped (if_env unsatisfied: agents.defaults.heartbeat.target)", out)
        self.assertEqual(
            [
                ["openclaw", "config", "set", "channels.telegram.dmPolicy", "allowlist"],
                *self._deny_calls(),
            ],
            self.calls_with("openclaw", "config", "set"),
        )

    def test_guarded_entry_applied_when_env_present(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["config"] = [
            {"path": "channels.telegram.dmPolicy", "value": "allowlist"},
            {
                "path": "agents.defaults.heartbeat.to",
                "value": "{env:TELEGRAM_CHAT_ID}",
                "strict": True,
                "if_env": ["TELEGRAM_CHAT_ID"],
            },
        ]
        env = dict(os.environ)
        env["TELEGRAM_CHAT_ID"] = "-100123"
        spec = self.load_spec_with(spec_doc, {"TELEGRAM_CHAT_ID": "-100123"})
        out, _err = self.capture(lambda: entrypoint.reconcile_config(spec, env))
        self.assertNotIn("if_env unsatisfied", out)
        self.assertEqual(
            [
                ["openclaw", "config", "set", "channels.telegram.dmPolicy", "allowlist"],
                [
                    "openclaw",
                    "config",
                    "set",
                    "agents.defaults.heartbeat.to",
                    '"-100123"',
                    "--strict-json",
                ],
                *self._deny_calls(),
            ],
            self.calls_with("openclaw", "config", "set"),
        )

    @staticmethod
    def _deny_calls() -> list[list[str]]:
        return [
            [
                "openclaw",
                "config",
                "set",
                "tools.deny",
                json.dumps(list(entrypoint.TOOLS_DENY_DEFAULT)),
                "--strict-json",
            ],
            ["openclaw", "config", "set", "gateway.bind", "lan"],
        ]

    def test_gateway_bind_seeded_unless_spec_owns_it(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["config"] = [{"path": "gateway.bind", "value": "tailnet"}]
        spec = self.load_spec_with(spec_doc)
        out, _err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        bind_calls = [
            c for c in self.calls_with("openclaw", "config", "set") if c[3] == "gateway.bind"
        ]
        self.assertEqual(
            [["openclaw", "config", "set", "gateway.bind", "tailnet"]],
            bind_calls,
        )

    def test_litellm_baseurl_seeded_for_litellm_auth(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["setup"] = {"auth_choice": "litellm-api-key"}
        spec = self.load_spec_with(spec_doc, {"LITELLM_API_KEY": "sk-canary-litellm-ZZZ"})
        out, err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertIn(
            [
                "openclaw",
                "config",
                "set",
                "models.providers.litellm.baseUrl",
                "http://litellm:4000",
            ],
            self.calls_with("openclaw", "config", "set"),
        )
        # The proxy key is load-gated env, never a logged value.
        self.assertNotIn("sk-canary-litellm-ZZZ", out + err)

    def test_litellm_baseurl_not_seeded_when_spec_owns_path(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["setup"] = {"auth_choice": "litellm-api-key"}
        spec_doc["config"] = [
            {"path": "models.providers.litellm.baseUrl", "value": "https://llm.example.com"}
        ]
        spec = self.load_spec_with(spec_doc, {"LITELLM_API_KEY": "sk-litellm"})
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        url_calls = [
            c
            for c in self.calls_with("openclaw", "config", "set")
            if c[3] == "models.providers.litellm.baseUrl"
        ]
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "models.providers.litellm.baseUrl",
                    "https://llm.example.com",
                ]
            ],
            url_calls,
        )

    def test_litellm_baseurl_seed_skips_when_already_current(self) -> None:
        self.write_openclaw_config(
            json.dumps({"models": {"providers": {"litellm": {"baseUrl": "http://litellm:4000"}}}})
        )
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["setup"] = {"auth_choice": "litellm-api-key"}
        spec = self.load_spec_with(spec_doc, {"LITELLM_API_KEY": "sk-litellm"})
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        url_calls = [
            c
            for c in self.calls_with("openclaw", "config", "set")
            if c[3] == "models.providers.litellm.baseUrl"
        ]
        self.assertEqual([], url_calls)

    def test_litellm_baseurl_seed_follows_gateway_bind(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["setup"] = {"auth_choice": "litellm-api-key"}
        spec = self.load_spec_with(spec_doc, {"LITELLM_API_KEY": "sk-litellm"})
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        paths = [c[3] for c in self.calls_with("openclaw", "config", "set")]
        self.assertEqual(
            [
                "channels.telegram.dmPolicy",
                "tools.deny",
                "gateway.bind",
                "models.providers.litellm.baseUrl",
            ],
            paths,
        )

    def test_non_litellm_auth_never_seeds_baseurl(self) -> None:
        spec = self.load_default_spec()
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        url_calls = [
            c
            for c in self.calls_with("openclaw", "config", "set")
            if c[3] == "models.providers.litellm.baseUrl"
        ]
        self.assertEqual([], url_calls)

    def test_thinking_default_seeded_when_spec_sets_it(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["model"] = {"fallback": "zai/glm-5.3-flash", "thinking": "high"}
        spec = self.load_spec_with(spec_doc)
        out, _err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        thinking_calls = [
            c
            for c in self.calls_with("openclaw", "config", "set")
            if c[3] == "agents.defaults.thinkingDefault"
        ]
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "agents.defaults.thinkingDefault",
                    '"high"',
                    "--strict-json",
                ]
            ],
            thinking_calls,
        )
        self.assertIn("Seeding agents.defaults.thinkingDefault", out)

    def test_thinking_default_not_seeded_when_spec_owns_path(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["model"] = {"fallback": "zai/glm-5.3-flash", "thinking": "high"}
        spec_doc["config"] = [
            {"path": "agents.defaults.thinkingDefault", "value": "low", "strict": True}
        ]
        spec = self.load_spec_with(spec_doc)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        thinking_calls = [
            c
            for c in self.calls_with("openclaw", "config", "set")
            if c[3] == "agents.defaults.thinkingDefault"
        ]
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "agents.defaults.thinkingDefault",
                    '"low"',
                    "--strict-json",
                ]
            ],
            thinking_calls,
        )

    def test_thinking_default_seed_skips_when_already_current(self) -> None:
        self.write_openclaw_config(json.dumps({"agents": {"defaults": {"thinkingDefault": "max"}}}))
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["model"] = {"fallback": "zai/glm-5.3-flash", "thinking": "max"}
        spec = self.load_spec_with(spec_doc)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        thinking_calls = [
            c
            for c in self.calls_with("openclaw", "config", "set")
            if c[3] == "agents.defaults.thinkingDefault"
        ]
        self.assertEqual([], thinking_calls)

    def test_thinking_default_never_seeded_without_spec_thinking(self) -> None:
        spec = self.load_default_spec()
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        thinking_calls = [
            c
            for c in self.calls_with("openclaw", "config", "set")
            if c[3] == "agents.defaults.thinkingDefault"
        ]
        self.assertEqual([], thinking_calls)

    def test_entries_applied_in_spec_order(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["config"] = [
            {"path": "z.last", "value": "1"},
            {"path": "a.first", "value": "2"},
            {"path": "m.middle", "value": "3"},
        ]
        spec = self.load_spec_with(spec_doc)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        paths = [c[3] for c in self.calls_with("openclaw", "config", "set")]
        self.assertEqual(["z.last", "a.first", "m.middle", "tools.deny", "gateway.bind"], paths)

    def test_split_csv_entry_marshals_as_strict_json_list(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["config"] = [
            {
                "path": "channels.telegram.allowFrom",
                "value": "{env:TELEGRAM_ALLOWED_USERS}",
                "split_csv": True,
            }
        ]
        spec = self.load_spec_with(spec_doc, {"TELEGRAM_ALLOWED_USERS": " 111 , 222 ,, "})
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "channels.telegram.allowFrom",
                    '["111", "222"]',
                    "--strict-json",
                ],
                *self._deny_calls(),
            ],
            self.calls_with("openclaw", "config", "set"),
        )

    def test_warm_volume_counts_skips_and_applies(self) -> None:
        self.write_openclaw_config('{"channels": {"telegram": {"dmPolicy": "allowlist"}}}')
        spec = self.load_default_spec()
        out, _err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        # dmPolicy matched on disk (value-skip); the guarded heartbeat entry
        # is guard-skipped, which does not count as a value skip.
        self.assertIn("Config reconcile: 0 set, 1 already current", out)


class ReconcileMcpMatrix(EntrypointTestCase):
    LOCAL_SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "mcp_servers": [
            {"name": "acme", "command": "tool", "env": {"K": "V"}, "timeout": 60},
            {"name": "guarded", "url": "https://mcp.example.com/g", "if_env": ["NEEDED_KEY"]},
        ],
    }

    def test_missing_server_registered_with_builder_flags(self) -> None:
        spec = self.load_spec_with(self.LOCAL_SPEC)
        out, err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual("", err)
        self.assertIn("Registering MCP server 'acme'", out)
        self.assertEqual(
            [
                "openclaw",
                "mcp",
                "add",
                "acme",
                "--command",
                "tool",
                "--env",
                "K=V",
                "--no-probe",
                "--timeout",
                "60",
            ],
            self.calls_with("openclaw", "mcp", "add")[0],
        )

    def _listing_with(self, names_json: str):
        def listing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "mcp", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=names_json, stderr="")
            return self._ok(cmd)

        return listing

    def test_existing_server_skipped_when_flags_unchanged(self) -> None:
        spec = self.load_spec_with(self.LOCAL_SPEC)
        # First boot: server absent (unparsable listing counts as missing),
        # so it registers and records its args digest.
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.calls.clear()

        self.handler = self._listing_with('{"acme": {}}')
        out, _err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertIn("MCP server 'acme' already registered — skipping", out)
        self.assertEqual([], self.calls_with("openclaw", "mcp", "add"))
        self.assertEqual([], self.calls_with("openclaw", "mcp", "unset"))

    def test_drifted_headers_reregister_with_new_values(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["mcp_servers"] = [
            {
                "name": "svc",
                "url": "https://mcp.example.com/s",
                "headers": {"Authorization": "Bearer {env:API_KEY}"},
            }
        ]
        spec_old = self.load_spec_with(spec_doc, {"API_KEY": "old-key"})
        self.capture(lambda: entrypoint.reconcile_mcp(spec_old, os.environ))

        self.handler = self._listing_with('{"svc": {}}')
        spec_new = self.load_spec_with(spec_doc, {"API_KEY": "new-key"})
        out, _err = self.capture(lambda: entrypoint.reconcile_mcp(spec_new, os.environ))
        self.assertIn("MCP server 'svc' spec changed — re-registering", out)
        self.assertEqual(
            ["openclaw", "mcp", "unset", "svc"],
            self.calls_with("openclaw", "mcp", "unset")[0],
        )
        add = self.calls_with("openclaw", "mcp", "add")[-1]
        self.assertIn("Authorization=Bearer new-key", add)

    def test_reregistered_digest_never_persists_secret_values(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["mcp_servers"] = [
            {
                "name": "svc",
                "url": "https://mcp.example.com/s",
                "headers": {"Authorization": "Bearer {env:API_KEY}"},
            }
        ]
        self.capture(
            lambda: entrypoint.reconcile_mcp(
                self.load_spec_with(spec_doc, {"API_KEY": "old-key"}), os.environ
            )
        )
        marker = self.data / "agent-mcp-args"
        raw = marker.read_text(encoding="utf-8")
        self.assertNotIn("old-key", raw)
        self.assertNotIn("Bearer", raw)
        recorded = json.loads(raw)
        self.assertEqual(["svc"], list(recorded))
        self.assertRegex(recorded["svc"], r"^[0-9a-f]{64}$")

    def test_untracked_existing_server_converges_to_spec(self) -> None:
        # Registered by an older boot (before the marker existed) or by
        # hand: no recorded digest, so the server converges to the spec.
        self.handler = self._listing_with('{"acme": {}}')
        spec = self.load_spec_with(self.LOCAL_SPEC)
        out, _err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertIn("MCP server 'acme' not yet args-tracked — re-registering", out)
        self.assertTrue(self.has_call("openclaw", "mcp", "unset", "acme"))
        self.assertTrue(self.has_call("openclaw", "mcp", "add", "acme"))

    def test_failed_readd_warns_and_keeps_previous_digest(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["mcp_servers"] = [
            {
                "name": "svc",
                "url": "https://mcp.example.com/s",
                "headers": {"Authorization": "Bearer {env:API_KEY}"},
            }
        ]
        self.capture(
            lambda: entrypoint.reconcile_mcp(
                self.load_spec_with(spec_doc, {"API_KEY": "old-key"}), os.environ
            )
        )
        marker_before = (self.data / "agent-mcp-args").read_text(encoding="utf-8")

        def listing_and_failing_add(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "mcp", "add"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="nope")
            if cmd[:3] == ["openclaw", "mcp", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"svc": {}}', stderr="")
            return self._ok(cmd)

        self.handler = listing_and_failing_add
        _out, err = self.capture(
            lambda: entrypoint.reconcile_mcp(
                self.load_spec_with(spec_doc, {"API_KEY": "new-key"}), os.environ
            )
        )
        self.assertIn("mcp add failed: svc", err)
        self.assertEqual(marker_before, (self.data / "agent-mcp-args").read_text(encoding="utf-8"))

    def test_failed_listing_counts_as_missing(self) -> None:
        def failing_list(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "mcp", "list"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
            return self._ok(cmd)

        self.handler = failing_list
        spec = self.load_spec_with(self.LOCAL_SPEC)
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertTrue(self.has_call("openclaw", "mcp", "add", "acme"))

    def test_failed_add_warns_never_raises(self) -> None:
        def failing_add(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "mcp", "add"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="nope")
            return self._ok(cmd)

        self.handler = failing_add
        spec = self.load_spec_with(self.LOCAL_SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertIn("mcp add failed: acme", err)

    def test_guard_unsatisfied_skips_server(self) -> None:
        spec = self.load_spec_with(self.LOCAL_SPEC)  # NEEDED_KEY unset
        out, _err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertIn("MCP server 'guarded' skipped (if_env unsatisfied)", out)
        self.assertEqual([], self.calls_with("openclaw", "mcp", "add", "guarded"))

    def test_remote_server_flags_exact(self) -> None:
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["mcp_servers"] = [
            {
                "name": "sentiment",
                "url": "https://mcp.example.com/s?key={env:API_KEY}",
                "headers": {"Authorization": "Bearer {env:API_KEY}"},
            }
        ]
        spec = self.load_spec_with(spec_doc, {"API_KEY": "sk-1"})
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual(
            [
                "openclaw",
                "mcp",
                "add",
                "sentiment",
                "--url",
                "https://mcp.example.com/s?key=sk-1",
                "--header",
                "Authorization=Bearer sk-1",
                "--no-probe",
            ],
            self.calls_with("openclaw", "mcp", "add")[0],
        )

    def _mcp_listing(self, stdout: str) -> None:
        def listing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "mcp", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
            return self._ok(cmd)

        self.handler = listing

    def test_mcp_exists_ignores_envelope_keys(self) -> None:
        # A structural key like "servers" is not a server name — substring
        # matching against the raw listing used to make it one.
        self._mcp_listing('{"servers": []}')
        self.assertFalse(entrypoint.mcp_exists("servers"))

    def test_mcp_exists_envelope_name_entries(self) -> None:
        self._mcp_listing('{"servers": [{"name": "acme"}]}')
        self.assertTrue(entrypoint.mcp_exists("acme"))
        self.assertFalse(entrypoint.mcp_exists("servers"))

    def test_mcp_exists_envelope_string_entries(self) -> None:
        self._mcp_listing('{"servers": ["kept", "guarded"]}')
        self.assertTrue(entrypoint.mcp_exists("kept"))
        self.assertFalse(entrypoint.mcp_exists("servers"))

    def test_mcp_exists_name_keyed_shape(self) -> None:
        self._mcp_listing('{"acme": {}, "servers": {}}')
        self.assertTrue(entrypoint.mcp_exists("acme"))
        self.assertTrue(entrypoint.mcp_exists("servers"))

    def test_mcp_exists_unparseable_output_counts_absent(self) -> None:
        self._mcp_listing("not json at all")
        self.assertFalse(entrypoint.mcp_exists("acme"))

    def test_server_named_servers_registers_under_envelope(self) -> None:
        # The hunter scenario end to end: empty envelope, spec wants a
        # server literally named "servers" — registration must happen.
        self._mcp_listing('{"servers": []}')
        spec_doc = copy.deepcopy(MINIMAL_SPEC)
        spec_doc["mcp_servers"] = [{"name": "servers", "command": "tool"}]
        spec = self.load_spec_with(spec_doc)
        out, _err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertIn("Registering MCP server 'servers'", out)


class ReconcilePluginsMatrix(EntrypointTestCase):
    REGISTRY_SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "plugins": [{"name": "chart-renderer"}],
    }
    LOCAL_SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "plugins": [{"name": "approval-gate", "source": "/opt/seed/plugins/approval-gate"}],
    }

    def test_registry_plugin_installs_when_absent(self) -> None:
        spec = self.load_spec_with(self.REGISTRY_SPEC)
        out, _err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertIn("Installing plugin 'chart-renderer'", out)
        self.assertEqual(
            [["openclaw", "plugins", "install", "chart-renderer"]],
            self.calls_with("openclaw", "plugins", "install"),
        )

    def test_registry_plugin_skips_when_present(self) -> None:
        def listing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='{"chart-renderer": {}}', stderr=""
                )
            return self._ok(cmd)

        self.handler = listing
        spec = self.load_spec_with(self.REGISTRY_SPEC)
        out, _err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertIn("Plugin 'chart-renderer' already installed — skipping", out)
        self.assertEqual([], self.calls_with("openclaw", "plugins", "install"))

    def test_registry_install_failure_warns(self) -> None:
        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "install"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="404")
            return self._ok(cmd)

        self.handler = failing
        spec = self.load_spec_with(self.REGISTRY_SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertIn("plugin install failed: chart-renderer", err)

    def test_local_plugin_force_installed_every_boot_without_listing(self) -> None:
        spec = self.load_spec_with(self.LOCAL_SPEC)
        self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertEqual(
            2,
            len(
                self.calls_with("openclaw", "plugins", "install", "/opt/seed/plugins/approval-gate")
            ),
        )
        for call in self.calls_with("openclaw", "plugins", "install"):
            self.assertIn("--force", call)
            self.assertIn("--accept-capabilities", call)
        # No first boot ran here → no agent-managed-plugins marker → the
        # orphan report is disabled and never lists.
        self.assertEqual([], self.calls_with("openclaw", "plugins", "list", "--json"))

    def test_registry_plugin_install_has_no_capability_consent_flag(self) -> None:
        spec = self.load_spec_with(self.REGISTRY_SPEC)
        self.capture(lambda: entrypoint.reconcile_plugins(spec))
        for call in self.calls_with("openclaw", "plugins", "install", "chart-renderer"):
            self.assertNotIn("--accept-capabilities", call)

    def test_local_plugin_install_failure_warns(self) -> None:
        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "install"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
            return self._ok(cmd)

        self.handler = failing
        spec = self.load_spec_with(self.LOCAL_SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertIn("plugin install failed: approval-gate", err)

    def _plugin_listing(self, stdout: str) -> None:
        def listing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
            return self._ok(cmd)

        self.handler = listing

    def test_plugin_exists_matches_ids_not_envelope_keys(self) -> None:
        # Structural keys ("plugins", "id", "origin") are not plugin names.
        self._plugin_listing('{"plugins": [{"id": "alpha", "origin": "registry"}]}')
        self.assertTrue(entrypoint.plugin_exists("alpha"))
        for key in ("plugins", "id", "origin"):
            self.assertFalse(entrypoint.plugin_exists(key))

    def test_plugin_exists_unparseable_output_counts_absent(self) -> None:
        self._plugin_listing("garbage")
        self.assertFalse(entrypoint.plugin_exists("alpha"))


class AuthenticateGhMatrix(EntrypointTestCase):
    def test_missing_token_warns_and_never_spawns(self) -> None:
        _out, err = self.capture(lambda: entrypoint.authenticate_gh({}))
        self.assertIn("AGENT_GIT_TOKEN not set — gh not authenticated", err)
        self.assertEqual([], self.calls)

    def test_missing_gh_binary_warns_and_never_spawns(self) -> None:
        with mock.patch.object(entrypoint.shutil, "which", return_value=None):
            _out, err = self.capture(lambda: entrypoint.authenticate_gh({"AGENT_GIT_TOKEN": "tok"}))
        self.assertIn("gh CLI not on PATH — skipping auth", err)
        self.assertEqual([], self.calls)

    def test_success_authenticates_via_stdin_token(self) -> None:
        with mock.patch.object(entrypoint.shutil, "which", return_value="/usr/bin/gh"):
            out, _err = self.capture(
                lambda: entrypoint.authenticate_gh({"AGENT_GIT_TOKEN": "tok-1"})
            )
        self.assertEqual([["gh", "auth", "login", "--with-token"]], self.calls)
        self.assertEqual(["tok-1"], self.stdin_inputs)
        self.assertIn("Authenticated gh CLI from AGENT_GIT_TOKEN", out)

    def test_failed_login_warns_without_token_in_logs(self) -> None:
        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bad credentials")

        self.handler = failing
        with mock.patch.object(entrypoint.shutil, "which", return_value="/usr/bin/gh"):
            _out, err = self.capture(
                lambda: entrypoint.authenticate_gh({"AGENT_GIT_TOKEN": "tok-secret"})
            )
        self.assertIn("gh auth login failed (exit 1) — gh not authenticated", err)
        self.assertIn("gh auth stderr: bad credentials", err)
        self.assertNotIn("tok-secret", err)

    def test_timeout_warns_and_is_non_fatal(self) -> None:
        def timing_out(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, 30)

        self.handler = timing_out
        with mock.patch.object(entrypoint.shutil, "which", return_value="/usr/bin/gh"):
            _out, err = self.capture(lambda: entrypoint.authenticate_gh({"AGENT_GIT_TOKEN": "tok"}))
        self.assertIn("gh auth login timed out — gh not authenticated", err)


class SeedContentSemantics(EntrypointTestCase):
    def make_seeds(self) -> None:
        (self.seed_base / "workspace" / "AGENTS.md").parent.mkdir(parents=True)
        (self.seed_base / "workspace" / "AGENTS.md").write_text("# seed\n", encoding="utf-8")
        (self.seed_base / "skills" / "propose.md").parent.mkdir(parents=True)
        (self.seed_base / "skills" / "propose.md").write_text("skill\n", encoding="utf-8")
        (self.seed_base / "docs" / "kb.md").parent.mkdir(parents=True)
        (self.seed_base / "docs" / "kb.md").write_text("docs\n", encoding="utf-8")

    def seed(self, env: dict[str, str] | None = None) -> tuple[str, str]:
        spec = self.load_default_spec()
        return self.capture(lambda: entrypoint.seed_content(spec, env or dict(os.environ)))

    def test_first_boot_copies_workspace_skills_and_docs(self) -> None:
        self.make_seeds()
        self.seed()
        self.assertEqual("# seed\n", (self.data / "workspace" / "AGENTS.md").read_text("utf-8"))
        self.assertEqual("skill\n", (self.data / "skills" / "propose.md").read_text("utf-8"))
        self.assertEqual("docs\n", (self.data / "workspace" / "docs" / "kb.md").read_text("utf-8"))
        self.assertTrue((self.data / "workspace" / "journal").is_dir())
        # The hard standard: docs live under workspace/, never {data}/docs.
        self.assertFalse((self.data / "docs").exists())

    def test_workspace_is_first_boot_only_and_survives_evolution(self) -> None:
        self.make_seeds()
        self.seed()
        evolved = self.data / "workspace" / "AGENTS.md"
        evolved.write_text("# evolved by agent\n", encoding="utf-8")
        (self.data / "workspace" / "journal" / "entry.md").write_text("j\n", encoding="utf-8")
        self.seed()
        self.assertEqual("# evolved by agent\n", evolved.read_text("utf-8"))
        self.assertTrue((self.data / "workspace" / "journal" / "entry.md").is_file())

    def test_agent_sync_forces_workspace_reseed(self) -> None:
        # AGENT_SYNC=1: the named reset — seeded persona files are
        # overwritten with image content on an existing volume, while
        # agent-written files outside the seed set (journal, memories)
        # survive.
        self.make_seeds()
        self.seed()
        evolved = self.data / "workspace" / "AGENTS.md"
        evolved.write_text("# evolved by agent\n", encoding="utf-8")
        (self.data / "workspace" / "journal" / "entry.md").write_text("j\n", encoding="utf-8")
        out, _err = self.seed({"AGENT_SYNC": "1"})
        self.assertEqual("# seed\n", evolved.read_text("utf-8"))
        self.assertTrue((self.data / "workspace" / "journal" / "entry.md").is_file())
        self.assertIn("AGENT_SYNC=1 — re-seeding workspace", out)

    def test_agent_sync_on_fresh_volume_behaves_like_first_boot(self) -> None:
        self.make_seeds()
        _out, _err = self.seed({"AGENT_SYNC": "1"})
        self.assertEqual("# seed\n", (self.data / "workspace" / "AGENTS.md").read_text("utf-8"))

    def test_skills_replaced_every_boot(self) -> None:
        self.make_seeds()
        self.seed()
        stale = self.data / "skills" / "stale-skill.md"
        stale.write_text("old\n", encoding="utf-8")
        self.seed()
        self.assertFalse(stale.exists())
        self.assertTrue((self.data / "skills" / "propose.md").is_file())

    def test_docs_replaced_every_boot(self) -> None:
        self.make_seeds()
        self.seed()
        stale = self.data / "workspace" / "docs" / "stale.md"
        stale.write_text("old\n", encoding="utf-8")
        self.seed()
        self.assertFalse(stale.exists())
        self.assertTrue((self.data / "workspace" / "docs" / "kb.md").is_file())

    def test_no_seeds_still_creates_workspace_and_journal(self) -> None:
        out, err = self.seed()
        self.assertEqual("", err)
        self.assertTrue((self.data / "workspace" / "journal").is_dir())

    def test_skip_seed_env_skips_content_seeding_only(self) -> None:
        self.make_seeds()
        out, _err = self.seed({"AGENT_SKIP_SEED": "1"})
        self.assertIn("Content seeding skipped (AGENT_SKIP_SEED=1", out)
        self.assertFalse((self.data / "workspace").exists())
        self.assertFalse((self.data / "skills").exists())

    def test_symlinked_skills_refused_and_victim_intact(self) -> None:
        # {data} is agent-writable: a symlink at a seeded root used to send
        # an uncaught OSError through main() — a permanent boot crash-loop.
        self.make_seeds()
        victim = self.home / "victim"
        victim.mkdir()
        (victim / "keep.md").write_text("keep\n", encoding="utf-8")
        self.data.mkdir(parents=True, exist_ok=True)
        os.symlink(victim, self.data / "skills")
        _out, err = self.seed()
        self.assertIn("refusing to replace skills", err)
        self.assertEqual("keep\n", (victim / "keep.md").read_text("utf-8"))
        self.assertTrue((self.data / "skills").is_symlink())
        self.assertEqual("# seed\n", (self.data / "workspace" / "AGENTS.md").read_text("utf-8"))

    def test_fifo_skills_refused_without_crash(self) -> None:
        self.make_seeds()
        self.data.mkdir(parents=True, exist_ok=True)
        os.mkfifo(self.data / "skills")
        _out, err = self.seed()
        self.assertIn("refusing to replace skills", err)

    def test_symlinked_workspace_refused_blocks_write_redirect(self) -> None:
        # mkdir(exist_ok=True) passes through a workspace symlink and the
        # docs/journal writes used to land inside the symlink target.
        self.make_seeds()
        victim = self.home / "victim"
        victim.mkdir()
        (victim / "marker.md").write_text("m\n", encoding="utf-8")
        self.data.mkdir(parents=True, exist_ok=True)
        os.symlink(victim, self.data / "workspace")
        _out, err = self.seed()
        self.assertIn("refusing to seed", err)
        self.assertEqual(["marker.md"], sorted(p.name for p in victim.iterdir()))
        self.assertFalse((victim / "journal").exists())

    def test_symlinked_docs_refused_and_target_intact(self) -> None:
        # docs_dst under a symlinked parent used to be rmtree'd through the
        # link, deleting real files in the target directory.
        self.make_seeds()
        (self.data / "workspace").mkdir(parents=True)
        victim = self.home / "docs-victim"
        victim.mkdir()
        (victim / "keep.md").write_text("keep\n", encoding="utf-8")
        os.symlink(victim, self.data / "workspace" / "docs")
        _out, err = self.seed()
        self.assertIn("refusing to replace docs", err)
        self.assertEqual("keep\n", (victim / "keep.md").read_text("utf-8"))


class SeedWorkspaceReconcile(EntrypointTestCase):
    """Decision-table coverage for the three-way workspace seed reconcile:
    image copy vs recorded baseline vs live file."""

    def make_workspace_seed(self, text: str = "# seed\n", rel: str = "AGENTS.md") -> Path:
        src = self.seed_base / "workspace" / rel
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text(text, encoding="utf-8")
        return src

    def seed(self, env: dict[str, str] | None = None) -> tuple[str, str]:
        spec = self.load_default_spec()
        return self.capture(lambda: entrypoint.seed_content(spec, env or dict(os.environ)))

    def baselines(self) -> dict[str, str]:
        return entrypoint._read_seed_baselines()

    def test_first_boot_records_baselines(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        self.assertEqual({"AGENTS.md": entrypoint._file_digest(src)}, self.baselines())

    def test_untouched_file_fast_forwards_to_image_version(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        out, err = self.seed()
        live = self.data / "workspace" / "AGENTS.md"
        self.assertEqual("# new image version\n", live.read_text("utf-8"))
        self.assertEqual({"AGENTS.md": entrypoint._file_digest(src)}, self.baselines())
        self.assertIn("seeded workspace file AGENTS.md fast-forwarded to image version", out)
        self.assertEqual("", err)
        self.assertFalse((self.data / "workspace" / ".seed-updates").exists())

    def test_unchanged_image_is_noop(self) -> None:
        self.make_workspace_seed()
        self.seed()
        out, err = self.seed()
        self.assertNotIn("fast-forwarded", out)
        self.assertEqual("", err)

    def test_agent_modified_file_conflicts(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        live = self.data / "workspace" / "AGENTS.md"
        live.write_text("# agent edit\n", encoding="utf-8")
        _out, err = self.seed()
        self.assertEqual("# agent edit\n", live.read_text("utf-8"))
        staged = self.data / "workspace" / ".seed-updates" / "AGENTS.md"
        self.assertEqual("# new image version\n", staged.read_text("utf-8"))
        self.assertIn("AGENTS.md", err)
        self.assertIn(".seed-updates/AGENTS.md", err)
        for content in ("# agent edit", "# new image version"):
            self.assertNotIn(content, err)
        # Baseline keeps the old digest (the agent has not adopted anything).
        self.assertEqual(
            {"AGENTS.md": entrypoint.hashlib.sha256(b"# seed\n").hexdigest()},
            self.baselines(),
        )

    def test_adopting_image_content_resolves_conflict(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        live = self.data / "workspace" / "AGENTS.md"
        live.write_text("# agent edit\n", encoding="utf-8")
        self.seed()
        live.write_text("# new image version\n", encoding="utf-8")
        out, err = self.seed()
        self.assertFalse((self.data / "workspace" / ".seed-updates").exists())
        self.assertEqual({"AGENTS.md": entrypoint._file_digest(src)}, self.baselines())
        self.assertIn("fast-forwarded", out)
        self.assertEqual("", err)

    def test_agent_deleted_file_not_restored_when_image_changed(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        (self.data / "workspace" / "AGENTS.md").unlink()
        _out, err = self.seed()
        self.assertFalse((self.data / "workspace" / "AGENTS.md").exists())
        self.assertIn(
            "seeded workspace file AGENTS.md is missing (agent-deleted?) — "
            "not restored; AGENT_SYNC=1 re-seeds",
            err,
        )

    def test_agent_deleted_file_with_unchanged_image_stays_silent(self) -> None:
        self.make_workspace_seed()
        self.seed()
        (self.data / "workspace" / "AGENTS.md").unlink()
        _out, err = self.seed()
        self.assertFalse((self.data / "workspace" / "AGENTS.md").exists())
        self.assertEqual("", err)

    def test_removed_from_seed_drops_baseline_and_warns_once(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.unlink()
        _out, err = self.seed()
        self.assertIn("no longer shipped", err)
        live = self.data / "workspace" / "AGENTS.md"
        self.assertEqual("# seed\n", live.read_text("utf-8"))
        self.assertEqual({}, self.baselines())
        self.assertFalse((self.data / "seed-baselines").exists())
        _out2, err2 = self.seed()
        self.assertNotIn("no longer shipped", err2)

    def test_agent_sync_resets_baselines_and_clears_conflicts(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        live = self.data / "workspace" / "AGENTS.md"
        live.write_text("# agent edit\n", encoding="utf-8")
        self.seed()
        staged = self.data / "workspace" / ".seed-updates" / "AGENTS.md"
        self.assertTrue(staged.is_file())
        self.seed({"AGENT_SYNC": "1"})
        self.assertEqual("# new image version\n", live.read_text("utf-8"))
        self.assertFalse((self.data / "workspace" / ".seed-updates").exists())
        self.assertEqual({"AGENTS.md": entrypoint._file_digest(src)}, self.baselines())

    def test_malformed_marker_self_heals_identical_and_conflicts_differing(
        self,
    ) -> None:
        src = self.make_workspace_seed()
        self.make_workspace_seed("# two\n", rel="SOUL.md")
        self.seed()
        (self.data / "seed-baselines").write_text("not json", encoding="utf-8")
        diverged = self.data / "workspace" / "SOUL.md"
        diverged.write_text("# agent soul\n", encoding="utf-8")
        out, err = self.seed()
        # Identical live file (AGENTS.md) self-heals; differing one conflicts.
        self.assertIn("AGENTS.md fast-forwarded", out)
        staged_soul = self.data / "workspace" / ".seed-updates" / "SOUL.md"
        self.assertEqual("# two\n", staged_soul.read_text("utf-8"))
        self.assertEqual("# agent soul\n", diverged.read_text("utf-8"))
        self.assertIn("SOUL.md", err)
        self.assertEqual({"AGENTS.md": entrypoint._file_digest(src)}, self.baselines())

    def test_malformed_marker_reseeds_missing_live_files(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        (self.data / "seed-baselines").write_text("[]", encoding="utf-8")
        (self.data / "workspace" / "AGENTS.md").unlink()
        self.seed()
        live = self.data / "workspace" / "AGENTS.md"
        self.assertEqual("# seed\n", live.read_text("utf-8"))
        self.assertEqual({"AGENTS.md": entrypoint._file_digest(src)}, self.baselines())

    def test_symlinked_conflict_dir_refused(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        live = self.data / "workspace" / "AGENTS.md"
        live.write_text("# agent edit\n", encoding="utf-8")
        victim = self.home / "victim"
        victim.mkdir()
        (victim / "keep.md").write_text("keep\n", encoding="utf-8")
        os.symlink(victim, self.data / "workspace" / ".seed-updates")
        _out, err = self.seed()
        self.assertIn("refusing to stage .seed-updates/AGENTS.md", err)
        self.assertEqual("keep\n", (victim / "keep.md").read_text("utf-8"))
        self.assertEqual(["keep.md"], sorted(p.name for p in victim.iterdir()))

    def test_docs_subtree_excluded_from_baselines(self) -> None:
        self.make_workspace_seed()
        self.make_workspace_seed("# wd\n", rel="docs/guide.md")
        self.seed()
        expected = {
            "AGENTS.md": entrypoint._file_digest(self.seed_base / "workspace" / "AGENTS.md")
        }
        self.assertEqual(expected, self.baselines())

    def test_nested_path_conflict_stages_with_parents(self) -> None:
        src = self.make_workspace_seed("# tpl\n", rel="templates/x.md")
        self.seed()
        src.write_text("# tpl new\n", encoding="utf-8")
        live = self.data / "workspace" / "templates" / "x.md"
        live.write_text("# agent tpl\n", encoding="utf-8")
        self.seed()
        staged = self.data / "workspace" / ".seed-updates" / "templates" / "x.md"
        self.assertEqual("# tpl new\n", staged.read_text("utf-8"))
        self.assertEqual("# agent tpl\n", live.read_text("utf-8"))

    def test_symlinked_live_file_staged_not_overwritten(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        live = self.data / "workspace" / "AGENTS.md"
        target = self.home / "agent-copy.md"
        target.write_text("# seed\n", encoding="utf-8")
        live.unlink()
        os.symlink(target, live)
        _out, err = self.seed()
        self.assertTrue(live.is_symlink())
        self.assertEqual("# seed\n", target.read_text("utf-8"))
        staged = self.data / "workspace" / ".seed-updates" / "AGENTS.md"
        self.assertEqual("# new image version\n", staged.read_text("utf-8"))
        self.assertIn("symlink", err)

    def test_unsafe_marker_keys_dropped_not_joined(self) -> None:
        # Marker keys are joined into filesystem paths; an absolute or
        # traversal key used to escape the workspace and, via the adopted
        # row, unlink out-of-tree files. Unsafe entries must be dropped at
        # read time instead.
        src = self.make_workspace_seed()
        self.seed()
        victim = self.home / "precious-agent-file.txt"
        victim.write_text("precious\n", encoding="utf-8")
        good = entrypoint._file_digest(src) or ""
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "seed-baselines").write_text(
            json.dumps(
                {
                    str(victim): "deadbeef",
                    "../escape": "x",
                    ".": "x",
                    "": "x",
                    "a\x00b": "x",
                    "AGENTS.md": good,
                }
            ),
            encoding="utf-8",
        )
        _out, err = self.seed()
        self.assertEqual("precious\n", victim.read_text("utf-8"))
        self.assertFalse((self.data / "workspace" / "escape").exists())
        self.assertEqual({"AGENTS.md": good}, self.baselines())
        self.assertEqual("", err)

    def test_agent_sync_restores_agent_deleted_file(self) -> None:
        self.make_workspace_seed()
        self.seed()
        (self.data / "workspace" / "AGENTS.md").unlink()
        self.seed({"AGENT_SYNC": "1"})
        live = self.data / "workspace" / "AGENTS.md"
        self.assertEqual("# seed\n", live.read_text("utf-8"))

    def test_symlinked_staged_target_refused(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        live = self.data / "workspace" / "AGENTS.md"
        live.write_text("# agent edit\n", encoding="utf-8")
        staging = self.data / "workspace" / ".seed-updates"
        staging.mkdir(parents=True)
        victim = self.home / "staging-victim.md"
        victim.write_text("keep\n", encoding="utf-8")
        os.symlink(victim, staging / "AGENTS.md")
        _out, err = self.seed()
        self.assertIn("refusing to stage .seed-updates/AGENTS.md", err)
        self.assertIn("symlink in the path", err)
        self.assertEqual("keep\n", victim.read_text("utf-8"))

    def test_unreadable_image_source_left_untouched(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        src.chmod(0o000)
        self.addCleanup(src.chmod, 0o644)
        _out, err = self.seed()
        self.assertIn("cannot read seeded workspace source AGENTS.md", err)
        live = self.data / "workspace" / "AGENTS.md"
        self.assertEqual("# seed\n", live.read_text("utf-8"))
        # The untrackable entry drops: no repeat warn on the next boot.
        self.assertEqual({}, self.baselines())

    def test_unreadable_source_marker_entry_dropped_after_one_warn(self) -> None:
        # A marker key naming a node the seed tree does not ship as a file
        # ("docs", no slash) can never reconcile; it must be dropped with
        # one warn instead of firing on every boot.
        self.make_workspace_seed()
        self.seed()
        kept = self.baselines()["AGENTS.md"]
        marker = self.data / "seed-baselines"
        marker.write_text(json.dumps({"docs": "x", "AGENTS.md": kept}), encoding="utf-8")
        _out, err = self.seed()
        self.assertIn("seeded workspace file docs", err)
        self.assertEqual({"AGENTS.md": kept}, self.baselines())
        _out2, err2 = self.seed()
        self.assertNotIn("seeded workspace file docs", err2)

    def test_symlinked_intermediate_staging_dir_refused_for_staging(self) -> None:
        src = self.make_workspace_seed("# tpl\n", rel="persona/x.md")
        self.seed()
        src.write_text("# tpl new\n", encoding="utf-8")
        live = self.data / "workspace" / "persona" / "x.md"
        live.write_text("# agent\n", encoding="utf-8")
        victim = self.home / "staging-victim"
        victim.mkdir()
        (victim / "x.md").write_text("precious\n", encoding="utf-8")
        staging = self.data / "workspace" / ".seed-updates"
        staging.mkdir()
        os.symlink(victim, staging / "persona")
        _out, err = self.seed()
        self.assertIn("refusing to stage .seed-updates/persona/x.md", err)
        self.assertIn("symlink in the path", err)
        self.assertEqual("precious\n", (victim / "x.md").read_text("utf-8"))
        self.assertEqual("# agent\n", live.read_text("utf-8"))

    def test_nested_fast_forward_without_staging_is_silent(self) -> None:
        # No prior conflict means no staging tree; pruning must not warn
        # about the missing parents of a copy it never staged.
        src = self.make_workspace_seed("# tpl\n", rel="persona/x.md")
        self.seed()
        src.write_text("# tpl new\n", encoding="utf-8")
        out, err = self.seed()
        live = self.data / "workspace" / "persona" / "x.md"
        self.assertEqual("# tpl new\n", live.read_text("utf-8"))
        self.assertIn("fast-forwarded", out)
        self.assertEqual("", err)

    def test_symlinked_intermediate_staging_dir_refused_for_cleanup(self) -> None:
        src = self.make_workspace_seed("# tpl\n", rel="persona/x.md")
        self.seed()
        src.write_text("# tpl new\n", encoding="utf-8")
        live = self.data / "workspace" / "persona" / "x.md"
        live.write_text("# agent\n", encoding="utf-8")
        self.seed()
        staged_parent = self.data / "workspace" / ".seed-updates" / "persona"
        staged_parent.joinpath("x.md").unlink()
        staged_parent.rmdir()
        victim = self.home / "cleanup-victim"
        victim.mkdir()
        (victim / "x.md").write_text("precious\n", encoding="utf-8")
        os.symlink(victim, staged_parent)
        live.write_text("# tpl new\n", encoding="utf-8")
        _out, err = self.seed()
        self.assertIn("refusing to clean up .seed-updates/persona/x.md", err)
        self.assertEqual("precious\n", (victim / "x.md").read_text("utf-8"))

    def test_symlinked_staging_root_refused_for_cleanup(self) -> None:
        src = self.make_workspace_seed()
        self.seed()
        src.write_text("# new image version\n", encoding="utf-8")
        live = self.data / "workspace" / "AGENTS.md"
        live.write_text("# agent edit\n", encoding="utf-8")
        self.seed()
        staging = self.data / "workspace" / ".seed-updates"
        shutil.rmtree(staging)
        victim = self.home / "root-cleanup-victim"
        victim.mkdir()
        (victim / "AGENTS.md").write_text("staged\n", encoding="utf-8")
        os.symlink(victim, staging)
        live.write_text("# new image version\n", encoding="utf-8")
        _out, err = self.seed()
        self.assertIn("refusing to clean up .seed-updates/AGENTS.md", err)
        self.assertIn("symlink in the path", err)
        self.assertEqual("staged\n", (victim / "AGENTS.md").read_text("utf-8"))
        self.assertTrue(victim.is_dir())


class MemoryStatusLadder(EntrypointTestCase):
    def status(self, payload: str) -> str:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:4] == ["openclaw", "memory", "status", "--agent"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
            return self._ok(cmd)

        self.handler = handler
        action_holder: list[str] = []

        def run_it() -> None:
            action_holder.append(entrypoint.check_memory_status())

        self.capture(run_it)
        return action_holder[0]

    def test_clean_index_skips(self) -> None:
        action = self.status('[{"status": {"files": 5, "dirty": false}}]')
        self.assertEqual("skip", action)

    def test_dirty_index_is_incremental(self) -> None:
        action = self.status('[{"status": {"files": 5, "dirty": true}}]')
        self.assertEqual("incremental", action)

    def test_identity_mismatched_is_force(self) -> None:
        action = self.status(
            '[{"status": {"files": 5, "custom": {"indexIdentity": '
            '{"status": "mismatched", "reason": "model changed"}}}}]'
        )
        self.assertEqual("force", action)

    def test_identity_missing_is_force(self) -> None:
        action = self.status(
            '[{"status": {"files": 5, "custom": {"indexIdentity": {"status": "missing"}}}}]'
        )
        self.assertEqual("force", action)

    def test_unparseable_json_defaults_to_force(self) -> None:
        self.assertEqual("force", self.status(""))

    def test_malformed_structure_defaults_to_force(self) -> None:
        self.assertEqual("force", self.status('[{"no_status": 1}]'))

    def test_nonzero_exit_defaults_to_force(self) -> None:
        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 2, stdout="[]", stderr="")

        self.handler = failing
        action_holder: list[str] = []
        self.capture(lambda: action_holder.append(entrypoint.check_memory_status()))
        self.assertEqual("force", action_holder[0])

    def test_timeout_defaults_to_force(self) -> None:
        def timing_out(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, 60)

        self.handler = timing_out
        action_holder: list[str] = []
        self.capture(lambda: action_holder.append(entrypoint.check_memory_status()))
        self.assertEqual("force", action_holder[0])


class ReindexRetryMatrix(EntrypointTestCase):
    def memory_index_calls(self) -> list[list[str]]:
        # --force belongs to the `memory index` subcommand; placing it at
        # the memory-group level ("memory --force index") is rejected by
        # the pinned CLI (docs.openclaw.ai/cli/memory).
        return [c for c in self.calls if c[:2] == ["openclaw", "memory"] and "index" in c]

    def reindex(
        self, results: list[subprocess.CompletedProcess[str]], force: bool = True
    ) -> tuple[str, str]:
        queue = list(results)

        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "memory"] and "index" in cmd:
                if queue:
                    item = queue.pop(0)
                    return subprocess.CompletedProcess(
                        cmd, item.returncode, item.stdout, item.stderr
                    )
                return self._ok(cmd)
            return self._ok(cmd)

        self.handler = handler
        with mock.patch.object(time, "sleep"):
            return self.capture(lambda: entrypoint.reindex_memory(force=force))

    def test_success_on_first_attempt(self) -> None:
        out, err = self.reindex([subprocess.CompletedProcess([], 0, stdout="", stderr="")])
        self.assertEqual("", err)
        self.assertIn("memory reindex succeeded (attempt 1/3)", out)
        self.assertEqual(1, len(self.memory_index_calls()))

    def test_force_flag_inserted_for_full_rebuild(self) -> None:
        self.reindex([subprocess.CompletedProcess([], 0, stdout="", stderr="")], force=True)
        self.assertEqual(
            ["openclaw", "memory", "index", "--force", "--agent", "main", "--verbose"],
            self.memory_index_calls()[0],
        )

    def test_no_force_flag_for_incremental(self) -> None:
        self.reindex([subprocess.CompletedProcess([], 0, stdout="", stderr="")], force=False)
        self.assertEqual(
            ["openclaw", "memory", "index", "--agent", "main", "--verbose"],
            self.memory_index_calls()[0],
        )

    def test_failure_retries_three_times_then_gives_up(self) -> None:
        _out, err = self.reindex(
            [
                subprocess.CompletedProcess([], 1, stdout="", stderr="e1"),
                subprocess.CompletedProcess([], 1, stdout="", stderr="e2"),
                subprocess.CompletedProcess([], 1, stdout="", stderr="e3"),
            ]
        )
        self.assertEqual(3, len(self.memory_index_calls()))
        self.assertIn("memory reindex failed after 3 attempts", err)

    def test_degraded_success_is_not_retried(self) -> None:
        # Exit 0 with "chunks_vec not updated" (openclaw 2026.11.3+) means
        # the index was rebuilt with FTS-only recall; the cause is a missing
        # embedding provider — deterministic, so retrying cannot upgrade it.
        degraded = subprocess.CompletedProcess([], 0, stdout="", stderr="chunks_vec not updated")
        out, err = self.reindex([degraded])
        self.assertEqual(1, len(self.memory_index_calls()))
        self.assertIn("memory reindex succeeded with degraded recall", out)
        self.assertIn("semantic vectors unavailable (FTS-only)", out)
        self.assertEqual("", err)
        self.assertNotIn("memory reindex failed after 3 attempts", err)

    def test_timeout_retries_then_gives_up(self) -> None:
        def timing_out(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, 600)

        self.handler = timing_out
        with mock.patch.object(time, "sleep"):
            _out, err = self.capture(lambda: entrypoint.reindex_memory())
        self.assertEqual(3, len(self.memory_index_calls()))
        self.assertIn("memory reindex failed after 3 attempts", err)


class PostStartupFlow(EntrypointTestCase):
    def setUp(self) -> None:
        super().setUp()
        # The skills-reconcile settle sleep is real (DOCTOR_SETTLE_S) but
        # must never stall the suite — record it instead.
        self.sleeps: list[float] = []
        sleep_patcher = mock.patch.object(entrypoint.time, "sleep", side_effect=self.sleeps.append)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def run_post_startup(self, env: dict[str, str] | None = None) -> tuple[str, str]:
        spec = self.load_default_spec()
        return self.capture(lambda: entrypoint.post_startup(spec, env or dict(os.environ)))

    def test_healthy_gateway_orders_cron_then_memory_then_checks(self) -> None:
        def dirty_status(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:4] == ["openclaw", "memory", "status", "--agent"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='[{"status": {"files": 3, "dirty": true}}]', stderr=""
                )
            return self._ok(cmd)

        self.handler = dirty_status
        out, err = self.run_post_startup()
        self.assertEqual("", err)
        self.assertIn("Gateway healthy — running post-startup tasks", out)
        health_idx = self.index_of("openclaw", "health")
        validate_idx = self.index_of("openclaw", "config", "validate")
        # One shared doctor run feeds the skills reconcile and the lint
        # summary — it precedes the final config validate now.
        doctor_idx = max(i for i, c in enumerate(self.calls) if c[:2] == ["openclaw", "doctor"])
        self.assertLess(health_idx, doctor_idx)
        self.assertLess(doctor_idx, validate_idx)
        # Memory reindex lives in the offline parent phase now — the
        # post-startup child must not touch it while the gateway is up.
        self.assertFalse(self.has_call("openclaw", "memory", "status"))
        self.assertFalse(self.has_call("openclaw", "memory", "index"))

    def test_seed_automations_invoked_in_process_with_spec_model(self) -> None:
        self.run_post_startup()
        self.assertEqual([["--model", "zai/glm-5.3-flash"]], self.automation_argv)

    def test_cron_failure_is_non_fatal_warning(self) -> None:
        with mock.patch.object(entrypoint.seed_automations, "main", side_effect=SystemExit(1)):
            _out, err = self.run_post_startup()
        self.assertIn("cron seeding failed (exit 1, non-fatal)", err)

    def test_unhealthy_gateway_skips_everything(self) -> None:
        def unhealthy(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "health"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="down")
            return self._ok(cmd)

        self.handler = unhealthy
        ticks = iter(range(0, 10**6, 5))

        with (
            mock.patch.object(time, "monotonic", side_effect=lambda: next(ticks)),
            mock.patch.object(time, "sleep"),
        ):
            _out, err = self.run_post_startup()
        self.assertIn("gateway did not become healthy within 180s", err)
        self.assertEqual([], self.automation_argv)
        self.assertFalse(self.has_call("openclaw", "memory", "status"))

    def test_offline_reindex_env_off_skips_ladder(self) -> None:
        out, err = self.capture(
            lambda: entrypoint.reconcile_memory_index({"AGENT_MEMORY_REINDEX": "0"})
        )
        self.assertIn("memory reindex: skipped (AGENT_MEMORY_REINDEX=0)", out)
        self.assertEqual("", err)
        self.assertFalse(self.has_call("openclaw", "memory", "status"))

    def test_offline_reindex_skips_clean_index(self) -> None:
        def clean(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:4] == ["openclaw", "memory", "status", "--agent"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='[{"status": {"files": 5, "dirty": false}}]', stderr=""
                )
            return self._ok(cmd)

        self.handler = clean
        out, err = self.capture(lambda: entrypoint.reconcile_memory_index({}))
        self.assertIn("memory reindex: complete", out)
        self.assertEqual("", err)
        self.assertFalse(self.has_call("openclaw", "memory", "index"))

    def test_offline_reindex_dirty_index_runs_incremental(self) -> None:
        def dirty(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:4] == ["openclaw", "memory", "status", "--agent"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='[{"status": {"files": 5, "dirty": true}}]', stderr=""
                )
            return self._ok(cmd)

        self.handler = dirty
        out, _err = self.capture(lambda: entrypoint.reconcile_memory_index({}))
        self.assertTrue(self.has_call("openclaw", "memory", "index"))
        for call in self.calls_with("openclaw", "memory", "index"):
            self.assertNotIn("--force", call)

    def test_stale_reindex_locks_removed_before_status(self) -> None:
        lock = self.data / "agents" / "main" / "agent" / "stale.reindex-lock.sqlite"
        lock.parent.mkdir(parents=True)
        lock.write_text("", encoding="utf-8")
        keeper = self.data / "agents" / "main" / "agent" / "other.sqlite"
        keeper.write_text("", encoding="utf-8")
        out, _err = self.capture(lambda: entrypoint.reconcile_memory_index({}))
        self.assertIn("removing 1 stale reindex lock(s)", out)
        self.assertFalse(lock.exists())
        self.assertTrue(keeper.exists())

    def test_doctor_findings_disable_unavailable_skills(self) -> None:
        findings = {
            "findings": [
                {
                    "checkId": "core/doctor/skills-readiness",
                    "path": "skills.entries.propose-doc-edit.enabled",
                },
                {
                    "checkId": "core/doctor/something-else",
                    "path": "skills.entries.other.enabled",
                },
            ]
        }

        def doctor(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "doctor"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(findings), stderr="")
            return self._ok(cmd)

        self.handler = doctor
        self.run_post_startup()
        # One batched write for the confirmed finding (persisted across
        # the settle-spaced confirm run) — not one CLI call per skill.
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "--batch-json",
                    '[{"path": "skills.entries.propose-doc-edit.enabled", "value": false}]',
                ]
            ],
            self.calls_with("openclaw", "config", "set"),
        )
        self.assertEqual(
            "propose-doc-edit\n",
            (self.data / "doctor-disabled-skills").read_text(encoding="utf-8"),
        )
        self.assertEqual([entrypoint.DOCTOR_SETTLE_S], self.sleeps)

    def test_doctor_findings_with_nonzero_exit_still_disable(self) -> None:
        # doctor --lint exits 1 iff any finding exists (verified against the
        # pinned image) — the old returncode guard made this the dead-code
        # path: findings were present exactly when the parse was skipped.
        findings = {
            "findings": [
                {
                    "checkId": "core/doctor/skills-readiness",
                    "path": "skills.entries.propose-doc-edit.enabled",
                }
            ]
        }

        def doctor(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "doctor"]:
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(findings), stderr="")
            return self._ok(cmd)

        self.handler = doctor
        self.run_post_startup()
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "--batch-json",
                    '[{"path": "skills.entries.propose-doc-edit.enabled", "value": false}]',
                ]
            ],
            self.calls_with("openclaw", "config", "set"),
        )

    def test_healed_skill_is_reenabled(self) -> None:
        # A skill the doctor disabled in an earlier boot (marker present)
        # whose finding stays cleared is re-enabled — but only after the
        # confirm run actually observed it enabled (disabled skills are
        # never flagged, so "not flagged" alone is not proof).
        self.write_openclaw_config(
            json.dumps({"skills": {"entries": {"old-skill": {"enabled": False}}}})
        )
        self._write_doctor_marker("old-skill\n")

        self.run_post_startup()
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "--batch-json",
                    '[{"path": "skills.entries.old-skill.enabled", "value": true}]',
                ]
            ],
            self.calls_with("openclaw", "config", "set"),
        )
        self.assertFalse((self.data / "doctor-disabled-skills").exists())
        self.assertFalse((self.data / "doctor-heal-attempts").exists())

    def test_steady_state_boot_writes_nothing(self) -> None:
        # The acceptance case: unchanged env, converged verdicts — zero
        # config writes, zero reload churn, and no confirm run (a single
        # doctor call feeds the reconcile and the diagnostics).
        self.write_openclaw_config(
            json.dumps({"skills": {"entries": {"gemini": {"enabled": False}}}})
        )
        self._write_doctor_marker("gemini\n")
        (self.data / "doctor-heal-attempts").write_text('{"gemini": ""}', encoding="utf-8")

        out, _err = self.run_post_startup()
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertEqual(1, len(self.calls_with("openclaw", "doctor")))
        self.assertEqual([], self.sleeps)
        self.assertIn("deferring 1 heal re-check(s)", out)
        self.assertEqual(
            "gemini\n", (self.data / "doctor-disabled-skills").read_text(encoding="utf-8")
        )

    def test_transient_finding_settles_clear_and_is_never_written(self) -> None:
        # A finding that exists only in the first doctor run (plugin
        # pre-warm, provider reach) is noise: nothing is disabled and
        # nothing lands in the marker.
        findings = {
            "findings": [
                {
                    "checkId": "core/doctor/skills-readiness",
                    "path": "skills.entries.gemini.enabled",
                }
            ]
        }

        def doctor(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if "--only" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}', stderr="")
            if cmd[:2] == ["openclaw", "doctor"]:
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(findings), stderr="")
            return self._ok(cmd)

        self.handler = doctor
        out, _err = self.run_post_startup()
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertEqual(1, len(self.calls_with("openclaw", "doctor", "--lint", "--only")))
        self.assertFalse((self.data / "doctor-disabled-skills").exists())
        self.assertIn("settled clear — leaving enabled", out)

    def test_unconfirmed_heal_is_redisabled_and_defers_retry(self) -> None:
        # Re-enabling a still-unavailable skill must land back disabled
        # in the SAME boot, and the retry defers until the image version
        # changes — this closes the one-shot verdict's disable→heal→
        # disable oscillation.
        self.write_openclaw_config(
            json.dumps({"skills": {"entries": {"gemini": {"enabled": False}}}})
        )
        self._write_doctor_marker("gemini\n")
        findings = {
            "findings": [
                {
                    "checkId": "core/doctor/skills-readiness",
                    "path": "skills.entries.gemini.enabled",
                }
            ]
        }

        def doctor(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if "--only" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(findings), stderr="")
            return self._ok(cmd)

        self.handler = doctor
        out, _err = self.run_post_startup()
        self.assertIn("still unavailable after re-enable", out)
        self.assertEqual(
            "gemini\n", (self.data / "doctor-disabled-skills").read_text(encoding="utf-8")
        )
        self.assertEqual(
            {"gemini": ""},
            json.loads((self.data / "doctor-heal-attempts").read_text(encoding="utf-8")),
        )

        # Second boot, same image version: fully quiet.
        self.calls.clear()
        out2, _err2 = self.run_post_startup()
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertEqual(1, len(self.calls_with("openclaw", "doctor")))
        self.assertIn("deferring 1 heal re-check(s)", out2)

    def test_confirm_run_failure_applies_first_run_verdict(self) -> None:
        findings = {
            "findings": [
                {
                    "checkId": "core/doctor/skills-readiness",
                    "path": "skills.entries.gemini.enabled",
                }
            ]
        }

        def doctor(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if "--only" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="not json", stderr="")
            if cmd[:2] == ["openclaw", "doctor"]:
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(findings), stderr="")
            return self._ok(cmd)

        self.handler = doctor
        _out, err = self.run_post_startup()
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "--batch-json",
                    '[{"path": "skills.entries.gemini.enabled", "value": false}]',
                ]
            ],
            self.calls_with("openclaw", "config", "set"),
        )
        self.assertIn("doctor confirm run failed", err)

    def test_operator_disabled_flagged_skill_is_not_rewritten(self) -> None:
        # enabled=false WITHOUT the marker is operator intent; a flag on
        # it records marker ownership but rewrites nothing (the batch
        # no-op filter, mirroring config_set's fast path).
        self.write_openclaw_config(
            json.dumps({"skills": {"entries": {"op-skill": {"enabled": False}}}})
        )
        findings = {
            "findings": [
                {
                    "checkId": "core/doctor/skills-readiness",
                    "path": "skills.entries.op-skill.enabled",
                }
            ]
        }

        def doctor(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "doctor"]:
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(findings), stderr="")
            return self._ok(cmd)

        self.handler = doctor
        self.run_post_startup()
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertEqual(
            "op-skill\n", (self.data / "doctor-disabled-skills").read_text(encoding="utf-8")
        )

    def test_operator_disabled_skill_is_never_reenabled(self) -> None:
        # enabled=false WITHOUT the doctor marker is operator intent
        # (spec config entry or hand-managed openclaw.json) — the doctor
        # reconcile only undoes its own actions.
        self.write_openclaw_config(
            json.dumps({"skills": {"entries": {"operator-skill": {"enabled": False}}}})
        )

        self.run_post_startup()
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertFalse((self.data / "doctor-disabled-skills").exists())

    def test_stale_marker_entry_without_config_is_dropped(self) -> None:
        self._write_doctor_marker("ghost-skill\n")

        self.run_post_startup()
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertFalse((self.data / "doctor-disabled-skills").exists())

    def test_unparseable_doctor_output_is_inert_and_keeps_the_marker(self) -> None:
        self._write_doctor_marker("old-skill\n")

        def doctor(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "doctor"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="not json", stderr="")
            return self._ok(cmd)

        self.handler = doctor
        self.run_post_startup()
        self.assertEqual([], self.calls_with("openclaw", "config", "set"))
        self.assertTrue((self.data / "doctor-disabled-skills").exists())

    def test_config_validation_and_lint_are_warn_only(self) -> None:
        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "config", "validate"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bad")
            if cmd[:2] == ["openclaw", "doctor"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="lint")
            return self._ok(cmd)

        self.handler = failing
        _out, err = self.run_post_startup()
        self.assertIn("config validation found issues", err)
        self.assertIn("doctor lint found issues", err)


class BackupBeforeUpgrade(EntrypointTestCase):
    """X1a: verified backup before an image-version delta touches a warm
    volume (`openclaw backup create --verify --output <dir>`, verified at
    the pinned tag). Fail-closed: a failed backup aborts the boot — data
    safety outranks gateway availability for a migration event."""

    def _marker(self) -> Path:
        return self.data / "last-image-version"

    def _delta_boot(self, version: str) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        entrypoint.backup_before_upgrade(
            {
                "AGENT_BASE_VERSION": version,
                "AGENT_BACKUP_DIR": str(self.data / "backups"),
            }
        )

    def test_dev_boot_without_version_skips_entirely(self) -> None:
        self.write_openclaw_config("{}")
        entrypoint.backup_before_upgrade({})
        self.assertEqual([], self.calls_with("openclaw", "backup"))
        self.assertFalse(self._marker().exists())

    def test_fresh_volume_writes_marker_without_backup(self) -> None:
        self._delta_boot("1.0")
        self.assertEqual([], self.calls_with("openclaw", "backup"))
        self.assertEqual("1.0", self._marker().read_text(encoding="utf-8").strip())

    def test_same_version_warm_volume_skips(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")
        self._delta_boot("1.0")
        self.assertEqual([], self.calls_with("openclaw", "backup"))
        self.assertEqual("1.0", self._marker().read_text(encoding="utf-8").strip())

    def test_version_delta_warm_volume_backs_up_and_updates_marker(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")
        self._delta_boot("2.0")
        call = self.calls_with("openclaw", "backup", "create")[0]
        self.assertIn("--verify", call)
        self.assertTrue(str(call[call.index("--output") + 1]).endswith("/backups"))
        self.assertEqual("2.0", self._marker().read_text(encoding="utf-8").strip())

    def test_missing_marker_on_warm_volume_counts_as_delta(self) -> None:
        # Volumes migrating from older images have no marker — they get the
        # backup on their first boot on a versioned image.
        self.write_openclaw_config("{}")
        self._delta_boot("2.0")
        self.assertEqual(1, len(self.calls_with("openclaw", "backup", "create")))

    def test_version_delta_runs_migration_before_backup(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")
        self._delta_boot("2.0")
        doctor_idx = next(
            i for i, call in enumerate(self.calls) if call[:3] == ["openclaw", "doctor", "--fix"]
        )
        self.assertIn("--non-interactive", self.calls[doctor_idx])
        backup_idx = next(
            i for i, call in enumerate(self.calls) if call[:3] == ["openclaw", "backup", "create"]
        )
        self.assertLess(doctor_idx, backup_idx)
        self.assertEqual("2.0", self._marker().read_text(encoding="utf-8").strip())

    def test_migration_failure_aborts_and_keeps_marker(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")

        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "doctor", "--fix"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="migration")
            return self._ok(cmd)

        self.handler = failing
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, redirect_stderr(err):
            self._delta_boot("2.0")
        self.assertEqual(1, ctx.exception.code)
        self.assertIn("state database migration failed", err.getvalue())
        self.assertEqual([], self.calls_with("openclaw", "backup", "create"))
        self.assertEqual("1.0", self._marker().read_text(encoding="utf-8").strip())

    def test_pre_migration_state_snapshot_taken_into_backups_dir(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")
        state = self.data / "state"
        state.mkdir(parents=True)
        (state / "openclaw.sqlite").write_bytes(b"db")
        (state / "openclaw.sqlite-wal").write_bytes(b"wal")
        self._delta_boot("2.0")
        backups = self.data / "backups"
        snapshots = sorted(p.name for p in backups.glob("pre-upgrade-state-*"))
        self.assertEqual(2, len(snapshots))
        self.assertTrue(snapshots[0].endswith(".sqlite"))
        self.assertTrue(snapshots[1].endswith(".sqlite-wal"))
        self.assertEqual(b"db", (backups / snapshots[0]).read_bytes())

    def test_missing_state_db_snapshots_nothing_and_migration_still_runs(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")
        self._delta_boot("2.0")
        self.assertEqual([], list((self.data / "backups").glob("pre-upgrade-state-*")))
        self.assertEqual(1, len(self.calls_with("openclaw", "doctor", "--fix")))

    def test_backup_failure_aborts_and_keeps_marker(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")

        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "backup", "create"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="disk full")
            return self._ok(cmd)

        self.handler = failing
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, redirect_stderr(err):
            self._delta_boot("2.0")
        self.assertEqual(1, ctx.exception.code)
        self.assertIn("upgrade backup failed", err.getvalue())
        self.assertEqual("1.0", self._marker().read_text(encoding="utf-8").strip())

    def test_backup_timeout_aborts(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")

        def hanging(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "backup", "create"]:
                raise subprocess.TimeoutExpired(cmd, 600)
            return self._ok(cmd)

        self.handler = hanging
        with self.assertRaises(SystemExit):
            self._delta_boot("2.0")

    def test_backup_dir_override_respected(self) -> None:
        self.write_openclaw_config("{}")
        self._marker().write_text("1.0", encoding="utf-8")
        custom = self.data / "custom-backups"
        entrypoint.backup_before_upgrade(
            {
                "AGENT_BASE_VERSION": "2.0",
                "AGENT_BACKUP_DIR": str(custom),
            }
        )
        call = self.calls_with("openclaw", "backup", "create")[0]
        self.assertEqual(str(custom), call[call.index("--output") + 1])
        self.assertEqual("2.0", self._marker().read_text(encoding="utf-8").strip())


class ManagedMcpRemoval(EntrypointTestCase):
    """X1c: de-specified MCP servers are removed — but only ones the base
    itself registered (marker `{data}/agent-managed-mcp`), never operator-
    additions, and never spec servers merely skipped by if_env. Removal is
    gated on features.mcp_prune (default off): the marker file lives in
    agent-writable {data}, so unsetting on its say-so is an opt-in, not a
    default."""

    SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "mcp_servers": [
            {"name": "kept", "command": "tool"},
            {"name": "guarded", "command": "tool", "if_env": ["NEEDED_KEY"]},
        ],
        "features": {"mcp_prune": True},
    }

    def _marker(self) -> Path:
        return self.data / "agent-managed-mcp"

    def _write_marker(self, names: list[str]) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        self._marker().write_text(json.dumps(names), encoding="utf-8")

    def _registered(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["openclaw", "mcp", "list"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"servers": ["kept", "guarded", "stale", "manual"]}),
                stderr="",
            )
        return self._ok(cmd)

    def _prime_args_marker(self) -> None:
        """Simulate a prior boot that registered this spec's servers: run
        reconcile against an unparsable (missing-everything) listing with
        pruning off, so only the args marker is written. Tests then flip
        the handler to a present-listing and assert on the second boot."""
        spec_doc = copy.deepcopy(self.SPEC)
        spec_doc.pop("features", None)
        self.capture(lambda: entrypoint.reconcile_mcp(self.load_spec_with(spec_doc), os.environ))
        self.calls.clear()

    def test_despecified_managed_server_is_unset(self) -> None:
        self._prime_args_marker()
        self._write_marker(["kept", "guarded", "stale"])
        self.handler = self._registered
        spec = self.load_spec_with(self.SPEC)
        out, _err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual(
            [["openclaw", "mcp", "unset", "stale"]],
            self.calls_with("openclaw", "mcp", "unset"),
        )
        self.assertIn("Removed MCP server 'stale'", out)
        self.assertEqual(
            ["kept", "guarded"], json.loads(self._marker().read_text(encoding="utf-8"))
        )

    def test_prune_off_leaves_de_specified_server_alone(self) -> None:
        # Default (features.mcp_prune unset): a forged or stale marker must
        # never unset anything — the drift surfaces as the orphan warn.
        self._prime_args_marker()
        self._write_marker(["kept", "stale"])
        self.handler = self._registered
        spec_doc = copy.deepcopy(self.SPEC)
        del spec_doc["features"]
        spec = self.load_spec_with(spec_doc)
        _out, err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual([], self.calls_with("openclaw", "mcp", "unset"))
        self.assertIn("MCP server 'stale' registered but not in spec", err)
        self.assertEqual(["kept", "stale"], json.loads(self._marker().read_text(encoding="utf-8")))

    def test_if_env_guarded_server_is_never_unset(self) -> None:
        # 'guarded' is in the spec (env merely unsatisfied this boot) — it
        # must not be treated as de-specified.
        self._prime_args_marker()
        self._write_marker(["kept", "guarded"])
        self.handler = self._registered
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual([], self.calls_with("openclaw", "mcp", "unset"))

    def test_manual_server_never_touched(self) -> None:
        # 'manual' is registered but was never base-managed (absent from
        # the marker) — removal must not consider it.
        self._prime_args_marker()
        self._write_marker(["kept"])
        self.handler = self._registered
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual([], self.calls_with("openclaw", "mcp", "unset"))

    def test_unset_failure_warns_and_keeps_marker_entry(self) -> None:
        self._prime_args_marker()
        self._write_marker(["kept", "stale"])

        def failing_unset(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "mcp", "unset"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="locked")
            return self._registered(cmd)

        self.handler = failing_unset
        spec = self.load_spec_with(self.SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertIn("mcp unset failed: stale", err)
        self.assertEqual(
            ["kept", "guarded", "stale"],
            json.loads(self._marker().read_text(encoding="utf-8")),
        )

    def test_already_gone_server_dropped_from_marker_silently(self) -> None:
        self._prime_args_marker()
        self._write_marker(["kept", "ghost"])

        def listing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "mcp", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"servers": ["kept"]}), stderr=""
                )
            return self._ok(cmd)

        self.handler = listing
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual([], self.calls_with("openclaw", "mcp", "unset"))
        self.assertEqual(
            ["kept", "guarded"], json.loads(self._marker().read_text(encoding="utf-8"))
        )

    def test_first_boot_writes_marker_with_spec_names(self) -> None:
        self._prime_args_marker()
        self.handler = self._registered
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        self.assertEqual([], self.calls_with("openclaw", "mcp", "unset"))
        self.assertEqual(
            ["kept", "guarded"], json.loads(self._marker().read_text(encoding="utf-8"))
        )


class PluginOrphanReport(EntrypointTestCase):
    """X1d: registry plugins installed but absent from the spec surface as
    a warn-only report. The base's own installs are recorded at first boot
    ({data}/agent-managed-plugins) — bundled and marker plugins are never
    orphans, and a missing marker (older-image volume) disables the report."""

    SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "plugins": [{"name": "approvals"}],
    }

    def _marker(self) -> Path:
        return self.data / "agent-managed-plugins"

    def _write_base_marker(self, ids: list[str]) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        self._marker().write_text(json.dumps(ids), encoding="utf-8")

    def _listing(
        self, installed: list[dict[str, object]]
    ) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"plugins": installed}), stderr=""
                )
            return self._ok(cmd)

        return handler

    def test_extra_registry_plugin_warns(self) -> None:
        self._write_base_marker(["zai", "llama-cpp"])
        self.handler = self._listing(
            [
                {"id": "approvals", "origin": "registry"},
                {"id": "old-plugin", "origin": "registry"},
            ]
        )
        spec = self.load_spec_with(self.SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertIn("plugin 'old-plugin' installed but not in spec", err)
        self.assertNotIn("approvals", err)

    def test_bundled_and_base_plugins_are_not_orphans(self) -> None:
        self._write_base_marker(["zai", "llama-cpp"])
        self.handler = self._listing(
            [
                {"id": "approvals", "origin": "registry"},
                {"id": "active-memory", "origin": "bundled"},
                {"id": "llama-cpp", "origin": "npm"},
                {"id": "zai", "origin": "registry"},
            ]
        )
        spec = self.load_spec_with(self.SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertNotIn("not in spec", err)

    def test_missing_marker_disables_report(self) -> None:
        # Volumes from older images have no marker — never mis-attribute.
        self.handler = self._listing([{"id": "old-plugin", "origin": "registry"}])
        spec = self.load_spec_with(self.SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertNotIn("not in spec", err)

    def test_unparseable_listing_stays_silent(self) -> None:
        self._write_base_marker([])

        def bad(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="not json", stderr="")
            return self._ok(cmd)

        self.handler = bad
        spec = self.load_spec_with(self.SPEC)
        _out, err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertNotIn("not in spec", err)

    def test_first_boot_snapshots_base_plugins(self) -> None:
        self.handler = self._listing(
            [
                {"id": "active-memory", "origin": "bundled"},
                {"id": "zai", "origin": "registry"},
                {"id": "llama-cpp", "origin": "npm"},
            ]
        )
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.first_boot_setup(spec))
        self.assertEqual(
            ["zai", "llama-cpp"],
            json.loads(self._marker().read_text(encoding="utf-8")),
        )


class McpPassThroughApply(EntrypointTestCase):
    """L2: per-server config knobs are applied via config set
    mcp.servers.<name>.<key> --strict-json after registration, every boot
    (config_set compares current value — knob drift heals); guarded
    servers with unsatisfied guards apply nothing."""

    SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "mcp_servers": [
            {
                "name": "slow",
                "url": "https://mcp.example.com/s",
                "config": {"requestTimeoutMs": 45000, "transport": "streamable-http"},
            },
            {
                "name": "opt",
                "url": "https://mcp.example.com/o",
                "config": {"oauth.token": "{env:OPT_TOKEN}"},
                "if_env": ["OPT_TOKEN"],
            },
        ],
    }

    def test_knobs_applied_as_config_sets(self) -> None:
        spec = self.load_spec_with(self.SPEC, {"OPT_TOKEN": "tok-1"})
        env = dict(os.environ)
        env["OPT_TOKEN"] = "tok-1"
        self.capture(lambda: entrypoint.reconcile_mcp(spec, env))
        sets = self.calls_with("openclaw", "config", "set")
        by_path = {c[3]: c[4] for c in sets if c[3].startswith("mcp.servers.")}
        self.assertEqual("45000", by_path.get("mcp.servers.slow.requestTimeoutMs"))
        self.assertEqual('"streamable-http"', by_path.get("mcp.servers.slow.transport"))
        self.assertEqual('"tok-1"', by_path.get("mcp.servers.opt.oauth.token"))
        for call in sets:
            if call[3].startswith("mcp.servers."):
                self.assertIn("--strict-json", call)

    def test_guard_unsatisfied_applies_no_knobs(self) -> None:
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        paths = [c[3] for c in self.calls_with("openclaw", "config", "set")]
        self.assertEqual([], [p for p in paths if p.startswith("mcp.servers.opt.")])


class McpOAuthApply(EntrypointTestCase):
    """L2: first-class auth="oauth" + oauth metadata land as
    mcp.servers.<name>.auth / .oauth strict-json config sets after
    registration; guarded servers apply nothing when the guard fails."""

    SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "mcp_servers": [
            {
                "name": "docs",
                "url": "https://mcp.example.com/mcp",
                "auth": "oauth",
                "oauth": {"identity": "shared", "scope": "docs.read"},
            },
            {
                "name": "opt",
                "url": "https://mcp.example.com/o",
                "auth": "oauth",
                "if_env": ["OPT_TOKEN"],
            },
        ],
    }

    def test_auth_and_metadata_applied_as_config_sets(self) -> None:
        spec = self.load_spec_with(self.SPEC, {"OPT_TOKEN": "tok-1"})
        env = dict(os.environ)
        env["OPT_TOKEN"] = "tok-1"
        self.capture(lambda: entrypoint.reconcile_mcp(spec, env))
        by_path = {
            c[3]: c[4]
            for c in self.calls_with("openclaw", "config", "set")
            if c[3].startswith("mcp.servers.")
        }
        self.assertEqual('"oauth"', by_path.get("mcp.servers.docs.auth"))
        self.assertEqual(
            '{"identity": "shared", "scope": "docs.read"}',
            by_path.get("mcp.servers.docs.oauth"),
        )
        self.assertEqual('"oauth"', by_path.get("mcp.servers.opt.auth"))
        self.assertNotIn("mcp.servers.opt.oauth", by_path)
        for call in self.calls_with("openclaw", "config", "set"):
            if call[3] in ("mcp.servers.docs.auth", "mcp.servers.docs.oauth"):
                self.assertIn("--strict-json", call)

    def test_guard_unsatisfied_applies_no_oauth(self) -> None:
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.reconcile_mcp(spec, os.environ))
        paths = [c[3] for c in self.calls_with("openclaw", "config", "set")]
        self.assertEqual([], [p for p in paths if p.startswith("mcp.servers.opt.")])


class FeaturesGatewayAuth(EntrypointTestCase):
    """X6: features.gateway_auth arms gateway token auth through
    OPENCLAW_GATEWAY_TOKEN alone — the gateway reads the env var natively
    and it WINS over any config secretRef (verified in the pinned
    gateway's credential-plan source, which marks the config surface
    inactive with "gateway token env var is configured"). The legacy
    config pair is therefore no longer written, and stale copies older
    images wrote are retired so the per-reload SECRETS_GATEWAY_AUTH_SURFACE
    warnings stop."""

    SPEC_WITH_FLAG: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "features": {"gateway_auth": True},
    }

    def _reconcile_with_token(self, spec_dict: dict[str, object] | None = None) -> tuple[str, str]:
        spec = self.load_spec_with(
            spec_dict if spec_dict is not None else self.SPEC_WITH_FLAG,
            {"OPENCLAW_GATEWAY_TOKEN": "gw-1"},
        )
        env = dict(os.environ)
        env["OPENCLAW_GATEWAY_TOKEN"] = "gw-1"
        return self.capture(lambda: entrypoint.reconcile_config(spec, env))

    def test_flag_plus_token_writes_no_pair(self) -> None:
        out, _err = self._reconcile_with_token()
        sets = self.calls_with("openclaw", "config", "set")
        paths = [c[3] for c in sets if len(c) > 3]
        self.assertNotIn("gateway.auth.token", paths)
        self.assertNotIn("secrets.providers.default", paths)
        self.assertEqual([], self.calls_with("openclaw", "config", "unset"))
        self.assertIn("Gateway auth armed by OPENCLAW_GATEWAY_TOKEN", out)

    def test_legacy_pair_retired_on_warm_volume(self) -> None:
        self.write_openclaw_config(
            json.dumps(
                {
                    "gateway": {
                        "auth": {
                            "token": {
                                "source": "env",
                                "provider": "default",
                                "id": "OPENCLAW_GATEWAY_TOKEN",
                            }
                        }
                    },
                    "secrets": {"providers": {"default": {"source": "env"}}},
                }
            )
        )
        out, _err = self._reconcile_with_token()
        self.assertEqual(
            [
                ["openclaw", "config", "unset", "gateway.auth.token"],
                ["openclaw", "config", "unset", "secrets.providers.default"],
            ],
            self.calls_with("openclaw", "config", "unset"),
        )
        self.assertIn("retired legacy gateway-auth key", out)

    def test_operator_owned_values_are_never_retired(self) -> None:
        self.write_openclaw_config(
            json.dumps(
                {
                    "gateway": {"auth": {"token": {"source": "env", "id": "OTHER_VAR"}}},
                    "secrets": {"providers": {"default": {"source": "file"}}},
                }
            )
        )
        _out, _err = self._reconcile_with_token()
        self.assertEqual([], self.calls_with("openclaw", "config", "unset"))

    def test_spec_entry_owning_one_path_blocks_only_that_retirement(self) -> None:
        self.write_openclaw_config(
            json.dumps(
                {
                    "gateway": {
                        "auth": {
                            "token": {
                                "source": "env",
                                "provider": "default",
                                "id": "OPENCLAW_GATEWAY_TOKEN",
                            }
                        }
                    },
                    "secrets": {"providers": {"default": {"source": "env"}}},
                }
            )
        )
        spec_dict = copy.deepcopy(self.SPEC_WITH_FLAG)
        spec_dict["config"] = [
            {
                "path": "gateway.auth.token",
                "value": {
                    "source": "env",
                    "provider": "default",
                    "id": "OPENCLAW_GATEWAY_TOKEN",
                },
            }
        ]
        _out, _err = self._reconcile_with_token(spec_dict)
        self.assertEqual(
            [["openclaw", "config", "unset", "secrets.providers.default"]],
            self.calls_with("openclaw", "config", "unset"),
        )

    def test_retirement_requires_the_flag(self) -> None:
        self.write_openclaw_config(
            json.dumps(
                {
                    "gateway": {
                        "auth": {
                            "token": {
                                "source": "env",
                                "provider": "default",
                                "id": "OPENCLAW_GATEWAY_TOKEN",
                            }
                        }
                    }
                }
            )
        )
        env = dict(os.environ)
        env["OPENCLAW_GATEWAY_TOKEN"] = "gw-1"
        spec = self.load_default_spec()
        self.capture(lambda: entrypoint.reconcile_config(spec, env))
        self.assertEqual([], self.calls_with("openclaw", "config", "unset"))

    def test_flag_without_token_sets_nothing_extra(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("OPENCLAW_GATEWAY_TOKEN", None)
            spec = self.load_spec_with(self.SPEC_WITH_FLAG)
            self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        paths = [c[3] for c in self.calls_with("openclaw", "config", "set") if len(c) > 3]
        self.assertNotIn("gateway.auth.token", paths)
        self.assertNotIn("secrets.providers.default", paths)
        self.assertEqual([], self.calls_with("openclaw", "config", "unset"))

    def test_flag_without_token_warns_and_never_logs_armed(self) -> None:
        # The skip must be loud and the "armed" line must not fire — an
        # operator reading it with no follow-up believes auth is set up
        # when it is not.
        with mock.patch.dict(os.environ):
            os.environ.pop("OPENCLAW_GATEWAY_TOKEN", None)
            spec = self.load_spec_with(self.SPEC_WITH_FLAG)
            out, err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertIn("OPENCLAW_GATEWAY_TOKEN absent", err)
        self.assertIn("NOT armed", err)
        self.assertNotIn("Gateway auth armed", out)

    def test_flag_absent_sets_nothing_extra(self) -> None:
        env = dict(os.environ)
        env["OPENCLAW_GATEWAY_TOKEN"] = "gw-1"
        spec = self.load_default_spec()
        self.capture(lambda: entrypoint.reconcile_config(spec, env))
        paths = [c[3] for c in self.calls_with("openclaw", "config", "set") if len(c) > 3]
        self.assertNotIn("gateway.auth.token", paths)
        self.assertEqual([], self.calls_with("openclaw", "config", "unset"))


class ToolsDenyDefault(EntrypointTestCase):
    """X2: the base applies a default tools.deny (recursion/spawn surfaces)
    unless the spec configures tools itself — the agent's own chat turns
    must not reach the cron tool (self-replication) or spawn chains.
    heartbeat_respond is deliberately NOT denied (heartbeat delivery)."""

    def test_default_applied_when_spec_silent(self) -> None:
        spec = self.load_default_spec()
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        calls = self.calls_with("openclaw", "config", "set", "tools.deny")
        self.assertEqual(1, len(calls))
        self.assertEqual(
            ["cron", "automations", "subagents", "sessions_spawn", "nodes"],
            json.loads(calls[0][calls[0].index("tools.deny") + 1]),
        )

    def test_spec_tools_deny_wins_over_base_default(self) -> None:
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [{"path": "tools.deny", "value": "custom"}]
        spec = self.load_spec_with(spec_dict)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        calls = self.calls_with("openclaw", "config", "set", "tools.deny")
        self.assertEqual(1, len(calls))
        self.assertEqual("custom", calls[0][calls[0].index("tools.deny") + 1])

    def test_spec_tools_profile_also_disables_base_default(self) -> None:
        # Any explicit tools configuration in the spec signals operator
        # ownership of tool policy; the base default stands down entirely.
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [{"path": "tools.profile", "value": "coding"}]
        spec = self.load_spec_with(spec_dict)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual([], self.calls_with("openclaw", "config", "set", "tools.deny"))

    def test_guard_blind_tools_entry_keeps_base_default(self) -> None:
        # A tools.* entry whose if_env never fires configures nothing this
        # boot — ownership (and the stand-down) must key on env-active
        # entries only, or the deny default silently disappears.
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [
            {"path": "tools.profile", "value": "coding", "if_env": ["NEVER_SET_XYZ"]}
        ]
        spec = self.load_spec_with(spec_dict)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual(1, len(self.calls_with("openclaw", "config", "set", "tools.deny")))

    def test_post_startup_passes_default_tools_flag(self) -> None:
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["automations"] = {
            "model": "zai/glm-5.3-flash",
            "default_tools": ["read"],
        }
        spec = self.load_spec_with(spec_dict)
        self.capture(lambda: entrypoint.post_startup(spec, os.environ))
        self.assertEqual(1, len(self.automation_argv))
        self.assertIn("--default-tools", self.automation_argv[0])
        self.assertEqual(
            "read", self.automation_argv[0][self.automation_argv[0].index("--default-tools") + 1]
        )

    def test_post_startup_omits_flag_without_spec_default(self) -> None:
        spec = self.load_default_spec()
        self.capture(lambda: entrypoint.post_startup(spec, os.environ))
        self.assertEqual(1, len(self.automation_argv))
        self.assertNotIn("--default-tools", self.automation_argv[0])


class PluginsAllowSeed(EntrypointTestCase):
    """The base seeds plugins.allow from its own plugin footprint so the
    gateway's empty-allowlist warning ("discovered non-bundled plugins
    may auto-load") never fires for consumers that did not configure one.
    Anything the operator already owns — a stored value or an env-active
    spec entry — is never clobbered. The seed also names the bundled
    plugins whose CLI commands the entrypoint drives (memory-core: a
    nonempty allowlist gates bundled plugin commands), and an allowlist
    that is exactly an earlier image's seed is widened in place."""

    def _write_plugin_marker(self, payload: str) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "agent-managed-plugins").write_text(payload, encoding="utf-8")

    def _allow_calls(self) -> list[list[str]]:
        return self.calls_with("openclaw", "config", "set", "plugins.allow")

    def _seed(self, spec: entrypoint.Spec) -> tuple[str, str]:
        return self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))

    def test_seeds_from_snapshot_union_spec_plugins(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["plugins"] = [{"name": "grow-approval-gate"}]
        spec = self.load_spec_with(spec_dict)
        out, _err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "plugins.allow",
                    '["grow-approval-gate", "llama-cpp", "memory-core"]',
                    "--strict-json",
                ]
            ],
            self._allow_calls(),
        )
        self.assertIn(
            "Seeding plugins.allow with the base default "
            "(grow-approval-gate, llama-cpp, memory-core)",
            out,
        )

    def test_existing_allow_is_never_clobbered(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        self.write_openclaw_config(json.dumps({"plugins": {"allow": ["custom"]}}))
        spec = self.load_default_spec()
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual([], self._allow_calls())

    def test_spec_entry_owns_the_path(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [{"path": "plugins.allow", "value": ["x"]}]
        spec = self.load_spec_with(spec_dict)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        # exactly the spec entry's own set — no additional seed call
        self.assertEqual(1, len(self._allow_calls()))
        self.assertEqual('["x"]', self._allow_calls()[0][4])

    def test_unsatisfied_guard_entry_does_not_own_the_path(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [{"path": "plugins.allow", "value": ["x"], "if_env": ["NEVER_SET"]}]
        spec = self.load_spec_with(spec_dict)
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual('["llama-cpp", "memory-core"]', self._allow_calls()[-1][4])

    def test_no_snapshot_seeds_nothing(self) -> None:
        spec = self.load_default_spec()
        out, err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual([], self._allow_calls())
        self.assertEqual("", err)

    def test_empty_snapshot_and_no_spec_plugins_seeds_nothing(self) -> None:
        # An allowlist of only bundled names would restrict without benefit.
        self._write_plugin_marker("[]")
        spec = self.load_default_spec()
        out, err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertEqual([], self._allow_calls())
        self.assertEqual("", err)

    def _write_plugins(self, plugins: dict[str, object]) -> None:
        self.write_openclaw_config(json.dumps({"plugins": plugins}))

    def _write_allow(self, allow: list[object]) -> None:
        self._write_plugins({"allow": allow})

    def test_legacy_base_seed_is_widened_in_place(self) -> None:
        # An image that predated the plugin-owned memory command seeded
        # the footprint alone; that list is still the base's own.
        self._write_plugin_marker('["llama-cpp"]')
        self._write_allow(["llama-cpp"])
        out, err = self._seed(self.load_default_spec())
        self.assertEqual(
            [
                [
                    "openclaw",
                    "config",
                    "set",
                    "plugins.allow",
                    '["llama-cpp", "memory-core"]',
                    "--strict-json",
                ]
            ],
            self._allow_calls(),
        )
        self.assertIn("Widening the base-seeded plugins.allow with memory-core", out)
        self.assertEqual("", err)

    def test_seed_extended_on_top_is_widened_never_narrowed(self) -> None:
        # Upgrade path as observed: the runtime's own doctor appends bundled
        # names to the stored seed before the entrypoint reconciles, so
        # byte equality is not the ownership test — containment is.
        self._write_plugin_marker('["zai", "llama-cpp"]')
        self._write_allow(["llama-cpp", "zai", "skill-workshop", "telegram"])
        out, err = self._seed(self.load_default_spec())
        self.assertEqual(
            '["llama-cpp", "memory-core", "skill-workshop", "telegram", "zai"]',
            self._allow_calls()[-1][4],
        )
        self.assertEqual(1, len(self._allow_calls()))
        self.assertIn("Widening the base-seeded plugins.allow with memory-core", out)
        self.assertEqual("", err)

    def test_seed_match_ignores_order_and_includes_spec_plugins(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["plugins"] = [{"name": "grow-approval-gate"}]
        self._write_allow(["llama-cpp", "grow-approval-gate"])
        self._seed(self.load_spec_with(spec_dict))
        self.assertEqual(
            '["grow-approval-gate", "llama-cpp", "memory-core"]', self._allow_calls()[-1][4]
        )

    def test_operator_dropped_a_base_plugin_warns_and_is_kept(self) -> None:
        self._write_plugin_marker('["llama-cpp", "zai"]')
        self._write_allow(["zai"])
        _out, err = self._seed(self.load_default_spec())
        self.assertEqual([], self._allow_calls())
        self.assertIn("plugins.allow omits 'memory-core'", err)

    def test_switched_off_bundled_plugin_is_neither_added_nor_warned(self) -> None:
        # The runtime's documented way to keep a bundled plugin out.
        for off_switch in (
            {"entries": {"memory-core": {"enabled": False}}},
            {"deny": ["memory-core"]},
        ):
            with self.subTest(off_switch=off_switch):
                self.calls.clear()
                self._write_plugin_marker('["llama-cpp"]')
                self._write_plugins({"allow": ["llama-cpp"], **off_switch})
                _out, err = self._seed(self.load_default_spec())
                self.assertEqual([], self._allow_calls())
                self.assertEqual("", err)

    def test_fresh_seed_skips_a_switched_off_bundled_plugin(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        self._write_plugins({"entries": {"memory-core": {"enabled": False}}})
        self._seed(self.load_default_spec())
        self.assertEqual('["llama-cpp"]', self._allow_calls()[-1][4])

    def test_already_widened_seed_is_left_alone(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        self._write_allow(["llama-cpp", "memory-core"])
        _out, err = self._seed(self.load_default_spec())
        self.assertEqual([], self._allow_calls())
        self.assertEqual("", err)

    def test_operator_allow_missing_memory_core_warns_and_is_kept(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        self._write_allow(["custom"])
        _out, err = self._seed(self.load_default_spec())
        self.assertEqual([], self._allow_calls())
        self.assertIn("plugins.allow omits 'memory-core'", err)
        self.assertIn("`openclaw memory ...` is refused", err)

    def test_allow_without_snapshot_is_not_proven_base_owned(self) -> None:
        # Same list an earlier image seeded, but no snapshot to prove it.
        self._write_allow(["llama-cpp"])
        _out, err = self._seed(self.load_default_spec())
        self.assertEqual([], self._allow_calls())
        self.assertIn("plugins.allow omits 'memory-core'", err)

    def test_empty_or_non_list_allow_is_left_alone(self) -> None:
        self._write_plugin_marker('["llama-cpp"]')
        for allow in ([], "llama-cpp", ["llama-cpp", 7]):
            with self.subTest(allow=allow):
                self.calls.clear()
                self._write_allow(allow)
                _out, err = self._seed(self.load_default_spec())
                self.assertEqual([], self._allow_calls())
                self.assertEqual("", err)


class AgentsModelsAllowlistSeed(EntrypointTestCase):
    """The base merges its default models into an existing
    agents.defaults.models allowlist: the openclaw setup zai-coding-* auth
    choices seed a pinned list that lags the GLM release train, so newer
    models (incl. the base default fallback) get rejected with "model not
    allowed". An absent map means allow-any — the seed never creates one —
    and anything an env-active spec entry owns is never clobbered."""

    def _models_calls(self) -> list[list[str]]:
        return self.calls_with("openclaw", "config", "set", "agents.defaults.models")

    def _seed(self, spec: entrypoint.Spec) -> None:
        self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))

    def _stale_setup_allowlist(self) -> dict[str, object]:
        return {
            "agents": {"defaults": {"models": {"zai/glm-4.7": {"alias": "old"}, "zai/glm-5.2": {}}}}
        }

    def test_merges_base_defaults_and_spec_models(self) -> None:
        self.write_openclaw_config(json.dumps(self._stale_setup_allowlist()))
        self._seed(self.load_default_spec())
        calls = self._models_calls()
        self.assertEqual(1, len(calls))
        self.assertEqual("--strict-json", calls[0][5])
        self.assertEqual(
            {
                "zai/glm-4.7": {"alias": "old"},
                "zai/glm-5.2": {},
                "zai/glm-5.3": {},
                "zai/glm-5.3-flash": {},
            },
            json.loads(calls[0][4]),
        )

    def test_idempotent_when_allowlist_current(self) -> None:
        self.write_openclaw_config(
            json.dumps(
                {
                    "agents": {
                        "defaults": {
                            "models": {
                                "zai/glm-4.7": {},
                                "zai/glm-5.2": {},
                                "zai/glm-5.3": {},
                                "zai/glm-5.3-flash": {},
                            }
                        }
                    }
                }
            )
        )
        self._seed(self.load_default_spec())
        self.assertEqual([], self._models_calls())

    def test_absent_allowlist_is_never_created(self) -> None:
        self.write_openclaw_config(json.dumps({"gateway": {"bind": "lan"}}))
        self._seed(self.load_default_spec())
        self.assertEqual([], self._models_calls())

    def test_spec_entry_owns_the_path(self) -> None:
        self.write_openclaw_config(json.dumps(self._stale_setup_allowlist()))
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [{"path": "agents.defaults.models", "value": {"zai/glm-4.7": {}}}]
        self._seed(self.load_spec_with(spec_dict))
        self.assertEqual(1, len(self._models_calls()))
        self.assertEqual('{"zai/glm-4.7": {}}', self._models_calls()[0][4])

    def test_per_key_spec_entry_owns_the_path(self) -> None:
        self.write_openclaw_config(json.dumps(self._stale_setup_allowlist()))
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [
            {"path": "agents.defaults.models.zai/glm-4.7", "value": {"alias": "mine"}}
        ]
        self._seed(self.load_spec_with(spec_dict))
        self.assertEqual([], self._models_calls())

    def test_unsatisfied_guard_entry_does_not_own_the_path(self) -> None:
        self.write_openclaw_config(json.dumps(self._stale_setup_allowlist()))
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["config"] = [
            {"path": "agents.defaults.models", "value": {"x": {}}, "if_env": ["NEVER_SET"]}
        ]
        self._seed(self.load_spec_with(spec_dict))
        self.assertEqual(1, len(self._models_calls()))

    def test_provider_wildcard_suppresses_redundant_refs(self) -> None:
        self.write_openclaw_config(json.dumps({"agents": {"defaults": {"models": {"zai/*": {}}}}}))
        self._seed(self.load_default_spec())
        self.assertEqual([], self._models_calls())

    def test_non_map_allowlist_warns_and_stands_down(self) -> None:
        self.write_openclaw_config(json.dumps({"agents": {"defaults": {"models": "x"}}}))
        spec = self.load_default_spec()
        out, err = self.capture(lambda: entrypoint.reconcile_config(spec, os.environ))
        self.assertIn("is not a map", err)
        self.assertEqual([], self._models_calls())

    def test_litellm_spec_merges_only_spec_models(self) -> None:
        self.write_openclaw_config(
            json.dumps({"agents": {"defaults": {"models": {"litellm/glm-5.1": {}}}}})
        )
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["setup"] = {"auth_choice": "litellm-api-key"}
        spec_dict["model"] = {"fallback": "litellm/glm-5.2"}
        spec_dict["automations"] = {"model": "litellm/glm-5.2"}
        spec = self.load_spec_with(spec_dict, env_extra={"LITELLM_API_KEY": "k"})
        self._seed(spec)
        calls = self._models_calls()
        self.assertEqual(1, len(calls))
        self.assertEqual({"litellm/glm-5.1": {}, "litellm/glm-5.2": {}}, json.loads(calls[0][4]))

    def test_bare_model_refs_are_not_seeded(self) -> None:
        self.write_openclaw_config(
            json.dumps({"agents": {"defaults": {"models": {"zai/glm-4.7": {}}}}})
        )
        spec_dict = copy.deepcopy(MINIMAL_SPEC)
        spec_dict["model"] = {"fallback": "glm-5.3-flash"}
        spec = self.load_spec_with(spec_dict)
        self._seed(spec)
        calls = self._models_calls()
        self.assertEqual(1, len(calls))
        self.assertEqual(
            {"zai/glm-4.7": {}, "zai/glm-5.3": {}, "zai/glm-5.3-flash": {}},
            json.loads(calls[0][4]),
        )


class PostStartupDiagnostics(PostStartupFlow):
    """X7: post_startup surfaces doctor counts, persists reports when
    findings exist, runs a warn-only security audit, and writes a boot
    status file ({data}/status.json) with the warning count. Doctor runs
    ONCE per boot — the skills reconcile and the lint warn share it."""

    def setUp(self) -> None:
        super().setUp()
        entrypoint._boot_warnings.clear()

    def _doctor(
        self, findings: list[dict[str, str]]
    ) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "doctor"]:
                payload = {
                    "ok": not findings,
                    "checksRun": 24,
                    "checksSkipped": 27,
                    "findings": findings,
                }
                code = 1 if findings else 0
                return subprocess.CompletedProcess(cmd, code, stdout=json.dumps(payload), stderr="")
            if cmd[:2] == ["openclaw", "security"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            if cmd[:3] == ["openclaw", "memory", "status"]:
                clean_memory = (
                    '[{"status": {"files": 0, "dirty": false, '
                    '"custom": {"indexIdentity": {"status": "valid"}}}}]'
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=clean_memory, stderr="")
            return self._ok(cmd)

        return handler

    def test_doctor_findings_surfaced_and_report_persisted(self) -> None:
        findings = [
            {"checkId": "core/doctor/gateway-auth", "severity": "warning", "path": "gateway.auth"}
        ]
        self.handler = self._doctor(findings)
        self.run_post_startup()
        report = self.data / "logs" / "doctor-report.json"
        self.assertTrue(report.exists())
        persisted = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual("core/doctor/gateway-auth", persisted["findings"][0]["checkId"])

    def test_clean_doctor_leaves_no_report(self) -> None:
        self.handler = self._doctor([])
        self.run_post_startup()
        self.assertFalse((self.data / "logs" / "doctor-report.json").exists())

    def test_doctor_runs_once_per_boot(self) -> None:
        self.handler = self._doctor([])
        self.run_post_startup()
        self.assertEqual(1, len(self.calls_with("openclaw", "doctor")))

    def test_security_findings_persisted(self) -> None:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "security"]:
                payload = [{"checkId": "gateway.trusted_proxies_missing", "severity": "warn"}]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            return self._doctor([])(cmd)

        self.handler = handler
        self.run_post_startup()
        report = self.data / "logs" / "security-report.json"
        self.assertTrue(report.exists())
        self.assertEqual(
            "gateway.trusted_proxies_missing",
            json.loads(report.read_text(encoding="utf-8"))["findings"][0]["checkId"],
        )

    def test_status_file_counts_warnings(self) -> None:
        def noisy(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "config", "validate"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            return self._doctor([])(cmd)

        self.handler = noisy
        self.run_post_startup()
        status = json.loads((self.data / "status.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(status["warnings"], 1)
        self.assertIn("imageVersion", status)

    def test_clean_boot_status_has_zero_warnings(self) -> None:
        self.handler = self._doctor([])
        self.run_post_startup()
        status = json.loads((self.data / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(0, status["warnings"])

    def test_doctor_findings_log_bounded_detail_lines(self) -> None:
        findings = [
            {"checkId": f"core/doctor/check-{i}", "path": f"skills.entries.s{i}.enabled"}
            for i in range(12)
        ]
        self.handler = self._doctor(findings)
        out, _err = self.run_post_startup()
        self.assertIn("doctor: 12 finding(s), 24 checks run", out)
        self.assertIn("doctor finding: core/doctor/check-0 skills.entries.s0.enabled", out)
        self.assertIn("doctor finding: core/doctor/check-9 skills.entries.s9.enabled", out)
        self.assertNotIn("core/doctor/check-10", out)
        self.assertIn("doctor: 2 more finding(s) in the persisted report", out)

    def test_security_findings_log_bounded_detail_lines(self) -> None:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "security"]:
                payload = [{"checkId": "gateway.trusted_proxies_missing", "path": "gateway"}]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            return self._doctor([])(cmd)

        self.handler = handler
        out, _err = self.run_post_startup()
        self.assertIn("security finding: gateway.trusted_proxies_missing gateway", out)

    def test_unparseable_security_output_is_inert(self) -> None:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["openclaw", "security"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="not json", stderr="")
            return self._doctor([])(cmd)

        self.handler = handler
        self.run_post_startup()
        self.assertFalse((self.data / "logs" / "security-report.json").exists())


class PluginPrune(EntrypointTestCase):
    """L6: de-specified plugins the base installed are uninstalled — only
    under features.plugin_prune, only ones on the spec-plugins marker
    ({data}/agent-managed-spec-plugins); operator installs are never
    touched. The marker converges to the spec's plugin list regardless."""

    SPEC: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "plugins": [{"name": "approvals"}],
    }
    SPEC_PRUNE: dict[str, object] = {
        **copy.deepcopy(MINIMAL_SPEC),
        "plugins": [{"name": "approvals"}],
        "features": {"plugin_prune": True},
    }

    def _marker(self) -> Path:
        return self.data / "agent-managed-spec-plugins"

    def _write_marker(self, names: list[str]) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        self._marker().write_text(json.dumps(names), encoding="utf-8")

    def _listing(
        self, installed: list[dict[str, object]]
    ) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
        def handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"plugins": installed}), stderr=""
                )
            return self._ok(cmd)

        return handler

    def test_prune_uninstalls_despecified_managed_plugin(self) -> None:
        self._write_marker(["approvals", "old-plugin"])
        self.handler = self._listing(
            [
                {"id": "approvals", "origin": "registry"},
                {"id": "old-plugin", "origin": "registry"},
            ]
        )
        spec = self.load_spec_with(self.SPEC_PRUNE)
        _out, _err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertEqual(
            [["openclaw", "plugins", "uninstall", "old-plugin"]],
            self.calls_with("openclaw", "plugins", "uninstall"),
        )
        self.assertEqual(["approvals"], json.loads(self._marker().read_text(encoding="utf-8")))

    def test_prune_off_never_uninstalls_and_marker_stays(self) -> None:
        # Marker is maintained only while the flag is on — a stale entry
        # survives so ENABLING the flag later catches up and removes it.
        self._write_marker(["approvals", "old-plugin"])
        self.handler = self._listing(
            [
                {"id": "approvals", "origin": "registry"},
                {"id": "old-plugin", "origin": "registry"},
            ]
        )
        spec = self.load_spec_with(self.SPEC)
        self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertEqual([], self.calls_with("openclaw", "plugins", "uninstall"))
        self.assertEqual(
            ["approvals", "old-plugin"],
            json.loads(self._marker().read_text(encoding="utf-8")),
        )

    def test_operator_install_never_uninstalled_even_with_prune(self) -> None:
        self._write_marker(["approvals"])
        self.handler = self._listing(
            [
                {"id": "approvals", "origin": "registry"},
                {"id": "operator-plugin", "origin": "registry"},
            ]
        )
        spec = self.load_spec_with(self.SPEC_PRUNE)
        self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertEqual([], self.calls_with("openclaw", "plugins", "uninstall"))

    def test_failed_uninstall_warns_and_keeps_marker_entry(self) -> None:
        self._write_marker(["approvals", "old-plugin"])

        def failing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "plugins", "uninstall"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="locked")
            if cmd[:3] == ["openclaw", "plugins", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "plugins": [
                                {"id": "approvals", "origin": "registry"},
                                {"id": "old-plugin", "origin": "registry"},
                            ]
                        }
                    ),
                    stderr="",
                )
            return self._ok(cmd)

        self.handler = failing
        spec = self.load_spec_with(self.SPEC_PRUNE)
        _out, err = self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertIn("plugin uninstall failed: old-plugin", err)
        self.assertEqual(
            ["approvals", "old-plugin"],
            json.loads(self._marker().read_text(encoding="utf-8")),
        )

    def test_already_gone_plugin_dropped_silently(self) -> None:
        self._write_marker(["approvals", "ghost"])
        self.handler = self._listing([{"id": "approvals", "origin": "registry"}])
        spec = self.load_spec_with(self.SPEC_PRUNE)
        self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertEqual([], self.calls_with("openclaw", "plugins", "uninstall"))
        self.assertEqual(["approvals"], json.loads(self._marker().read_text(encoding="utf-8")))

    def test_bundled_plugin_in_marker_skipped(self) -> None:
        self._write_marker(["approvals", "active-memory"])
        self.handler = self._listing(
            [
                {"id": "approvals", "origin": "registry"},
                {"id": "active-memory", "origin": "bundled"},
            ]
        )
        spec = self.load_spec_with(self.SPEC_PRUNE)
        self.capture(lambda: entrypoint.reconcile_plugins(spec))
        self.assertEqual([], self.calls_with("openclaw", "plugins", "uninstall"))


class MainFlow(EntrypointTestCase):
    def test_full_boot_orders_phases_and_supervises_cmd(self) -> None:
        result = self.boot()
        self.assertEqual(0, result.code)
        result.fork.assert_called_once_with()
        result.supervise.assert_called_once_with(["openclaw", "gateway"], 600, forward_pids=(1234,))
        setup_idx = self.index_of("openclaw", "setup")
        config_idx = self.index_of("openclaw", "config", "set")
        self.assertLess(setup_idx, config_idx)
        self.assertTrue((self.data / "workspace" / "journal").is_dir())

    def test_warm_boot_reconciles_but_never_sets_up(self) -> None:
        self.write_openclaw_config("{}")
        self.boot()
        self.assertFalse(self.has_call("openclaw", "setup"))
        self.assertTrue(self.has_call("openclaw", "config", "set"))

    def test_manage_config_zero_skips_reconcile_but_not_first_boot_or_seeding(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_MANAGE_CONFIG": "0"}):
            result = self.boot()
        self.assertEqual(0, result.code)
        self.assertFalse(self.has_call("openclaw", "config", "set"))
        self.assertFalse(self.has_call("openclaw", "mcp"))
        # The only plugins list is first boot's ownership snapshot — the
        # reconcile-side orphan report never runs under AGENT_MANAGE_CONFIG=0.
        self.assertEqual(1, len(self.calls_with("openclaw", "plugins", "list", "--json")))
        self.assertTrue(self.has_call("openclaw", "setup"))
        # First boot installs the llama-cpp provider (the only plugins
        # install in this boot: the default spec declares no plugins).
        self.assertTrue(self.has_call("openclaw", "plugins", "install"))
        self.assertTrue((self.data / "workspace" / "journal").is_dir())

    def test_skip_seed_still_reconciles_config(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_SKIP_SEED": "1"}):
            result = self.boot()
        self.assertEqual(0, result.code)
        self.assertTrue(self.has_call("openclaw", "config", "set", "channels.telegram.dmPolicy"))
        self.assertFalse((self.data / "workspace").exists())

    def test_child_branch_runs_post_startup_and_never_supervises(self) -> None:
        result = self.boot_child()
        self.assertEqual([0], result.exit_codes)
        result.supervise.assert_not_called()
        self.assertTrue(self.has_call("openclaw", "health"))
        self.assertEqual([["--model", "zai/glm-5.3-flash"]], self.automation_argv)

    def test_missing_command_exits_two(self) -> None:
        self.assertEqual(2, entrypoint.main([]))

    def test_spec_error_aborts_boot_loudly(self) -> None:
        bad = copy.deepcopy(MINIMAL_SPEC)
        bad["specVersion"] = 99
        self._write_spec(bad)
        with self.assertRaises(entrypoint.SpecError):
            entrypoint.main(["openclaw", "gateway"])
        self.assertEqual([], self.calls)


class ValidateSpecMode(EntrypointTestCase):
    def validate(self) -> tuple[int, str, str]:
        code_holder: list[int] = []

        def run_validate() -> None:
            code_holder.append(entrypoint.main(["--validate-spec"]))

        out, err = self.capture(run_validate)
        return code_holder[0], out, err

    def test_grow_agent_fixture_validates_without_mutation(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "AGENT_SPEC_PATH": str(FIXTURES / "grow-agent-like" / "spec.json"),
                "AGENT_AUTOMATIONS_DIR": str(FIXTURES / "grow-agent-like" / "automations"),
                **GROW_AGENT_ENV,
            },
        ):
            code, out, err = self.validate()
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertIn("spec validation passed", out)
        self.assertEqual([], self.calls)

    def test_trade_agent_fixture_validates_without_mutation(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "AGENT_SPEC_PATH": str(FIXTURES / "trade-agent-like" / "spec.json"),
                "AGENT_AUTOMATIONS_DIR": str(FIXTURES / "trade-agent-like" / "automations"),
                **TRADE_AGENT_ENV,
            },
        ):
            code, out, err = self.validate()
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertIn("spec validation passed", out)
        self.assertEqual([], self.calls)

    def test_unsupported_specversion_is_rejected(self) -> None:
        bad = copy.deepcopy(MINIMAL_SPEC)
        bad["specVersion"] = SPEC_VERSION_SUPPORTED + 1
        self._write_spec(bad)
        with mock.patch.dict(os.environ, {"AGENT_SPEC_PATH": str(self.home / "spec.json")}):
            code, _out, err = self.validate()
        self.assertEqual(1, code)
        self.assertIn("specVersion", err)
        self.assertEqual([], self.calls)

    def test_missing_required_env_is_rejected(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "AGENT_SPEC_PATH": str(FIXTURES / "grow-agent-like" / "spec.json"),
                "AGENT_AUTOMATIONS_DIR": str(FIXTURES / "grow-agent-like" / "automations"),
                **{k: v for k, v in GROW_AGENT_ENV.items() if k != "AC_INFINITY_PASSWORD"},
            },
        ):
            code, _out, err = self.validate()
        self.assertEqual(1, code)
        self.assertIn("AC_INFINITY_PASSWORD", err)

    def test_missing_optional_guarded_env_passes_validation(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "AGENT_SPEC_PATH": str(FIXTURES / "grow-agent-like" / "spec.json"),
                "AGENT_AUTOMATIONS_DIR": str(FIXTURES / "grow-agent-like" / "automations"),
                **{k: v for k, v in GROW_AGENT_ENV.items() if k != "TELEGRAM_ALLOWED_USERS"},
            },
        ):
            code, _out, _err = self.validate()
        self.assertEqual(0, code)

    def test_empty_automations_dir_is_rejected(self) -> None:
        empty = self.home / "empty-automations"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"AGENT_AUTOMATIONS_DIR": str(empty)}):
            code, _out, err = self.validate()
        self.assertEqual(1, code)
        self.assertIn("no automation specs found", err)

    def test_missing_spec_file_is_rejected(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_SPEC_PATH": str(self.home / "nope.json")}):
            code, _out, err = self.validate()
        self.assertEqual(1, code)
        self.assertIn("spec validation failed", err)


class FixtureBoots(EntrypointTestCase):
    def boot_fixture(self, name: str, env: dict[str, str]) -> SimpleNamespace:
        fixture = FIXTURES / name
        with (
            mock.patch.dict(
                os.environ,
                {
                    "AGENT_SPEC_PATH": str(fixture / "spec.json"),
                    "AGENT_AUTOMATIONS_DIR": str(fixture / "automations"),
                    **env,
                },
            ),
            mock.patch.object(entrypoint, "SEED_BASE", fixture),
        ):
            return self.boot()

    def test_grow_agent_like_full_boot(self) -> None:
        with mock.patch.object(entrypoint.shutil, "which", return_value="/usr/bin/gh"):
            result = self.boot_fixture("grow-agent-like", GROW_AGENT_ENV)
        self.assertEqual(0, result.code)
        result.supervise.assert_called_once_with(["openclaw", "gateway"], 600, forward_pids=(1234,))

        self.assertTrue(self.has_call("openclaw", "setup"))
        self.assertEqual(
            [
                "openclaw",
                "config",
                "set",
                "channels.telegram.allowFrom",
                '["111", "222"]',
                "--strict-json",
            ],
            self.calls_with("openclaw", "config", "set", "channels.telegram.allowFrom")[0],
        )
        self.assertTrue(
            self.has_call("openclaw", "config", "set", "agents.defaults.heartbeat.to", '"-100123"')
        )
        self.assertTrue(
            self.has_call(
                "openclaw",
                "config",
                "set",
                "plugins.entries.grow-approval-gate.config.gatedTools",
                '["set_port_mode", "set_stage_thresholds", "calibrate_sensor"]',
            )
        )
        self.assertEqual(
            [
                "openclaw",
                "mcp",
                "add",
                "ac-infinity",
                "--command",
                "ac-infinity-mcp",
                "--env",
                "AC_INFINITY_EMAIL=grower@example.com",
                "--env",
                "AC_INFINITY_PASSWORD=ac-secret",
                "--no-probe",
                "--timeout",
                "60",
            ],
            self.calls_with("openclaw", "mcp", "add", "ac-infinity")[0],
        )
        self.assertTrue(
            self.has_call("openclaw", "plugins", "install", "/opt/seed/plugins/grow-approval-gate")
        )
        self.assertEqual([["gh", "auth", "login", "--with-token"]], self.calls_with("gh"))
        self.assertEqual(["ghp-grow-agent-token"], self.stdin_inputs)
        self.assertEqual(
            "# grow-agent-like\n\nGrow-tent agent fixture for the standard-agent base image.\n",
            (self.data / "workspace" / "AGENTS.md").read_text("utf-8"),
        )
        self.assertTrue((self.data / "skills" / ".gitkeep").is_file())

    def test_grow_agent_like_fails_closed_without_declared_env(self) -> None:
        # heartbeat.to templates {env:TELEGRAM_CHAT_ID}; templates resolve
        # Unguarded refs stay fail-closed: a boot without the required
        # AC credentials aborts loudly instead of running half-configured.
        env = {k: v for k, v in GROW_AGENT_ENV.items() if k != "AC_INFINITY_EMAIL"}
        fixture = FIXTURES / "grow-agent-like"
        with (
            mock.patch.dict(
                os.environ,
                {
                    "AGENT_SPEC_PATH": str(fixture / "spec.json"),
                    "AGENT_AUTOMATIONS_DIR": str(fixture / "automations"),
                    **env,
                },
            ),
            mock.patch.object(entrypoint, "SEED_BASE", fixture),
            self.assertRaises(entrypoint.SpecError) as ctx,
        ):
            self.boot()
        self.assertIn("AC_INFINITY_EMAIL", str(ctx.exception))
        self.assertEqual([], self.calls)

    def test_grow_agent_like_boots_without_optional_chat_env(self) -> None:
        # Optional-secret pattern (X6): TELEGRAM_CHAT_ID is guarded
        # everywhere it appears, so a boot without it succeeds — the
        # heartbeat entries skip instead of aborting the load.
        env = {k: v for k, v in GROW_AGENT_ENV.items() if k != "TELEGRAM_CHAT_ID"}
        result = self.boot_fixture("grow-agent-like", env)
        self.assertEqual(0, result.code)

    def test_trade_agent_like_full_boot_registers_all_six_servers(self) -> None:
        result = self.boot_fixture("trade-agent-like", TRADE_AGENT_ENV)
        self.assertEqual(0, result.code)
        added = [c[3] for c in self.calls_with("openclaw", "mcp", "add")]
        self.assertEqual(
            ["trade-agent", "defillama", "tradingview", "alpha-vantage", "lunarcrush", "postgres"],
            added,
        )
        self.assertEqual(
            [
                "openclaw",
                "mcp",
                "add",
                "alpha-vantage",
                "--url",
                "https://mcp.alphavantage.co/mcp?apikey=av-key",
                "--transport",
                "streamable-http",
                "--no-probe",
            ],
            self.calls_with("openclaw", "mcp", "add", "alpha-vantage")[0],
        )
        self.assertEqual(
            [
                "openclaw",
                "mcp",
                "add",
                "lunarcrush",
                "--url",
                "https://lunarcrush.ai/mcp",
                "--header",
                "Authorization=Bearer lc-key",
                "--transport",
                "streamable-http",
                "--no-probe",
            ],
            self.calls_with("openclaw", "mcp", "add", "lunarcrush")[0],
        )
        # gh_auth false and no local plugins: neither path runs.
        self.assertEqual([], self.calls_with("gh"))
        self.assertFalse(self.has_call("openclaw", "plugins", "install", "/opt/seed"))
        self.assertTrue((self.data / "workspace" / "AGENTS.md").is_file())
        self.assertFalse((self.data / "skills").exists())

    def test_trade_agent_like_boot_phase_order(self) -> None:
        self.boot_fixture("trade-agent-like", TRADE_AGENT_ENV)
        config_idx = self.index_of("openclaw", "config", "set")
        llama_idx = self.index_of("openclaw", "plugins", "install")
        mcp_idx = self.index_of("openclaw", "mcp", "add", "trade-agent")
        self.assertLess(config_idx, mcp_idx)
        self.assertLess(llama_idx, mcp_idx)


class SecretsCanary(EntrypointTestCase):
    SECRET = "canary-ZZZ-never-for-logs"

    def canary_spec(self) -> dict[str, object]:
        spec = copy.deepcopy(MINIMAL_SPEC)
        spec["config"] = [
            {"path": "gateway.auth.token", "value": "{env:SECRET_TOKEN}", "strict": True}
        ]
        spec["mcp_servers"] = [
            {"name": "sentinel", "url": "https://mcp.example.com/mcp?key={env:SECRET_TOKEN}"}
        ]
        return spec

    def test_resolved_secret_reaches_cli_but_never_logs(self) -> None:
        self._write_spec(self.canary_spec())
        with mock.patch.dict(os.environ, {"SECRET_TOKEN": self.SECRET}):
            result = self.boot()
        self.assertEqual(0, result.code)
        combined = result.stdout + result.stderr
        self.assertNotIn(self.SECRET, combined)
        # ...while it did flow to the CLI (both the config set and the mcp add).
        secret_calls = [c for c in self.calls if self.SECRET in " ".join(c)]
        self.assertEqual(2, len(secret_calls))

    def test_failed_config_set_warns_without_leaking_secret(self) -> None:
        def failing_set(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["openclaw", "config", "set"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="denied")
            return self._ok(cmd)

        self.handler = failing_set
        self._write_spec(self.canary_spec())
        with mock.patch.dict(os.environ, {"SECRET_TOKEN": self.SECRET}):
            result = self.boot()
        self.assertIn("config set failed: gateway.auth.token", result.stderr)
        self.assertNotIn(self.SECRET, result.stdout + result.stderr)


class GraceParsing(unittest.TestCase):
    """parse_shutdown_grace: AGENT_SHUTDOWN_GRACE seconds — 600 default,
    0 preserved (forward + immediate force-kill), invalid/negative values
    warn naming the env var and fall back to the default."""

    def parse(self, env: dict[str, str]) -> tuple[int, str]:
        err = io.StringIO()
        with redirect_stderr(err):
            grace = entrypoint.parse_shutdown_grace(env)
        return grace, err.getvalue()

    def test_defaults_to_600_when_unset(self) -> None:
        self.assertEqual((600, ""), self.parse({}))

    def test_parses_valid_seconds(self) -> None:
        self.assertEqual((45, ""), self.parse({"AGENT_SHUTDOWN_GRACE": "45"}))

    def test_zero_is_preserved(self) -> None:
        self.assertEqual((0, ""), self.parse({"AGENT_SHUTDOWN_GRACE": "0"}))

    def test_non_integer_warns_and_uses_default(self) -> None:
        grace, err = self.parse({"AGENT_SHUTDOWN_GRACE": "soon"})
        self.assertEqual(600, grace)
        self.assertIn("AGENT_SHUTDOWN_GRACE", err)

    def test_negative_warns_and_uses_default(self) -> None:
        grace, err = self.parse({"AGENT_SHUTDOWN_GRACE": "-5"})
        self.assertEqual(600, grace)
        self.assertIn("AGENT_SHUTDOWN_GRACE", err)


class _FakePopen:
    """Popen stand-in: fixed pid, recorded spawn kwargs, settable returncode."""

    def __init__(self, command: list[str], **kwargs: object) -> None:
        self.command = list(command)
        self.pid = 4242
        self.kwargs = kwargs
        self.returncode: int | None = None


class _Kills:
    """os.kill fake recording every signal; listed pids raise (already dead)."""

    def __init__(self, fail_pids: set[int] | None = None) -> None:
        self.calls: list[tuple[int, int]] = []
        self.fail_pids = fail_pids or set()

    def __call__(self, pid: int, sig: int) -> None:
        if pid in self.fail_pids:
            raise ProcessLookupError()
        self.calls.append((pid, sig))


class _Killpg:
    """os.killpg fake: signal-0 probes succeed `empty_after` times, then the
    group reads as gone; real signals are recorded."""

    def __init__(self, empty_after: int = 0) -> None:
        self.calls: list[tuple[int, int]] = []
        self.probes = 0
        self.empty_after = empty_after

    def __call__(self, pgid: int, sig: int) -> None:
        self.calls.append((pgid, sig))
        if sig == 0:
            if self.probes >= self.empty_after:
                raise ProcessLookupError()
            self.probes += 1


class _Waitpid:
    """os.waitpid fake consuming a scripted (pid, status) list; (0, 0) when
    exhausted (WNOHANG: nothing reapable right now)."""

    def __init__(self, script: list[tuple[int, int]]) -> None:
        self.script = list(script)

    def __call__(self, pid: int, flags: int) -> tuple[int, int]:
        return self.script.pop(0) if self.script else (0, 0)


class _Clock:
    def __init__(self, start: float = 1000.0, step: float = 1.0) -> None:
        self.now = start
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


class _Sleep:
    """time.sleep fake running one scripted hook per call (how the unit tests
    inject signals and gateway exits between supervisor loop iterations)."""

    def __init__(self) -> None:
        self.steps: list[Callable[[], None]] = []

    def __call__(self, seconds: float) -> None:
        if self.steps:
            self.steps.pop(0)()


GATEWAY_PID = 4242


def _exit_status(code: int) -> int:
    """Raw wait-status encoding for a normal (non-signal) exit code."""
    return code << 8


class SuperviseUnit(unittest.TestCase):
    """ShutdownSupervisor state machine under scripted OS primitives."""

    def setUp(self) -> None:
        self.kill = _Kills()
        self.killpg = _Killpg()
        self.waitpid = _Waitpid([])
        self.clock = _Clock()
        self.sleep = _Sleep()

    def supervisor(
        self, popen: Callable[..., object] | None = None
    ) -> entrypoint.ShutdownSupervisor:
        return entrypoint.ShutdownSupervisor(
            popen=popen or _FakePopen,
            kill=self.kill,
            killpg=self.killpg,
            waitpid=self.waitpid,
            monotonic=self.clock,
            sleep=self.sleep,
        )

    @staticmethod
    def deliver(sup: entrypoint.ShutdownSupervisor, sig: int) -> Callable[[], None]:
        return lambda: sup._handle_signal(sig, None)

    def test_popen_spawns_cmd_in_own_session(self) -> None:
        popen_calls: list[dict[str, object]] = []

        class RecordingPopen(_FakePopen):
            def __init__(self, command: list[str], **kwargs: object) -> None:
                super().__init__(command, **kwargs)
                popen_calls.append(dict(kwargs))

        self.waitpid.script.append((GATEWAY_PID, _exit_status(0)))
        rc = self.supervisor(popen=RecordingPopen).supervise(["openclaw", "gateway"], 600)
        self.assertEqual(0, rc)
        self.assertEqual([{"start_new_session": True}], popen_calls)

    def test_first_signal_forwarded_to_gateway_pid_only(self) -> None:
        sup = self.supervisor()
        self.sleep.steps = [
            self.deliver(sup, signal.SIGTERM),
            lambda: self.waitpid.script.append((GATEWAY_PID, _exit_status(0))),
        ]
        rc = sup.supervise(["openclaw", "gateway"], 600)
        self.assertEqual(0, rc)
        self.assertIn((GATEWAY_PID, signal.SIGTERM), self.kill.calls)
        for _pgid, sig in self.killpg.calls:
            self.assertNotIn(sig, (signal.SIGTERM, signal.SIGINT))

    def test_first_signal_forwarded_to_tracked_pids(self) -> None:
        self.kill = _Kills(fail_pids={8888})  # post_startup child already reaped
        sup = self.supervisor()
        self.sleep.steps = [
            self.deliver(sup, signal.SIGTERM),
            lambda: self.waitpid.script.append((GATEWAY_PID, _exit_status(0))),
        ]
        rc = sup.supervise(["openclaw", "gateway"], 600, forward_pids=(7777, 8888))
        self.assertEqual(0, rc)
        self.assertIn((7777, signal.SIGTERM), self.kill.calls)
        self.assertNotIn((8888, signal.SIGTERM), self.kill.calls)

    def test_drain_waits_for_process_group_to_empty(self) -> None:
        self.killpg = _Killpg(empty_after=2)  # two probes alive, third: gone
        sup = self.supervisor()
        self.sleep.steps = [
            self.deliver(sup, signal.SIGTERM),
            lambda: self.waitpid.script.append((GATEWAY_PID, _exit_status(7))),
        ]
        rc = sup.supervise(["openclaw", "gateway"], 600)
        self.assertEqual(7, rc)
        self.assertEqual(2, self.killpg.probes)
        self.assertNotIn((GATEWAY_PID, signal.SIGKILL), self.killpg.calls)

    def test_grace_expiry_force_kills_and_returns_137(self) -> None:
        self.clock = _Clock(step=1000.0)  # each loop tick blows past the deadline
        sup = self.supervisor()
        self.sleep.steps = [
            self.deliver(sup, signal.SIGTERM),
            lambda: None,
            lambda: self.waitpid.script.append((GATEWAY_PID, 9)),  # killed by our KILL
        ]
        rc = sup.supervise(["openclaw", "gateway"], 600)
        self.assertEqual(137, rc)
        self.assertIn((GATEWAY_PID, signal.SIGKILL), self.killpg.calls)

    def test_second_signal_force_kills_immediately(self) -> None:
        sup = self.supervisor()
        self.sleep.steps = [
            self.deliver(sup, signal.SIGTERM),
            self.deliver(sup, signal.SIGINT),
            lambda: self.waitpid.script.append((GATEWAY_PID, 9)),
        ]
        rc = sup.supervise(["openclaw", "gateway"], 600)
        self.assertEqual(137, rc)
        self.assertEqual(1, len([s for _p, s in self.killpg.calls if s == signal.SIGKILL]))
        self.assertIn((GATEWAY_PID, signal.SIGTERM), self.kill.calls)

    def test_unprompted_gateway_exit_kills_group_and_returns_code(self) -> None:
        self.waitpid.script.append((GATEWAY_PID, _exit_status(3)))
        rc = self.supervisor().supervise(["openclaw", "gateway"], 600)
        self.assertEqual(3, rc)
        self.assertIn((GATEWAY_PID, signal.SIGKILL), self.killpg.calls)
        self.assertEqual([], self.kill.calls)

    def test_signaled_gateway_exit_code_maps_to_128_plus_signum(self) -> None:
        sup = self.supervisor()
        self.sleep.steps = [
            self.deliver(sup, signal.SIGTERM),
            lambda: self.waitpid.script.append((GATEWAY_PID, 15)),
        ]
        rc = sup.supervise(["openclaw", "gateway"], 600)
        self.assertEqual(143, rc)

    def test_grace_zero_forwards_then_force_kills(self) -> None:
        sup = self.supervisor()
        self.sleep.steps = [
            self.deliver(sup, signal.SIGTERM),
            lambda: self.waitpid.script.append((GATEWAY_PID, 9)),
        ]
        rc = sup.supervise(["openclaw", "gateway"], 0)
        self.assertEqual(137, rc)
        self.assertIn((GATEWAY_PID, signal.SIGTERM), self.kill.calls)
        self.assertIn((GATEWAY_PID, signal.SIGKILL), self.killpg.calls)

    def test_popen_failure_warns_naming_command_returns_one(self) -> None:
        def failing_popen(command: list[str], **kwargs: object) -> object:
            raise OSError("No such file or directory")

        err = io.StringIO()
        with redirect_stderr(err):
            rc = self.supervisor(popen=failing_popen).supervise(
                ["definitely-missing", "--flag"], 600
            )
        self.assertEqual(1, rc)
        self.assertIn("failed to start definitely-missing", err.getvalue())

    def test_signal_handlers_restored_after_supervise(self) -> None:
        before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
        self.waitpid.script.append((GATEWAY_PID, _exit_status(0)))
        self.supervisor().supervise(["openclaw", "gateway"], 600)
        after = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
        self.assertEqual(before, after)


class MainSuperviseHandoff(EntrypointTestCase):
    def test_main_passes_parsed_grace_and_forked_pid_to_supervise(self) -> None:
        with (
            mock.patch.object(os, "fork", return_value=1234),
            mock.patch.dict(os.environ, {"AGENT_SHUTDOWN_GRACE": "90"}),
            mock.patch.object(entrypoint, "supervise", return_value=0) as supervise_mock,
        ):
            code = entrypoint.main(["openclaw", "gateway"])
        self.assertEqual(0, code)
        supervise_mock.assert_called_once_with(["openclaw", "gateway"], 90, forward_pids=(1234,))

    def test_main_returns_supervisor_exit_code(self) -> None:
        with (
            mock.patch.object(os, "fork", return_value=1234),
            mock.patch.object(entrypoint, "supervise", return_value=7),
        ):
            self.assertEqual(7, entrypoint.main(["openclaw", "gateway"]))


class SuperviseIntegration(unittest.TestCase):
    """Real subprocesses + real signals: supervise() drains the gateway's
    process group on SIGTERM, force-kills at grace expiry, and kills the
    group when the gateway exits unprompted. Marker files (not timings)
    carry the assertions; every wait() is timeout-bounded."""

    GATEWAY_DRAIN = textwrap.dedent(
        """\
        import os
        import signal
        import subprocess
        import sys
        from pathlib import Path

        signal.signal(signal.SIGTERM, lambda *_: None)
        child_code = (
            "import os, time; from pathlib import Path; time.sleep(1.5); "
            "Path(os.environ['MARKER_PATH']).write_text('drained', encoding='utf-8')"
        )
        child = subprocess.Popen([sys.executable, "-u", "-c", child_code])
        Path(os.environ["READY_PATH"]).write_text("1", encoding="utf-8")
        child.wait()
        sys.exit(7)
        """
    )

    GATEWAY_STUBBORN = textwrap.dedent(
        """\
        import os
        import signal
        import subprocess
        import sys
        import time
        from pathlib import Path

        signal.signal(signal.SIGTERM, lambda *_: None)
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        Path(os.environ["READY_PATH"]).write_text("1", encoding="utf-8")
        time.sleep(30)
        """
    )

    GATEWAY_CRASH = textwrap.dedent(
        """\
        import os
        import subprocess
        import sys
        from pathlib import Path

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        Path(os.environ["CHILD_PID_PATH"]).write_text(str(child.pid), encoding="utf-8")
        sys.exit(3)
        """
    )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def start_driver(
        self, gateway_source: str, grace: int, extra_env: dict[str, str] | None = None
    ) -> subprocess.Popen:
        gateway = self.tmp / "gateway.py"
        gateway.write_text(gateway_source, encoding="utf-8")
        driver = textwrap.dedent(
            f"""\
            import sys
            sys.path.insert(0, {str(REPO_ROOT / "container")!r})
            import entrypoint
            sys.exit(entrypoint.supervise({[sys.executable, "-u", str(gateway)]!r}, {grace}))
            """
        )
        env = {**os.environ, "READY_PATH": str(self.tmp / "ready")}
        env.update(extra_env or {})
        return subprocess.Popen([sys.executable, "-c", driver], env=env)

    def wait_for_ready(self, timeout: float = 15.0) -> None:
        ready = self.tmp / "ready"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if ready.exists():
                return
            time.sleep(0.05)
        self.fail("fake gateway never reported ready")

    def test_sigterm_drains_inflight_child_and_returns_gateway_code(self) -> None:
        marker = self.tmp / "drain.marker"
        driver = self.start_driver(
            self.GATEWAY_DRAIN, grace=30, extra_env={"MARKER_PATH": str(marker)}
        )
        self.wait_for_ready()
        driver.send_signal(signal.SIGTERM)
        self.assertEqual(7, driver.wait(timeout=30))
        self.assertEqual("drained", marker.read_text(encoding="utf-8"))

    def test_grace_expiry_force_kills_stubborn_gateway(self) -> None:
        driver = self.start_driver(self.GATEWAY_STUBBORN, grace=1)
        self.wait_for_ready()
        driver.send_signal(signal.SIGTERM)
        started = time.monotonic()
        self.assertEqual(137, driver.wait(timeout=30))
        self.assertLess(time.monotonic() - started, 25)

    def test_unprompted_gateway_exit_kills_group_and_returns_code(self) -> None:
        child_pid_file = self.tmp / "child.pid"
        driver = self.start_driver(
            self.GATEWAY_CRASH, grace=600, extra_env={"CHILD_PID_PATH": str(child_pid_file)}
        )
        started = time.monotonic()
        self.assertEqual(3, driver.wait(timeout=30))
        self.assertLess(time.monotonic() - started, 9)
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("gateway's child survived the unprompted-exit group kill")


if __name__ == "__main__":
    unittest.main()
