---
type: Decision
title: oasgen-provider evolution
description: Generation gaps found against the unmodified specs, and which were fixed upstream.
tags: [aruba, kog]
timestamp: 2026-09-05T00:00:00Z
---

# Aruba Cloud KOG — issues that require an oasgen-provider evolution

This document enumerates every issue found while generating RestDefinitions for
**all** Aruba Cloud APIs directly from the official OpenAPI specifications
(`https://arubacloud.github.io/api/openapi/<provider>.json`, vendored under
`openapi/`, byte-for-byte unmodified) with
[`oasgen-provider`](https://github.com/krateo-platformops/oasgen-provider) and
**no wrapper/proxy web service**.

It is written to be actionable: each issue states what the API does, why the
current oasgen-provider cannot handle it natively, and the concrete provider
evolution that would close the gap.

**This repository applies no workarounds to the specifications themselves.** They
are vendored byte-for-byte as Aruba publishes them (see
[OAS policy](oas-patches.md)); every gap below is therefore either harmless in
practice, handled inside the RestDefinition, or a live limitation tracked
upstream.

Scope analysed: 11 specs, ~108 operations, **34 manageable resources** across the
`network`, `compute`, `container`, `database`, `storage`, `security`, `schedule`,
`baremetal`, `project` and `metering` providers.

> Legend — **Status**: 🟥 blocks generation without patching · 🟧 works only via a
> RestDefinition workaround · 🟩 solved by the fork, documented for completeness.

---

## 0. Summary table

> **Pin status (2026-11-14, later): 0.67.0.** Moved from 0.65.0, skipping 0.66.0. This is the
> release where `LoadBalancer` and `AiKey` finally report honestly **without** the cost 0.66.0
> charged: both settle at `Ready=False` / `Synced=False` carrying `NoCreateVerbDeclared`, carry
> both `external-create-pending` and `external-create-not-requested` at the same timestamp, and
> transition **three minutes apart** — the resync — where 0.66.0 churned an annotation ~5 times a
> second. Same instrument, same window: **18 watch deliveries against 0.66.0's 2839**. Shape 36
> rendered / 0 failures / 0 stamped with the control at 1, blast radius 2 of 36 unchanged;
> prediction A 0 of 36 with detector controls at 36/36 and the corpus control at 36; auth shape
> 36 / 0; the adoption chain adopted, converged, corrected injected drift and verified its delete
> with a 404, residue 0; transport census 19 / 18 / 0 / 1, **identical across 0.61.0, 0.64.0,
> 0.65.0 and 0.67.0**. One clause was predicted and not measured: `ExternalCreateIncomplete`
> reading false is inferred from the loop's absence, because a Go predicate is not readable from
> a CR. See the 0.67.0 appendix.
>
> > **0.66.0 is SKIPPED (2026-11-14), measured.** It is the release that finally makes
> `LoadBalancer` and `AiKey` report honestly — `Ready=False` AND `Synced=False`, both carrying
> `NoCreateVerbDeclared`, with no phantom `CreatedExternalResource` and no false
> `external-create-succeeded`. It also introduces a **write loop** on exactly those two kinds:
> `krateo.io/external-create-pending` is set and cleared about **five times a second, per object,
> indefinitely**, while the CR's conditions stay correct the whole time — so nothing in the
> resource shows it. Measured on released images: 2839 and 3918 watch deliveries in eleven
> minutes, ~50/50 annotation present/absent, against a 3-minute resync; and the controller's own
> log shows the passes are **Create**-typed (`event=create` 5, `observe` 0), one per write pair.
> The trigger is an `OnDelete` watch registered on that annotation, so clearing it fires another
> Create — see the 0.66.0 appendix and oasgen#674. Ours are the only known no-create-verb kinds,
> so nobody else will hit this. oasgen fixes it forward in 0.67.0.
>
> **Pin status (2026-11-14): 0.65.0.** Moved from 0.64.0 after three axes on the shipped tag.
> Nothing in the release required the move — #645, #646, #649, #644 and two indirect otel bumps —
> so this is a routine currency move rather than a fix we needed, and it is recorded as such.
> **Shape:** 36 rendered / 0 failures / 0 stamped `default: {}` with the control at 1.
> **Reconcile** on released images with all 36 definitions applied: auth shape 36 / 0, the free
> adoption chain green (adopted, converged, drift corrected, delete verified 404, residue 0), and
> a transport census of 19 / 18 / 0 / 1 **identical to 0.61.0 and 0.64.0** on the same chain.
> **Upgrade**, which no earlier pin move measured: the served-version set after an in-place
> 0.64.0 → 0.65.0 upgrade is a superset of the set before it, 0 kinds lost a version, and all 36
> CRD JSONs were byte-identical. See the 0.65.0 appendix for what that run does *not* establish.
>
> Previously (2026-11-13, later): 0.64.0. Moved from 0.63.1 because 0.64.0 stops two of
> our own kinds reporting a create that cannot happen: `LoadBalancer` and `AiKey` declare no
> create verb, and before 0.64.0 the runtime recorded a Normal `CreatedExternalResource`
> event — *"Successfully requested creation of external resource"* — once per poll, forever,
> for a resource that does not exist and never will. Measured here on shipped 0.64.0: both
> now report `Ready=False` / `Synced=False` with the cause in the message, and the vendor
> collections stayed at 0, which the absent create verb requires. See the 0.64.0 appendix.
>
> Previously (2026-11-13): 0.63.1, moved from 0.61.0 because 0.63.1 is the only tag
> outside the schema-latch span: on the Create path every tag from **0.45.0 through 0.63.0**
> advanced `status.oasHash` without rendering, so the CRD keeps its old schema indefinitely
> while the RestDefinition reports Ready, and choosing an earlier pin does not reduce
> exposure. `scripts/latch_check.py` found **34 of 34 hashes agreeing** on the long-lived
> cluster, so we had no latch to clear. 0.63.0's breaking `not` enforcement is a measured
> no-op here (zero `not` nodes in all 13 documents; the release notes cite that census), and
> the plumbing jump v1.33.0 → v1.60.0 does not reintroduce the 0.53.0 stamping hazard.
> `VIEW_NARROWING_FINDBY_QUERY` is still kept — see the 0.54.1 → 0.61.0 appendix for why that
> is a separate change.
>
> Previously (2026-11-12): 0.61.0, moved from 0.54.1 deliberately without waiting for
> oasgen#512, which Diego parked: waiting no longer bought one clean pin move, it only grew
> the gap. `VIEW_NARROWING_FINDBY_QUERY` is **kept** in this move and comes out later as its
> own change, so a failure afterwards has one candidate cause rather than two.
>
> Still true and still the reason the floor is where it is: 0.53.0 and 0.54.0 are both skipped
> and both measured — 0.53.0 stamps `default: {}` on 240 optional object paths; 0.54.0 fixes
> that and then cannot reconcile at all, because its auth-secret RBAC collector missed
> `apiKey.tokenRef`, which is 25 of our 36 kinds. See the appendices.


| # | Issue | Status | Resources affected | Evolution needed |
|---|-------|--------|--------------------|------------------|
| A1 | `nullable: true` ignored | 🟩 | all (~4119 keys) | **Shipped** in oasgen 0.52.0 ([#424](https://github.com/krateo-platformops/oasgen-provider/pull/424)) — `nullable` and `minProperties` reach the CRD; measured present at 0.52.0 and absent at 0.41.0. The strip this once forced was a no-op and has been removed |
| A2 | `additionalProperties: {schema}` unsupported | 🟩 | container, metering, compute, storage, audit (42) | **Shipped** in oasgen 0.18.0 — typed maps reach the CRD ([#45](https://github.com/krateo-platformops/oasgen-provider/issues/45)) |
| A3 | `readOnly` / `writeOnly` ignored | 🟧 | metering, network, container, compute, storage (25) | Honour `readOnly` → status-only; `writeOnly` → create-only. Keywords now preserved in the specs |
| A4 | `number` / `format: double` coerced to integer | 🟧 | all billing/`price` fields (18) | Native `number` (float) type in CRD generation |
| A5 | `format` only appended to description | 🟧 | all (int32/int64/date-time/uuid/uri) | Map `format` to CRD `format`/validation |
| A6 | numeric/length/pattern constraints dropped | 🟧 | scattered (`minLength`, …) | Emit CRD validation from OAS constraints |
| A7 | `apiKey` security schemes unsupported | 🟩 | 8 specs (24 of 34 resources) | **Shipped** in oasgen 0.19.0 + RDC 0.19.0 — `authentication.apiKey` with `header`/`valuePrefix`, and skipped schemes now surfaced ([#49](https://github.com/krateo-platformops/oasgen-provider/issues/49)) |
| B1 | `metadata`-wrapped name/id (nested identifier) | 🟩 | ~28 resources | Solved (nested identifiers + `requestFieldMapping`) — was the reason for the old subnet proxy |
| B2 | Different path-param name per verb | 🟩/🟧 | `database/Database`, `schedule/BackupPolicy` | Solved per-verb; a spec-level alias would be cleaner |
| B3 | `findby` list envelope (`{total, values[]}`) | 🟩 | all list endpoints | **Shipped** — `findby.itemsPath`, optional, with ≥2 arrays an error rather than a guess ([#110](https://github.com/krateo-platformops/oasgen-provider/issues/110)) |
| B4 | Secret-bearing spec fields (password, keys) | 🟧 | `database/DatabaseUser`, `compute/KeyPair`, `container/Registry` | `secretRef` resolver + OAS-declarable `*SecretRef` field |
| B5 | `findby` reads only the first page | 🟩 | `KeyPair` only (its list declares no `total`) | **Shipped** in 1.16.0 as `offsetLimit`, and declared on the other 35. Before that: implement the `offset` strategy already designed in `types.go`. Measured: Aruba's page is 50 and `limit` is honoured downward only, so `limit=2000` still returns 50. No `pagination` block can express this today, and the findby entry point returns early to `CallFindBySingle` before any paginator exists, so the 404 is unconditional after one page |
| C1 | Lifecycle expressed as POST action sub-endpoints | 🟥 | compute, container, database, project, baremetal | First-class "action verbs" or `createApiRef`/`updateApiRef` delegation |
| C2 | Async readiness | 🟩 | all create/update | Solved by `async` (requeue); wired on `Hpc`. Poll-path validation + `handleParam` **shipped** in 0.18.0 ([#46](https://github.com/krateo-platformops/oasgen-provider/issues/46)). Residual: open-string state enums |
| C6 | Delete-direction `*ApiRef` extras lack the spec | 🟩 | `compute/CloudServer` (any delegated delete) | **Shipped** in RDC 0.18.0 — spec forwarded on every direction ([rdc#41](https://github.com/krateo-platformops/rest-dynamic-controller/issues/41)) |
| C3 | Create requires multiple chained calls | 🟥 | `compute/CloudServer` | Multi-call composition (`createApiRef` / Snowplow) |
| C4 | Resource has no delete verb | 🟧 | `baremetal/Hpc` | Allow lifecycle without delete; skip finalizer teardown |
| C5 | Update only via sub-endpoint (no `PUT {id}`) | 🟧 | `compute/CloudServer` | `updateApiRef` delegation / action verbs |
| D1 | One OAS document per RestDefinition | 🟧 | `compute` (create in `_v1.1`) | Allow multiple OAS documents / overlays per RestDefinition |
| D2 | Immutable `identifiers`/`kind`/`resourceGroup` (`configurationFields` became mutable in 0.84.0, `excludedSpecFields` in 0.72.0) | 🟩 | operational | Documented; no change required |

---

## Category A — OAS constructs oasgen-provider cannot consume

These are constructs the toolchain does not consume natively. **None of them is
patched any more** — this repo ships Aruba's documents byte-for-byte unmodified
(see [OAS policy](oas-patches.md)), so each entry below is either harmless in
practice or a live limitation tracked upstream. §A7 is the one that currently
costs functionality.

### A1 — `nullable: true` (🟩 SHIPPED in oasgen 0.52.0 — [#424](https://github.com/krateo-platformops/oasgen-provider/pull/424))
The Aruba specs are OAS **3.0.1**, which expresses "may be null" with
`nullable: true`. Through 0.41.0 oasgen-provider did not read the keyword at all —
no `Nullable` field on its domain schema and zero references in
`internal/tools/oas2jsonschema/` — so it was silently dropped during conversion and
the generated CRD declared the field non-nullable.

**0.52.0 carries it through**, and this is the reason the pin moved. Measured on this
repo's own `openapi/network-provider.json`, rendering the committed `Vpc`
RestDefinition at each tag:

| | `spec.properties` in the generated CRD |
|---|---|
| 0.41.0 | `type: object` — no `nullable` |
| 0.52.0 | `type: object`, **`nullable: true`** |

`Schema.Nullable` now exists in `internal/tools/oas2jsonschema/types.go`, documented as
carrying "OAS 3.0's `nullable: true` and Swagger 2.0's `x-nullable` into the generated
CRD"; `grep -rl Nullable internal/tools/oas2jsonschema/` matches 0 files at 0.41.0.
`minProperties` arrives in the same PR. What this buys in practice: a `null` the API
returns, or that a user sends explicitly for an optional object, now survives the
apiserver instead of being pruned to "unspecified" and then defaulted.

**Correction (this repo used to overstate it).** An earlier revision graded this
🟥 "blocks" and had a patch script strip all ~4119 nodes. That was wrong on both
counts: the strip was a **no-op** (regenerating every RestDefinition without it
produces byte-identical output), and it could never have "tripped strict response
validation in the controller" because RDC does not validate response bodies at
all — `ValidateRequest` covers parameters/query/headers/cookies, and body
validation is commented out pending a stable libopenapi-validator. The strip has
been removed; the specs now carry `nullable` exactly as published.

**Evolution:** translate OAS 3.0 `nullable: true` into the OAS 3.1
`type: [<t>, "null"]` union during ingestion, so the CRD permits the nulls the
API actually returns. Real, but a fidelity gap rather than a blocker — and one
that only becomes user-visible if/when body validation is enabled.

### A2 — `additionalProperties` as an object (🟩 SHIPPED in oasgen 0.18.0)
> **Resolved.** oasgen 0.18.0 carries the object form through to crdgen as a
> typed map: the adapter recurses the value schema through the same
> guard/visited/depth machinery as `items`, and the serializer emits it. The
> workaround below (coercing to `additionalProperties: true`) has been **removed**.
>
> **Scope correction (measured on a live cluster).** The fix is real and correct,
> but for *this* API surface it changes nothing observable: all 42 of Aruba's typed
> maps live in **response/catalog DTOs**, and zero appear in any create request
> body — so none reaches a generated CRD spec (verified: 0 `additionalProperties`
> across all 68 generated CRDs). The value of the fix here is latent — it applies
> the moment a map appears in a request body. An earlier revision of this document
> claimed the maps "keep their value type in the generated CRDs"; that was
> overstated. Requires oasgen >= 0.18.0.
> ([oasgen-provider#45](https://github.com/krateo-platformops/oasgen-provider/issues/45))

Historical context — only the boolean form used to be supported. The Aruba APIs
use typed free-form maps for genuinely useful, resource-facing fields, not just
catalog noise:

- `metadata.annotations` / `metadata.labels` on `container/Kaas`,
  `container/KaasBackup`, `container/Registry`, `storage/*`.
- `AlertModel.labels` / `AlertModel.annotations`, `AlertAction.parameters` on
  `metering/AlertRule`.
- `CloudServerNetworkInterfaceDto.properties` on `compute/CloudServer`.

The repo used to coerce these to `additionalProperties: true`, which
**lost the value type** (they became untyped maps in the CRD). Annotations and
labels are first-class Kubernetes concepts, so degrading them to untyped was a
real ergonomic loss — which is why this was the first gap filed and fixed.

### A3 — `readOnly` / `writeOnly` (🟧 ignored, 25 occurrences)
Ignored by oasgen (zero references in `oas2jsonschema`), so these land in the CRD
spec as writable. This repo used to strip them too; that was likewise a **no-op**
and has been removed — the keywords are now preserved in the shipped specs, ready
for the day oasgen honours them. Concrete server-managed fields that should be
**status-only** but currently land in the spec as writable:

- `metering/AlertRule`: `lastReception`, `lastActivation`, `lastEdit`.
- `network`: `VpcTypologyExtraInfo.maxVpc{Sg,Subnet,VpnTunnel}Count`.
- `container`: kubernetes version display fields; `compute/storage`:
  `TemplateDto.sshEnabled`.

Leaving them writable invites spurious drift and confusing specs.

**Evolution:** map `readOnly: true` to a status/output-only field and
`writeOnly: true` to a create-only field excluded from Observe/diff.

### A4 — `number` / `format: double` (🟧 precision loss, 18 occurrences)
oasgen-provider converts `number` to `integer`. Every affected field is a
monetary amount (`AddonDto.price`, `EcommerceDto…totalPrice`,
`Kaas…nodePools[].instance.price`). Coercing `12.99` to an integer is data
corruption. These are read-only billing fields today, but the type gap is real.

**Evolution:** first-class floating-point (`number`) support in CRD generation
and in the controller's response handling.

### A5 — `format` not honoured (🟧)
`format` is only appended to the field description. Pervasive here:
`int32`/`int64` (numeric width), `date-time` (timestamps on every resource),
`uuid` (ids), `uri` (self/links). No CRD-level validation is produced.

**Evolution:** translate common formats to CRD `format` and/or validation.

### A6 — constraint keywords dropped (🟧)
`minLength`, `maxLength`, `minimum`, `maximum`, `pattern`, `min/maxItems` are
ignored, so CRDs accept values the API will reject (round-trip 400s that could
be caught at admission).

**Evolution:** emit CRD `x-kubernetes-validations` / OpenAPI validation from OAS
constraints.

### A7 — `apiKey` security schemes (🟩 SHIPPED in oasgen 0.19.0 + RDC 0.19.0)
> **Resolved.** oasgen 0.19.0 generates an `authentication.apiKey` block
> (`tokenRef` + `header` + optional `valuePrefix`), defaulting `header` from the
> scheme's declared name when the document has exactly one apiKey scheme; RDC
> 0.19.0 sends `Header.Set(header, valuePrefix+token)`. A scheme it still cannot
> support is no longer skipped in silence. **All 34 resources can now authenticate
> against Aruba's unmodified specs.**
>
> One Aruba-specific detail: the generated Configurations must set
> `valuePrefix: 'Bearer '` (trailing space included) because Aruba declares
> `apiKey` but expects bearer framing — oasgen rightly does not default a prefix.
> The generated samples derive this from each document's own scheme; see
> [authentication](authentication.md).
> ([oasgen-provider#49](https://github.com/krateo-platformops/oasgen-provider/issues/49))

Historical context follows.
Eight of eleven specs declare the token as
`type: apiKey, in: header, name: Authorization`. oasgen wires only `http`
(`bearer`/`basic`) schemes: `createSchemaForSecurityScheme` returns an error for
anything else and `buildAuthMethodsSchemaMap` swallows it with a bare `continue`.
The generated `<Kind>Configuration` therefore has **no `authentication` block at
all** — there is no field through which to supply a credential, and nothing warns.

| Aruba spec | Scheme | Status |
|---|---|---|
| compute, database, schedule | `http` / `bearer` | ✅ authenticates |
| network, container, security, storage, baremetal, project, metering | `apiKey` in header | ❌ **24 of 34 resources cannot authenticate** |

This repo previously rewrote the scheme to `{type: http, scheme: bearer}`. That
patch is **gone**: the specs are now shipped unmodified
([OAS policy](oas-patches.md)), so the gap is visible instead of papered over.

**Evolution:** support `apiKey`-in-header (sending the header the document
declares), and — independently — never skip a security scheme silently; a
document whose only scheme is unsupported should raise a warning or condition
rather than yield a Configuration with no way to authenticate.

> Filed upstream: [oasgen-provider#49](https://github.com/krateo-platformops/oasgen-provider/issues/49).

---

## Category B — resource-shape gaps

### B1 — `metadata`-wrapped name & id / nested identifiers (🟩 solved — this is why the proxy existed)
Almost every Aruba resource nests its human name and server id inside a
`metadata` object: the **create** body is `{metadata:{name,location,tags}, properties:{…}}`
and the **read** body returns the id at `metadata.id`. The original blueprint
shipped a Go **`subnet-plugin`** whose *entire purpose* was to flatten this
`metadata` object, because "nested fields used as identifiers are not fully
supported" (quoted from the old plugin README).

oasgen-provider removes that need. Every metadata-wrapped resource in this
repo uses, with **no proxy**:

```yaml
identifiers: [metadata.name]
additionalStatusFields: [metadata.id]
excludedSpecFields: [id]
verbsDescription:
  - {action: get,    method: GET,    path: .../{id}, requestFieldMapping: [{inPath: id, inCustomResource: status.metadata.id}]}
  - {action: update, method: PUT,    path: .../{id}, requestFieldMapping: [{inPath: id, inCustomResource: status.metadata.id}]}
  - {action: delete, method: DELETE, path: .../{id}, requestFieldMapping: [{inPath: id, inCustomResource: status.metadata.id}]}
```

This is the fork's own canonical Subnet example, applied uniformly to all ~28
metadata-wrapped resources — **the single biggest proxy elimination.**

*Residual ergonomic note:* the pattern is verbose (repeated `requestFieldMapping`
on three verbs for every resource). A per-resource default such as
`idParamSource: status.metadata.id` would remove ~90 lines of boilerplate across
this repo. Nice-to-have, not a blocker.

### B2 — different path-parameter name per verb (🟩 handled, brittle)
The source OAS is internally inconsistent for two resources:
`database/Database` uses `{databaseName}` on GET but `{name}` on DELETE;
`schedule/BackupPolicy` uses `{id}` on GET but `{backupPolicyId}` on PUT/DELETE.
The generator maps each verb's own path parameter individually, so it works, but
only because `requestFieldMapping` is per-verb. Authors hitting this by hand will
be surprised.

**Evolution:** none strictly required; a spec-level path-parameter alias would be
cleaner than relying on the author to notice the mismatch.

### B3 — `findby` list envelope (🟩 shipped in #110)
Every Aruba list endpoint returns `{total, self, prev, next, first, last, values:[…]}`
— the resources are under `values`, not at the top level.

**This section asked for a feature that already existed, and said so for longer than
it was true.** The ask below was filed as open and is now closed: `findby.itemsPath`
shipped in [#110](https://github.com/krateo-platformops/oasgen-provider/issues/110),
and it is present in the version this repo pins. Verified by reading the released
source at **0.41.0** — the pin when that check was made — and re-read at the current
pin **0.52.0**, where `getter.go:63` is unchanged. Not on main and not on report:
`ItemsPath string \`json:"itemsPath,omitempty"\`` at
`go/rest-dynamic-controller/internal/tools/definitiongetter/getter.go:63`, consumed by
`ExtractItemsFromResponse(body, itemsPath)` in
`go/rest-dynamic-controller/internal/tools/client/restclient.go`, whose branches are:

| response shape | result |
|---|---|
| bare JSON array | itself |
| `itemsPath` declared | that property — **authoritative**: resolving to a non-array, or being absent, is an error, not a reason to look elsewhere |
| exactly one array property | that one, unambiguously |
| two or more array properties | an error naming them in sorted order; never a guess |
| no array property | the object itself, as a list of one |

**Why this repo still declares no `itemsPath` anywhere.** All 68 list envelopes in
these specs carry exactly one array, so the single-array branch resolves `values`
with nothing declared — including the two variants that are not the common shape
(`metering.json` `StandardAlertResponse`/`StandardAlertReceivedResponse` add a
`metadata` key; `auditing.json` `AuditResponseFilter` has no `first`/`last`/`prev`).
The inference never looks at key *names*, only at how many properties are arrays, so
all three shapes resolve for the same reason.

**What was withdrawn, and what held.** The claim that there is "no field to declare
the items' location" is withdrawn — there is. The diagnosis underneath it held and was
the thing actually fixed: the old code ranged the map and took the first list, and Go
randomises map iteration order, so an envelope with two arrays searched a different
one on different reconciles. Losing that toss means `findby` reports not-found, which
the reconciler acts on by **creating a duplicate** — a coin flip, not a stable wrong
answer. #110 replaced it with the table above and sorts the names before building the
error, so the diagnostic is stable too.

### B4 — secret-bearing spec fields (🟧)
Some create bodies carry credentials that should come from a Kubernetes Secret,
not sit in plaintext in the CR spec:
`database/DatabaseUser.password`, `compute/KeyPair` (public/returned private
key), `container/Registry` admin password.

The fork ships a `secretRef` **resolver** (`fieldMapping[].resolver`) that
substitutes a Secret value into a request field — but its
`nameFromCustomResource`/`keyFromCustomResource` JSONPaths must point at CR spec
fields, and those fields do not exist in an OAS-derived schema. So today the
password remains a plaintext spec string (left as-is by the generator).

**Evolution:** a supported way to (a) declare a synthetic `*SecretRef` object
field in the generated CRD and (b) exclude the plaintext field, so `secretRef`
can source it. Without both halves, `secretRef` cannot be wired from a pure OAS.

---

### B5 — `findby` reads only the first page, and Aruba caps the page at 50 (🟩)

> **Resolved for 35 of 36 kinds at 1.17.0.** The definitions declare `offsetLimit` paging, which
> walks by `offset` and stops at the list's `total`. `KeyPair` is left out because Aruba's document
> declares no `total` on its list. Measured against a stub: see [the pin plan](oasgen-pin-plan.md).
> The rest of this section describes the versions before that.

> **Measured 2026-11-13, first contact, released 0.62.0:** a truncated findby **does**
> infer absence (`AbsenceInferredFromUnmatchedListing`, twice, "2 times for the same spec
> generation") and **does** drive a create attempt — and Aruba refuses it with **400**
> because the resource already exists. So here B5 is a **convergence failure**, not a
> duplicate-resource bug: the CR never becomes Ready and the create endpoint is hit once
> per reconcile forever. On a vendor that permits duplicate names it would be the
> duplicate instead. Control: the same CR against an on-page resource adopted cleanly
> with 0 absence events. See `tests/experimental/findby-pagination/`.
>
> Also measured: the hazard is **first-contact only**. All 36 kinds declare a `get` verb,
> so once `status.metadata.id` exists observe uses `get` and never asks the collection
> again (600s with a blinded findby on an addressable Vpc: no event, no error,
> `Ready=Available`). Adoption is the window.

Every one of our 36 RestDefinitions declares **no** `pagination` block, because
there is nothing it could declare. That is not an omission; it is the only
option the two sides leave.

**Measured against the live API** on a 1175-item collection
(`Aruba.Audit/events`, 2026-11-06):

| request | HTTP | `total` | `len(values)` | `next` set |
|---|---|---|---|---|
| *(no params)* | 200 | 1175 | **50** | yes |
| `limit=1` | 200 | 1175 | 1 | yes |
| `limit=10` | 200 | 1175 | 10 | yes |
| `limit=50` | 200 | 1175 | 50 | yes |
| `limit=100` | 200 | 1175 | **50** | yes |
| `limit=500` | 200 | 1175 | **50** | yes |
| `limit=2000` | 200 | 1175 | **50** | yes |

*Added 2026-12-22:* the same list held 46 items by then. Reads at an `offset`, with and without
`limit`, returned exactly the items from that offset on (`paging_probe.py --walk`).

So the default page is 50, `limit` is honoured **downward only**, and a larger
`limit` is silently ignored. There is no request that returns item 51 — you
cannot opt out of paging by asking for one big page.

The absences above are measured, not assumed: collections holding fewer than 50
objects report `total == len(values)`, so the probe demonstrably reports
agreement when it exists. Every other collection in the test account holds
**≤ 6** objects, which is exactly why no live run has ever shown this.

**Why no `pagination` block fits.** RDC implements two strategies,
`continuationToken` and `pageNumber`
(`go/rest-dynamic-controller/internal/tools/pagination/`). Aruba pages by
`offset`/`limit`:

* `continuationToken` re-sends a response value verbatim as a token. Aruba's
  signal is `next`/`first`/`last` as whole URLs, not a token.
* `pageNumber` advances by **one** (`page_number.go`, `p.page++`), so
  `pagePath: offset` would request offset 0, then 1, then 2 — overlapping pages,
  not successive ones.
* `offset` is commented out in
  `go/oasgen-provider/apis/restdefinitions/v1alpha1/types.go` as *"(Future) …
  deliberately unimplemented rather than undesigned: it is pageNumber with
  offsetPath/limitPath and an advance of limit rather than 1"*. That is exactly
  what Aruba needs.

**Why the `Indeterminate` guard does not save us.** RDC is careful here: a
pagination mechanism that is *declared but cannot be read* yields
`Indeterminate` rather than a verdict, and exhausting `maxPages` is
`Indeterminate` too — "I was told to stop looking" is deliberately not "it is
not there". That guard protects a **declared** mechanism, and we declare none.

The path we actually take never reaches it. In
`go/rest-dynamic-controller/internal/tools/client/restclient.go` the findby entry
point returns early before any paginator exists:

```go
if findByAction == nil || findByAction.Pagination == nil {
    return u.CallFindBySingle(ctx, cli, path, opts, itemsPath, findByAction)
}
```

`CallFindBySingle` issues **one** request, walks the items, and ends with:

```go
// If no match is found after checking all items, return a Not Found error.
return Response{}, &StatusError{StatusCode: http.StatusNotFound,
    Inner: fmt.Errorf("item not found"), Synthesised: true}
```

So with nothing declared the 404 is **unconditional after one page**, and nothing
in the call knows a page was truncated — there is no `PageResult` and therefore no
verdict to be `Indeterminate` about.

> **Correction.** This entry first cited `NewPaginator(nil)` returning
> `nil, nil` as the mechanism. That is dead code on this path: the early return
> above means `NewPaginator` is never called, and `restclient.go:458` is its only
> non-test caller, reached only with a non-nil config. The conclusion was right
> and the evidence was wrong, which is worse than it sounds — anyone checking the
> claim would have found an unreachable branch and had reason to doubt the rest.
> Caught by the github-provider-kog session trying to break the claim rather than
> confirm it. The published upstream issue carries the same correction.

Also distinct, and easy to conflate: `MaxFindByPages = 1000` is a hard ceiling on
a *paginated* walk and returns an **error**, not a 404. It is not `maxPages`.

**Consequence.** For a collection exceeding 50 items, `findby` cannot match an
object that sits past the first page. It reports not-found, and an unmatched
listing is then treated as absence — see
[oasgen-provider#485](https://github.com/krateo-platformops/oasgen-provider/issues/485),
which establishes that the normal Observe path tests `IsNotFoundError` and does
not distinguish a synthesised 404 from a vendor one. Not-found drives a
**create**. Nothing in Aruba's API corresponds to GitHub's 422 "already exists",
so there is no vendor-side backstop.

**Honest limits on this entry.** The API behaviour in the table is observed. The
RDC and oasgen code paths are read, not observed. **Nobody has watched a
reconciler create a duplicate** — the step from "observe reports absent" to "a
second resource exists at the vendor" is inferred. Treat the severity as
code-derived until someone sees it. Reproducing it needs 51+ objects in one
collection, which no current chain creates.

**Evolution:** implement the `offset` strategy already designed in that type
comment. For Aruba it also wants the page size to come from the declaration
rather than a request parameter, since the server ignores a `limit` above 50.

---

## Category C — lifecycle patterns not expressible as five CRUD verbs

This is where genuine, non-cosmetic evolution is required.

> **A working, proxy-free solution to this whole category is implemented in this
> repository** — see [`lifecycle-beyond-crud.md`](lifecycle-beyond-crud.md).
> `compute/CloudServer` delegates create/update/delete to Snowplow RESTActions via
> `*ApiRef` (`restactions/compute/`), and a Krateo Composition
> (`chart/`) provisions a whole environment. The items below therefore
> describe the *gap* and, where relevant, whether it is closed by delegation
> today or still wants first-class support.

### C1 — lifecycle as POST action sub-endpoints (🟥)
oasgen models exactly five verbs (findby/get/create/update/delete). Many Aruba
operations are neither — they are imperative actions on an existing resource:

| Provider | Resource | Action-only endpoints (not expressible today) |
|----------|----------|-----------------------------------------------|
| compute | CloudServer | `poweron`, `poweroff`, `password`, `associateDisassociateElasticIPs`, `associateDisassociateSecurityGroups`, `associateDisassociateSubnets`, `attachDetachDataVolumes`, `restore` |
| container | Kaas | `detach`, `nodePools/{name}` (PUT), `nodes/{id}/attach`, `nodes/{id}/detach`, `download` (kubeconfig) |
| container | Registry | `resetAdminPassword` |
| database | DBaaS/Backup | `backups/{id}/download`, `backups/{id}/restore`, `users/{u}/password` |
| project | Folder | `automaticrenew` (enable/disable) |
| baremetal | Hpc | `name` (rename), `automaticrenew` |

These are dropped from the generated RestDefinitions (they cannot be verbs).

**Evolution options:**
1. First-class **action verbs** — declarative, triggered by spec intent (e.g.
   `spec.powerState: On|Off` mapped to a POST action), with idempotent
   convergence.
2. **Snowplow delegation** — the fork already has `createApiRef`/`updateApiRef`/
   `deleteApiRef`/`observeApiRef` to delegate a verb to a multi-call RESTAction.
   This dissolves these proxies **provided** each RESTAction is authored; it is
   the recommended path today for CloudServer (see C3). It needs the RESTActions
   to exist, which is out of scope for a pure-OAS generator.

### C2 — async readiness (🟩 largely solved; one ergonomic residual)
Aruba creates return the resource immediately with `status.state = InCreation`,
transitioning to `Active` (and `baremetal` exposes a dedicated
`GET …/hpcs/monitor/{id}` progress endpoint). This is **controller-native
territory** and the fork's per-verb `async` block handles it — in `requeue` mode
it is a non-blocking, level-based wait with terminal-failure detection. Both Aruba
shapes are expressible:

- **operation handle** — `baremetal/Hpc` is wired end to end (create returns
  `monitorUri`; poll Aruba's own `…/hpcs/monitor/{id}` with `handleParam: id` for
  `Succeeded`/`Failed`). See [async-readiness](async-readiness.md).
- **status field** — point `async.poll` at the resource's own GET with
  `statusPath: status.state`, `successValues: [Active]`. Expressible today.

**Residual (ergonomic only):** for the status-field shape the terminal values
(`Active`, …) must be supplied per resource because the API models `status.state`
as an **open string** (`{"type":"string","nullable":true}`), not an enum. This is
by design, not an oversight: the specs are generated from ASP.NET server models and
do emit enums where the backing type is a C# enum (18 of them, including a
`ResourceProviderClaimStatus` lifecycle enum) — but `state` is a deliberately
loosely-typed projection (its runtime values `Active`/`InCreation`/`Updating`/
`Deleted` don't even match that enum, which is used only on a failure DTO). See
[async-readiness §why](async-readiness.md#why-the-state-field-has-no-enum). The
operation-handle shape has no such gap (HPC's monitor enum is self-describing). A
convenience would be a "poll-own-get until `status.state`" shorthand so the
status-field pattern needs no hand-entered value set. This no longer blocks
readiness — it is wired for HPC and enable-per-resource elsewhere.

**Addendum (adversarial review) — 🟩 SHIPPED in 0.18.0.** Two hardening asks came
out of reading the executor source, and both were fixed:

- **`async.poll.handleParam`** (oasgen 0.18.0 + RDC 0.18.0) declares *which* path
  parameter receives the operation handle, instead of hardcoding `operationId`.
  Aruba's published `.../hpcs/monitor/{id}` is now used **unmodified** with
  `handleParam: id`, and the OAS-renaming workaround has been removed.
- **Admission-time validation** of `async.poll.path` (oasgen
  `restdefinition/helper.go: validateAsyncPollPaths`) now checks both halves of
  the contract — exact OAS key *and* the `{handleParam}` token — when the
  RestDefinition is processed, instead of failing on the first poll.

Full evidence: [adversarial-review](adversarial-review.md) findings #1/#6.
([oasgen-provider#46](https://github.com/krateo-platformops/oasgen-provider/issues/46))

### C3 — multi-call create composition (🟥) — `compute/CloudServer`
A usable CloudServer is created by chaining calls: create the server (OAS
**v1.1**), then `attachDetachDataVolumes`, `associateDisassociate{Subnets,
SecurityGroups,ElasticIPs}`, then `poweron`. A single `create` verb cannot
express this. The generated RestDefinition therefore covers only
create/get/findby/delete.

**Evolution:** `createApiRef` delegation to a Snowplow RESTAction that runs the
sequence idempotently (the fork explicitly designed `createApiRef` for exactly
"create instance → attach disk → start"). First-class multi-step create would be
the fuller solution.

### C4 — resource with no delete verb (🟧) — `baremetal/Hpc`
HPC bare-metal has create/get/list but **no** DELETE (decommission is a separate
commercial flow). oasgen tolerates a missing delete verb, but the reconcile model
assumes deletability; the RestDefinition omits `delete`.

**Evolution:** an explicit "non-deletable / retain" resource mode so the absence
of a delete verb is intentional rather than incidental.

### C5 — update only via sub-endpoint (🟧) — `compute/CloudServer`
CloudServer has no `PUT {id}`; every mutation is an action endpoint (C1). With no
update verb, drift on spec fields cannot be reconciled.

**Evolution:** `updateApiRef` delegation, or action verbs (C1).

---

### C6 — delete-direction `*ApiRef` invocations do not receive the spec (🟩 SHIPPED in RDC 0.18.0)
> **Resolved.** RDC 0.18.0's `buildExtras` forwards the CR spec on **every**
> `*ApiRef` direction (`writesDesiredState` now governs only whether the
> RESTAction's *result* is projected into status, not what it *receives*). The
> CloudServer delete RESTAction reads `.spec.projectId` like its create/update
> siblings, and the static `deleteApiRef.extras.projectId` workaround — which
> pinned one RestDefinition to one project — has been removed.
> ([rdc#41](https://github.com/krateo-platformops/rest-dynamic-controller/issues/41))

**Found by the adversarial review** (RDC `observe_restaction.go: buildExtras`):
create/update delegation forwarded the whole CR spec to the RESTAction, but a
**delete** invocation forwarded only static extras, `name`/`namespace`/`uid`, and
identifier values keyed by their path string (`.["metadata.name"]`). A teardown
sequence needing any other spec field — for Aruba, the `projectId` that scopes
every URL — could not obtain it dynamically.

The failure mode was nasty enough to be worth remembering: the RESTAction's
guards saw nulls, skipped every step, snowplow returned success, RDC's existence
check found the resource alive, and the finalizer never released — a silent
delete deadlock. **This is exactly what happens if you run these manifests
against RDC < 0.18.0** (see [troubleshooting](troubleshooting.md)).

## Category D — cross-cutting

### D1 — one OAS document per RestDefinition (🟧)
`compute/CloudServer`'s create lives in a **separate** document
(`compute-provider_v1.1.json`) from its get/list/delete
(`compute-provider.json`). A RestDefinition references a single `oasPath`, so a
resource needing verbs from both documents cannot express them.

This repo used to merge the v1.1 `POST` into the base document; that merge is
**gone**, and nothing was lost — CloudServer delegates create via `createApiRef`,
so no verb ever referenced the v1.1 path. The constraint is still real for any
future resource that needs a *native* verb from a second document.

**Evolution:** allow a RestDefinition to reference multiple OAS documents (or an
overlay), so version-split APIs need not be spliced.

### D2 — immutability of structural fields (🟩 operational)

**Three fields, not six, and the list shrank twice.** Measured on the served CRD at the
0.84.0 pin by reading `x-kubernetes-validations` field by field:

| field | rule at 0.84.0 | effect |
|---|---|---|
| `spec.resourceGroup` | `self == oldSelf` | immutable |
| `spec.resource.kind` | `self == oldSelf` | immutable |
| `spec.resource.identifiers` | `self == oldSelf` | immutable |
| `spec.resource.additionalStatusFields` | `size(self) >= size(oldSelf) && oldSelf.all(i, v, self[i] == v)` | **append-only** |
| `spec.resource.includedSpecFields` | the same append-only rule | **append-only** |
| `spec.resource.excludedSpecFields` | none | mutable from 0.72.0 (oasgen#666) |
| `spec.resource.configurationFields` | none | mutable from 0.84.0 (oasgen#837) |

So this section said "immutable" about four fields that are not: two were never immutable
but **append-only** (new entries at the end are explicitly allowed), and two have become
mutable — the second of them in the release this repository is now pinned to.

**`identifiers` stays immutable deliberately, and that is the one to understand.** Adding
an identifier makes matching stricter and can orphan a live CR; removing one makes it
looser, which is oasgen#444's measured case where a CR adopted another object, reported
`Synced=True` and then deleted it. There is **no safe direction**, unlike its two former
siblings which each had one. So this is not an omission waiting to be fixed.

What still holds unchanged: a regeneration that alters `resourceGroup`, `resource.kind` or
`identifiers` requires delete + recreate of the RestDefinition and its generated CRD.

---

## Appendix — how each old `subnet-plugin` endpoint maps to a native feature

The original blueprint's Go proxy existed only to reshape the `metadata` object.
Every one of its endpoints is now a declarative feature:

| Old plugin behaviour | Native replacement |
|----------------------|--------------------|
| Flatten `metadata.*` → top-level on GET/LIST responses | nested `additionalStatusFields: [metadata.id]` + `identifiers: [metadata.name]` (B1); or `fieldMapping.inResponse` for arbitrary reshaping |
| Un-flatten top-level `name` → `metadata.name` on create/update request | send the native `{metadata:{…}}` body directly (no reshape needed); `requestTransform` (gojq) if a body rewrite is ever required |
| Map `{id}` path param from flattened `id` | `requestFieldMapping: [{inPath: id, inCustomResource: status.metadata.id}]` (B1) |
| Forward Bearer `Authorization` header | native Bearer from the (patched) `http`/`bearer` security scheme (A7) |
| Proxy list envelope `{total, values}` | controller reads the envelope directly (B3) |

Result: **the `subnet-plugin` is fully eliminated**, and no new plugin is
introduced for any of the 36 resources. The only genuinely proxy-shaped needs
that remain (compute CloudServer multi-call create/lifecycle) are covered by the
fork's Snowplow `*ApiRef` delegation rather than a bespoke web service.


---

## Appendix — the 0.41.0 → 0.52.0 pin move, and the evidence behind it

**The move was made. 0.53.0 exists and was declined, for a measured reason.**

Everything below comes from one probe run against this repo's own vendored documents
and its 36 committed RestDefinitions, at three tags, with no overrides. The probe and
its positive control are reproduced at the end so the numbers can be re-taken.

### Why move off 0.41.0

[#424](https://github.com/krateo-platformops/oasgen-provider/pull/424) carries OAS 3.0
`nullable: true` and `minProperties` into the generated CRD — see section **A1** above, which this
release closes. Three more fixes land in the same span and bear directly on this repo:

* [#421](https://github.com/krateo-platformops/oasgen-provider/pull/421) — a
  `fieldMapping` no longer deletes the spec property it reads from. Every `get`,
  `update` and `delete` in `restdefinitions/` uses `requestFieldMapping`, so this is
  the whole fleet.
* [#456](https://github.com/krateo-platformops/oasgen-provider/pull/456) — an
  `excludedSpecFields` entry that matches nothing is now reported instead of ignored.
* [#428](https://github.com/krateo-platformops/oasgen-provider/pull/428),
  [#431](https://github.com/krateo-platformops/oasgen-provider/pull/431),
  [#437](https://github.com/krateo-platformops/oasgen-provider/pull/437).

### Why NOT 0.53.0

0.53.0 bumps `krateo-platformops/plumbing` **v1.14.2 → v1.27.0**. 0.41.0 and 0.52.0 are
both on v1.14.2, so this is the first pin that would change `crdgen` behaviour.

v1.27.0's `crdgen/nesteddefault.go` stamps `default: {}` on any property that is not
required by its parent, is `type: object`, has no default of its own, and has a
reachable defaulted descendant. oasgen 0.53.0 does not opt out: `NoParentDefaults`
appears nowhere in the tag, and the `crdgen.Options` literal at
`internal/tools/render/render.go:180` omits it, so the zero value applies and stamping
is on. 0.53.0 does wire the stamped paths into a warning — mitigation, not prevention.

Our shape is `allOf: [$ref VpcPropertiesDto]` + `nullable: true` + `description`, not an
inline `type: object`, so whether it is even eligible was an open question. It is:

| rendered `Vpc` | plumbing | `spec.properties` own `default` |
|---|---|---|
| 0.41.0 | v1.14.2 | absent |
| **0.52.0** | **v1.14.2** | **absent** |
| 0.53.0 | v1.27.0 | **`{}`** |

The `false` rows are measurements, not blind zeroes: the same probe carries a positive
control on upstream's own `render/testdata/parentdefault/stamped.yaml` fixture, which
stamps at 0.53.0 and does not at 0.52.0 — the instrument demonstrably can report a
stamp, and reports none at the pin.

Fleet-wide, the same three tags across all 36 definitions:

| generation warnings | 0.41.0 | **0.52.0** | 0.53.0 |
|---|---|---|---|
| stamped-parent `default: {}` | 0 | **0** | **240** |
| `excludedSpecFields: id` matches nothing (#456) | 0 | 36 | 36 |
| identifier absent from findby items | 0 | 16 | 16 |
| other (pre-existing) | 2 | 2 | 2 |
| **render failures** | **0** | **0** | **0** |

240 stamped paths is the cost of 0.53.0 stated plainly: 240 places where the apiserver
would store defaulted values into every object that omits the parent. It matters at
exactly one of them. `VpcPropertiesDto.default` carries `"default": true` and its own
description says "Only one default vpc for region is admissible" — so on 0.53.0 a `Vpc`
that omits `spec.properties` claims that region-unique role silently. Across all 13
vendored documents there are exactly **three** real `default` keywords, and the other
two are `false`; the remaining 237 stamped paths are inert today and are a standing
invitation for a future vendored document to make one of them live.

What 0.53.0 is forgoing by not being the pin, so the trade is on the record:
[#475](https://github.com/krateo-platformops/oasgen-provider/pull/475), a BREAKING fix
that makes the auth-secret RBAC actually scope credential access — security-relevant
here — plus [#460](https://github.com/krateo-platformops/oasgen-provider/pull/460)
(re-render a CRD when its generator was upgraded),
[#472](https://github.com/krateo-platformops/oasgen-provider/pull/472) and
[#474](https://github.com/krateo-platformops/oasgen-provider/pull/474). The sequence
that gets both: land the guards in this repo first (`required` on the chart's resource
property objects, and samples that spell every property out — both done), then 0.53.0's
stamping is harmless here and its RBAC fix is worth taking.

### Live verification of the pin (2026-11-07)

CI proves install, CRD generation and 36/36 RestDefinitions reaching Ready at 0.52.0
on a clean runner. It cannot reach Aruba — no credentials — so a live reconcile was
the one claim the pin rested on by inference. `scripts/pin_verify.sh` was run against
the real API on **released 0.52.0 images with no overrides** (`oasgen-provider:0.52.0`,
`rest-dynamic-controller:0.52.0`, verified in the log):

```
RESULT: 4 resources created and observed
  drift Vpc/ga-ns-vpc:          ok
  drift Subnet/ga-ns-subnet:    ok
  drift SecurityGroup/ga-ns-sg: SKIPPED
  drift SecurityRule/ga-ns-sr:  ok
```

Create and observe: demonstrated for all four. Drift correction: demonstrated for
three. **Residue: clean** — the ground-truth check found zero leftovers, so nothing
was left running at Aruba.

Two caveats, named rather than buried, because the run's own exit code was 1:

**1. SecurityGroup drift could not be INJECTED.** The chain reported `PUT returned 400
for every body shape tried (declared spec, response echo) — Status: invalid status`
with the resource `Active`. This is not the controller failing to correct drift; the
harness could not create a divergence to correct. The OAS says it should be possible —
`SecurityGroupUpdateDto` is `{metadata:{name,location,tags}, properties:{default}}`, so
`tags` is non-identifying, the same field that worked on Vpc and Subnet in this very
run. So this is a live-versus-OAS divergence and **`docs/coverage.md`'s claim that
SecurityGroup has "full lifecycle live incl. drift correction, re-runnable on demand
under `tests/ga/chains/network-security.yaml`" overstates what that chain demonstrates
today.** That row is pending a targeted PUT probe rather than being rewritten from one
run; note also that `coverage.md` attributes SecurityGroup's original confirmation to
the *cloudserver* chain, not to the chain it cites as the reproduction.

**2. Two deletes completed OUTSIDE the confirmation window.** `SecurityRule` and
`Subnet` still read 200 during their own delete and were 404 at the residue check
minutes later. The chain refuses to attribute a deletion it did not witness, which is
why it exits 1 — the right strictness, and a different thing from a failed delete. Both
resources are gone.

**Weather, not findings.** The run logged 23 transport timeouts and one 401 (recovered
by re-reading the ESO Secret), and `SecurityRule` took 340s to reach Active. None of
these is attributable: the per-resource state lines print only on CHANGE, so the log
shows the failures and hides the successes, and no denominator existed. That gap is now
closed — `ga_chain.py` prints a transport census, so the next run can say whether 23 is
5.8% or 63.6%. Until then the timeouts are an observation and nothing has been reported
to Aruba on their strength.

**The samples were checked against these CRDs too**, captured from the cluster before
teardown rather than rendered locally: 8 CRDs for the 4 installed kinds, and
`scripts/check_samples.py` found no type, unknown-field or missing-required mismatch.

## Appendix — the 0.52.0 → 0.54.1 pin move (2026-11-07)

0.54.1 is the pin. 0.53.0 and 0.54.0 are both skipped and both measured — see the
appendix above for 0.54.0, which fixed the stamping and then could not reconcile at all.

### Step 1 — warning census

Same instrument, same 13 documents, same 36 definitions:

| | resource CRD | Configuration CRD | total |
|---|---|---|---|
| 0.53.0 | 2 | 238 | 240 |
| **0.54.1** | **0** | **0** | **0** |

0 render failures. The zero is measured: the identical test reports 240 at 0.53.0.

### Step 2 — 72-CRD diff against the pin it replaces

Same definitions on both sides, key-level:

```
0.52.0 vs 0.54.1 -> differing 36, identical 36 (all 36 Configuration CRDs identical)
  ADDED:          status.observedGeneration.{type,format,description}  (x36)
  REMOVED:        none
  VALUE CHANGED:  none
```

### Step 3 — the live reconcile, which is the step that decides

Released 0.54.1 images, no overrides, current definitions, free network chain:

```
RESULT: 4 resources created and observed
  drift Vpc/ga-ns-vpc:          ok
  drift Subnet/ga-ns-subnet:    ok
  drift SecurityGroup/ga-ns-sg: ok      <- SKIPPED at 0.52.0
  drift SecurityRule/ga-ns-sr:  ok
residue check: leftovers = 0, clean
chain exited 0
```

**Better than 0.52.0's own run**, which was 3/4 drift with two unconfirmed deletes. The
SecurityGroup row moved because of this repo's own fix, visible in the log — `drift body
pruned to the update schema — declared spec: dropped properties.preset` — not because of
anything upstream.

### The #500 fix, verified rather than read

`authSecretRefPaths` is now derived by reflection over the auth shape map. Reading that
is not running it, since reflection can silently yield nothing, so it was executed:

```
[spec authentication apiKey tokenRef]      <- the path whose absence broke 25 of 36 kinds
[spec authentication basic usernameRef]
[spec authentication basic passwordRef]
[spec authentication bearer tokenRef]
```

The probe asserts the derivation produces *something* before checking for `apiKey`, so
the check cannot pass vacuously.

And the Roles now exist in the **Secret's** namespace with rules, tightly scoped:

```
vpcs-arubacloud.ogen.krateo.io-v1alpha1-authsecrets: rules=1
  grants secrets: verbs=[get, list, watch] names=[arubacloud-token]
```

`rules=1` rather than merely existing is the check — 0.54.0's failure included a Role
that existed and was empty.

### One of our own checks was wrong, and the run is what exposed it

A `kubectl auth can-i get secrets` probe returned **no** for both namespaces, which
contradicts a chain that created, observed and drift-corrected four resources — a
reconcile cannot happen without reading the Secret. The Role is named
`vpcs-…-v1alpha1-**authsecrets**` and the probe asked about the subject
`vpcs-…-v1alpha1`, a name that was guessed. **The `no` is an artifact of the wrong
subject, not a denial.**

**The binding is verified, and by the stronger instrument.** `kubectl auth can-i`
*simulates* an authorization decision; the chain *is* one. Four resources reconciled, so
the ServiceAccount read `arubacloud-token` — that settles whether the binding is correct.
What remains unread is narrower: the binding's subject *string*, worth a one-line
`kubectl get rolebinding` next time a cluster is up and not worth standing one up for.
This correction is the oasgen-provider maintainer's; the first draft of this appendix
recorded the binding as "unverified", which over-corrected by discarding evidence that
outranked the probe.

**The rule, which is the finding rather than the footnote: ask the ground truth, not the
reimplementation.** A guessed subject name produced a confident `no` about a system that
was working. Had the chain not disagreed, this would have gone out as a second
stop-the-line against a defect that does not exist.

---

## Appendix — the `offset` footgun: three corrections, ending with the mechanism

PR #41 removed `offset`, `limit`, `filter`, `sort` and `projection` from
`configurationFields` and excluded them from the spec. **That change is still right.**
This corrects the consequence its description claimed.

### What is measured and stands

```
GET .../vpcs             -> 200  total=1  len(values)=1
GET .../vpcs?offset=1    -> 200  total=1  len(values)=0
GET .../vpcs?offset=5    -> 200  total=1  len(values)=0
```

A Configuration-settable `offset` can make the findby response carry **zero items while
`total` says otherwise**, with the contradiction sitting unread in the same envelope.
That is a real footgun on a field no user has a legitimate reason to set, and removing it
needs no further justification.

### What was claimed and is NOT proven

PR #41 said this produces "a duplicate external resource per reconcile". **That has not
been observed, and the one attempt to observe it was invalid.**

The experiment set `offset=1` against a collection that by then held **two** vpcs — the
account's standing one plus the test resource — so `offset=1` skipped one and returned
the other, possibly the target. The `offset=1 -> 0 items` measurement above was taken on
a **one**-item collection and did not transfer. The run reported no duplicate in eight
minutes, with the CR at `Ready=True`, `Synced=True`, `Observed=True(ResponseObtained)`.

Worse than the bad offset: the script printed a list of candidate explanations for the
null result and **that list did not include the confound it had just fallen into.** A
hedge that enumerates the wrong candidates is not much better than no hedge.

### The candidate that would narrow the claim substantially

`Observed=True(ResponseObtained)` says observe ran and concluded the resource exists. One
explanation is that once a CR carries an id in status, `IsResourceKnown` returns true and
observe uses **get**, never reaching findby — exactly the branch in RDC's `exists.go`:

```go
action := apiaction.Get
if !isKnown {
    // Not addressable by identifier yet ... findby is the only way to answer
    action = apiaction.FindBy
}
```

If that is what happened, a blinded findby is irrelevant to an **established** resource,
and the hazard needs a resource that exists while its CR carries no recorded id — a fresh
CR adopting an existing resource, or a CR whose status was lost. That is far narrower
than "every reconcile", and it is the same case the `github-provider-kog` session raised
against oasgen#485's design.

### Measured, with a control: the duplicate does NOT happen (2026-11-07)

Two further runs settle it. Both on a 0.52.0 cluster with the pre-#41 definitions, and
both with the offset **derived from the collection size and verified by a direct GET to
return zero items before patching**.

**Established resource** — one CR reconciled to Ready, then the offset applied:

```
offset=12 verified -> total=2 items=0
480s watched       -> no duplicate
conditions: Ready=True Synced=True Observed=True(ResponseObtained)
```

**Adopt shape**, which is where it should fire hardest — the resource exists and the CR
carries no recorded id, so findby is the only way to decide existence. Run with a
control arm, because a duplicate alone would prove nothing:

| arm | offset | result | conditions |
|---|---|---|---|
| **A (control)** | none | `x1` for 300s, **adopted** | `Observed=True Ready=True Synced=True` |
| **B (subject)** | set, verified blind | `x1` for 420s, **no duplicate** | `Ready=False Synced=False`, no `Observed` |

The control is what makes arm B meaningful: adoption demonstrably works, so the absence
of a duplicate under a blinded findby is a result rather than a non-event.

### The mechanism, captured on a third run — and it reverses the refutation

The runs above recorded condition *types* only. Re-run with reasons and messages:

```
ARM A   Observed=True  reason=ResponseObtained
        Ready=True     reason=Available
        Synced=True    reason=ReconcileSuccess
        status.metadata.id = '6aef4270…'            <- adopted

ARM B   Ready=False    reason=Creating
          message: create failed: unexpected status: 400
        Synced=False   reason=ReconcileError
        status.metadata.id = None                   <- never adopted
```

**`reason=Creating` with `create failed`.** The chain happened exactly as originally
claimed: findby blinded → observe concluded absent → **the reconciler called create**.
It was the vendor that stopped the duplicate, not the controller.

So "the offset does not reach the create path" — written in the previous section and in
PR #41's comment — **was wrong**. It does reach it.

### And Aruba HAS a name-collision backstop, which contradicts what we told two peers

Measured directly, two POSTs:

```
POST .../vpcs {"metadata":{"name":"ga-dupname-probe", …}}  -> 201
POST .../vpcs {"metadata":{"name":"ga-dupname-probe", …}}  -> 400
  {"errors":[{"field":"Name",
              "message":"resource with the same name already exists for user …"}]}
```

Functionally the same backstop as GitHub's 422. We had asserted the opposite — "this
vendor has no equivalent of GitHub's 422" — in upstream #486 and to two peer sessions,
drawn from another team's analysis of *their* vendor and never tested against ours. One
POST would have settled it at any point. Corrected on #486.

### Where that leaves it

| claim | status |
|---|---|
| `offset` empties the findby response | **measured true** |
| observe then concludes absent and create is attempted | **measured true** (`reason=Creating`) |
| a duplicate resource results | **false for a name-unique kind** — the vendor refuses with 400 |
| the resource is left broken | **measured true** — `Ready=False`, retrying a create that cannot succeed |
| "Aruba has no 422-equivalent" | **false** |

The outcome is a resource stuck retrying a refused create, which is arguably easier to
miss than a duplicate because nothing appears at the vendor to notice.

**Not established:** whether every kind is name-constrained. `Vpc` is; a kind identified
by something the vendor does not constrain could still duplicate. One kind measured, not
the catalogue.

### Status

The removal stays. What changed three times was the *consequence*, and the final version
is the one with the mechanism attached: create IS attempted, and the vendor refuses it.
The resource ends up stuck rather than duplicated.

Worth recording the shape of the error, since it repeated: each intermediate conclusion
was drawn from a measurement that was real but did not cover the step being claimed —
resource counts, then condition types, then condition reasons. Only the third actually
looked at the step in question.

---

## Appendix — 0.54.0 is UNUSABLE here, and 0.53.0 remains skipped (2026-11-07)

**Do not pin 0.54.0.** The render side is fixed and the reconcile side is broken.

### What 0.54.0 got right

0.54.0 sets `crdgen`'s `NoParentDefaults` at both call sites in `render.go`, which
resolves the stamping that kept us off 0.53.0. Measured with the same census against
the same 13 documents:

| | resource CRD | Configuration CRD | total |
|---|---|---|---|
| 0.53.0 | 2 across 2 kinds | **238 across 36 kinds** | 240 |
| 0.54.0 | 0 | 0 | **0** |

The zero is measured, not assumed — the identical instrument reports 240 at 0.53.0.
And rendering all 72 CRDs with the **same** definitions at 0.52.0 and 0.54.0: the only
difference is `status.observedGeneration` added to the 36 resource CRDs, with all 36
Configuration CRDs **byte-identical**, nothing removed and no value changed.

Worth recording that 238 of the 240 were on the **Configuration** CRD and only 2 on the
resource CRDs, and that exactly **one** of the 240 was ever a hazard
(`VpcPropertiesDto.default = true`). "240 stamped paths" with no qualifier reads as 240
hazards; it was not.

### Why it is unusable anyway

On a kind cluster running released 0.54.0 images with no overrides, **no managed
resource reaches Ready**:

```
Vpc/ga-ns-vpc  Ready=Unknown(ObserveFailed):
  observe failed: secrets "arubacloud-token" is forbidden:
  User "system:serviceaccount:krateo-system:vpcs-arubacloud.ogen.krateo.io-v1alpha1"
  cannot get resource "secrets" in API group "" in the namespace "default"
```

```
can-i get secrets -n default         -> no
can-i get secrets -n krateo-system   -> no      <- not a namespace-scoping problem
can-i get vpcs (its own CR)          -> yes     <- the ClusterRole is fine
```

There is **no namespace** in which that ServiceAccount can read a Secret, so moving the
Secret is not a workaround.

**The cause** (established by the oasgen-provider maintainer, recorded here with that
attribution rather than as our finding): `deploy/authsecretrbac.go` collects auth-secret
refs from three paths — `basic.usernameRef`, `basic.passwordRef`, `bearer.tokenRef` —
while the generator produces a fourth shape, `apiKey.tokenRef`. oasgen#475 removed the
blanket `resources: ["secrets"]` ClusterRole grant that had been masking the gap. Filed
as [oasgen-provider#500](https://github.com/krateo-platformops/oasgen-provider/issues/500)
as the measurement, with the cause added by the maintainer.

**Our exposure, measured:** 25 of the 36 kinds use `apiKey` and 11 use `bearer`.

```
apiKey (25): AlertRule Backup BlockStorage ElasticIp Folder Hpc Image Kaas KaasBackup
             Key Kmip Kms LoadBalancer Project Registry Restore SecurityGroup
             SecurityRule Snapshot Subnet Vpc VpcPeering VpcPeeringRoute VpnRoute
             VpnTunnel
bearer (11): AiKey BackupPolicy BackupPolicyAssignment CloudServer Database
             DatabaseBackup DatabaseUser Dbaas Grant KeyPair ScheduledJob
```

Whether the 11 bearer kinds still work at 0.54.0 is **not measured** — the run failed on
the first apiKey kind and never reached a bearer one.

### An error of ours worth keeping

A first reading of the cluster found a Role named for the resource with `rules: null` in
`krateo-system` and reported that as the cause. **That was wrong**: it is an unrelated
placeholder rendered by `deploy.go` into the RestDefinition's namespace. The facts that
held were the `can-i` results; the explanation was attached to the first mechanism that
fit the shape of the evidence.

### Why CI could not catch it, which is the reusable part

The 0.54.0 run went **green** on every check:

```
Every RestDefinition reaches Ready        <- the RestDefinition, i.e. CRD generation
Each Configuration CRD exposes EXACTLY its document's auth method   <- the CRD's shape
Samples are accepted by the generated CRDs   <- kubectl dry-run, no reconcile
Composition charts render against the generated CRDs
Provider logged no errors
```

**None of those reconciles a managed resource, and the smoke job never creates an
`arubacloud-token` Secret at all.** So the Secret-read path is structurally
unexercised, and the suite passed for reasons unrelated to what changed — the same shape
as a golden file that stays byte-identical because no fixture carries the shape under
test. A green run here licenses "it installs and generates", never "it reconciles".

The conclusion drawn from that green run at the time — "#475 does not break a
36-definition consumer at install, generation, readiness or auth" — was **over-scoped**.
The four steps were true; what they licensed was not.

Only a live reconcile against the vendor found this, and it was kept as the gate for the
unpin rather than CI being accepted in its place. That decision is the whole reason the
pin did not move.

### State

**The pin stays 0.52.0**, which is live-verified end to end. 0.53.0 stays skipped for the
stamping. 0.54.0 is skipped for this. 0.54.1 is expected with the collector fixed, and
will be measured the same way: census, 72-CRD diff, then a live reconcile — with the live
reconcile understood as the step that actually decides.

---

### A warning the bump adds that is WRONG, and should not be acted on

16 of the 36 definitions acquire this at 0.52.0:

```
spec.resource.identifiers: identifier "metadata.name" is absent from the items the
findby response carries ... findby can never match any item regardless of policy: it
will report not-found and the reconciler acts on not-found by creating
```

It predicts a duplicate external resource per reconcile. It is a false positive, and the
cause is `allOf`. `VpcResponseDto.metadata` is `allOf: [$ref ...]`, and that definition
carries all 17 fields including `name`; the checker's `lookupTypeByPath`
(`internal/tools/oas2jsonschema/spec_builder.go`) walks `Schema.Properties` only, and
the domain `Schema` keeps `AllOf` as a separate field rather than merging it. Measured
directly against our document at 0.52.0:

```
item.Properties      = [metadata status properties]
metadata.Properties  = []                      <-- what lookupTypeByPath searches
metadata.AllOf len   = 1                       <-- what it does not search
metadata.AllOf[0]    = [id uri name location project tags category ...]
lookupTypeByPath(metadata.name) = false
```

The affected kinds: AlertRule, Backup, BlockStorage, ElasticIp, Image, LoadBalancer,
Restore, SecurityGroup, SecurityRule, Snapshot, Subnet, Vpc, VpcPeering,
VpcPeeringRoute, VpnRoute, VpnTunnel. All 16 have verified create/observe/drift/delete
in [coverage](coverage.md), which is what a "findby can never match" prediction has to
be reconciled against. **Do not remove an identifier on the strength of this warning.**

The 36 `excludedSpecFields: id` warnings, by contrast, are CORRECT: `id` is genuinely
absent from those create bodies, which is the same inertness recorded against the
cleanup-ordering constraint. They are still not a reason to delete the entries without
checking the floor that made them necessary.

### Not yet verified in a cluster

`scripts/pin_verify.sh` has NOT been run at 0.52.0. Everything above is CRD generation —
it says the 36 definitions render, and what they render — and nothing about a live
reconcile at this tag. The free `network-security` chain on a kind cluster is what would
close that, and it needs the credential source cluster up.

### Reproducing the numbers

The probes are Go tests against a clone of oasgen-provider, run per tag. They are
committed under `tests/probes/` with a runbook -- they cannot run in this repo's CI,
because they import oasgen internals, but keeping them only in someone's shell cost a
full rebuild from this prose on 2026-11-09. Two of them:

* render the committed `Vpc`/`SecurityGroup` definitions against
  `openapi/network-provider.json` and report whether `spec.properties` carries its own
  `default`, with a positive control on upstream's `parentdefault/stamped.yaml`;
* render all 36 definitions from `restdefinitions/` and tally `GenerationWarnings` by
  code — untyped warnings, which is what crdgen's stamping notices are, must be counted
  under their own bucket or the 240 disappears.

## Appendix — 0.56.0: the CRD-shape axis is measured clean (2026-11-09)

**The question.** 0.55.0 and 0.56.0 landed on 2026-11-08 and 2026-11-09. From the 0.54.1
pin the CRD generator's `plumbing` dependency moves **v1.27.0 → v1.33.0** (0.55.0 is
v1.29.1), read from `go/oasgen-provider/go.mod` at each tag. v1.27.0 is the version whose
`crdgen/nesteddefault.go` produced the 240 stamped paths that kept the pin off 0.53.0, so
"did two more plumbing minors regress the fix" is the one question worth asking first.

**The static answer, which is not sufficient.** `NoParentDefaults: true` is present at
both `crdgen.GenerateWithWarnings` call sites — the resource CRD and the Configuration
CRD — in `internal/tools/render/render.go`, identical at 0.54.1 and 0.56.0. That shows
oasgen still *passes* the flag. It does not show plumbing v1.33.0 still *honours* it,
which is one layer away and exactly the gap that has produced wrong answers here before.

**The measurement.** `tests/probes/fleet_parentdefault_probe_test.go` renders all 36
committed RestDefinitions against the 12 generated-from vendored documents (`auditing.json`
is vendored and not generated from) and counts every node where `default` is an empty
object, across both the resource CRD and the Configuration CRD:

| tag | plumbing | definitions rendered | render failures | stamped `default: {}` | control, flag UNSET |
|---|---|---|---|---|---|
| 0.53.0 | v1.27.0 | 36 | 0 | **240** | 1 |
| **0.54.1** (the pin then) | v1.27.0 | 36 | 0 | **0** | 1 |
| 0.56.0 | v1.33.0 | 36 | 0 | **0** | 1 |

`identifier absent from findby items` warnings: 18 at every tag, unchanged.

**What that zero does and does not say.** It counts **materialised optional parents** —
nodes where `default` is an *empty object* — and nothing else. It is not a count of
defaults. The same 36 kinds carry **225 `default` keys** at 0.56.0, essentially all of them
authored by the documents and benign:

```
 35x  ConfigurationCRD …query.get.api-version        = "1"      (and findby 35, delete 32,
 25x  ConfigurationCRD …authentication.apiKey.header = "Authorization"   create 32, update 27)
 14x  ConfigurationCRD …query.get.ignoreDeletedStatus = false
  7x  ConfigurationCRD …query.get.includeDeleted      = false
  1x  CRD …spec.properties.properties.default         = true    <- the one that matters
```

The `apiKey.header` default appears on all 25 apiKey kinds and is the value the security
scheme declares, which is what RDC must send — benign, and still a default that
materialises on a live Configuration CR. The single consequential one remains `Vpc`'s
`default: true`, as the rest of this appendix describes.

This distinction is recorded because the precise claim and the available misreading differ:
"0 stamped `default: {}`" is exact, and "no defaults" is what a skim takes away.
openstack-nova-operator-kog published two wrong figures from exactly that gap — a
fingerprint produced by a build that could not see defaults, whose zeros meant "cannot see
any" rather than "there are none".

**A limitation of the all-defaults census, named rather than left implicit:** Aruba has
vendor properties *literally named* `default` — `Vpc`, `Subnet`, `SecurityGroup` and
`Project` each declare a boolean property called `default` — so a walk that reads the
`default` key conflates a property of that name with the `default` keyword. Four of the 225
are that conflation. The stamping walk above is immune, because it requires the value to be
an empty map and a property schema never is; so the 240/0/0 figures are unaffected.

**Why the zeros are worth something.** Two independent reasons, because a zero from a
broken instrument is the failure mode this document keeps recording.

1. **The control is positive at every tag.** It re-renders the real `Vpc` spec schema
   through `crdgen` with `NoParentDefaults` unset and requires a stamp to appear. So the
   library still stamps when told to, at v1.33.0 as at v1.27.0 — the flag is being
   honoured, not quietly ignored.
2. **240 reproduces exactly.** The same probe, same walker, same fleet, returns the
   figure this document recorded independently for 0.53.0. A counter that reproduces a
   known non-zero is a counter, not a constant.

The probe fails rather than reporting a clean fleet when the control reads zero, and it
did fail twice on the way to this table — once because `crdgen` returns YAML and the
control's `json.Unmarshal` rejected it, once because the control was anchored on whichever
definition sorted first, which has no defaulted descendant and therefore cannot stamp
whatever the flag says. Both looked like corroboration of a clean fleet.

**Where the 240 actually sit**, from the per-kind paths: `Vpc` is the only kind stamped on
its **resource** CRD, at `spec.properties.properties` — the region-unique `default: true`
hazard. Every other stamp is a Configuration CRD parent, `configuration`, `configuration.query`
and `configuration.query.{create,delete,findby,get,update}`, which is the inert bulk and
matches the 238/2 split recorded for 0.53.0.

**What this does NOT cover, and it is the half that bit us.** Render says nothing about
reconcile. 0.54.0 rendered cleanly, with the stamping fixed, and still could not reconcile
at all because its auth-secret RBAC collector missed `apiKey.tokenRef` — 25 of our 36
kinds (oasgen#500). Nothing in a CRD diff can see that. So this appendix clears one axis
of a 0.56.0 pin move and the live axis is a separate measurement; see
`scripts/pin_verify.sh`, which installs the released chart with no image overrides and
runs the free `network-security` chain. **That axis is now measured too** — below.

### The reconcile axis, measured on the released stack (2026-11-09)

`scripts/pin_verify.sh` with `OASGEN_VERSION=0.56.0`, a fresh cluster, released charts,
no image overrides. Images actually running: `oasgen-provider:0.56.0` ×1 and
`rest-dynamic-controller:0.56.0` ×4.

```
4 resources created and observed
4/4 drift injected, confirmed present upstream, and corrected
4/4 deleted -- residue check: leftovers = 0
59 API call attempts, 55 ok, 0 transport failures, 4 HTTP errors
PIN_VERIFY_RC=0
```

**Why those four kinds are the right four**, which was nearly got wrong here: Vpc, Subnet,
SecurityGroup and SecurityRule all come from `network-provider.json`, which declares
`apiKey: header`. They are in the apiKey 25 — the exact class whose RBAC gap made 0.54.0
unusable. A clean chain on bearer kinds would have proved nothing about it.

The RBAC itself, read from the cluster rather than inferred:

```
role/vpcs-arubacloud.ogen.krateo.io-v1alpha1-authsecrets   (ns default)
  apiGroups=[""] resources=["secrets"] verbs=["get","list","watch"]
  resourceNames=["arubacloud-token"]
  ... identical for subnets, securitygroups, securityrules; RoleBindings present
blanket cluster-wide ClusterRoles with an unqualified `secrets` resource: 0
```

The zero is what makes the rest conclusive instead of merely consistent. With the blanket
grant gone — removed in 0.53.0 by oasgen#475, which is what had been masking the collector
gap — these per-kind Roles are the *only* Secret access. A still-gapped collector would
mean no access and no reconcile, so 4 created / 4 drift-corrected / 4 deleted could not
have happened.

### Which Role family the RBAC finding above measured (added 2026-11-12)

oasgen 0.57.0 ships `fix(secretrbac)!: stop self-provisioning per-CR secretRef RBAC, so
adoption can converge`
([#571](https://github.com/krateo-platformops/oasgen-provider/pull/571), issue
[540](https://github.com/krateo-platformops/oasgen-provider/issues/540)) — a BREAKING change
that **deletes** a family of Secret-granting Roles. That is not the family measured above,
and nothing but the name distinguishes them:

| family | name shape | grants access to | provisioned by | at 0.57.0 |
|---|---|---|---|---|
| auth-secret, per **Kind** | `vpcs-arubacloud.ogen.krateo.io-v1alpha1-authsecrets` | the **credential** Secret (`arubacloud-token`) | `deploy/authsecretrbac.go` in oasgen-provider | unchanged (confirmed at `origin/main`) |
| secretRef, per **CR** | `serviceendpointusernamepasswords-v7-1-ba4f6645-secrets` | a **spec-field** Secret resolved by the `secretRef` resolver | `EnsureSecretRole` in rest-dynamic-controller | **deleted** |

Both end in a `secrets`-ish suffix, both carry `resources: ["secrets"]`, and both appear as
namespaced Roles beside the controllers. A reader who takes the block above as "0.56.0's
Secret RBAC, measured" would therefore read it as covering something 0.57.0 removes. It does
not: every Role quoted above is the per-Kind auth-secret family, which exists so a generated
controller can read the one credential Secret, and which is what oasgen#475 narrowed and
oasgen#500 showed had a collector gap for `apiKey.tokenRef`.

**Why the other family went away.** Issue 540 is not a 0.56.0 regression — it was measured
identical at four tags, so it predates 0.52.0. Adoption never converged for any `secretRef`
kind: `ensureSecretRefRBACAndResolve` passed `expectExisting = false` on Create and **true**
on Update, and an adopted CR never ran Create, so Update hard-failed forever on a per-CR Role
that only Create creates. #571's framing of the fix is worth keeping: *a subject cannot grant
itself less than nothing* — self-imposed least privilege needs a broader grant to narrow from,
and 0.54.0 had removed exactly that. The replacement grant is provisioned from the generated
Kind's instances (#527), **which shipped in 0.56.0** — so the mechanism that replaces it is
already present at the version measured above, and `RoleName`/`DeleteSecretRole` are kept so
an upgrade still tears down Roles left by older releases.

**Our exposure to the deleted family is one kind.** Measured 2026-11-12 over the 36 generated
definitions, with a positive control (`kind: RestDefinition` 36/36, `findby` 36/36, proving the
search reaches the tree):

```
secretRef in restdefinitions/:  1 of 36   -- database/databaseuser.yaml only
bracket notation in paths:      0 of 36   -- 0.57.0 pathparsing! has nothing to act on here
```

So the per-CR family is reachable here only through `DatabaseUser`, and none of the four kinds
in the live chain above (Vpc, Subnet, SecurityGroup, SecurityRule) uses `secretRef` at all —
their grant is the auth-secret family, unchanged. The third breaking change in 0.57.0,
`restclient!` withholding collection bodies from verbose dumps, touches no measurement in this
repo: `scripts/ga_chain.py` counts its **own** HTTP attempts (`_CALLS`, the transport census),
nothing consumes the `krateo.io/connector-verbose` annotation it sets, and no script reads
controller logs for an assertion.

**Confirmed by the oasgen-provider maintainer, measured at `origin/main` (2026-11-12).**
`EnsureSecretRole` is gone — the one non-test occurrence left is a comment at
`internal/tools/deploy/secretrefrbac.go:84` — while `internal/tools/deploy/authsecretrbac.go`
exists untouched, with `AuthSecretRoleName(gvr)` producing
`<resource>-<group>-<rbacVersion>-authsecrets`. The Role recorded above matches that function
exactly, so it is the **current** shape and it survives 0.57.0. Two mechanisms, two files, two
name functions; #571 is only about the other one.

**A name form to watch for, from the same answer:** #440 renamed this family from
`<resource>-<rbacVersion>-authsecrets` to the group-qualified form, and
`legacyAuthSecretRoleName` plus `DeleteLegacyAuthSecretRBAC` exist to tear down the old one.
Every `-authsecrets` reference in this document was checked on 2026-11-12 and all three carry
the group-qualified form, so none is stale — but a quotation of the short form anywhere else
dates from before #440 and should not be read as current.

**What is still not triaged.** 0.60.0 and 0.61.0 shipped after this section was written
(0.61.0 is latest as of 2026-11-12; the gap from the 0.54.1 pin is now seven releases). The
three breaking changes triaged here are 0.57.0's only. Whatever 0.60.0 and 0.61.0 contain needs
its own pass before a pin move, and the fact that this paragraph had to be added twice in two
days — the section was first written against "0.59.0 is latest" — is the argument for checking
`ls-remote` at the moment of the claim rather than trusting a number from the day before.

### The auth-CRD shape across all 36 kinds, offline

`TestFleetAuthShape` in `tests/probes/`, at 0.56.0:

```
checked: 36   mismatches: 0   NOT checked: 0
apiKey: 25    bearer: 11
```

which reproduces the 25/11 split this document records, derived independently from the
documents' own `securitySchemes` rather than hardcoded. It asserts **equality**, not
membership — `got == ["apiKey"]` is a completeness claim, `"apiKey" in got` passes on a
CRD that also carries bearer. That idea is openstack-nova-operator-kog's.

**Why offline and not in a cluster.** A `RESTDEFS_SCOPE=all` run was attempted first and
failed at `kind create`: `wait-control-plane: ... client rate limiter Wait returned an
error: rate: Wait(n=1) would exceed context deadline`, with seven kind clusters and a load
average of 55 on the shared VM. That is contention, not a 0.56.0 defect, and it is worth
naming because an environmental failure in a version-verification run is exactly the thing
that gets misfiled as a version verdict. The offline probe needs no cluster, no
credentials and no vendor API, so it is the better instrument for *shape* — but it cannot
see RBAC provisioning, which lives in `deploy/authsecretrbac.go` and only exists in a
cluster. Shape offline; RBAC live. The live evidence above therefore covers **4 of the 25**
apiKey kinds, and that is the honest width of the claim.

`scripts/assert_auth_crds.py` is now wired into `pin_verify.sh` so the in-cluster half is
asserted on every future pin move rather than depending on someone remembering.

### Two things NOT to carry out of this, both from peer sessions

**"A provider bump cannot silently re-render your CRDs" is NOT established.** It was
reported from a 0.52.0 → 0.56.0 in-place upgrade showing 12 of 12 CRDs with unchanged
`resourceVersion`, and the reporting session then retracted the mechanism: oasgen-provider
read the code and `regenerate-on-upgrade` defaults to true while `generatorChanged`
returns true unconditionally when the stored `generatorBuild` is empty, so no branch
produces that result. Whether the re-render fired and was a byte-identical no-op apply, or
never fired at all, is open. Do not rely on either.

**What survives, and it is the part that shaped the method here:** under *both* of those
cases an upgrade-and-diff would show unchanged CRDs, so it cannot distinguish "nothing
changed" from "nothing was re-rendered". The CRD-shape test therefore has to be a **fresh
render per tag**, which is what the table above is. keycloak-provider-kog then refined the
discriminator with a measured counter-example: an in-place upgrade *does* regenerate a CRD
when that kind's OAS asset hash moves — a keycloak CRD went to `generation: 2` on a
combined provider-and-asset bump. So the question is whether the OAS hash moved, not
whether the upgrade was in place; for a provider-only bump, fresh-render-per-tag remains
the right instrument.

---

## Appendix — the 0.27.1 → 0.34.0 pin move, and the evidence behind it

**The move was made, and the pin has since gone further.** 0.34.0 is where the
Kubernetes floor rose from 1.33 to 1.36 — a real cost passed to users, taken for the
two fixes below — and that is why this appendix is about 0.34.0. The pin is now
**0.36.0**, which costs nothing more in cluster version (the floor is unchanged
through 0.37.0) and is required for `profile/AiKey`: 0.35.0 to parse `profile.json`
at all, 0.36.0 for oasgen#236. See [release](release.md#compatibility).

What follows is the evidence the 0.34.0 decision rested on, kept because the
reasoning is what makes it reviewable.

We used to pin **0.27.1**. Two fixes we depend on land above it:
[#225](https://github.com/krateo-platformops/oasgen-provider/pull/225) (the
`resourceHash` gate, released in 0.33.0), which is what makes the
`status.error` field appended on 2026-10-27 actually reach CRDs that already
exist, and [#227](https://github.com/krateo-platformops/oasgen-provider/pull/227)
(per-verb `oasPath` reaching the controller — the #220 that keeps CloudServer's
create unreachable), heading for 0.34.0.

Moving the pin means deciding whether the 27 GA resources need re-verifying.
Most of the span is fixes, but oasgen-provider flagged two changes with real
behavioural surface:

1. **The built-in collision guard (0.32.0)** — already paid for. `ScheduledJob`
   exists because of it; see `KIND_MAP` in `scripts/generate_restdefinitions.py`.
2. **Path-item parameters becoming visible (0.32.0)** — this one *changes
   generated CRDs*, but only for documents that declare `parameters` on the
   **path item** rather than on the operation.

**Point 2 is measured, not reasoned about, and the answer is zero.** Across
every vendored document, counting `paths./x.parameters` (path item) against
`paths./x.get.parameters` (operation):

| | path items declaring `parameters` | operations declaring `parameters` |
|---|---|---|
| All 12 generated-from documents | **0** | 220 |
| `auditing.json` (vendored, not consumed) | 0 | — |

Aruba declares parameters on the operation, every time, in all 13 documents. For
comparison, oasgen's own 0.32.0 notes cite Keycloak declaring them on 273 of 274
path items. So **the path-item change cannot alter our generated CRDs** — not
because the change is small, but because our inputs never use the construct.

So of the two flagged changes, one is **ruled out by evidence** (path-item
parameters — our documents don't use the construct) and the other is **already
paid for** (the collision guard). On today's information the span therefore
carries **no unbounded CRD-shape risk** for the 36 resources, with exactly one
deliberate exception: #225's one-time regeneration — which is the change we
*want*, since it is what makes the `status.error` append take effect on CRDs
that already exist.

That is a much smaller thing to weigh than "27 GA resources may need
re-verifying", which is where this started.

It does **not** amount to "nothing changes", and the two must not be run
together. Zero path items removes a *known* risk; it does not demonstrate the
regeneration is a no-op. That needs
`oasgen-render` run at both versions and compared, with the output captured so
the comparison is demonstrably performed rather than inferred from an empty
`git diff`. `openapi/profile.json` is the one to look at first — vendored
2026-10-27, it has never been through generation on any version, so a diff
attributes nothing about it to the upgrade; generate it at both to separate
"this document is new" from "this version changed it".

### What upgrading actually does to existing CRDs

oasgen-provider's 0.33.0 release note (amended in their #235 — point at the section
on `main`, not the originally released text, which omitted this) records the
behaviour we depend on:

> **Do values actually travel down those paths? Measured 2026-11-12, read-only.**
> `verify_status_fields_exist_in_response_schema` proves the path exists in the response
> *schema* (88 declarations across 33 kinds, all present). It cannot show that anything
> arrives. `scripts/status_field_census.py` reads live resources instead:
>
> ```
> kinds with a parameterless findby and declared fields   23
> of those, kinds with a resource to read                  7
> identifier field present in all declared paths         7 of 7, zero gaps
> ```
>
> **The error-path fields are reported as untestable, not as absent.** The dominant triple
> across 33 kinds is `{metadata.id, status.error, status.failureReason}`, and the vendor
> sends the latter two only when a resource has FAILED — so their absence on a healthy
> resource is correct. Counting them as missing would have reported "2 of 3 never
> populated" and read as a defect.
>
> **Still unmeasured, stated rather than omitted:** 16 kinds have no live resource to read
> (most would be billable to create), and the error-path fields would need a resource
> deliberately broken.

* appending to `additionalStatusFields` was accepted and **silently did nothing**
  before #225, and `includedSpecFields` the same — which is why our
  `status.error` append needs the pin to move to take effect;
* on upgrade, expect a **one-time CRD regeneration per RestDefinition**. It is
  expected, it happens once, and it is the thing that finally applies spec changes
  previously accepted and dropped;
* an appended entry now reaches an **existing** CRD: `resourceHash` covers the whole
  of `spec.resource`, so the append changes it, `Observe` reports drift and `Update`
  regenerates. No manual step and no delete-and-recreate — which matters, because
  delete-and-recreate was previously the only route and it destroys the CRD and every
  CR of that kind.

One operational caveat worth repeating to anyone doing the upgrade: the regeneration
happens on the **next reconcile**, not at apply time. On the default 3-minute poll, an
operator who applies and immediately inspects the CRD sees the old schema and may
conclude it is stuck. It is not.

Reproduce the table with:

```sh
python3 - <<'EOF'
import json, os, sys
sys.path.insert(0, "scripts")
from providers import CONFIGMAP_PROVIDERS
VERBS = {"get","put","post","delete","patch","head","options","trace"}
for prov, fn in sorted(CONFIGMAP_PROVIDERS.items(), key=lambda kv: kv[1]):
    d = json.load(open(os.path.join("openapi", fn)))
    pi = sum(1 for _, i in (d.get("paths") or {}).items()
             if isinstance(i, dict) and i.get("parameters"))
    op = sum(1 for _, i in (d.get("paths") or {}).items()
             for v, o in i.items()
             if v in VERBS and isinstance(o, dict) and o.get("parameters"))
    print(f"{fn:<32} path-item={pi:<4} operation={op}")
EOF
```

## Appendix — the 0.54.1 → 0.61.0 pin move (2026-11-12)

**Why this move happened without oasgen#512.** The 0.54.1 hold existed so that one pin move
could also delete `VIEW_NARROWING_FINDBY_QUERY`, the local stand-in for #512's refusal. On
2026-11-12 Diego parked #512 — the confirmed queue is #614 → #617 → #543 → #598 → #563 → #550
and #512 is not in it — so waiting no longer bought a single clean move, it only grew the gap.
The gap had reached seven releases, with three breaking changes in 0.57.0 alone.

**The exclusion is KEPT in this move, deliberately.** It comes out later as its own change.
The reason is not caution, it is separability: if the bump and the removal land together, a
failure afterwards has two candidate causes and cannot be attributed. We are the only consumer
that can run the experiment at all — findby in 36 of 36 kinds, `configurationFields` in 36 of
36, against nova's 0 and 0 — so a muddled result here is not recoverable from anyone else's
corpus. The maintainer asked for the same split independently. `generate_restdefinitions.py`
now records that the coexistence is expected, so it is not deleted later as redundant.

### The CRD-shape axis, fresh render at the tag

`tests/probes/fleet_parentdefault_probe_test.go` in a detached worktree at `0.61.0^{}`:

```
definitions rendered: 36   render failures: 0   stamped `default: {}` paths: 0
CONTROL stamped paths (flag UNSET, must be > 0): 1
TestFleetAuthShape: checked 36   mismatches 0   NOT checked 0
```

The control line is the point. A fleet zero from this probe means nothing unless the control
reads greater than zero, because two earlier versions of it produced a clean fleet result from
a dead instrument.

### The reconcile axis, released images, no overrides

`scripts/pin_verify.sh` with `OASGEN_VERSION=0.61.0` on a disposable GKE cluster:

```
images actually running: oasgen-provider:0.61.0 x1, rest-dynamic-controller:0.61.0 x4
RESULT: 4 resources created and observed
  drift Vpc/ga-ns-vpc: ok     drift Subnet/ga-ns-subnet: ok
  drift SecurityGroup/ga-ns-sg: ok    drift SecurityRule/ga-ns-sr: ok
4/4 deleted -- residue check: leftovers = 0
transport census: 58 attempts, 54 ok, 0 transport failures (0.0%), 4 HTTP errors
auth-CRD shape: 4/4 OK, methods=['apiKey'] fields=['header','tokenRef','valuePrefix']
PIN_VERIFY_RC=0
```

All four drifts corrected, including `SecurityGroup`, which was SKIPPED at 0.52.0.

**Two failed runs preceded that one, and neither was a version finding.** The first died on a
GKE quota — three clusters is the per-zone maximum and europe-west3-a was full of other
sessions' clusters — and the second on an unset `PROJECT`, which the chain fixture declares
empty so it is never committed. Recorded because an environmental failure inside a
version-verification run is exactly the thing that gets misfiled as a version verdict, and the
0.56.0 appendix had to say the same thing about a `kind create` that failed under load. Both are
now preflights: the zone cap is counted before the create, and the first run also exposed a
defect in the new code — with `KEEP=1` and a failed create, teardown announced a cluster that
did not exist.

### Verification moved off the laptop

This is the first pin move not measured on `kind`. Diego's 2026-11-12 directive is to stop
building kind clusters on the shared laptop: seven at once took the load average to 148 and
crashed the Docker VM, and that crash is what left `kind-aruba-110` — which holds the only copy
of the client credential — exited for 27 hours. `pin_verify.sh` gained
`CLUSTER_PROVIDER=kind|gke`; `kind` remains the default. The credential is still piped
cluster-to-cluster and still never touches disk.

### What this move does NOT cover

- **`secretRef` is not exercised.** It appears in 1 of 36 definitions
  (`database/databaseuser.yaml`) and the free network chain uses none, so 0.57.0's
  `secretrbac!` change is unverified *here*. azuredevops-provider-kog verified it on shipped
  0.57.0 against their own vendor — 25 RDs, adoption passing, 0 occurrences of the
  `missing but was expected to already exist` hard error — and stated two limits: they asserted
  drift at the vendor rather than waiting on `Synced=True`, and it is one kind with a scalar
  ref on one vendor. Our harness has the same first gap: `ga_chain.py` asserts ground truth
  upstream and never reads `Synced`.
- **Adoption is not exercised at all.** `ga_chain.py` has no pre-create-at-vendor path, so
  nothing here tests the defect issue 540 describes.
- **0.60.0 and 0.61.0 carry no per-change triage.** 0.57.0's three breaking changes were
  triaged; these two were read only at release-note level. 0.60.0 repairs a 0.59.0 deploy
  defect (the restart gate never fired and the apply erased what it wrote, issues 599+595) and
  0.61.0 fixes oasgen#576, where a failed instance list read as zero instances and the
  `restresources-still-exist` finalizer could be removed while instances existed.


## Appendix — the 0.61.0 → 0.63.1 pin move (2026-11-13)

**Why this move was not optional.** 0.63.1 fixes a permanent schema latch: on the Create
path — taken when the generated controller's Deployment is absent — the reconciler advanced
`status.oasHash` **without having rendered**. Every subsequent Observe then compares the live
document against the already-advanced hash, finds no drift, and the CRD keeps its old schema
indefinitely **while the RestDefinition reports Ready**. The affected span is every tag from
**0.45.0 through 0.63.0**, so the 0.61.0 pin was inside it and moving *backwards* would not
have helped.

`scripts/check_oas_drift.py` cannot see this. It compares our vendored documents against
upstream; the latch is a disagreement between the CRD and the document.

### Did we have a latch? No — 34 of 34

`scripts/latch_check.py` recomputes each stored hash from the cluster's own ConfigMaps.
`compositeOASDigest`'s inputs are exactly the `oasPath` string and the document bytes, so the
value is reproducible without any version information.

```
45-day-old cluster: definitions 34   AGREES 34   MISMATCH 0   not checkable 0
```

Confirmed a second way, independently: the fresh 0.63.1 cluster computed
`network.json -> c270bd2dbb0a8c25…`, **identical** to the stored value on the 45-day-old
0.52.0-era cluster. That also demonstrates empirically that the hash carries no version
information — two clusters eleven releases apart agreeing on the same document.

The evidence survived only because that cluster's oasgen controller sits at **0/0 replicas**:
nothing had reconciled since 2026-10-29. A re-render stamps the current hash and would have
cleared a latch before it could be observed — `generatorChanged` returns true unconditionally
when `generatorBuild` is empty, which is the state of all 34 there.

### Both axes at 0.63.1

```
shape       36 rendered, 0 failures, 0 stamped `default: {}`, CONTROL 1
            auth shape 36 checked / 0 mismatches / 0 not-checked
            plumbing v1.60.0 (up from v1.33.0 at 0.61.0)
reconcile   released 0.63.1 images x1 provider + x4 rdc, no overrides
            4 created and observed, 4/4 drift corrected
            4/4 deleted, each verified 404 at the vendor, residue 0
            58 attempts, 54 ok, 0 transport failures, 4 HTTP errors
            auth-CRD 4/4 OK   PIN_VERIFY_RC=0
```

The **plumbing jump v1.33.0 → v1.60.0** is the largest since 0.53.0, which stamped
`default: {}` on 240 optional object paths. The shape probe says it does not recur, and the
control reading 1 is what makes that zero mean anything.

The transport census is **identical to 0.61.0's** — 58 / 54 / 0 / 4 — so nothing moved in the
call path either.

### What this move does NOT cover

- **0.63.0's breaking `not` enforcement is a no-op here, measured:** zero `not` nodes in all
  13 documents, with a planted control proving the walker finds them. That census is what the
  0.63.0 release notes cite as "six consumer corpora (96 documents): zero affected".
- **`VIEW_NARROWING_FINDBY_QUERY` is still kept.** oasgen#512 remains parked; removing the
  exclusion stays a separate change for the separability reason in the 0.54.1 → 0.61.0
  appendix.
- **A correction worth recording:** 0.63.1's release notes say the fix does not clear an
  existing latch. That sentence is **wrong** and was corrected upstream after the tag was cut;
  an upgrade crossing a version boundary *does* clear a latch, because `generatorChanged` is
  OR'd into the drift inputs and returns true when `generatorBuild` is empty. The annotated
  tag carries the wrong sentence permanently.


## Appendix — the 0.63.1 → 0.64.0 pin move (2026-11-13)

**Why this move fixes something we actually carry.** `LoadBalancer` (findby + get) and
`AiKey` (no POST published) declare no create verb — both legitimate, because Aruba
publishes no POST for either. Before 0.64.0, when findby did not match, the runtime called
Create, found no create action, and **returned nil, which reports the create as
SUCCEEDED**. It then recorded a Normal `CreatedExternalResource` event reading *"Successfully
requested creation of external resource"*, once per poll, forever, for a resource that does
not exist and never will. 0.64.0 turns that false success into an honest refusal.

### The rows, measured on shipped 0.64.0

Nobody else can produce these: per the maintainer, these two are the only consumer
instances of the no-create shape anyone has. A CR was applied for each, naming a resource
that does not exist upstream.

```
LoadBalancer/example-loadbalancer and AiKey/example-aikey, identically:
  cond Ready=False  reason=Creating
  cond Synced=False reason=ReconcileError
       msg=create failed: no create action is declared for this resource:
           no create verb, no dispatch verb and no createApiRef
  event Normal/AbsenceInferredFromUnmatchedListing
  event Warning/CannotCreateExternalResource

vendor state: loadBalancers 0 -> 0,  aiKeys 0 -> 0   UNCHANGED
```

The experiment is **safe by construction**: neither kind declares a create verb, so no
create request can be built. The absence of the verb *is* the safety property — and the
0 → 0 collection counts measure it rather than assuming it.

The message enumerates all three escapes — no create verb, no dispatch verb, no
`createApiRef` — which is the same predicate `scripts/validate.py` encodes in
`verify_create_absence_is_declared`. Pleasing to have the runtime state it rather than a
consumer infer it.

### What these rows found upstream

The release notification said the reason would be `NoCreateVerbDeclared`. **It appears
nowhere** in either CR. Reported, and the maintainer traced it: the runtime's own
create-failure path calls `SetConditions(condition.Creating(), ...)` on `TypeReady`, and
`SetConditions` upserts **by type**, so the provider's earlier write was replaced on every
reconcile. The reason was **inert and shipped inert**. Removed after 0.64.0, along with the
dead constant. Their own framing of the cause, kept because it generalises: *checking one
path for an overwrite and not its sibling is the whole defect* — #636 had been restructured
to avoid exactly that, one code path over.

So this pin ships a version whose announced condition reason does not exist. The behaviour
is right; only the reason string was fiction.

### Both axes at 0.64.0

```
shape       36 rendered, 0 failures, 0 stamped `default: {}`, CONTROL 1
            auth shape 36 checked / 0 mismatches / 0 not-checked
            plumbing v1.60.0 (unchanged from 0.63.1 -- no jump to re-examine)
reconcile   released 0.64.0 images x1 provider + x4 rdc, no overrides
            4 created and observed, 4/4 drift corrected, 4/4 deleted, residue 0
            58 attempts, 54 ok, 0 transport failures, 4 HTTP errors
            PIN_VERIFY_RC=0
```

**The transport census is identical across 0.61.0, 0.63.1 and 0.64.0** — 58 / 54 / 0 / 4 on
all three. A stability claim no single run supports.

### Two limits of the instrument, stated rather than omitted

- **The controller-readiness gate reported a timeout while the rows were being produced.**
  It waited on Deployment names guessed as `arubacloud-network-loadbalancer-controller`
  and `arubacloud-profile-aikey-controller`; both timed out after 420s, yet the CRs
  reconciled and produced the conditions above. So the controllers ran under names the gate
  did not know, and it printed "rows are not measured" while they were. The rows are real;
  that gate was not measuring what it claimed.
- **Event counts are unknown.** The `{.count}` jsonpath came back empty, so each event is
  known to have fired at least once and no more than that.

### Getting here cost two failed attempts, both environmental

The first run died on `Quota 'SSD_TOTAL_GB' exceeded. Limit: 500.0 in region europe-west3`
— a **regional** quota that node boot disks consume, which the per-zone cluster-count
preflight does not see. It left a cluster at `status=ERROR` still holding its node quota.
Both are now guarded: the regional headroom is measured before the create, and a failed
create is deleted regardless of `KEEP`. Recorded because an environmental failure inside a
version-verification run is exactly the thing that gets misfiled as a version verdict.

## Appendix — the 0.64.0 → 0.65.0 pin move (2026-11-14)

Nothing in 0.65.0 fixes a defect this fleet has. The merged set is #644 (marking arms that are
permanently the only coverage), #645 (removing the inert `NoCreateVerbDeclared` condition), #646
(`status.resolvedResolversDigest`, gated on an update verb carrying a `secretRef`), #649 (the
controller half of rotation detection) and two indirect otel bumps. So this is a currency move,
and the interesting part is not the verdict but three predictions staked **before** the runs.

### Three falsifiable predictions, three corpora, one release

`#646` adds a status field gated on `hasUpdatableSecretRefResolver`. Three KOG fleets staked a
number in advance:

| corpus | prediction | what it tests |
|---|---|---|
| **ours** | the field on **0 of 36** CRDs | the gate's SCOPE |
| azuredevops | exactly **4 of 25**, named kinds | that it counts correctly at scale |
| openstack-ironic | **must appear** on their node CRD | that the positive case exists |

Ours is the discriminating one, and only because of an awkward shape: `DatabaseUser` carries a
`secretRef` with **no update verb**. Under the documented update-verb gate it gets nothing; under
a looser any-`secretRef` reading it would gain the field. So our single number separates two
readings that no other corpus can — azuredevops's 21 non-`secretRef` kinds answer the same either
way. Measured: **0 of 36**, so the gate is the update-verb one as documented.

### What the detector control cost, and why it is in the record

The first run of that check had a control proving the **corpus was queried** — 36 managed CRDs
read — and no control proving the **detector worked**. For a prediction whose expected value is
*absence* that is the wrong way round: a detector with a typo returns 0 and **confirms** the
prediction, where a positive prediction would fail loudly. The gap was pointed out after that
cluster had been torn down, so the control moved into the upgrade run, where the same code path
had to find `observedGeneration` and `conditions` on all 36:

```
detector at 0.64.0   observedGeneration 36/36   conditions 36/36   digest 0   CONTROL PASSED
detector at 0.65.0   observedGeneration 36/36   conditions 36/36   digest 0   CONTROL PASSED
```

Until those read 36, the zero was recorded as *"the detector saw nothing"* rather than *"the field
is absent"*. The rule that came out of it: **take the control reading in the same query as the
measurement, because the resource may not exist later.**

### Blast radius of the `default: {}` suppression: 2 of 36

`TestFleetParentDefaultStamping` has always reported 0 stamped paths with a control at 1, which
shows the suppression works but not across how many shapes. `TestFleetParentDefaultBlastRadius`
(added here) answers that by re-rendering each definition's already-rendered spec schema through
`crdgen` with `NoParentDefaults` **unset** and counting the stamps crdgen itself produces:

```
definitions examined 36   not checked 0
kinds with >= 1 eligible parent: 2     SecurityGroup 1, Vpc 1
TOTAL eligible parents (blast radius): 2
```

So if the toggle ever regresses, exactly `Vpc` and `SecurityGroup` would start showing a
`properties: {}` their authors never set — and only `Vpc` has resources in the wild, being the
kind the free chains create. A regressed stamp is irreversible per CR: the apiserver applies the
default on reads from etcd.

**A first attempt counted this statically from the OAS documents and returned 0** — contradicted
by `Vpc`, which the probe's own control proves eligible. The walk required an explicit
`type: object` on the parent, which these documents omit on a `$ref`'d object and the renderer
supplies. It was discarded rather than patched, and the counterfactual is the reason: patched into
agreement about `Vpc`, it would still have missed `SecurityGroup`, reporting **1 of 36 with a
green control** — worse than the original error, because the agreement is what gets cited.

### The upgrade path, which no earlier pin move measured

Every pin move before this one built a fresh cluster, so every result described a clean install
and none described what a user upgrading actually gets. Measured in place, 0.64.0 → 0.65.0, all
36 definitions, released charts, regeneration knob at its default:

```
served-version set after is a SUPERSET of the set before : HELD
  kinds that disappeared entirely   0
  kinds that lost a served version  0
  kinds whose storage version moved 0
  CRD JSON byte-identical before vs after   36 of 36
```

**What this run does not establish**: whether the re-render ran at all. Both tags ship plumbing
v1.60.0, so the rendered output is identical and the applies are no-ops — and a no-op apply does
not bump `resourceVersion`, which is what the instrument watched. The field that records the
decision is `status.generatorBuild` on the RestDefinition; this run snapshotted the CRDs the
decision *affects* rather than the objects that *record* it. Effect measured and nil; occurrence
unmeasured. The live counter in that run also read `-1` for all 40 ticks — environment variables
passed *after* `python3 -c` instead of before it — so the superset assertion was recovered offline
from the saved snapshots rather than computed in the run.

The dangerous case is therefore an upgrade whose generator output **differs**, which means one
that moves plumbing or crdgen rather than merely the provider version.

### Transport census, fourth consecutive tag

```
19 API call attempts, 18 ok, 0 transport failures, 1 HTTP error
```

Identical to 0.61.0 and 0.64.0 on the same adoption chain. A number that has not moved across
three minor versions is a stronger signal than any single green run, because it would catch a
change that broke one call and fixed another.

## Appendix — why 0.66.0 is skipped (2026-11-14)

0.66.0 does the thing three releases had been working towards and breaks the same two kinds doing
it. Both halves are measured on released images, on a cluster built for the run.

### What it fixes

`#664` adopts `ResultCreator`, so a create that was never requested stops reporting success. On
`LoadBalancer` and `AiKey` — the only consumer instances of the no-`create`-verb shape anyone has:

```
Ready=False  reason=NoCreateVerbDeclared
Synced=False reason=NoCreateVerbDeclared     <- the reason now survives on BOTH
krateo.io/external-create-succeeded : ABSENT
CreatedExternalResource             : 0 occurrences in the whole run
vendor collections                  : loadBalancers 0 -> 0, aiKeys 0 -> 0
```

At 0.65.0 the same two read `Ready=False/Creating` + `Synced=False/ReconcileError`, because the
runtime overwrote the provider's reason. The condition announced in 0.64.0's notes stops being
fiction here.

### What it breaks

```
watch deliveries in 11 minutes      LoadBalancer 2839      AiKey 3918
annotation present / absent         1415 / 1424            1955 / 1963
rate                                250-355 per minute per object, flat
distinct condition states seen      one, plus (none) at create and Deleting at teardown
Observe events (AbsenceInferred)    15:39, 15:41, 15:44, 15:47, 15:50 -- the 3-minute resync
controller pass lines               "event":"create" x5,  "observe" x0
create passes per second            ~2 (LoadBalancer), ~1.5 (AiKey) -- one per write PAIR
```

So the conditions are stable and correct while the annotation churns three orders of magnitude
faster than the resync. The trigger is an `OnDelete` watch registered on
`krateo.io/external-create-pending` (`unstructured-runtime` `builder/options.go:61`), which fires
a **Create** event directly: clearing the annotation re-enters the create path, which sets it
again. `#664` closed the cycle — the pre-0.64.0 branch returned an *error*, which took the
workqueue's failure path and its exponential backoff, and `Requested:false` with a nil error
means the pass succeeds, so the backoff that had bounded this is gone.

A second consequence: `pending` is present with `succeeded` and `failed` both absent for roughly
half of the cycle, so `meta.ExternalCreateIncomplete` returns true **intermittently** — which
matters because checking once and seeing it absent is not evidence of being unaffected.

### Two instrument corrections, kept because the numbers are unusable without them

**A watch cannot distinguish a stable condition from one rewritten identically.** The apiserver
no-ops a write that changes nothing, so a quiet watch is consistent with "no writes attempted"
and "identical writes discarded". The conditions are measured stable; the *absence of rewrites*
is not measured.

**The log capture window was ~1 second, not the 120 it was written for.** `kubectl logs
--since=1s` **without `-f`** is one-shot: it fetched a second of history and exited, so the
`sleep 120` waited on nothing. Reported as "4 log lines in ~120s" it would have understated the
defect by two orders of magnitude and read as an idle controller. What caught it was the
per-second histogram showing **one** distinct second, which a 120-second capture cannot contain.
The pass **type** — the decisive finding — does not depend on window length; the rate is a
snapshot consistent with the independently measured write rate.

### Why skipping rather than taking it

0.66.0 also carries fixes confirmed on other consumers' vendors: `#668`'s rotation loss on a
pending update and `#669`'s map-list latching. Those are real and we do not have them. But the
write loop lands on two kinds we ship samples for and document, and the fix is one release away,
so waiting costs less than taking a loop whose symptom is invisible in the CR.

## Appendix — the 0.65.0 → 0.67.0 pin move, skipping 0.66.0 (2026-11-14)

0.66.0 and 0.67.0 are one story: the first makes our two no-`create`-verb kinds report honestly
and charges a write loop for it, the second removes the loop and keeps the honest report. Both
halves measured on released images; the 0.66.0 appendix above has the defect.

### The two kinds, before and after

```
                        0.65.0                    0.66.0                 0.67.0
Ready                   False/Creating            False/NoCreateVerb…    False/NoCreateVerb…
Synced                  False/ReconcileError      False/NoCreateVerb…    False/NoCreateVerb…
watch deliveries/11min  --                        2839 and 3918          18 and 18
annotation churn        --                        1415 on / 1424 off     none; both stable
create annotations      pending (re-stamped)      pending (churning)     pending + not-requested,
                                                                         same timestamp
CreatedExternalResource once per poll (<0.64.0)   absent                 absent
vendor collections      0 -> 0                    0 -> 0                 0 -> 0
```

`18` against `2839` is the same instrument over the same window, so the loop is **gone** rather
than quieter. Transitions land three minutes apart — the resync — instead of twice a second.

**What the fix's shape bought, which is more than quiet.** v1.17.1 closes `pending` with a second
timestamp (`external-create-not-requested`) instead of deleting it, so the `OnDelete` watch that
drove the loop never fires — there is nothing left to rate-limit. And the CR now carries a
**positive record that a create was deliberately not requested**, where before 0.64.0 that state
was indistinguishable from a create that had succeeded. An absence replaced by readable evidence.

### Measured versus inferred

Stated because the distinction is the whole value of the run:

* **Measured:** the condition pair, both annotations and their timestamps, the delivery counts,
  the three-minute cadence, the absent event, the unchanged vendor collections.
* **Inferred:** that `meta.ExternalCreateIncomplete` now reads false. A Go predicate is not
  readable from a CR; what the run observes is its *consequence* — passes once per resync rather
  than continuously, which a true predicate would have prevented by re-entering recovery.

### What it closes beyond this repo

oasgen#660 — a child stuck at `Ready=False/Creating` taking `childhealth`'s `childConverging`
default, so a composition containing it converges forever with no failure signal — is closed for
these two kinds, and **the parent's own condition has now been observed** rather than inferred.

> **Runtime verification (2026-11-18).** The paragraph that stood here said the composition
> itself had *not* been observed at 0.67.0 and that the parent's verdict followed from two
> separately measured halves — 0.67.0 emitting `NoCreateVerbDeclared`, and core-provider
> 2.13.96 (#496) mapping that reason to `childFailed`. **That reasoning was right and is now
> superseded by a run.** The halves are left stated above because the inference was sound and
> a reader comparing the two should see what was inferred and what was then measured.

> **Still the only observation, and both halves re-checked at the pin (2026-11-22).** The run
> above is at **0.67.0 with core-provider 2.13.114**, and the pin has since moved to 0.84.0.
> Rather than spend a cluster re-observing it, both halves were read at source:
> oasgen-provider confirmed `ReasonNoCreateVerbDeclared` is unchanged at `condition.go:362`
> on the 0.84.0 tag — with a **control at 0.67.0**, where the string also appears, so the
> grep is known to work on the version that was measured — and core-provider diffed
> `childhealth.go` across `2.13.114..kp/main`, where the arm matching this reason is 36 lines
> at both tags with an **empty diff**, both ending in `return is(childFailed)`.
> **That is a reason not to re-run; it is not a measurement at the new pin.** Neither side's
> code changed between the observation and the current pin, which is a different and weaker
> statement than having observed the parent at 0.84.0 — cite it as such. A re-run is the only
> thing that would close the gap, and it remains unrun.

Measured on a disposable GKE cluster with a probe-only composition
(`tests/compositions/no-create-rollup`, never shipped) rendering one `LoadBalancer` — no
create verb — alongside one `Vpc` that reconciles, so the parent's message has to *name* a
child rather than merely be false:

```
=== PARENT (ArubaNoCreateRollupProbe/no-create-rollup-probe) ===
type=ChartRenderable status=True  reason=Renderable
type=RBACComplete    status=True  reason=Applied
type=Ready           status=False reason=Unavailable
  message=managed children not healthy: loadbalancers/krateo-system/probe-lb
type=Synced          status=True  reason=ReconcileSuccess

=== CHILD loadbalancer/probe-lb ===
type=Ready  status=False reason=NoCreateVerbDeclared
type=Synced status=False reason=NoCreateVerbDeclared

=== CHILD vpc/probe-vpc ===
type=Ready    status=True reason=Available
type=Synced   status=True reason=ReconcileSuccess
type=Observed status=True reason=ResponseObtained
```

```
core-provider image      core-provider:2.13.112   (read from the IMAGE tag, not the chart)
core-provider-crds       2.13.112
oasgen pin               oasgen-provider:0.67.0
rest-dynamic-controller  0.67.0 on BOTH controllers
parent Ready transition  2026-11-18T10:22:49Z
```

The version is established twice over rather than by timing: `git ls-remote` at 10:22:20Z
showed no 2.13.113 tag, and core-provider tagged it at 10:27:23Z — after the transition above.

**The `Vpc` is absent from the parent's message**, which is the half a single broken child could
not have shown: the rollup names the failing child, not everything it manages.

And the status is self-describing in a way that made it readable without asking core-provider
anything:

```
managedChildrenCount:    4        the two resources plus their two Configurations
healthEvaluatedChildren: 2
unevaluatedChildren:
  noReadyCondition:      2        the Configurations, which carry no Ready condition
  assertedReady: 0   noEvidenceBelow: 0   notObserved: 0
unreadableChildrenCount: 0
```

`4 = 2 evaluated + 2 noReadyCondition`, and the arithmetic closes. A rollup reporting
"2 of 4 healthy" would have been technically true and useless.

**What this does NOT establish**, in core-provider's own framing, which belongs beside the
result: no composition this repo ships renders `LoadBalancer` or `AiKey` — verified, the one
chart under `chart/` renders `Vpc`, `Subnet` and `SecurityGroup` — so the user-visible
impact of this path today is **nil**. What the run establishes is the contract across the
rest-dynamic-controller → cdc boundary, not fleet coverage. The probe composition lives under
`tests/` and is never published, because shipping a child that can never be created would be a
worse artifact than the missing evidence.

### The other axes at 0.67.0

```
shape       36 rendered / 0 failures / 0 stamped `default: {}`, CONTROL 1
            blast radius 2 of 36 (SecurityGroup, Vpc), unchanged since 0.65.0
prediction A  resolvedResolversDigest on 0 of 36, detector controls observedGeneration 36/36
              and conditions 36/36, corpus control 36 managed CRDs
auth shape  36 Configuration CRDs asserted / 0 failures
chain       ADOPTED, CONVERGED, drift injected and corrected, delete verified 404, residue 0
transport   19 attempts / 18 ok / 0 transport failures / 1 HTTP error
            identical across 0.61.0, 0.64.0, 0.65.0 and 0.67.0
artifacts   chart, crds chart and both images verified here before the run, with a negative
            control (a chart that must not exist at 0.67.0 does not)
```

## Appendix — the shape axis at 0.83.1, offline (2026-11-18)

**The pin is 16 releases behind, not one.** 0.67.0 was pinned while waiting for oasgen#676
to land "alone"; it had in fact shipped in **0.68.0**, and the issue stayed open until
2026-11-18 08:33Z. oasgen's newest tag is **0.83.1**. This is the **first of three axes**
for that bump, and the only one that needs no cluster.

> **This appendix measures SHAPE ONLY.** Reconcile and in-place upgrade are NOT measured
> here, and nothing below licenses moving the pin on its own. What it establishes is that
> the CRDs this repo generates do not change between the two tags — which is the axis that
> would have caught 0.53.0's `default: {}` stamping, and the one whose regressions reach
> users through generated CRDs rather than through a controller log.

Rendered offline, in a detached worktree per tag, by copying
`tests/probes/fleet_parentdefault_probe_test.go` into each tag's
`internal/tools/render/` and running it against this repo's committed definitions. No
cluster, no vendor API.

```
                                              0.67.0      0.83.1
definitions rendered                              36          36
render failures                                    0           0
documents parsed (configmaps/)                    12          12
stamped `default: {}` paths                        0           0
CONTROL stamped paths, suppression flag UNSET      1           1   <- the zero is a real zero
blast radius (eligible parents if unsuppressed)    2           2
warning: identifier absent from findby items      18          18
auth shape                               36 OK, 0 failures   36 OK, 0 failures
                                         25 apiKey / 11 bearer   25 apiKey / 11 bearer
```

**Every one of the 51 reported assertion lines is byte-identical between the two tags**
(`diff` over the extracted lines, not an eyeball comparison of the summary figures).

Two things make the identical result worth something rather than merely reassuring:

* **The detector control fires.** With `NoParentDefaults` unset the probe finds 1 stamped
  path at both tags, so "0 stamped" is a measurement and not an instrument that cannot
  report a one. A zero from a detector never shown to detect a one is the recurring mistake
  this file keeps logging.
* **The auth-shape split is corroborated independently.** The render reports 25 `apiKey` and
  11 `bearer` kinds; a separate Python census over `openapi/*.json`, written from the OAS
  rather than from oasgen's code, reports the same 25/11 (8 documents `apiKey`, 5
  `http/bearer`, 0 `oauth2`). Two instruments, one answer.

**Provenance of the code that did the rendering**, because getting this wrong would have
produced a confident result from the wrong source:

```
clone     ~/krateo/krateo-oasgen-provider   origin https://github.com/krateo-platformops/oasgen-provider.git
          (two other local clones exist: one STALE on the same org -- it has no 0.83.1 tag --
           and one a personal fork on an unrelated account. Neither is a valid source for a
           pin measurement; see the hyphen trap below)
tag SHAs  verified against `git ls-remote` rather than trusted locally:
            0.67.0 -> f0fd1bf698ea   MATCH
            0.83.1 -> 8743a645542b   MATCH
```

The org hyphen matters: `krateo-platformops` carries these tags and `krateoplatformops`
has a same-named, non-archived repo with none of them. Earlier the same day, querying the
wrong source returned "no such version" for **0.67.0 itself** — the version running in
production — which is the only reason the instrument was suspected instead of the claim.

### What still has to be measured before the pin moves

* **reconcile** — released images on a disposable cluster, through the controller.
* **in-place upgrade** — 0.67.0 → 0.83.1 on a live cluster with CRs already present.
* **the path is not walkable in one step.** Four versions between here and 0.83.1 must be
  excluded, and `scripts/pin_verify.sh` now refuses them rather than documenting them (see
  `scripts/check_retracted.py`): **0.69.0** and **0.70.0** (duplicate on a status-write
  race), **0.77.0** (a create whose outcome is unknown stays `Ready=False/Creating`, and
  this corpus is the maximum-exposure case at 36 of 36 findby-addressed kinds), and
  **0.83.0** (tagged and never published — it fails at fetch and so enforces itself).
* **a floor appears if `partialFields` is ever adopted**: below **0.76.0** the
  RestDefinition CRD does not declare it, Kubernetes prunes it, and an update then sends
  each map WHOLE. Measured here: 0 of 36 definitions declare it today (control: 33 of 36
  declare `additionalStatusFields`), so there is no instance — by luck, not design.
* **#818, present from 0.75.0 through 0.83.1** (CORRECTED 2026-11-18: this said "from
  0.80.0", too narrow by five releases and wrong in the reassuring direction -- the
  boundary is the `unstructured-runtime` version, v1.21.1 clearing unconditionally and
  v1.22.0 guarding, which oasgen 0.74.0 and 0.75.0 ship respectively): a create answering 404 stamps
  `krateo.io/external-create-pending` and it never clears. Its exposure is a FRESH install,
  which is exactly what a bump-verification cluster is, so it will bite the measurement
  rather than steady state. Fixed only on oasgen's unreleased main (#825).

## Appendix — the reconcile axis at 0.83.1 (2026-11-18)

**Second of the three bump axes, and the one the pin decision turns on.** The shape axis
(previous appendix) said the CRDs do not change; this says the controllers reconcile.

Released images on a disposable GKE cluster in europe-west2-a, driven by
`tests/ga/chains/network-security.yaml` through the controllers — not an API probe:

```
images the chain actually ran against, read from the cluster:
  oasgen-provider                1 x ghcr.io/krateo-platformops/oasgen-provider:0.83.1
  rest-dynamic-controller        4 x ghcr.io/krateo-platformops/rest-dynamic-controller:0.83.1

RESULT: 4 resources created and observed
  drift Vpc/ga-ns-vpc            ok
  drift Subnet/ga-ns-subnet      ok
  drift SecurityGroup/ga-ns-sg   ok
  drift SecurityRule/ga-ns-sr    ok

teardown, reverse dependency order: all four deleted, EACH delete verified 404 at the vendor
residue check (ground truth): leftovers = 0, clean on attempt 1
transport census: 58 API attempts / 54 ok / 0 transport failures / 4 HTTP errors
chain exited 0
```

**The 4 HTTP errors are the 4 delete verifications**, which are 404 by design — checked
line by line rather than assumed from the count matching the resource count.

So at 0.83.1 the full GA bar holds for all four kinds in the chain: **create, observe,
drift injected and corrected, delete verified absent, residue zero.**

### oasgen#818 did not fire, and here is what that is worth

#818 (present from **0.75.0** through 0.83.1 -- CORRECTED from "0.80.0" on 2026-11-18,
see the release.md obstacle row for the runtime-version boundary; fixed in 0.84.0 by #825) stamps
`krateo.io/external-create-pending` on a create answering 404 and nothing clears it. Its
exposure is a FRESH install, which is exactly what this cluster was, so it was sampled
rather than hoped about: `scripts/create_pending_latch_check.py` ran every 20 seconds for
the life of the chain.

```
peak CRs sampled while alive : 4 of 4
latched                      : 0 at every sample
final sample                 : exit 2 (no CRs -- the chain had deleted them), not a pass
```

**What this does NOT establish.** Every create in this chain SUCCEEDED, and #818 needs a
create that answers 404. So the detector was never given a positive to find, and its
ability to report a latch remains **undemonstrated** — a zero from an instrument not shown
capable of a one is weaker than the number looks. What the run does establish is that
nothing in this chain's ordinary path produces the latch.

### What is still unmeasured before the pin can move

* ~~**in-place upgrade** — 0.67.0 → 0.83.1 on a live cluster with CRs already present.~~
  **MEASURED 2026-11-18, and to 0.84.0 rather than 0.83.1** — see the in-place upgrade axis
  appendix. Both halves pass. What remains unmeasured is the opposite half of the same
  question: a **fresh create at 0.84.0**, which this axis never performs.
* the path still has to skip 0.69.0, 0.70.0, 0.77.0 (retracted) and 0.83.0 (never
  published), all of which `pin_verify.sh` now refuses rather than documents.

## Appendix — the in-place upgrade axis, 0.67.0 → 0.84.0 (2026-11-18)

**The third axis, and the first time this repository has measured one.** It passes on both
halves. It also answers a question this document left open at the top of the 0.65.0 → 0.67.0
appendix, and it does so with a field rather than a better diff.

### The instrument, and the retraction it does not undo

This document says, and still says:

> under *both* of those cases an upgrade-and-diff would show unchanged CRDs, so it cannot
> distinguish "nothing changed" from "nothing was re-rendered"

**That retraction stands. What changed is that there is a discriminator outside the diff.**
oasgen-provider named it: `status.GeneratorBuild` is compared by `restdefinition.go` as the
**fifth** drift trigger, the generator being the one input nothing else hashes —

```go
// restdefinition.go:640-648
if e.genCfg.generatorChanged(cr.Status.GeneratorBuild) {
    return e.observeDrift(cr, "the provider that generated this CRD has been upgraded; regenerating the CRD")
}
```

so **if the build moves, a re-render demonstrably happened**, and if it does not move while
the provider version did, the CRD was left on the old generator while the RestDefinition
kept reporting `Ready` — oasgen-provider#453.

**This also closes the "is open" above.** That passage reasoned about the case where the
stored `generatorBuild` is *empty*, where `generatorChanged` returns true unconditionally.
Here it was **not** empty, and both readings exist:

```
before   0.67.0-f0fd1bf698ea9e44d8206c3ac2fb1f5164768c84     all 4 RestDefinitions
after    0.84.0-de67f828b6a4831d7862f07c8c57df8c78f9c90b     all 4 RestDefinitions
```

**So the re-render FIRED, and it was a byte-identical no-op apply** — all eight CRD schemas
hash the same before and after (sha256 over the schema only; a whole-object hash moves for
reasons that are not a re-render). Of the two possibilities the passage left open, it is the
first. The fresh-render-per-tag method was still the right call, because the discriminator is
a status field the offline method never has.

### The snapshot half

```
RestDefinitions      4/4 Ready=True after, generatorBuild moved on 4/4
CRD schemas          8/8 byte-identical (securitygroups, securityrules, subnets, vpcs
                     and their four Configuration CRDs)
CRs                  4/4 survived with the SAME uid, the same spec key sets, the same
                     top-level spec keys, Synced=True and Ready=True, generation still 1
storedVersions       unchanged on all 8 -- no stored object needs a migration
```

`generation` still 1 is worth its own line: **nothing rewrote a spec.** The object the
controller re-read is the object the old stack stored.

### The behavioural half, on the CRs the old stack created

Run through `scripts/ga_chain.py --existing`, which observes CRs an earlier run left behind
instead of creating them — because creating them would measure a fresh CR and report it as a
survivor.

```
4 resources observed (pre-existing)
drift corrected      Vpc, Subnet, SecurityGroup, SecurityRule -- 4/4
deletes verified     4/4 -> 404 at the vendor, each by its own URL
residue              attempt 1: leftovers = 0, clean
transport census     54 attempts, 50 ok, 0 transport failures, 4 HTTP errors
chain exit           0
```

The 4 HTTP errors **are** the four intentional 404s from delete verification; the census
counts them, and a reader who does not know that will misread the line.

### A window nobody had named: the controllers roll separately from the provider

Ten seconds after `helm upgrade` returned:

```
oasgen-provider                               oasgen-provider:0.84.0
arubacloud-network-vpc-controller             rest-dynamic-controller:0.84.0
arubacloud-network-subnet-controller          rest-dynamic-controller:0.67.0   <--
arubacloud-network-securitygroup-controller   rest-dynamic-controller:0.67.0   <--
arubacloud-network-securityrule-controller    rest-dynamic-controller:0.67.0   <--
```

**Three controllers on the old rest-dynamic-controller while the CRDs had already been
re-rendered.** It closed on its own — all four read 0.84.0 ten minutes later — but a
snapshot that does not record images cannot tell a closed window from one that never closes,
and the second is a stuck roll. `upgrade_snapshot.py` now records every Deployment's images
and ready replicas, and the diff **fails** when an image does not carry the target version.

### What arrived with the upgrade: `krateo.io/unmodelled-keys-reported`

New on all four CRs, absent before (measured, not assumed — the before-snapshot records
annotations):

```
Vpc            gen=1;metadata=category,createdBy,creationDate,id,ownerId,project,updateDate,updatedBy,uri,version
Subnet         gen=1;metadata=<same>;properties=vpc
SecurityGroup  gen=1;metadata=<same>;properties=vpc
```

This is the unmodelled-key warning (oasgen-provider#725) recording itself per CR, and it is
a real gain: it names vendor response keys **the CR's `spec` does not carry**, which is
otherwise a manual audit across 36 kinds.

**That qualifier is load-bearing, and this paragraph lacked it until 2026-11-18 (UTC;
local clocks had rolled past midnight, and every timestamp in this document is UTC).** It read
"keys the CRD does not model", which invites "these values are lost". They are not
necessarily lost: a key surfaced into `status` by `additionalStatusFields` is **still
listed**. Measured — all four kinds above declare `additionalStatusFields: [metadata.id]`
and populate `status.id` from it, and all four report `metadata.id` as unmodelled anyway.
Across this corpus 87 paths are in that category.

The imprecision was ours, not the producer's: oasgen's own event text says the vendor
"holds keys this CR does not express", its reason constant's comment says the keys are
"unmodelled in the RestDefinition", and the annotation itself is a dedup signature carrying
no prose at all. **I proposed a wording fix to oasgen for a sentence I had never read, and
the sentence that needed fixing was in this file.**

**Read it as a floor, never as an inventory.** oasgen-provider#732 is **open**: the
comparison is only one level deep, so keys lost inside a nested object are silent — and, in
the issue's own words, *that silence reads as "nothing is being lost."* Two related defects
are closed (#757, which asserted an update **would** delete the keys, a property of the
vendor's endpoint it cannot observe; #734, where the annotation stayed at an old generation
while the spec moved on — our `gen=1` matches `generation: 1`, so it is current here).

### Three defects this run found, all in our own instruments

1. **`ga_chain.py` defaults `KUBE_CONTEXT` to `kind-aruba-ga`.** The driver did not set it,
   so every `kubectl` went to a context that does not exist on GKE and the chain reported
   `no token in default/arubacloud-token` — a message about the credential for a failure
   about the cluster. The Secret was readable throughout (1656 bytes). **This cost the
   behavioural half of the first attempt, after the upgrade had already been spent.** The
   driver now exports the context; the chain's error names the context and the kubectl
   stderr; and a token preflight refuses *before* the upgrade, the same class as the
   `PROJECT` check.
2. **A crash impersonating a verdict.** `upgrade_snapshot.py --diff` used exit 1 for "the
   upgrade is not clean" (about the cluster) and 2 for VOID (about the instrument) — and
   then a `KeyError` on a field an older snapshot lacked exited **1**. Both sides of a diff
   are now normalised against field defaults, and any unexpected exception exits 2.
3. **A guard that stopped the run and said nothing.** Under `set -euo pipefail` the failing
   `kubectl` in the token preflight failed the *assignment*, so `set -e` killed the script
   before the diagnostic printed: exit 1, no message, right answer, useless.

### What this does NOT establish

* **A fresh create at 0.84.0.** Stage 1 created under 0.67.0; stages 2 and 3 observed,
  drifted and deleted under 0.84.0. **Nothing has yet created a resource under 0.84.0**, and
  that is the half a pin move rests on. Until it is measured the pin stays at 0.67.0.
* **36 kinds.** This run installs `RESTDEFS_SCOPE=chain`, so it is **4** RestDefinitions.
  "All 36 re-reach Ready" is not a sentence this measurement supports, and oasgen-provider
  has agreed not to write it either.
* **In-place upgrade from any version other than 0.67.0**, and no intermediate stop: this is
  one hop, 0.67.0 straight to 0.84.0.
