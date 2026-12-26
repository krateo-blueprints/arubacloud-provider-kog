---
type: Runbook
title: Troubleshooting
description: Symptoms, causes and fixes observed on live clusters.
tags: [aruba, kog]
timestamp: 2026-08-31T00:00:00Z
---

# Troubleshooting

## RestDefinition never becomes `Ready`

```sh
kubectl get restdefinitions.ogen.krateo.io -A | awk 'NR==1 || /arubacloud/'
kubectl describe restdefinition <name> -n krateo-system
kubectl logs deploy/oasgen-provider -n krateo-system
```

Common causes:

- **Wrong provider image or version.** These RestDefinitions need
  oasgen-provider **≥ 1.16.0**. Check the deployment image is
  `ghcr.io/krateo-platformops/oasgen-provider` at that version or newer; older
  lineages reject or mis-handle these definitions. Below **0.35.0** the failure is
  total and unhelpfully silent: libopenapi cannot parse these OAS documents, so
  *no* RestDefinition reaches Ready and nothing in the message names the parser.
  Two other registries will hand you something far older — `charts.krateo.io`, and
  the unhyphenated `krateoplatformops` org, which still resolves but is abandoned.
- **ConfigMap missing or in the wrong namespace.** `oasPath` is
  `configmap://krateo-system/arubacloud-<provider>-openapi/<published-filename>.json`; apply
  `configmaps/` into the **same namespace** oasgen-provider reads
  (`krateo-system` here).
- **No `authentication` block in the generated `<Kind>Configuration`.** On the 7
  providers whose spec declares an `apiKey` scheme this means oasgen is older than
  **0.19.0** — earlier versions skipped that scheme silently. Upgrade the provider
  (the pin is 1.24.0). See [authentication](authentication.md).

## A resource CR gets `401 Unauthorized`

- The token Secret is missing/expired, or `configurationRef` points at the wrong
  `<Kind>Configuration`. See [authentication](authentication.md).
- Aruba tokens are short-lived (~1h). Update `stringData.token` in the Secret.
- Ensure the Secret holds the **raw** token — no `Bearer ` prefix, no quotes. The
  framing is applied by the Configuration, not stored in the Secret.
- **On an `apiKey` provider, check `valuePrefix`.** network/container/security/
  storage/baremetal/project/metering need
  `authentication.apiKey.valuePrefix: 'Bearer '` — *with the trailing space*.
  Empty sends the bare token; missing the space sends `Bearerxyz`. Both 401
  exactly like a wrong credential. See [authentication](authentication.md).

## A resource is repeatedly re-created (findby never matches)

The reconciler decides existence via `findby` + identifiers. If it keeps creating
duplicates:

- **IDs must have no dashes.** The Aruba web UI shows resource IDs with dashes,
  but the API expects them **without**. Use the dash-free id form in
  `projectId`/`vpcId`/… (carried over from the original blueprint's known issue).
- **List envelope.** Aruba list responses wrap items in `{total, values:[…]}`;
  the controller must read `.values`. If a custom resource's findby never matches,
  confirm the response shape (evolution report §B3).
- **Identifier mismatch.** For metadata-wrapped resources the identifier is
  `metadata.name`; make sure `spec.metadata.name` is set (not a top-level `name`).

## The resource updates on every reconcile (false drift)

- **`readOnly` fields leaked into spec.** oasgen ignores `readOnly`, so
  server-managed fields (timestamps, counters) are writable and can be compared as
  drift. Move them out of your spec, or set `compareScope: identifiersAndStatus` on
  the RestDefinition to compare only identifiers + status.
- **`number`/`double` coercion.** Monetary/float fields are coerced to integer
  (evolution report §A4); avoid putting them in the desired spec.
- **Nullability.** oasgen ignores `nullable`, so a field the API returns as
  `null` is declared non-nullable in the CRD (§A1).

## Editing a RestDefinition fails with an immutability error

Three fields are immutable, two are append-only, and the rest are mutable — measured on
the served CRD at the 0.84.0 pin:

| field | rule in the served CRD | effect |
|---|---|---|
| `spec.resourceGroup` | `self == oldSelf` | **immutable** |
| `spec.resource.kind` | `self == oldSelf` | **immutable** |
| `spec.resource.identifiers` | `self == oldSelf` | **immutable** |
| `spec.resource.additionalStatusFields` | `size(self) >= size(oldSelf) && oldSelf.all(i, v, self[i] == v)` | **append-only** — adding entries at the end is allowed |
| `spec.resource.includedSpecFields` | same append-only rule | **append-only** |
| `spec.resource.excludedSpecFields` | none | mutable (since 0.72.0, oasgen#666) |
| `spec.resource.configurationFields` | none | mutable (since 0.84.0, oasgen#837) |
| `spec.oasPath`, `compareScope`, `verbsDescription` | none | mutable |

Only a change to one of the three **immutable** fields needs the RestDefinition deleted
and recreated (which recreates the generated CRD). See
[adding-a-resource](adding-a-resource.md#immutability).

## Delegated (`*ApiRef`) actions fail with "no snowplow client is configured"

RDC only enables RESTAction delegation when its `-snowplow-url` flag /
`URL_SNOWPLOW` env is set (empty = disabled), plus `URL_AUTHN` for authenticated
calls — and the chart's generated RDC deployment sets **neither**. Add them to
the RDC deployment's environment. Verified against RDC `main.go` and the chart's
`rdc/` assets ([adversarial review](adversarial-review.md) finding #3).

## A delegated delete hangs forever (finalizer never released)

**First check the RDC version — this is almost always version skew.** These
manifests require **RDC >= 0.18.0**, which forwards the CR spec on every
`*ApiRef` direction. On an older RDC, delete invocations receive no spec, so the
RESTAction's `.spec.projectId` is null, every guard skips, snowplow reports
success, RDC's existence check finds the resource still alive, and the finalizer
is never released. Nothing in the logs points at the version.

```sh
kubectl get deploy -n krateo-system -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.template.spec.containers[0].image}{"\n"}{end}' | grep rest-dynamic-controller
```

If it is below 1.24.0, upgrade the provider chart to **1.24.0** — the RDC tag is
derived from the chart's `appVersion`, so on the monorepo charts the pair does not drift
**unless `rdc.image.tag` has been set explicitly, which overrides the derivation**. This
paragraph previously said there was "nothing to override", which was wrong: if a
controller is running an unexpected RDC tag, an explicit `rdc.image.tag` in the values is
the first thing to check
— see [prerequisites](../README.md#prerequisites). Otherwise, check the
RESTAction's jq against the contract in
[lifecycle-beyond-crud](lifecycle-beyond-crud.md#runtime-contracts-verified-against-rdc-source).

Checking the jq is necessary but not sufficient, and a `200` does not prove the delegation worked: do not trust it here, and assert on the resource itself (does it exist, does it have the expected state). A write stage whose path jq fails is skipped with no stage outcome and the call still answers `200`, so a failing jq is indistinguishable from success at the HTTP layer. This is [snowplow#1001](https://github.com/krateo-platformops/snowplow/issues/1001), **open** as of 2026-11-28; on 2026-11-03 it was widened from writes to cover reads as well.

## A resource stays at `CreateOutcomeUnknown` or `CreateOutcomeUnresolved`

The controller sent a create and never learned the result: the connection broke, Aruba answered with a server
error, or the controller was stopped in between. The CR carries the annotation `krateo.io/external-create-pending`,
and after 15 minutes the reason changes from `CreateOutcomeUnknown` to `CreateOutcomeUnresolved`.

**It waits on purpose.** The create may have worked, and a second one could make a second resource that costs money.
The controller keeps looking the resource up by name at every resync (3 minutes), but "not in the list" is no
proof that it does not exist, so it never sends the create again by itself. Upstream:
[oasgen-provider#901](https://github.com/krateo-platformops/oasgen-provider/issues/901).

**Look for the resource at Aruba, by its name and in the right project, then:**

| at Aruba | what to do |
|---|---|
| it exists | nothing. The next lookup finds it, and the CR becomes `Ready` without a second create |
| it does not exist | remove the annotation. The controller then sends one create |
| you cannot tell | wait, or ask Aruba support. Do not remove the annotation |

```sh
kubectl annotate <kind> <name> -n <namespace> krateo.io/external-create-pending-
```

Both ways were tested at 1.17.0 with a stub in place of Aruba (#255). A resource that is only created **before
its controller may read the token Secret** is a different case: it shows `ObserveFailed`, sends nothing, and goes on by
itself once the Role exists.

**We do not use oasgen's `absenceIsAuthoritative`,** which ends the wait after a set time. It requires that the fields a
resource is looked up by can never change at the vendor. Ours are looked up by name, and Aruba's update accepts a new
name on 28 of the 36 kinds: a renamed resource would look absent and be created again.

## A resource stays in `Deleting` because Aruba never finishes the delete

Aruba can accept a `DELETE`, move the resource to state `Deleting`, and never finish. The API keeps
answering 200 for it, so the controller keeps the finalizer and tries again. That is correct: the
resource still exists. We have measured it on `BackupPolicyAssignment`, and on a `BackupPolicy` that
such an assignment refers to; the longest was 56 days
([aruba-api-blockers](aruba-api-blockers.md), raised as [#34](https://github.com/Arubacloud/api/issues/34)).

**1. Do not trust the message in the condition.** It can be days old: a repeated identical error does not
move `lastTransitionTime`, and a controller scaled to 0 updates nothing. One condition we read was about 10
days old and named a problem that was gone. Look at its age, and check that the controller runs:

```sh
kubectl get <kind> <name> -n <namespace> -o jsonpath='{range .status.conditions[*]}{.type}{"\t"}{.reason}{"\t"}{.lastTransitionTime}{"\n"}{end}'
kubectl get deploy -A | grep <kind-in-lower-case>
```

**2. Ask the API.** Send a `GET` for the resource by its id. The path is the `get` path in
`restdefinitions/`, the id is in the CR's `status`:

| answer | meaning | what to do |
|---|---|---|
| 404 | the resource is gone | nothing: the controller removes the finalizer at its next pass |
| 200, state `Deleting`, for minutes | an ordinary slow delete | wait |
| 200, state `Deleting`, for hours or days | stuck at Aruba | step 3 |
| 401 | the token has expired, which says nothing about the resource | refresh the token and ask again |

**3. Report the id to Aruba support, and leave the CR where it is.** Nothing in the cluster can finish the
delete. The CR costs nothing, holds the id, and goes away by itself once the API answers 404.

**4. Only if the CR has to go first** (a namespace or a cluster that must be removed): write down the kind and
the id, then remove the finalizer by hand. From then on nothing in Kubernetes knows about the resource. **Never do
this while the resource can still cost money**, a `Kaas` or a `CloudServer` for example: get a 404 first.

```sh
kubectl patch <kind> <name> -n <namespace> --type=merge -p '{"metadata":{"finalizers":null}}'
```

**Until Aruba has removed it:**

- Give a new resource of this kind another name. The controller looks a resource up by name, so with the old
  name it adopts the one in `Deleting` and reports it `Ready` (measured).
- A volume with a stuck `BackupPolicyAssignment` refuses a new one: `There is already a backup policy assigned
  to the resource`. The volume itself shows nothing. Use another volume; the old one can still be deleted.

## Async polling never completes (or the RestDefinition is rejected)

- **Rejected at admission** with a poll-path message: oasgen >= 0.18.0 validates
  that `async.poll.path` is an exact key of the OAS **and** contains the
  `{handleParam}` token. Fix the path or declare the right `handleParam`.
- **Accepted but never polls**: the deployed RDC is older than 0.18.0, so
  `handleParam` is ignored and the handle binds to `operationId` — which the
  Aruba monitor path (`…/monitor/{id}`) does not contain. Same version check as
  above.

## CloudServer never converges

- Apply the RESTActions and the Endpoint Secret they call Aruba through:
  `kubectl apply -f restactions/compute/ -f eso/endpoint-externalsecret.yaml`.
- A delete that never finishes: `kubectl -n krateo-system get externalsecret arubacloud-endpoint`
  must be Ready. A token pasted into that Secret by hand expires after about an hour, and
  Aruba then answers the delete with 401.
- The RESTActions assume the CR spec is reachable under `.spec` in the Snowplow
  context and that Aruba's action payloads match; both need validation on a live
  cluster (see [lifecycle-beyond-crud](lifecycle-beyond-crud.md#caveats)). Enable
  `krateo.io/verbose: "true"` on the RESTAction to inspect each step.
- Desired power state is assumed "on"; there is no `spec.powerState` field
  (evolution report §C1).

## Validate everything locally

```sh
python3 scripts/validate.py      # RD paths vs OAS, oasPath resolution, YAML, helm lint/template
```

If `helm` is missing, chart checks are skipped with a warning; install it with
`go install helm.sh/helm/v3/cmd/helm@latest`.
