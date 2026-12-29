{{/*
  The authentication block is NOT defined here any more. Its shape depends on the
  provider document's own security scheme -- Aruba declares apiKey in eight of its
  thirteen documents and http/bearer in the other five -- so a single shared block
  was wrong for most kinds. See "aruba.gen.auth.<Kind>" in _generated.tpl.
*/}}

{{/* Per-verb query config carrying api-version for the given verbs. */}}
{{- define "aruba.queryConfig" -}}
{{- $v := .apiVersion -}}
query:
{{- range .verbs }}
  {{ . }}:
    api-version: {{ $v | quote }}
{{- end }}
{{- end -}}

{{/*
  aruba.yaml: use it wherever toYaml would be used, as (include "aruba.yaml" $value) or at the
  end of a pipeline. Writes YAML, reads it back and compares it with the input; anything else
  stops the render.
*/}}
{{- define "aruba.yaml" -}}
{{- $out := toYaml . -}}
{{- $back := fromYaml (printf "x:\n%s\n" (indent 4 $out)) -}}
{{- if or (not $out) (hasKey $back "Error") (ne (toJson $back.x) (toJson .)) -}}
{{-   fail "a text field cannot be written as given: remove control characters and unusual line breaks from the values" -}}
{{- end -}}
{{- $out -}}
{{- end -}}
