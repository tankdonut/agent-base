{{/*
Chart name: the chart's own name unless nameOverride is set.
*/}}
{{- define "agent-base.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Fully qualified app name: release name when it already contains the chart
name (so `helm install agent-base` yields `agent-base`, not
`agent-base-agent-base`).
*/}}
{{- define "agent-base.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Chart label value: name-version.
*/}}
{{- define "agent-base.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Selector labels that every object the chart owns for the agent shares
(Deployment, Service, claims), so `-l app.kubernetes.io/instance=<release>`
lists the whole agent. The LiteLLM subchart carries its own name label.
*/}}
{{- define "agent-base.selectorLabels" -}}
app.kubernetes.io/name: {{ include "agent-base.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Common labels: selector labels plus chart, version, and manager metadata.
*/}}
{{- define "agent-base.labels" -}}
helm.sh/chart: {{ include "agent-base.chart" . }}
{{ include "agent-base.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Image reference: `repository@digest` when a digest is pinned (digests win:
they are immutable), else `repository:tag` with the tag falling back to the
chart's appVersion, which tracks the repo-root VERSION file.
*/}}
{{- define "agent-base.image" -}}
{{- if .Values.image.digest }}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest }}
{{- else }}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion) }}
{{- end }}
{{- end }}

{{/*
ServiceAccount name.
*/}}
{{- define "agent-base.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "agent-base.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
The gateway port: 18789 is the image contract (EXPOSE, HEALTHCHECK, the
base's own probe), not a value.
*/}}
{{- define "agent-base.gatewayPort" -}}18789{{- end }}

{{/*
Pod grace period: the drain grace plus a minute, so the kubelet's SIGKILL
lands after the entrypoint's own force-kill, never before it.
*/}}
{{- define "agent-base.terminationGracePeriodSeconds" -}}
{{- add (.Values.shutdownGraceSeconds | int) 60 }}
{{- end }}

{{/*
Names set through extraEnv; extraEnvFrom is opaque, so it counts as possibly
carrying any name.
*/}}
{{- define "agent-base.extraEnvNames" -}}
{{- $names := list -}}
{{- range .Values.extraEnv -}}
{{- $names = append $names (.name | default "") -}}
{{- end -}}
{{- join "," $names -}}
{{- end }}

{{/*
"true" when a gateway token reaches the agent: the Secret the chart injects,
an extraEnv entry of the runtime's own name, or an extraEnvFrom source.
*/}}
{{- define "agent-base.gatewayTokenConfigured" -}}
{{- if or .Values.gatewayAuth.existingSecret .Values.extraEnvFrom (has "OPENCLAW_GATEWAY_TOKEN" (splitList "," (include "agent-base.extraEnvNames" .))) -}}
true
{{- end -}}
{{- end }}

{{/*
Render-time contract checks. Each one fails the render with its reason, the
way the image's loader fails the boot: a value that cannot work is refused
here, not discovered as a crash loop.
*/}}
{{- define "agent-base.validate" -}}
{{- $budget := mul (.Values.startupProbe.periodSeconds | int) (.Values.startupProbe.failureThreshold | int) -}}
{{- if lt $budget 300 -}}
{{- fail (printf "startupProbe budget is %ds (periodSeconds x failureThreshold); the image contract needs at least 300s of cold start" $budget) -}}
{{- end -}}
{{- $extraEnvNames := splitList "," (include "agent-base.extraEnvNames" .) -}}
{{- range .Values.extraEnv -}}
{{- $name := .name | default "" -}}
{{- if has $name (list "AGENT_BASE_VERSION" "OPENCLAW_HOME") -}}
{{- fail (printf "extraEnv must not set %s: the image owns it (AGENT_BASE_VERSION drives upgrade detection; OPENCLAW_HOME double-nests the data dir)" $name) -}}
{{- end -}}
{{- if eq $name "AGENT_SHUTDOWN_GRACE" -}}
{{- fail "extraEnv must not set AGENT_SHUTDOWN_GRACE: set shutdownGraceSeconds, from which the pod's termination grace period is derived" -}}
{{- end -}}
{{- if and $.Values.gatewayAuth.existingSecret (eq $name "OPENCLAW_GATEWAY_TOKEN") -}}
{{- fail "extraEnv must not set OPENCLAW_GATEWAY_TOKEN while gatewayAuth.existingSecret is set: gatewayAuth already injects it" -}}
{{- end -}}
{{- if and $.Values.litellm.enabled (eq $name "LITELLM_API_KEY") -}}
{{- fail "extraEnv must not set LITELLM_API_KEY while litellm.enabled is true: the chart mirrors the proxy's master key into it" -}}
{{- end -}}
{{- end -}}
{{- if and .Values.litellm.enabled (not .Values.litellm.masterkeySecretName) -}}
{{- fail "litellm.masterkeySecretName is required when litellm.enabled: name a Secret holding the proxy's master key under litellm.masterkeySecretKey" -}}
{{- end -}}
{{- if or .Release.IsInstall .Release.IsUpgrade -}}
{{- if not (include "agent-base.gatewayTokenConfigured" .) -}}
{{- fail "gateway auth: the gateway refuses every non-loopback client without a token, and on Kubernetes that is every client. Set gatewayAuth.existingSecret (a Secret with the token under gatewayAuth.secretKey), or pass OPENCLAW_GATEWAY_TOKEN through extraEnv or extraEnvFrom" -}}
{{- end -}}
{{- if and (hasPrefix "ghcr.io/tankdonut/agent-base" .Values.image.repository) (not (has "AGENT_SPEC_PATH" $extraEnvNames)) -}}
{{- fail "image.repository is the bare base image, which ships no spec.json and cannot boot. Point it at a project image built FROM agent-base (docs/standard-agent.md Quick start), or mount a spec and name it through an AGENT_SPEC_PATH extraEnv" -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
The agent's env: the chart's own contract vars, then extraEnv. Secrets
arrive only as secretKeyRef references; resolved values never render. The
list is assembled as data and emitted by one toYaml, so no entry can glue
to the next whatever the conditionals render.
*/}}
{{- define "agent-base.env" -}}
{{- $env := list (dict "name" "AGENT_SHUTDOWN_GRACE" "value" (toString .Values.shutdownGraceSeconds)) -}}
{{- if .Values.gatewayAuth.existingSecret -}}
{{- $env = append $env (dict "name" "OPENCLAW_GATEWAY_TOKEN" "valueFrom" (dict "secretKeyRef" (dict "name" .Values.gatewayAuth.existingSecret "key" .Values.gatewayAuth.secretKey))) -}}
{{- end -}}
{{- if .Values.litellm.enabled -}}
{{- /* The proxy's own master key, from the Secret key the chart hands the
       proxy: the pair cannot drift. */ -}}
{{- $env = append $env (dict "name" "LITELLM_API_KEY" "valueFrom" (dict "secretKeyRef" (dict "name" .Values.litellm.masterkeySecretName "key" .Values.litellm.masterkeySecretKey))) -}}
{{- end -}}
{{- range .Values.extraEnv -}}
{{- $env = append $env . -}}
{{- end -}}
{{- toYaml $env -}}
{{- end }}
