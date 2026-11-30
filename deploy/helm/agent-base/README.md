# agent-base chart

Helm chart for a standard agent on Kubernetes: the gateway Deployment with its
data and backup volumes, the compose hardening baseline (immutable root
filesystem, no capabilities), a shutdown that outlasts the agent's drain, and
the LiteLLM model-proxy sidecar from the upstream `litellm-helm` chart — the
db-less shape `examples/compose.prod.agent.yml` deploys. The contract it
deploys is [docs/standard-agent.md](../../../docs/standard-agent.md); the
platform notes are in
[docs/deployment.md](../../../docs/deployment.md#kubernetes).

## Install

The chart deploys a project image: a thin Dockerfile
`FROM ghcr.io/tankdonut/agent-base:<date-tag>` that bakes in the spec, seed
content, and automations. The gateway needs a token, and the spec's `{env:}`
names come from Secrets. Neither value ever renders into a manifest:

```sh
# gateway.env: OPENCLAW_GATEWAY_TOKEN=<token>. agent.env: the spec's {env:} names.
kubectl create namespace grow
kubectl --namespace grow create secret generic grow-gateway --from-env-file=gateway.env
kubectl --namespace grow create secret generic grow-env --from-env-file=agent.env

helm install grow deploy/helm/agent-base --namespace grow \
  --set image.repository=ghcr.io/tankdonut/grow-agent \
  --set gatewayAuth.existingSecret=grow-gateway \
  --set 'extraEnvFrom[0].secretRef.name=grow-env' \
  --wait --timeout 8m
```

`helm install` and `helm template` refuse two shapes before anything runs:
the bare base image, which ships no `spec.json` and cannot boot, and a
deployment with no gateway token source (the gateway fails closed beyond
loopback, and on Kubernetes every client is beyond loopback).

## Values

| Key | Default | Notes |
| --- | --- | --- |
| `image.repository` | `ghcr.io/tankdonut/agent-base` | Point at a project image built `FROM` the base; `tag` falls back to the chart's `appVersion`, `digest` (`sha256:…`) wins over both |
| `replicaCount` | `1` | One gateway owns `{data}`; `0` stops the agent without uninstalling |
| `gatewayAuth.existingSecret` | `""` | Secret holding the token under `gatewayAuth.secretKey` (`OPENCLAW_GATEWAY_TOKEN`, the env var the gateway reads natively) |
| `shutdownGraceSeconds` | `600` | `AGENT_SHUTDOWN_GRACE`; the pod's termination grace period is derived from it (plus 60s), so the kubelet never cuts a drain short |
| `startupProbe` | `10s` × `42` | 420s cold-start budget: setup, reconcile, and seed run before the gateway listens, and upgrade boots add a verified backup. Must stay ≥ 300s |
| `persistence.data` | enabled, 5Gi | Claim for `{data}` (`/home/node/.openclaw`) |
| `persistence.backups` | enabled, 5Gi | Claim for `/backups`: every image-version change writes a verified archive there first |
| `service.type` | `ClusterIP` | The gateway is a bearer-auth-only surface; remote exposure belongs behind a TLS-terminating ingress |
| `networkPolicy.enabled` | `false` | Deny all ingress to the gateway except `ingressFrom` peers and the proxy; the proxy accepts only the agent |
| `litellm.enabled` | `false` | Deploy the upstream `litellm-helm` chart beside the agent |
| `litellm.masterkeySecretName` | `""` | Required with `litellm.enabled`: the Secret holding the proxy's master key. The agent's `LITELLM_API_KEY` is the same key |

`values.yaml` documents every key. After editing templates, run the chart
gate (`./make.sh lint` runs it):

```sh
helm lint --strict --quiet deploy/helm/agent-base
python3 -m unittest discover -s tests -p "helm_chart_test.py"
```

## Storage

Both volumes are ReadWriteOnce claims named after the release's fullname
(`<fullname>-data`, `<fullname>-backups`), so the Deployment rolls with
`Recreate` and one replica. The image runs as uid/gid 1000, and the pod sets
`fsGroup: 1000` with `fsGroupChangePolicy: OnRootMismatch`. The kubelet
applies that to CSI volumes that declare fsGroup support; a StorageClass that
does not (local-path, hostPath, most NFS) must hand over directories already
owned by `1000:1000`, or the boot fails with a `PermissionError` on `{data}`.
For those, an init container from `extraInitContainers` does the handover
(a Pod-Security `restricted` namespace refuses it):

```yaml
extraInitContainers:
  - name: chown-data
    image: docker.io/library/busybox:1.36
    command: ["sh", "-c", "chown -R 1000:1000 /home/node/.openclaw /backups"]
    securityContext:
      # Overrides the pod's runAsNonRoot: true — without this line the
      # kubelet refuses a uid-0 init container outright ("runAsUser breaks
      # non-root policy").
      runAsNonRoot: false
      runAsUser: 0
    volumeMounts:
      - name: data
        mountPath: /home/node/.openclaw
      - name: backups
        mountPath: /backups
```

Off-cluster copies still matter — the claims are only as durable as the
storage class:

```sh
kubectl --namespace grow exec deployment/grow-agent-base -- openclaw backup create --verify --output /backups
kubectl --namespace grow cp deployment/grow-agent-base:/backups ./backups
```

A consistent file-level snapshot needs the agent stopped:
`kubectl --namespace grow scale deployment/grow-agent-base --replicas=0`,
snapshot the volume, scale back (or set `replicaCount: 0` for a stop that
survives the next upgrade).

## Exposure

The Service is cluster-internal. Terminate TLS at an ingress and forward the
`Authorization` header; never add basic auth on the same paths (it collides
with the bearer header), and raise the proxy timeouts past the longest idle
WebSocket session — the 60s defaults drop quiet agent sessions. For
ingress-nginx:

```yaml
metadata:
  annotations:
    nginx.ingress.kubernetes.io/proxy-read-timeout: "3600"
    nginx.ingress.kubernetes.io/proxy-send-timeout: "3600"
```

## LiteLLM sidecar

`helm template` with the sidecar on also renders the vendored chart's
test-hook Pods (unpinned `busybox`, no security context). Installs and Argo
CD never create them — only `helm test` and pipelines that apply rendered
output do — so apply templates with `--no-hooks` or skip `helm test`.

`litellm.enabled=true` deploys the upstream chart beside the agent, in the
shape this repo's clusters already run it (the Argo CD apps in `kagent-test`
and `haf`): db-less (`db.deployStandalone: false`, `redis.enabled: false`),
the master key from a Secret, provider keys only in the proxy's environment,
routing in a ConfigMap.

- **DNS name**: the Service is `litellm` — the host the base seeds as the
  agent's proxy URL (`http://litellm:4000`) unless the spec owns
  `models.providers.litellm.baseUrl`. The values schema locks the name; one
  agent per namespace keeps it unique, which is also the trust model
  (agents are not each other's trust domain).
- **Key pair**: `litellm.masterkeySecretName` names the Secret holding the
  proxy's master key. The chart hands it to the proxy and reads the agent's
  `LITELLM_API_KEY` from the same key, so the pair cannot half-rotate.
- **Provider keys**: `litellm.environmentSecrets` lists the Secrets the proxy
  loads as env. Every `os.environ/NAME` in `litellm.proxy_config` lives there
  and only there — the agent container never sees a provider key.
- **Routing**: `litellm.proxy_config` defaults to `model_list` and
  `litellm_settings` of `examples/litellm/config.example.yaml` (a test pins
  the two together) plus `general_settings.master_key`, which names the env
  var the chart injects from the master-key Secret.

Upstream retired `litellm-helm` in 2026-11 for a chart that requires
PostgreSQL, which rules it out for the db-less sidecar this contract
prescribes. The dependency is pinned to `1.109.1` — the version the Argo CD
apps run — and vendored under `charts/` so renders need no network and the
bytes live in git; `tests/helm_chart_test.py` pins the archive's sha256 —
the only byte-level guard, since no render-time command consults the lock
digest (a repackaged archive under a valid `Chart.lock` renders and lints
clean; [helm/helm#32133](https://github.com/helm/helm/issues/32133) tracks
digest references for OCI dependencies). To bump it:
edit `dependencies[].version` in `Chart.yaml`, run
`helm dependency build deploy/helm/agent-base`, update the hash in the test,
and run the chart gate.

An external gateway needs none of this: leave `litellm.enabled=false` and own
`models.providers.litellm.baseUrl` in the spec.

## Network policy

`networkPolicy.enabled=true` is the compose two-network split: the gateway
accepts the `networkPolicy.ingressFrom` peers plus, with the sidecar, the
proxy (which may reach the gateway — it is token-gated on every interface);
the proxy accepts only its agent. Egress stays open unless
`networkPolicy.egress` lists rules, which then replace it entirely — include
DNS (UDP and TCP 53 to the cluster resolver) or no name resolves.

## Operating

- **First boot**: `kubectl rollout status` against the startup budget, then
  `kubectl logs -f` for the phased boot output; the boot summary lands in
  `{data}/status.json`.
- **Operator CLI**: `kubectl exec` into the pod — `openclaw mcp login` writes
  OAuth tokens into the live volume, `openclaw mcp list` checks registration.
- **Upgrade**: bump `image.tag` (date tags are immutable). The image takes a
  verified backup into `/backups` before any version delta mutates a warm
  volume, and aborts the boot if that fails. Roll back to the previous tag.
- **Exec and drain**: `kubectl delete` and node drains honor the derived
  grace period; a second stop signal is the only thing that skips the drain.
