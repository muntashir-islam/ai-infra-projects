{{- define "sglang-chat.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "sglang-chat.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/part-of: {{ include "sglang-chat.fullname" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "sglang-chat.selector" -}}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "sglang-chat.apiKeySecret" -}}
{{- if .Values.sglang.existingApiKeySecret -}}
{{- .Values.sglang.existingApiKeySecret -}}
{{- else if .Values.sglang.apiKey -}}
{{- printf "%s-api-key" (include "sglang-chat.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "sglang-chat.engineUrl" -}}
{{- printf "http://%s-sglang:30000" (include "sglang-chat.fullname" .) -}}
{{- end -}}
