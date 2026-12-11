{{- define "butlers.labels" -}}
app.kubernetes.io/part-of: butlers
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{- define "butlers.selector" -}}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- /*
Pods that host `tailscale serve` proxies to must run on the serve host's node:
tailscaled's marked sockets cannot cross the flannel tunnel (see
docs/operations/kubernetes-deployment.md). Renders nothing when unset.
*/ -}}
{{- define "butlers.hostServedNodeSelector" -}}
{{- with .Values.hostServedNodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{- define "butlers.image" -}}
{{ .Values.image.repository }}:{{ required "image.tag is required (git SHA)" .Values.image.tag }}
{{- end -}}

{{- define "butlers.bwsSecret" -}}
{{ .Release.Name }}-bws
{{- end -}}

{{/* Postgres connection env, shared by every app container (the shared runtime login). */}}
{{- define "butlers.postgresEnv" -}}
{{- include "butlers.postgresLoginEnv" (dict "root" . "keyPrefix" "") -}}
{{- if eq (toString .Values.database.migratorLogin.enabled) "true" }}
{{- /* The runtime login owns nothing once split: daemons head-check, never migrate. */}}
- name: BUTLERS_STARTUP_MIGRATIONS
  value: "check"
{{- end }}
{{- end -}}

{{/* The migrations initContainer's env: the migrator login when database.migratorLogin
     is enabled (bu-dss7he.6 S3), else the shared login, exactly as butlers.postgresEnv. */}}
{{- define "butlers.migratorPostgresEnv" -}}
{{- $prefix := ternary "MIGRATOR_" "" (eq (toString .Values.database.migratorLogin.enabled) "true") -}}
{{- include "butlers.postgresLoginEnv" (dict "root" . "keyPrefix" $prefix) -}}
{{- end -}}

{{- define "butlers.postgresLoginEnv" -}}
{{- $r := .root -}}
- name: POSTGRES_HOST
  value: {{ required "database.host is required" $r.Values.database.host | quote }}
- name: POSTGRES_PORT
  value: {{ $r.Values.database.port | quote }}
- name: POSTGRES_DB
  value: {{ $r.Values.database.name | quote }}
- name: POSTGRES_SSLMODE
  value: {{ $r.Values.database.sslmode | quote }}
- name: POSTGRES_USER
  valueFrom:
    secretKeyRef: {name: {{ include "butlers.bwsSecret" $r }}, key: {{ .keyPrefix }}POSTGRES_USER}
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef: {name: {{ include "butlers.bwsSecret" $r }}, key: {{ .keyPrefix }}POSTGRES_PASSWORD}
- name: BUTLERS_DB_POOL_MIN_SIZE
  value: {{ $r.Values.database.poolMinSize | quote }}
- name: BUTLERS_DB_POOL_MAX_SIZE
  value: {{ $r.Values.database.poolMaxSize | quote }}
- name: GIT_SHA
  value: {{ $r.Values.image.tag | quote }}
{{- range $k, $v := $r.Values.commonEnv }}
- name: {{ $k }}
  value: {{ $v | quote }}
{{- end }}
{{- end -}}

{{- define "butlers.publicBase" -}}
https://{{ .Values.publicUrl.host }}
{{- end -}}

{{/* initContainer that blocks until an HTTP health endpoint answers 2xx. */}}
{{- define "butlers.waitFor" -}}
- name: wait-for-{{ .name }}
  image: {{ include "butlers.image" .root }}
  imagePullPolicy: {{ .root.Values.image.pullPolicy }}
  command: ["sh", "-c"]
  args:
    - |
      until curl -sf {{ .url }} >/dev/null; do
        echo "waiting for {{ .url }}"; sleep 5
      done
{{- end -}}

{{/* OAuth gate: blocks until a Google refresh token exists in the DB. */}}
{{- define "butlers.oauthGate" -}}
- name: oauth-gate
  image: {{ include "butlers.image" . }}
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  command: ["/usr/local/bin/python", "-I", "/app/scripts/runtime_clis/python_entrypoint.py", "python", "scripts/oauth_gate.py"]
  env:
    {{- include "butlers.postgresEnv" . | nindent 4 }}
    - name: OAUTH_GATE_TIMEOUT
      value: {{ .Values.oauthGate.timeoutSeconds | quote }}
    - name: SKIP_OAUTH_CHECK
      value: {{ .Values.oauthGate.skip | quote }}
{{- end -}}

{{- define "butlers.logsVolume" -}}
- name: logs
  persistentVolumeClaim:
    claimName: {{ .Release.Name }}-logs
{{- end -}}

{{- define "butlers.verifiersVolume" -}}
- name: runtime-probe-verifiers
  secret:
    secretName: {{ .Values.localSecrets.runtimeProbeControlSecretName }}
    items:
      - key: runtime_probe_control_verifiers
        path: runtime_probe_control_verifiers
{{- end -}}

{{- define "butlers.verifiersMount" -}}
- name: runtime-probe-verifiers
  mountPath: /run/secrets/runtime_probe_control_verifiers
  subPath: runtime_probe_control_verifiers
  readOnly: true
{{- end -}}

{{- define "butlers.switchboardClientEnv" -}}
- {name: SWITCHBOARD_MCP_URL, value: "http://butlers-up:41100/sse"}
{{- end -}}
