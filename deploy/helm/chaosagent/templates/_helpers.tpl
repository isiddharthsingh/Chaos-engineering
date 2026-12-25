{{/*
The admission policies and every executor name these identities literally, so
they are fixed rather than derived from the release name: one agent per cluster.
*/}}
{{- define "chaosagent.systemNamespace" -}}chaos-agent-system{{- end }}

{{- define "chaosagent.labels" -}}
app.kubernetes.io/name: chaosagent
app.kubernetes.io/part-of: chaosagent
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}

{{- define "chaosagent.selectorLabels" -}}
app.kubernetes.io/name: chaosagent
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "chaosagent.tokenSecret" -}}
{{- .Values.auth.existingSecret | default "chaosagent-api-token" -}}
{{- end }}

{{/*
Everything the chart cannot safely default. Rendered once, from the Deployment.
*/}}
{{- define "chaosagent.validate" -}}
{{- if ne .Release.Namespace (include "chaosagent.systemNamespace" .) }}
{{- fail (printf "chaosagent must be installed in the %s namespace (got %q): the admission policies bind that namespace's agent-experimenter ServiceAccount. Use: --namespace %s --create-namespace" (include "chaosagent.systemNamespace" .) .Release.Namespace (include "chaosagent.systemNamespace" .)) }}
{{- end }}
{{- if not (has .Values.target.environment (list "dev" "staging" "prod")) }}
{{- fail "target.environment is required and must be one of: dev, staging, prod. There is no default — a production cluster must never be treated as dev by omission." }}
{{- end }}
{{- if not .Values.namespaces }}
{{- fail "namespaces is required: list the namespaces the agent may act in, e.g. --set 'namespaces={shop,checkout}'" }}
{{- end }}
{{- if has (include "chaosagent.systemNamespace" .) .Values.namespaces }}
{{- fail "the agent's own namespace cannot be one of its targets: it never experiments on itself" }}
{{- end }}
{{- range .Values.machines.namespaces }}
{{- if has . $.Values.namespaces }}
{{- fail (printf "namespace %q is listed in both namespaces and machines.namespaces; a namespace holds workloads or machines, not both" .) }}
{{- end }}
{{- if eq . (include "chaosagent.systemNamespace" $) }}
{{- fail "the agent's own namespace cannot hold its VM group" }}
{{- end }}
{{- end }}
{{- if and .Values.machines.namespaces (eq .Values.machines.targetId .Values.target.id) }}
{{- fail "machines.targetId must differ from target.id: specs name the VM group by it" }}
{{- end }}
{{- if not (.Capabilities.APIVersions.Has "kyverno.io/v1") }}
{{- fail "Kyverno is not installed (no kyverno.io/v1 API). The agent's write grants ship only together with their admission gates; install Kyverno first." }}
{{- end }}
{{- end }}
