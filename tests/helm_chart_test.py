#!/usr/bin/env python3
"""Helm chart gate for deploy/helm/agent-base.

Static drift guards that need neither helm nor a cluster — the chart's
appVersion against the repo's VERSION file, the vendored LiteLLM archive
against its pinned hash, the default values against the image contract —
plus render assertions against the helm binary. The renders assert the
chart's wiring (volumes, probes, the drain arithmetic, the LiteLLM key pair,
the render-time guards), not a live install.

Usage: python3 -m unittest discover -s tests -p "helm_chart_test.py"

PyYAML parses the chart and its renders, and helm renders it; without either
the tests that need them skip. ./make.sh lint runs the same suite through a
pre-commit hook that supplies both.

Environment:
  HELM                   helm binary override (default: `helm` on PATH)
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:  # the pre-commit hook's environment supplies it
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "deploy" / "helm" / "agent-base"
GOLDEN_LITELLM_CONFIG = REPO_ROOT / "examples" / "litellm" / "config.example.yaml"

HELM = shutil.which(os.environ.get("HELM", "helm"))

# sha256 of charts/litellm-helm-<version>.tgz as pulled from the OCI registry
# Chart.yaml names. No render-time command consults the lock digest — a
# repackaged archive under a valid Chart.lock renders and lints clean — so
# this constant is what makes the vendored bytes a pin (helm/helm#32133
# tracks digest references for OCI dependencies).
LITELLM_HELM_SHA256 = "1c72518baa7f5dfdd12404df8c07272c627fcc7b77c32497b18cf14eb18a22ae"

requires_yaml = unittest.skipIf(
    yaml is None, "PyYAML is not installed (./make.sh lint supplies it)"
)
requires_helm = unittest.skipIf(HELM is None, "helm is not on PATH")


def chart_text(name: str) -> str:
    return (CHART_DIR / name).read_text(encoding="utf-8")


def chart_field(name: str) -> str:
    """A top-level scalar of Chart.yaml, unquoted. The file is flat `key:
    value` lines plus one dependencies list, so a regex reads it without a
    YAML parser and keeps the VERSION guard independent of PyYAML."""
    match = re.search(
        rf'^{name}:[ \t]*"?([^"\s#]+)"?[ \t]*(?:#.*)?$',
        chart_text("Chart.yaml"),
        re.MULTILINE,
    )
    assert match is not None, f"Chart.yaml has no {name} field"
    return match.group(1)


def subchart_dependency() -> dict[str, str]:
    """The single Chart.yaml dependency, as its name/repository/version."""
    lines = chart_text("Chart.yaml").splitlines()
    for index, line in enumerate(lines):
        if line.strip() != "- name: litellm-helm":
            continue
        entry: dict[str, str] = {"name": "litellm-helm"}
        for follow in lines[index + 1 :]:
            if not follow.startswith("    "):
                break
            key, _, value = follow.strip().partition(":")
            entry[key] = value.strip().strip('"')
        return entry
    raise AssertionError("Chart.yaml declares no litellm-helm dependency")


def vendored_archive(version: str) -> Path:
    return CHART_DIR / "charts" / f"litellm-helm-{version}.tgz"


def archive_member(archive: Path, member: str) -> str:
    with tarfile.open(archive) as tar:
        extracted = tar.extractfile(f"litellm-helm/{member}")
        assert extracted is not None, f"{member} is missing from {archive.name}"
        return extracted.read().decode("utf-8")


class ChartContracts(unittest.TestCase):
    """Always on: what pins the chart to this repo and to its dependency."""

    def test_appversion_tracks_the_version_file(self):
        # The tag the chart's image defaults to is the newest released date
        # tag, the same file the release tag is cut from.
        self.assertEqual(
            chart_field("appVersion"),
            (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip(),
        )

    def test_vendored_subchart_is_the_declared_dependency_at_the_pinned_hash(self):
        dependency = subchart_dependency()
        archive = vendored_archive(dependency["version"])
        self.assertTrue(
            archive.is_file(),
            f"{archive.relative_to(REPO_ROOT)} is missing: "
            f"run `helm dependency build {CHART_DIR}` and commit the archive",
        )
        self.assertEqual(
            sorted(path.name for path in (CHART_DIR / "charts").iterdir()),
            [archive.name],
            "charts/ carries exactly the declared archive, no stale versions",
        )
        self.assertEqual(
            hashlib.sha256(archive.read_bytes()).hexdigest(),
            LITELLM_HELM_SHA256,
            "the vendored archive changed: re-pin LITELLM_HELM_SHA256 in the "
            "same commit as the dependency bump",
        )
        lock = chart_text("Chart.lock")
        self.assertRegex(
            lock,
            rf"- name: {dependency['name']}\n"
            rf"  repository: {re.escape(dependency['repository'])}\n"
            rf"  version: {re.escape(dependency['version'])}\n",
            "Chart.lock must resolve the dependency Chart.yaml declares",
        )


@requires_yaml
class ChartDefaults(unittest.TestCase):
    """The shipped values against the image contract, without rendering."""

    @classmethod
    def setUpClass(cls):
        cls.values = yaml.safe_load(chart_text("values.yaml"))
        cls.schema = json.loads(chart_text("values.schema.json"))

    def test_default_values_are_the_image_contract(self):
        values = self.values
        self.assertEqual(values["image"]["repository"], "ghcr.io/tankdonut/agent-base")
        self.assertEqual(values["image"]["tag"], "", "the tag falls back to appVersion")
        self.assertEqual(values["replicaCount"], 1, "one gateway owns the data volume")
        self.assertEqual(values["shutdownGraceSeconds"], 600)
        self.assertGreaterEqual(
            values["startupProbe"]["periodSeconds"] * values["startupProbe"]["failureThreshold"],
            300,
            "the cold-start budget covers the image HEALTHCHECK's 300s",
        )
        self.assertEqual(values["service"]["type"], "ClusterIP")
        self.assertFalse(values["networkPolicy"]["enabled"])
        for volume in ("data", "backups"):
            self.assertTrue(values["persistence"][volume]["enabled"], volume)

        security = values["securityContext"]
        self.assertTrue(security["readOnlyRootFilesystem"])
        self.assertFalse(security["allowPrivilegeEscalation"])
        self.assertEqual(security["capabilities"]["drop"], ["ALL"])
        pod_security = values["podSecurityContext"]
        self.assertTrue(pod_security["runAsNonRoot"])
        self.assertEqual(
            (pod_security["runAsUser"], pod_security["runAsGroup"], pod_security["fsGroup"]),
            (1000, 1000, 1000),
            "the image's node user",
        )

        litellm = values["litellm"]
        self.assertFalse(litellm["enabled"], "the sidecar is opt-in")
        self.assertEqual(litellm["fullnameOverride"], "litellm", "the seeded baseUrl host")
        self.assertEqual(litellm["masterkeySecretKey"], "LITELLM_MASTER_KEY")
        self.assertFalse(litellm["db"]["deployStandalone"])
        self.assertFalse(litellm["db"]["useExisting"])
        self.assertFalse(litellm["redis"]["enabled"])
        self.assertFalse(litellm["migrationJob"]["enabled"], "db-less: nothing to migrate")
        self.assertFalse(litellm["serviceAccount"]["automount"])

    def test_proxy_routing_defaults_to_the_golden_config(self):
        golden = yaml.safe_load(GOLDEN_LITELLM_CONFIG.read_text(encoding="utf-8"))
        proxy_config = self.values["litellm"]["proxy_config"]
        self.assertEqual(proxy_config["model_list"], golden["model_list"])
        self.assertEqual(proxy_config["litellm_settings"], golden["litellm_settings"])
        self.assertEqual(
            proxy_config["general_settings"]["master_key"],
            "os.environ/PROXY_MASTER_KEY",
            "the env var the subchart injects from masterkeySecretName",
        )

    def test_proxy_image_and_env_names_match_the_vendored_chart(self):
        dependency = subchart_dependency()
        archive = vendored_archive(dependency["version"])
        app_version = re.search(
            r"^appVersion:\s*(\S+)$", archive_member(archive, "Chart.yaml"), re.MULTILINE
        )
        assert app_version is not None
        self.assertEqual(
            self.values["litellm"]["image"]["tag"],
            f"v{app_version.group(1)}",
            "the proxy image is the version the vendored chart ships with",
        )
        helpers = archive_member(archive, "templates/_helpers.tpl")
        self.assertRegex(
            helpers,
            r"- name: PROXY_MASTER_KEY[\s\S]{0,200}?masterkeySecretName"
            r"[\s\S]{0,160}?masterkeySecretKey",
            "the subchart must still inject PROXY_MASTER_KEY from the master-key Secret",
        )
        self.assertIn(
            "automountServiceAccountToken: {{ .Values.serviceAccount.automount }}",
            archive_member(archive, "templates/serviceaccount.yaml"),
            "the chart disables the projected token only on a ServiceAccount it creates",
        )

    def test_schema_locks_what_the_contract_locks(self):
        properties = self.schema["properties"]
        self.assertFalse(
            self.schema["additionalProperties"], "a typo in values must fail the render"
        )
        self.assertEqual(properties["replicaCount"]["maximum"], 1)
        self.assertEqual(
            properties["litellm"]["properties"]["fullnameOverride"]["const"], "litellm"
        )
        self.assertEqual(
            properties["litellm"]["properties"]["service"]["properties"]["port"]["const"], 4000
        )
        self.assertEqual(
            properties["litellm"]["properties"]["nameOverride"]["enum"], ["", "litellm"]
        )
        self.assertEqual(
            sorted(self.values), sorted(properties), "values.yaml and its schema name the same keys"
        )


@requires_yaml
@requires_helm
class ChartRender(unittest.TestCase):
    """helm template against the chart: its wiring, and its refusals."""

    RELEASE = "grow"
    BASE_VALUES = {
        "image": {"repository": "ghcr.io/tankdonut/grow-agent"},
        "gatewayAuth": {"existingSecret": "grow-gateway"},
    }
    SELECTOR = {"app.kubernetes.io/name": "agent-base", "app.kubernetes.io/instance": RELEASE}
    AGENT_OBJECTS = [
        "Deployment/grow-agent-base",
        "PersistentVolumeClaim/grow-agent-base-backups",
        "PersistentVolumeClaim/grow-agent-base-data",
        "Service/grow-agent-base",
        "ServiceAccount/grow-agent-base",
    ]

    @classmethod
    def setUpClass(cls):
        cls.default_values = yaml.safe_load(chart_text("values.yaml"))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)

    def helm(self, *args: str) -> subprocess.CompletedProcess[str]:
        assert HELM is not None, "gated by requires_helm"
        return subprocess.run(
            [HELM, *args], capture_output=True, text=True, timeout=300, check=False
        )

    def render(
        self,
        values: dict | None,
        expect_ok: bool = True,
        no_hooks: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = ["template", self.RELEASE, str(CHART_DIR), "--namespace", self.RELEASE]
        if values is not None:
            path = Path(self.tmp.name) / f"{self.id().rsplit('.', 1)[-1]}.json"
            path.write_text(json.dumps(values), encoding="utf-8")
            args += ["--values", str(path)]
        if no_hooks:
            args.append("--no-hooks")
        proc = self.helm(*args)
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def objects(
        self, values: dict | None = None, no_hooks: bool = False
    ) -> dict[tuple[str, str], dict]:
        docs = yaml.safe_load_all(self.render(values, no_hooks=no_hooks).stdout)
        return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs if doc is not None}

    @staticmethod
    def only(objects: dict, kind: str) -> dict:
        hits = [doc for (doc_kind, _), doc in objects.items() if doc_kind == kind]
        assert len(hits) == 1, f"expected exactly one {kind}, got {len(hits)}"
        return hits[0]

    @staticmethod
    def container(deployment: dict, name: str) -> dict:
        containers = deployment["spec"]["template"]["spec"]["containers"]
        return next(candidate for candidate in containers if candidate["name"] == name)

    @staticmethod
    def env(container: dict) -> dict:
        return {entry["name"]: entry for entry in container["env"]}

    def agent(self, objects: dict) -> dict:
        return self.container(objects[("Deployment", "grow-agent-base")], "agent")

    def with_values(self, **overrides) -> dict:
        return self.BASE_VALUES | overrides

    def assert_refused(self, values: dict, pattern: str) -> None:
        proc = self.render(values, expect_ok=False)
        self.assertNotEqual(proc.returncode, 0, f"render accepted {json.dumps(values)}")
        self.assertRegex(proc.stderr.lower(), pattern.lower())

    def test_lint_is_clean_under_strict(self):
        proc = self.helm("lint", "--strict", "--quiet", str(CHART_DIR))
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_project_image_renders_the_agent_and_nothing_else(self):
        objects = self.objects(self.BASE_VALUES)
        self.assertEqual(sorted(f"{kind}/{name}" for kind, name in objects), self.AGENT_OBJECTS)

        deployment = objects[("Deployment", "grow-agent-base")]
        spec = deployment["spec"]
        self.assertEqual((spec["replicas"], spec["strategy"]["type"]), (1, "Recreate"))
        self.assertEqual(spec["selector"]["matchLabels"], self.SELECTOR)
        pod = spec["template"]["spec"]
        self.assertEqual(pod["terminationGracePeriodSeconds"], 660, "600s drain plus 60s")
        self.assertEqual(pod["serviceAccountName"], "grow-agent-base")
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertFalse(pod["enableServiceLinks"])
        pod_security = pod["securityContext"]
        self.assertTrue(pod_security["runAsNonRoot"])
        self.assertEqual(
            (pod_security["runAsUser"], pod_security["runAsGroup"], pod_security["fsGroup"]),
            (1000, 1000, 1000),
        )

        agent = self.agent(objects)
        self.assertEqual(
            agent["image"], f"ghcr.io/tankdonut/grow-agent:{chart_field('appVersion')}"
        )
        self.assertEqual(
            agent["ports"], [{"name": "gateway", "protocol": "TCP", "containerPort": 18789}]
        )
        env = self.env(agent)
        self.assertEqual(
            env["AGENT_SHUTDOWN_GRACE"], {"name": "AGENT_SHUTDOWN_GRACE", "value": "600"}
        )
        self.assertEqual(
            env["OPENCLAW_GATEWAY_TOKEN"]["valueFrom"]["secretKeyRef"],
            {"name": "grow-gateway", "key": "OPENCLAW_GATEWAY_TOKEN"},
        )
        for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
            self.assertEqual(
                agent[probe]["httpGet"], {"path": "/healthz", "port": "gateway"}, probe
            )
        startup = agent["startupProbe"]
        self.assertGreaterEqual(startup["periodSeconds"] * startup["failureThreshold"], 300)
        liveness = agent["livenessProbe"]
        self.assertEqual(
            (liveness["periodSeconds"], liveness["timeoutSeconds"], liveness["failureThreshold"]),
            (30, 10, 3),
            "the image HEALTHCHECK, translated",
        )
        security = agent["securityContext"]
        self.assertTrue(security["readOnlyRootFilesystem"])
        self.assertFalse(security["allowPrivilegeEscalation"])
        self.assertEqual(security["capabilities"], {"drop": ["ALL"]})
        self.assertEqual(security["seccompProfile"], {"type": "RuntimeDefault"})

        mounts = {mount["name"]: mount["mountPath"] for mount in agent["volumeMounts"]}
        self.assertEqual(
            mounts,
            {
                "data": "/home/node/.openclaw",
                "backups": "/backups",
                "tmp": "/tmp",
                "cache": "/home/node/.cache",
            },
        )
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        self.assertEqual(
            volumes["data"],
            {"name": "data", "persistentVolumeClaim": {"claimName": "grow-agent-base-data"}},
        )
        self.assertEqual(
            volumes["backups"]["persistentVolumeClaim"]["claimName"], "grow-agent-base-backups"
        )
        self.assertEqual(volumes["tmp"]["emptyDir"], {"sizeLimit": "1Gi"})
        self.assertEqual(volumes["cache"]["emptyDir"], {"sizeLimit": "1Gi"})
        for claim in ("grow-agent-base-data", "grow-agent-base-backups"):
            claim_spec = objects[("PersistentVolumeClaim", claim)]["spec"]
            self.assertEqual(
                (claim_spec["accessModes"], claim_spec["resources"]["requests"]["storage"]),
                (["ReadWriteOnce"], "5Gi"),
            )

        service = self.only(objects, "Service")
        self.assertEqual(service["spec"]["type"], "ClusterIP")
        self.assertEqual(
            service["spec"]["ports"],
            [{"name": "gateway", "protocol": "TCP", "port": 80, "targetPort": "gateway"}],
        )
        self.assertEqual(service["spec"]["selector"], self.SELECTOR)
        self.assertFalse(self.only(objects, "ServiceAccount")["automountServiceAccountToken"])

    def test_termination_grace_is_derived_from_the_drain_grace(self):
        for grace in (0, 300, 900):
            with self.subTest(grace=grace):
                objects = self.objects(self.with_values(shutdownGraceSeconds=grace))
                deployment = objects[("Deployment", "grow-agent-base")]
                self.assertEqual(
                    self.env(self.agent(objects))["AGENT_SHUTDOWN_GRACE"]["value"], str(grace)
                )
                self.assertEqual(
                    deployment["spec"]["template"]["spec"]["terminationGracePeriodSeconds"],
                    grace + 60,
                )

    def test_image_digest_wins_over_tag_and_tag_over_appversion(self):
        def image(**image_values: str) -> str:
            objects = self.objects(
                self.with_values(
                    image={"repository": "ghcr.io/tankdonut/grow-agent", **image_values}
                )
            )
            return self.agent(objects)["image"]

        digest = "sha256:" + "a" * 64
        self.assertEqual(
            image(tag="2026.11.22", digest=digest), f"ghcr.io/tankdonut/grow-agent@{digest}"
        )
        self.assertEqual(image(tag="2026.11.22"), "ghcr.io/tankdonut/grow-agent:2026.11.22")

    def test_values_that_cannot_boot_are_refused_at_render(self):
        sidecar = {"enabled": True, "masterkeySecretName": "litellm-keys"}
        cases = [
            (
                "bare base image",
                self.with_values(image={"repository": "ghcr.io/tankdonut/agent-base"}),
                "bare base image",
            ),
            (
                "no gateway token",
                self.with_values(gatewayAuth={"existingSecret": ""}),
                "gateway auth",
            ),
            (
                "startup budget under 300s",
                self.with_values(startupProbe={"periodSeconds": 10, "failureThreshold": 20}),
                "at least 300s",
            ),
            (
                "sidecar without a master key",
                self.with_values(litellm={"enabled": True}),
                "masterkeySecretName",
            ),
            ("two replicas", self.with_values(replicaCount=2), "replicaCount"),
            (
                "malformed digest",
                self.with_values(
                    image={"repository": "ghcr.io/tankdonut/grow-agent", "digest": "sha256:nope"}
                ),
                "digest",
            ),
            (
                "renamed proxy Service",
                self.with_values(litellm=sidecar | {"fullnameOverride": "proxy"}),
                "fullnameOverride",
            ),
            (
                "typo beside a top-level key",
                self.with_values(litelm={"enabled": True}),
                "additional properties",
            ),
            (
                "typo inside a locked key",
                self.with_values(gatewayAuth={"existingSecret": "s", "secretkey": "k"}),
                "additional properties",
            ),
            (
                "image-owned version",
                self.with_values(extraEnv=[{"name": "AGENT_BASE_VERSION", "value": "1"}]),
                "must not set AGENT_BASE_VERSION",
            ),
            (
                "double-nested home",
                self.with_values(extraEnv=[{"name": "OPENCLAW_HOME", "value": "/x"}]),
                "must not set OPENCLAW_HOME",
            ),
            (
                "grace outside its knob",
                self.with_values(extraEnv=[{"name": "AGENT_SHUTDOWN_GRACE", "value": "5"}]),
                "shutdownGraceSeconds",
            ),
            (
                "token set twice",
                self.with_values(extraEnv=[{"name": "OPENCLAW_GATEWAY_TOKEN", "value": "x"}]),
                "already injects",
            ),
            (
                "proxy key set twice",
                self.with_values(
                    litellm=sidecar, extraEnv=[{"name": "LITELLM_API_KEY", "value": "x"}]
                ),
                "mirrors the proxy",
            ),
            (
                "renamed proxy port",
                self.with_values(litellm=sidecar | {"service": {"port": 4001}}),
                "4000",
            ),
            (
                "renamed proxy labels",
                self.with_values(litellm=sidecar | {"nameOverride": "gateway"}),
                "nameOverride",
            ),
        ]
        for name, values, pattern in cases:
            with self.subTest(case=name):
                self.assert_refused(values, pattern)

    def test_gateway_token_may_arrive_through_extraenv(self):
        # The operator's own injection, and a spec mounted beside the bare
        # base image: escape hatches the guards must leave open.
        objects = self.objects(
            self.with_values(
                image={"repository": "ghcr.io/tankdonut/agent-base"},
                gatewayAuth={"existingSecret": ""},
                extraEnv=[
                    {"name": "AGENT_SPEC_PATH", "value": "/etc/agent/spec.json"},
                    {
                        "name": "OPENCLAW_GATEWAY_TOKEN",
                        "valueFrom": {"secretKeyRef": {"name": "grow-gateway", "key": "token"}},
                    },
                ],
            )
        )
        env = self.env(self.agent(objects))
        self.assertEqual(
            env["OPENCLAW_GATEWAY_TOKEN"]["valueFrom"]["secretKeyRef"],
            {"name": "grow-gateway", "key": "token"},
        )

    def test_persistence_toggles_follow_the_values(self):
        objects = self.objects(
            self.with_values(persistence={"data": {"existingClaim": "keep-data"}})
        )
        pod = objects[("Deployment", "grow-agent-base")]["spec"]["template"]["spec"]
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        self.assertEqual(
            volumes["data"], {"name": "data", "persistentVolumeClaim": {"claimName": "keep-data"}}
        )
        self.assertEqual(
            [name for kind, name in objects if kind == "PersistentVolumeClaim"],
            ["grow-agent-base-backups"],
            "an existing claim is not re-created",
        )

        objects = self.objects(
            self.with_values(
                persistence={"data": {"enabled": False}, "backups": {"enabled": False}}
            )
        )
        deployment = objects[("Deployment", "grow-agent-base")]
        pod = deployment["spec"]["template"]["spec"]
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        self.assertEqual(volumes["data"], {"name": "data", "emptyDir": {}})
        self.assertEqual(volumes["backups"], {"name": "backups", "emptyDir": {}})
        self.assertNotIn("strategy", deployment["spec"], "no ReadWriteOnce claim, no Recreate")
        self.assertFalse([kind for kind, _ in objects if kind == "PersistentVolumeClaim"])

    def test_replica_count_zero_stops_the_agent(self):
        objects = self.objects(self.with_values(replicaCount=0))
        self.assertEqual(objects[("Deployment", "grow-agent-base")]["spec"]["replicas"], 0)

    def test_network_policy_splits_the_networks_like_compose(self):
        proxy_labels = {
            "app.kubernetes.io/name": "litellm",
            "app.kubernetes.io/instance": self.RELEASE,
        }
        proxy_peer = {"podSelector": {"matchLabels": proxy_labels}}
        agent_peer = {
            "podSelector": {"matchLabels": self.SELECTOR | {"app.kubernetes.io/component": "agent"}}
        }

        objects = self.objects(self.with_values(networkPolicy={"enabled": True}))
        policy = self.only(objects, "NetworkPolicy")
        self.assertEqual(
            (policy["spec"]["policyTypes"], policy["spec"]["ingress"]),
            (["Ingress"], []),
            "no rules and no peers denies all ingress",
        )
        self.assertEqual(
            policy["spec"]["podSelector"]["matchLabels"],
            self.SELECTOR | {"app.kubernetes.io/component": "agent"},
        )

        ingress_peer = {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}
        }
        egress = [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}]}]
        objects = self.objects(
            self.with_values(
                networkPolicy={"enabled": True, "ingressFrom": [ingress_peer], "egress": egress},
                litellm={"enabled": True, "masterkeySecretName": "litellm-keys"},
            )
        )
        gateway = objects[("NetworkPolicy", "grow-agent-base")]
        self.assertEqual(gateway["spec"]["policyTypes"], ["Ingress", "Egress"])
        self.assertEqual(gateway["spec"]["egress"], egress)
        self.assertEqual(
            gateway["spec"]["ingress"],
            [
                {"from": [ingress_peer], "ports": [{"protocol": "TCP", "port": 18789}]},
                {"from": [proxy_peer], "ports": [{"protocol": "TCP", "port": 18789}]},
            ],
        )
        proxy = objects[("NetworkPolicy", "grow-agent-base-litellm")]
        self.assertEqual(proxy["spec"]["podSelector"]["matchLabels"], proxy_labels)
        self.assertEqual(proxy["spec"]["policyTypes"], ["Ingress"])
        self.assertEqual(
            proxy["spec"]["ingress"],
            [{"from": [agent_peer], "ports": [{"protocol": "TCP", "port": 4000}]}],
        )

    def test_sidecar_render_object_set_is_exact_and_policy_follows_the_switch(self):
        # helm template renders the vendored chart's test-hook Pods; installs
        # and Argo CD never create them (the README says to apply with
        # --no-hooks), so the assertion reads hooks off for an exact set.
        sidecar = {"enabled": True, "masterkeySecretName": "litellm-keys"}
        expected = sorted(
            [
                "ConfigMap/litellm-config",
                "Deployment/grow-agent-base",
                "Deployment/litellm",
                "PersistentVolumeClaim/grow-agent-base-backups",
                "PersistentVolumeClaim/grow-agent-base-data",
                "Service/grow-agent-base",
                "Service/litellm",
                "ServiceAccount/grow-agent-base",
                "ServiceAccount/litellm",
            ]
        )
        objects = self.objects(self.with_values(litellm=sidecar), no_hooks=True)
        self.assertEqual(sorted(f"{kind}/{name}" for kind, name in objects), expected)
        objects = self.objects(
            self.with_values(litellm=sidecar, networkPolicy={"enabled": True}), no_hooks=True
        )
        self.assertEqual(
            sorted(f"{kind}/{name}" for kind, name in objects),
            sorted(
                expected
                + ["NetworkPolicy/grow-agent-base", "NetworkPolicy/grow-agent-base-litellm"]
            ),
        )

    def test_litellm_sidecar_shares_one_master_key_and_stays_db_less(self):
        objects = self.objects(
            self.with_values(
                litellm={
                    "enabled": True,
                    "masterkeySecretName": "litellm-keys",
                    "environmentSecrets": ["litellm-keys"],
                }
            )
        )
        names = sorted(f"{kind}/{name}" for kind, name in objects)
        for expected in (
            "Deployment/grow-agent-base",
            "Deployment/litellm",
            "Service/litellm",
            "ConfigMap/litellm-config",
            "ServiceAccount/litellm",
        ):
            self.assertIn(expected, names)
        self.assertNotIn("Job", [kind for kind, _ in objects], "db-less: nothing to migrate")

        service = objects[("Service", "litellm")]["spec"]
        port = service["ports"][0]
        self.assertEqual(
            (service["type"], port["port"], port["targetPort"]), ("ClusterIP", 4000, "http")
        )
        self.assertEqual(
            service["selector"],
            {"app.kubernetes.io/name": "litellm", "app.kubernetes.io/instance": self.RELEASE},
        )

        proxy_deployment = objects[("Deployment", "litellm")]
        proxy = self.container(proxy_deployment, "litellm")
        master_key = {"name": "litellm-keys", "key": "LITELLM_MASTER_KEY"}
        self.assertEqual(
            self.env(proxy)["PROXY_MASTER_KEY"]["valueFrom"]["secretKeyRef"], master_key
        )
        self.assertEqual(
            [source["secretRef"]["name"] for source in proxy["envFrom"]],
            ["litellm-keys"],
            "provider keys reach the proxy, and only the proxy",
        )
        self.assertFalse(
            [name for name in self.env(proxy) if name.startswith(("DATABASE_", "REDIS_"))]
        )
        security = proxy["securityContext"]
        self.assertTrue(security["readOnlyRootFilesystem"])
        self.assertFalse(security["allowPrivilegeEscalation"])
        self.assertEqual(security["capabilities"], {"drop": ["ALL"]})
        pod = proxy_deployment["spec"]["template"]["spec"]
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod["serviceAccountName"], "litellm")
        self.assertFalse(objects[("ServiceAccount", "litellm")]["automountServiceAccountToken"])
        self.assertEqual(
            yaml.safe_load(objects[("ConfigMap", "litellm-config")]["data"]["config.yaml"]),
            self.default_values["litellm"]["proxy_config"],
        )

        self.assertEqual(
            self.env(self.agent(objects))["LITELLM_API_KEY"]["valueFrom"]["secretKeyRef"],
            master_key,
            "one Secret key serves both halves of the pair",
        )

    def test_sidecar_off_leaves_the_agent_alone(self):
        objects = self.objects(
            self.with_values(extraEnv=[{"name": "TELEGRAM_BOT_TOKEN", "value": "x"}])
        )
        env = self.env(self.agent(objects))
        self.assertNotIn("LITELLM_API_KEY", env)
        self.assertEqual(env["TELEGRAM_BOT_TOKEN"]["value"], "x")


if __name__ == "__main__":
    unittest.main()
