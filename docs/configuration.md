---
type: Configuration
title: arubacloud-provider-kog — configuration
description: The whole config surface — the Aruba token Secret, the per-kind <Kind>Configuration (authentication + per-verb query config), the RestDefinition fields that shape a CRD, and the Composition chart values.
resource: oci://ghcr.io/krateo-blueprints/charts/aruba-network-environment
tags: [configuration, secret, configuration-cr, restdefinition, chart-values]
timestamp: 2026-08-11T00:00:00Z
---

# Configuration

Configuration lives at three layers: the shared auth **Secret**, a per-kind
**`<Kind>Configuration`**, and — for the whole-environment path — the
**Composition chart values**. The `RestDefinition` fields that shape each CRD are
also documented here for reference.

## 1. The auth Secret

A single Kubernetes `Secret` holds the Aruba Bearer token (short-lived JWT). It is
referenced by every `<Kind>Configuration`. Tokens are short-lived; rotation is the
operator's responsibility. See `samples/arubacloud-token-secret.yaml`.

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: arubacloud-token
  namespace: default
type: Opaque
stringData:
  token: REPLACE_WITH_ARUBA_JWT
```

## 2. The `<Kind>Configuration`

Per resource kind, a `<Kind>Configuration` (group
`arubacloud.ogen.krateo.io/v1alpha1`) references the token Secret and carries
per-verb query config. Each CR references it via `spec.configurationRef`. Example
(`samples/network/subnet-configuration.yaml`):

```yaml
apiVersion: arubacloud.ogen.krateo.io/v1alpha1
kind: SubnetConfiguration
metadata:
  name: subnet-config
  namespace: default
spec:
  authentication:
    bearer:
      tokenRef:
        name: arubacloud-token
        namespace: default
        key: token
  configuration:
    query:
      findby:
        api-version: '1.0'
      get:
        api-version: '1.0'
        ignoreDeletedStatus: false
      create:
        api-version: '1.0'
      update:
        api-version: '1.0'
      delete:
        api-version: '1.0'
```

- `authentication.bearer.tokenRef` — points at the Secret above (name, namespace,
  key).
- `configuration.query.<verb>` — the query parameters injected for that verb. The
  available parameters per verb come from the `configurationFields` block of the
  `RestDefinition` (each maps an OpenAPI query parameter to one or more actions).
  `api-version` is bound to `*` (all actions); `findby` additionally accepts
  `filter`, `sort`, `projection`, `offset`, `limit`; `get` accepts
  `ignoreDeletedStatus`.

## 3. RestDefinition fields (how a CRD is shaped)

Each `RestDefinition` (`ogen.krateo.io/v1alpha1`) declares:

| Field | Purpose |
|-------|---------|
| `oasPath` | `configmap://<ns>/<configmap>/<file.json>` — the patched spec to generate from |
| `resourceGroup` | the API group of the generated CRD (`arubacloud.ogen.krateo.io`) |
| `resource.kind` | the generated Kind |
| `resource.identifiers` | nested identifier(s), e.g. `[metadata.name]` — no flattening proxy |
| `resource.additionalStatusFields` | fields surfaced into `status`, e.g. `[metadata.id]` |
| `resource.excludedSpecFields` | fields the API returns but that must not appear in spec |
| `resource.verbsDescription[]` | one entry per verb: `action`, `method`, `path`, optional `fieldMapping` |
| `resource.configurationFields[]` | maps OpenAPI query params to actions → the `<Kind>Configuration` surface |
| `resource.createApiRef` / `updateApiRef` / `deleteApiRef` | delegate that verb to a Snowplow RESTAction (multi-call lifecycle) |

`fieldMapping` feeds a status field back into a path parameter (e.g.
`inPath: id` ← `inCustomResource: status.metadata.id`), which is what lets
`get`/`update`/`delete` address a resource by its server-assigned id.

## 4. Composition chart values {#composition-chart-values}

The `aruba-network-environment` chart takes one high-level input set and fans
it out into `Vpc` + `Subnet` + `SecurityGroup` and their Configurations.
`CloudServer` is not part of it; the
[example](../examples/network-environment/README.md) says why. Values (`chart/values.yaml`,
typed by `values.schema.json`):

| Value | Required | Default | Meaning |
|-------|----------|---------|---------|
| `namespace` | — | `default` | namespace the objects are created in; empty: the namespace of the installation. Don't change it afterwards |
| `projectId` | **yes** | none | id of the Aruba project the environment lives in, without the dashes Aruba's web page shows |
| `location` | **yes** | none | Aruba location/region value, e.g. `ITBG-Bergamo`; an install that leaves it unset is rejected |
| `apiVersion` | — | `"1.0"` | Aruba API version for the query config |
| `name` | **yes** | none | the environment's name, e.g. `team-a-dev`, in lowercase letters, digits, `-` and `.`; an install that leaves it unset is rejected. Every resource is named after it. Use a different one for every environment in the same Aruba project: resources are found by name, so two environments with the same `name` would manage the same ones |
| `tokenSecret.{name,namespace,key}` | **yes** | `arubacloud-token`/`default`/`token` | reference to the auth Secret |
| `subnet.cidr` | **yes** | none | address range of the subnet, e.g. `10.0.1.0/24`, inside `10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`; an install that leaves it unset is rejected. Can't be changed afterwards |
| `subnet.type` | — | `Advanced` | `Advanced` uses your `cidr`. With `Basic`, Aruba chooses the range: enter that range as `cidr` once the subnet exists, otherwise it doesn't become `Ready`. Can't be changed afterwards |
| `subnet.default` | — | `false` | the subnet's `default` create setting |
| `vpc.{default,preset}` | — | `false`/`false` | the VPC's create settings; `preset` only works where the location has no VPC yet |
| `securityGroup.{default,preset}` | — | `false`/`false` | the security group's create settings; `preset` can't be changed afterwards |
| `vpcId` | — | `REPLACE_WITH_VPC_ID` | id of the VPC this environment creates, needed by the subnet and the security group; set it on a second pass, without dashes |
| `tags` | — | `[]` | tags applied to every resource |

> **Updating an environment that never set `name`:** until 0.8.0 the default was `demo`. Set
> `name: demo` to keep the environment as it is. Without it nothing changes on Aruba: Helm
> refuses the update, and in Krateo the environment reports `Ready=False` until you set the name.
>
> **Updating to 0.10.0:** a `projectId` that is unset or has dashes, and a `subnet.cidr` that is no
> private range, are now refused. Aruba's own rules exclude both; only for a `Basic` subnet does it
> ignore the `cidr`. Nothing changes on Aruba; correct the value and the update goes on. For a
> `Basic` subnet the right `cidr` is the range Aruba chose.
>
> **Don't change `name` afterwards.** A new name creates a second environment. With Helm the
> old one is not removed cleanly: its resources stay on Aruba and hang in deletion here, because
> Helm deletes their Configurations at the same time. [How to finish such a deletion](#removing-an-environment).

> Cross-resource references are a known gap: the VPC's id exists only after the VPC is
> created, so `vpcId` is filled in by hand and the chart applied again; see
> [Lifecycle beyond CRUD](lifecycle-beyond-crud.md).

### Removing an environment {#removing-an-environment}

**Installed through Krateo:** delete the environment there. Nothing else is needed.

**Installed with Helm:** delete the three resources first and run `helm uninstall` last.
`helm uninstall` alone deletes the Configurations together with the resources. The controllers
then have no access to Aruba any more: the network stays there, and the resources hang in
deletion here.

```sh
NAME=team-a-dev     # the value `name`
NAMESPACE=default   # the value `namespace`
RELEASE=team-a-dev  # the Helm release, see `helm list -A`; add -n if it is in another namespace

kubectl delete -n "$NAMESPACE" "subnet.arubacloud.ogen.krateo.io/$NAME-subnet" "securitygroup.arubacloud.ogen.krateo.io/$NAME-sg"
kubectl delete -n "$NAMESPACE" "vpc.arubacloud.ogen.krateo.io/$NAME-vpc"
helm uninstall "$RELEASE"
```

Each `kubectl delete` returns only when the resource is gone on Aruba too. If one doesn't
return, don't go on: `kubectl describe` on that resource shows the reason.

**Already uninstalled, and the resources hang in deletion:** put the Configurations back, with
the values and the chart version of the installation. The deletion then finishes by itself.

```sh
VERSION=0.9.2       # the chart version of the installation; NAME, NAMESPACE and RELEASE as above

helm template "$RELEASE" oci://ghcr.io/krateo-blueprints/charts/aruba-network-environment \
  --version "$VERSION" -f values.yaml --show-only templates/configurations.yaml > configurations.yaml
kubectl apply -n "$NAMESPACE" -f configurations.yaml
kubectl wait -n "$NAMESPACE" --for=delete --timeout=15m "vpc.arubacloud.ogen.krateo.io/$NAME-vpc" \
  "subnet.arubacloud.ogen.krateo.io/$NAME-subnet" "securitygroup.arubacloud.ogen.krateo.io/$NAME-sg"
kubectl delete -n "$NAMESPACE" -f configurations.yaml
```
