{{- define "llm-chat.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "llm-chat.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/part-of: {{ include "llm-chat.fullname" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "llm-chat.selector" -}}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "llm-chat.apiKeySecret" -}}
{{- if .Values.vllm.existingApiKeySecret -}}
{{- .Values.vllm.existingApiKeySecret -}}
{{- else if .Values.vllm.apiKey -}}
{{- printf "%s-api-key" (include "llm-chat.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "llm-chat.vllmUrl" -}}
{{- printf "http://%s-vllm:8000" (include "llm-chat.fullname" .) -}}
{{- end -}}
