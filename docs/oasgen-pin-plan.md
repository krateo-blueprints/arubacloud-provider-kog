---
type: Runbook
title: oasgen-provider pin plan
description: Which oasgen-provider version this repo pins, how it got there, and the evidence each step rests on.
tags: [aruba, kog, oasgen-provider, pin, upgrade]
timestamp: 2026-12-21T00:00:00Z
---

# The oasgen-provider pin, and the path forward

The pinned version lives in one place: `PIN="${OASGEN_VERSION:-1.24.0}"` in
`scripts/pin_verify.sh`. Nothing else in the repo names a version, so this document is the only
record of *why* that number is what it is and what it moves to next.

**Current pin: `1.24.0`.** Moved there in step four. The pin before it was 1.17.0, set on 2026-12-22 (step three, for findby paging, #261).

## The steps

| step | target | status |
|---|---|---|
| one | `0.86.0` | not yet run |
| two | `1.8.3` | done 2026-12-07 (re-targeted from `1.8.2` on 2026-12-05) |
| three | `1.17.0` | done 2026-12-22 |
| four | `1.24.0` | **current** |

## Step four: `1.24.0`

Updating to 1.24.0 is recommended.

**Before you update.** Wait until no Aruba resource is still being created or deleted. Upstream warns
that an update during an asynchronous operation can create a resource twice; `Dbaas`, `Registry` and
`Hpc` are created that way here.

**Measured on 2026-12-26** with a stub in place of Aruba, on kind clusters on disposable machines.
The evidence files were not committed.

| check | 1.24.0 compared with 1.17.0 |
|---|---|
| definitions Ready, controllers replaced in place | 36 of 36, also on the way back to 1.17.0 |
| generated CRDs | identical |
| read, create and update requests, 15 kinds | identical |
| create and delete requests, every kind that can be created (34) | identical; 32 have a delete, one request each |
| status fields filled in | 63 of 64, 1 void, the same fields |
| resources created during the update | 106, one create each; 118 on the way back |
| asynchronous creates in flight during the update | 6 of 6, one create each, in both directions |
| 30 resources at rest | no write sent, specs and ids unchanged, still Ready |
| rights | none removed; each generated Role gains `get` on its controller's own `-digest-key` Secret, and oasgen-provider gains `create` on Secrets in any namespace (it could already read them) |

**Not measured:** a create cut off before Aruba answered. The controllers finished their open creates
before they stopped. Nothing here ran against the real Aruba.

**All generated controllers restart once** during the update.

## Step three: `1.17.0`

**Why move.** A findby with no paging block reads the first page only, and Aruba's page is 50 items.
A resource further on looks absent, so the controller sends a create for something that exists.
1.16.0 added `offsetLimit` paging, and 1.17.0 fixes that release's known issue with declined creates.

**Measured on 2026-12-21** with a stub in place of Aruba, 1.8.3 and 1.17.0 side by side, on kind
clusters on GitHub runners. The evidence files were not committed.

| check | 1.8.3 | 1.17.0 |
|---|---|---|
| definitions Ready | 36 of 36 | 36 of 36 |
| generated CRDs | baseline | one optional field added, `status.conditions[].observedGeneration` |
| update bodies, 15 kinds | baseline | identical |
| status fields filled in | 63 of 64, 1 void | 63 of 64, 1 void |
| in-place upgrade, 15 resources | | no create or delete sent, specs unchanged |
| adopting item 111 of 120, no paging block | create sent | create sent |
| adopting item 111 of 120, with paging | CRD refuses the block | adopted, no create |

**Measured live on 2026-12-22**, against Aruba:

- `pin_verify.sh` passed at 1.17.0 on a disposable machine. `Vpc`, `Subnet`, `SecurityGroup` and
  `SecurityRule` were created and observed, drift was corrected on 4 of 4, and the deletes left nothing
  behind. Their findby already used the new paging block, on lists of one page.
- `paging_probe.py --walk` on the audit events, 46 items that day: reads at offsets 1, 23, 45 and 46
  without `limit`, and all five pages of 10, returned exactly the items from that offset on.
- **Not seen live: a second default page.** No list in the account held more than 50 items. The step
  from item 50 to 51 rests on the offset reads above and on the stub.

**Upgrade order.** Upgrade both oasgen-provider charts first, then apply the definitions. A CRD
older than 1.16.0 refuses them.

**Changes an operator can see**
- RestDefinitions move to the finalizer `managedresource.krateo.io/finalizer`. Do not roll back past
  oasgen-provider 1.8.2: older versions cannot remove it, and deletes hang.
- An update delegated to a RESTAction (`CloudServer`) reads `Ready=False` until the next observe
  confirms it, so a `kubectl wait` can take longer.
- `UpdateBodyComplete=False` appears after an update that left some fields out. The update sent is
  the same as before.
- `SecurityRule`, `VpnRoute`, `VpcPeering` and `VpcPeeringRoute` also get `RequestBodyAddressable=False`:
  Aruba's update accepts none of their `properties`, so an edit there is never sent.

**`KeyPair` has no paging block**, because Aruba's document declares no `total` on its list.
The live API did return `total: 0` for the account's empty list (2026-12-22), so the document may be
what is incomplete. A list with key pairs in it has not been read.

Step two was `1.8.2` until 2026-12-05. **The reasoning that kept it there was wrong and is
retracted here rather than quietly replaced:** the argument was "1.8.3 does not resolve #1093, so
1.8.2 remains step two". That does not follow. Both versions carry the same plumbing
(`v1.116.0` for rest-dynamic-controller, `v1.102.0` for oasgen-provider — byte-identical go.mod
lines), so #1093 is unresolved in *both* and is **neutral between them**. "1.8.3 does not fix it"
had been read as "1.8.3 is worse on it". **A defect shared by two candidates is not a
differentiator.**

## Why `1.8.3` rather than `1.8.2`

There is no axis on which `1.8.2` is better, which makes this a dominance argument rather than a
preference:

| axis | 1.8.2 | 1.8.3 | effect here |
|---|---|---|---|
| plumbing pins | v1.116.0 / v1.102.0 | byte-identical | #1093 neutral |
| #1080 "findby unresolvable" observe path | asserts up-to-date without comparing | compares | **inert** — see below |
| #1080 "nil response body" observe path | asserts up-to-date without comparing | compares | can only **add** a comparison |
| #1084 generated CRD `categories` | `[<kind>, restresources, rr]` | `[restresources, rdr]` | **no exposure** — see below |
| #1092 bare `oneOf`/`anyOf` | — | emits a `warning` entry | **cannot occur** — see below |

### #1080, and why half of it is inert here

`1.8.3` makes the spec-change assessment run on two observe paths that previously returned
up-to-date without comparing anything.

The first fires when the findby API call cannot be found. **It cannot fire for any of our
resources.** Every restdefinition's findby `method` + `path` was resolved against the vendored
documents' `paths` maps — not merely checked for the presence of a `findby` action, because
*declaring* a findby and the call being *findable* are different claims:

```
findby declared                      36 / 36
resolvable in exactly one document   36 / 36   (with the declared GET verb)
resolvable in no document             0
```

**What that measurement buys, stated plainly, because "inert" undersells it.** This path does not
merely skip a drift comparison. It returns `ResourceExists: true` alongside the assumed-up-to-date
condition — and it sits in the branch the controller takes when a CR *cannot yet address itself by
identifier*. So a kind whose findby did not resolve would take this path on its **first** observe
(for 33 of our 36 kinds — see the correction below), report that the resource already exists, and
the runtime would never dispatch Create at all: nothing provisioned, while the CR reports
`Ready=True`. Returning `exists: false` instead is not the
fix — it would dispatch a create on every reconcile — so **the 36/36 above is what rules this out
here, not anything in the version we pin.**

Which verb a CR observes through is therefore a **lifecycle phase, not a property of the kind**: no
identifier yet means findby, a populated identifier means get from then on, and a kind declaring no
`get` verb means findby forever. That is why the measurement had to cover all 36 rather than the
subset that "uses findby" — every one of them does, once per CR.

The second fires when the observed response body is nil, which the controller was treating as
agreement. **There are two routes to a nil body, and only one of them depends on the vendor:**

- **A verb declaring `tolerateCodes`.** If the returned status is in that list, the client returns a
  nil body *without reading the response at all* — a declared-tolerated `404` included. This is
  decided entirely by our own definitions, and it is **measured zero**: no verb in any of the 36
  definitions declares `tolerateCodes`. `TolerateCodes` is declaration-driven with no hardcoded
  defaults, so that is the whole story. **This route cannot fire here.**
- **A zero-byte body on a status that permits one** (`200`, `201`, `202`, `203`, `204`, `205`,
  `304`). This depends on what Aruba actually sends and is **the one axis still unmeasured**. A
  zero-byte body on any other status is a hard error instead, so this is narrower than "an empty
  response".

Because #1080 can only add comparisons and never remove them, the remaining route affects *how
much* `1.8.3` helps, not whether it beats `1.8.2`.

**When that probe runs, record bytes rather than a verdict.** Six outcomes share the informal
description "empty response" and they behave completely differently — two reach the silent
assumed-up-to-date path, two are hard errors, one compares an empty object, and one fails a type
assertion with `body is not an object`:

| vendor sends | behaviour at 1.8.2 |
|---|---|
| a status in the verb's `tolerateCodes` | nil body, **assumed up-to-date**, response never read |
| 0 bytes, status permits an empty body | nil body, **assumed up-to-date** |
| 0 bytes, any other status | hard error, "requires a body" |
| whitespace only | hard error — the nil test is a **byte-length** check, so whitespace is not nil |
| `{}` | compares an empty object |
| `[]` | fails the map assertion, "body is not an object" |

So the probe must keep the status, the content-length as sent (absent differing from zero), the raw
length and the first non-whitespace byte. **A boolean "was it empty" cannot distinguish the quietest
outcome from the loudest.**

### #1084 changes CRD short names, and a short name in automation is the real risk

```
1.8.2 emitted   [<kind>, restresources, rr]   [<kind>, restconfigs, rc]
1.8.3 emitted   [restresources, rdr]          [restconfigs, rdc]
```

Three changes: the kind name is dropped, `rr` becomes `rdr`, and `rc` becomes `rdc`. The last is a
genuine collision — `rc` is the core short name of `replicationcontrollers`, so `kubectl get rc`
was returning generated resources beside core ones.

**`kubectl get rr` against a renamed category returns empty rather than erroring**, so a script
built on a short name loses its resources silently. This repo has no exposure: `rr`, `rdr` and
`restconfigs` appear nowhere, and the scripts name resources fully qualified
(`arubacloud.ogen.krateo.io`) or discover them with `api-resources --api-group=`. **Keep it that
way — a short name is a UI affordance, and using one in automation couples a script to a constant
the generator owns.**

**Carry this caveat into step two:** `#1084` means the "36 CRDs render byte-identical" control used
for the `1.8.2` assessment **will not reproduce at `1.8.3`**. The CRDs change by design. Anyone
re-running that control must confirm the diff is confined to `categories` before reading it as
drift.

### #1092 cannot occur against these documents

The new `warning` entry is emitted for a bare `oneOf`/`anyOf`. There are **zero** `oneOf` or
`anyOf` constructs in any of the 13 vendored documents. Since
[the OAS is never modified](oas-patches.md), that stays true.

Related: the warning is currently emitted twice for a single field (an upstream double-emission).
It cannot reach us at zero occurrences, but **a gate that counts warnings rather than reading
`errors[].severity` would over-report** — worth knowing if such a gate is ever added.

## Versions to avoid

A retraction gate runs before every pin verification and asks upstream directly, so this list is a
convenience and not the authority:

- **`0.66.0`** — deliberately skipped: a write loop delivering 2839 updates.
- **`0.92.0` and `0.93.0`** — step two must never land on these.
- **`1.23.0`** — skipped here; use 1.24.0. See the upstream release notes.
- Retracted as of 2026-12-05: `0.53.0`, `0.54.0`, `0.66.0`, `0.69.0`, `0.70.0`, `0.77.0`,
  `0.83.0`, `0.85.0`, `0.85.1`, `0.91.0`, `1.0.1`, `1.8.0`.

**`0.83.0` and `0.91.0` are absent from the registry while `0.83.1` and `0.91.1` pull normally**, so
there is no gap in the pinnable sequence — an earlier claim of one was wrong.

## Verifying a pin

`scripts/pin_verify.sh` builds a cluster, installs the pinned stack and drives a chain through it.
Two things about it are easy to get wrong:

- **It refuses to start without the chain's required variables**, deliberately, so that a credential
  window is not spent on an unset variable. `SKIP_CHAIN=1` bypasses that and stops after the
  cluster is ready.
- **A cluster on this host waits for the host-load gate; a remote one skips it.** On a loaded
  workstation the default `CLUSTER_PROVIDER=kind` waits and then fails by design. The intended
  escape is `CLUSTER_PROVIDER=existing KUBE_CONTEXT=<context>` against a remote cluster. The script
  never creates or deletes that cluster, and what it installs there stays.

## What can and cannot be verified about the published artifact

**The artifact's identity is verified.** The `1.8.3` image digest was read independently by two
sessions using different tools (`docker image inspect` and `buildx imagetools inspect --raw`) and
matched: `sha256:aedbad5b0f221785f38002751c85aad51d1ce65d734e03641008b7a0f03c3097`. The `1.8.2`
image is a genuinely different digest with a genuinely different binary. So **`1.8.3` is what it
claims to be and is not `1.8.2` relabelled.**

**Whether the binary contains the fixes is NOT verifiable by inspection, and the attempt is
recorded here so it is not repeated:**

- **#1080 adds no string.** It deletes two early returns and adds a call to a function that was
  already referenced elsewhere, so the call sites go from 1 to 2 and the string table does not
  change. Measured: `"Resource is assumed to be up-to-date"` appears 6 times in both versions.
  **A `strings` probe sees text, not control flow.**
- **#1084's new constants are three characters long and drown in substring noise.** Three matchers
  were tried against both versions; none discriminated. An exact-line match found 0 in both (too
  strict — Go concatenates constants), a substring match found 1 vs 2 for `rdr` and 6 vs 7 for
  `rdc` (too loose — the sequences occur inside unrelated strings in a 65 MB binary), and a
  concatenation hypothesis found 0 in both. **A delta of 2-vs-1 is not a discriminator.**

**So "artifact exists" and "artifact contains the fix" are different claims, and the second is not
always reachable by inspection.** For these two fixes the evidence is: source reading, a live
install reconciling on a real cluster, and the digest check above. **Path B's behaviour — whether
a nil response body ever actually occurs against Aruba — is the only remaining measurement that
would change the decision, and only a raw GET body per resource answers it.**

## Path B is ANSWERED, 2026-12-07: no nil body occurs, on 21 of 36 kinds

`scripts/path_b_probe.py` was run read-only against the live account (23 collection GETs, nothing created
or modified, zero euros). It records bytes and headers and classifies afterwards, because **six distinct
outcomes share the informal description "an empty response"** and a boolean "was it empty" cannot tell the
quietest from the loudest.

```
NORMAL__body_present_and_parses            21
UNREAD_404__no_answer_about_success_body    2
rows in any nil/empty/whitespace/array class: 0
smallest body seen: 23 bytes      no body of 0 bytes
23 probed + 13 skipped = 36 of 36 definitions
```

**No nil, zero-byte, whitespace-only, `{}` or `[]` body was returned by any readable kind.** So #1080's
nil-body comparison path is not exercised against Aruba on the kinds we can read, and the question the
earlier revision of this document called "the only remaining measurement that would change the decision"
is settled in the direction that supports the 1.8.3 pin.

**The scope is 21, not 36, and the probe refuses to round that up.** Two kinds answered 404 — `Hpc` and
`AlertRule` — and are held out of the body-shape tally entirely, because *a findby that cannot be read
tells you nothing about what a readable one would return*. Thirteen more are SKIPPED, each printing the
parent parameter that blocks it (`{vpcId}`, `{dbaasId}`, `{backupId}` and so on) rather than being
silently dropped; the 23 + 13 = 36 reconciliation is asserted by the probe's own self-test.

### The same requests answer the key-casing question, and it is NOT clean

A collection GET returns the items, so their keys show whether the vendor SENDS what the document
DECLARES. **Seven kinds had a live resource to compare; the rest report `KEYS_UNANSWERED` because zero
items is not evidence of agreement.** Of those seven:

| kind | case | sent, not declared | declared, not sent |
|---|---|---|---|
| `Vpc`, `Folder`, `Project`, `BlockStorage` | 0 | none | 12, 0, 0, 12 |
| `BackupPolicy` | 0 | **4** incl. `metadata.linkedResources`, `status.disableStatusInfo` | 12 |
| `BackupPolicyAssignment` | 0 | **7** incl. `metadata.location` and its `city`/`code`/`country` | 8 |
| `Image` | 0 | **1** — `properties.linkedResources` | 12 |

**`case=0` is a real zero, not a blind instrument.** The probe's self-test plants the exact #1064 shape —
`('nodeCidr', 'nodecidr')` — and a nested `('properties.nodeCidr', 'properties.nodecidr')`, and shows the
detector reporting both. A clean reading from a detector proven to fire is evidence; the same reading from
an unproven one is not. **So the `nodecidr` casing mismatch did not reproduce on any of these seven kinds**
— which does NOT retract the mismatch itself, only bounds where it has been looked for.

The undeclared keys are a coherent pattern rather than noise: the vendor adds `linkedResources` in
whichever container the kind uses, `metadata` for two kinds and `properties` for the third. Extra keys are
ignored on the observe path, so this is recorded as a measured fact about the vendor and not as an
objection to the pin.

**What is still not measured:** the 13 parent-blocked kinds and the 2 that 404'd, for both questions; and
the key comparison for the 16 of the 23 probed kinds that had no live resource to compare. Creating a parent to reach them costs money
for most, which is why the probe reports them as unanswered instead of guessing.

## The four declarations that change how a response is read

Four per-verb declarations can turn a response into something other than what its status code says.
They matter to the pin because the first one is a route into the observe path #1080 fixes, and
because a reader auditing that path needs to know which are in play here. **All four are
declaration-driven with no hardcoded defaults** — the declarations are the whole story.

| declaration | effect | declared here |
|---|---|---|
| `tolerateCodes` | the listed statuses become a success **with no body**, which reads as up-to-date | **0** |
| `notFoundCodes` | the listed statuses are remapped to not-found | **0** |
| `notFoundBody` | a jq predicate over the successful observe body; true means the resource does not exist | **1** |
| `conflictNotCreated` | equality tests against a `409` body meaning "nothing was created" | **0** |

Measured with a planted declaration of each as a positive control, and traversal confirmed against
36 `verbsDescription` blocks in 36 files.

**`tolerateCodes` being zero is what makes one of path B's two routes unreachable here** — see
above. Were one ever added, that verb would reach the assumed-up-to-date path on the tolerated
status with the response never read, which is worth knowing before declaring one.

**The single `notFoundBody` is on `Kmip`'s `get`** (`restdefinitions/security/kmip.yaml`). Aruba
keeps returning a deleted KMIP object with `status: deleted`, so without it a delete would never be
observed as complete. The predicate type-checks before comparing and lowercases, so a non-string
status cannot make it error:

```jq
if (.status | type) == "string" then (.status | ascii_downcase) == "deleted" else false end
```

Two properties of that mechanism are easy to miss and both are deliberate: **it guards itself on a
non-nil body**, so a bodyless response skips the predicate entirely and falls through to the
nil-body path rather than being evaluated against nothing; and **it is skipped while the resource is
`Pending`**, because during an async create the GET may return a transient provisioning body that
the predicate could read as absent, which would re-trigger Create in a loop.


### Correction: "every freshly created CR takes findby" was wrong, and 3 of 36 are exempt

**An earlier revision of this document said the unresolvable-findby path is reached in "the state of
every freshly created CR". That is false and is withdrawn.** The reasoning behind it was sound as far
as it went — which is why it needs stating rather than quietly deleting:

`IsResourceKnown` is a dry run that builds the `get` call from the CR as it stands and validates it.
I inferred from that that a *fresh* CR cannot be addressable, because a server-assigned identifier
has not arrived yet. **The missing step is that a get path parameter does not have to come from
`status`.** `BuildCallConfig` populates path parameters from `spec` — by explicit
`requestFieldMapping`, or by name — so a kind whose identifier is an *input the user supplies*
rather than an *output the vendor assigns* builds its get call on reconcile 1, is `known`, and never
takes findby at all.

Measured across all 36 definitions, by reading each `get` verb's path parameters and asking whether
any resolves from `status`:

```
needs a status.* identifier   -> findby on reconcile 1   33 / 36
addressable from spec alone   -> get on reconcile 1       3 / 36
no get verb at all            -> findby always            0 / 36
```

The three exempt kinds are the ones whose identity is a **name the user chooses**, not an id the
vendor mints:

| kind | get path parameter | resolved from |
|---|---|---|
| `Database` | `{databaseName}` | `spec.name` |
| `DatabaseUser` | `{username}` | `spec.username` |
| `Grant` | `{username}` | `spec.user.username` |

**So those three have zero first-observe exposure to this path, and the other 33 hit it on their
first reconcile.** The distinction that matters is not "fresh or established" but **"is this kind's
identifier an input or a server-assigned output"** — and that is a per-kind, statically readable
property, unlike the lifecycle phase it sits inside.

Both halves still rest on the 36/36 resolution result above: with every findby resolvable, neither
group reaches the path at all. The split matters for how much the measurement was worth, not for
whether it holds.

### What the asserted condition actually looks like, and why the exact reason matters

An earlier revision of this section said such a CR reports `Ready=True/Available` and
`Synced=ReconcileSuccess`. **The first half is wrong and is corrected here**, because the difference
decides whether the state is detectable at all.

The condition constructor sets:

```go
metav1.Condition{
    Type:   condition.TypeReady,
    Status: metav1.ConditionTrue,
    Reason: ReasonAssumedUpToDate,     // <- NOT "Available"
    Message: "...assumed to be up-to-date. API call not found for FindBy." (or "...Returned body is nil.")
}
```

So it is `Ready=True` with reason **`AssumedUpToDate`** — a distinct, greppable reason, not the
ordinary `Available`. `Synced=ReconcileSuccess` is separately plausible because the path returns a
nil error, but it comes from the runtime rather than from this condition, and we have not measured
it.

**That changes the shape of the problem in a useful direction.** The assertion is not
indistinguishable from an observed ready state — the reason names itself, and the message names
which of the two paths produced it. What makes it dangerous is that **a consumer reading only
`status: True` cannot tell the difference**, which is precisely what an upstream rollup does. So the
signal already exists and nothing reads it; the gap is a consumer, not a condition.

Anyone checking a cluster for this state should therefore select on the reason rather than on
health:

```
kubectl get <kind> -A -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.conditions[?(@.type=="Ready")].reason}{"\n"}{end}'
```

A row reading `AssumedUpToDate` is a resource the controller never actually compared against the
vendor. **None are expected here** — the 36/36 findby resolution above and the zero `tolerateCodes`
together mean neither path can fire — so this is the negative check that would catch the assumption
being wrong, not a diagnosis of a known problem.
**Where the wrong reading came from, since anyone checking this will land on the same lines.** The
upstream comment is **accurate**, and it is worth saying so plainly: it is a changelog entry whose
opening line states the current behaviour and whose next sentence begins *"This used to set
`condition.Available()`"*. The `Ready=True/Available` string genuinely appears a few lines below
that — inside the historical clause. **Quoting a line range from the middle of it produces a true
sentence about the past, presented as a fact about the present.**

That is why going and checking the file does not catch this one: the string is there, in the right
file, on the right path. Only the surrounding clause carries the tense, and a line-range quote
discards it. **So the rule for citing a comment is to read to the start of its paragraph, not to the
start of the line** — and when citing a comment at all, prefer the declaration it describes.


## The `allOf` + `nullable` wrapper renders correctly — measured, not read

Worth recording here because a missing nested property would be invisible: **a field absent from a
CRD cannot drift**, so the "drift corrected" criterion would pass without ever testing anything.

These documents wrap almost every nested object as `{"allOf": [...], "nullable": true}` with **no
`type` key** — 485 occurrences, all in `network-provider.json` and `storage-provider.json`. A
resolver that keys off `type` or `properties` sees only the three envelope names (`metadata`,
`status`, `properties`) and reports agreement.

Driven through the real generator at `1.8.2` — `NewLibOASParser().Parse` on the actual
`network-provider.json`, then `ExtractSchemaForAction(findby, GET …/vpcs)` (which unwraps the list
envelope to one item), then `prepareSchemaForCRD` and `schemaToMap`:

```
Vpc item, emitted property names    50   (3 top-level, 47 nested)
  under metadata                    33   category.typology.id, location.city, project.folderId, …
  under status                      12   disableStatusInfo.previousStatus.state, error.message, …
  under properties                   4   default, linkedResources[].uri, …
```

**50 and 47 match an independent flattening resolver written without reference to the generator**,
which is the only reason the number is worth anything — two implementations agreeing on a 50-way
result rather than on a single bit.

Controls, through the same code path: a synthetic document with plain nested objects emitted
`flat`, `metadata`, `metadata.id`, `metadata.name`; the same document with `metadata` rewritten as
`{allOf: [{$ref: M}], nullable: true}` and no `type` emitted **exactly the same four names**. So the
wrapper is transparent to the generator, and the result is not an extraction that silently emitted
nothing.

The mechanism, for anyone auditing it: `prepareSchemaForCRD` is reached from `BuildSpecSchema` and
`BuildStatusSchema` (its only two non-test callers); its `allOf` merge is **not** gated on
`type == "object"`; and it inherits the type from the `allOf` member when the parent has none,
which is precisely this shape. The merge's own comment cites `SubnetType` in an ArubaCloud schema,
so it was written against these documents.

**Bound:** the measurement drives `prepareSchemaForCRD` over the response schema, which is the
sequence the status builder runs before composing status — it does not call `BuildStatusSchema` or
`BuildSpecSchema` end to end, because both need declared status or spec fields to compose against.
