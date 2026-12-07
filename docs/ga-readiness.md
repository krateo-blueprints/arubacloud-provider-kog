---
type: Decision
title: GA readiness
description: What GA means for this provider, what blocks it, and how each tier is earned.
tags: [aruba, kog, ga, release]
timestamp: 2026-09-29T00:00:00Z
---

# GA readiness

**Goal: make this provider generally available for public use.**

The governing principle comes from this repository's own history. Every serious
defect found so far — the `oasPath` regex, the CRD version derivation, the
credential newline, the unfixable drift loop, the RBAC `watch` verb, the
Configuration query fields, the separate CRD chart — was **invisible to static
review and surfaced only on a real cluster**. Seven for seven.

So GA here is defined by *executed* behaviour, never by reviewed behaviour. A
resource is GA when it has been driven through its lifecycle against the live
Aruba API, not when its RestDefinition looks right.

## Tiers

A resource's tier is **earned by test evidence**, not asserted.

| Tier | Bar | Support claim |
|------|-----|---------------|
| **GA** | full `create → observe → drift → delete` against the live API, in CI-reproducible form | fit for public production use |
| **Beta** | applies cleanly, reaches `Ready`, observe verified; mutation unproven | usable, sharp edges documented |
| **Experimental** | generated and statically valid only | try it, expect to find things |

### Proposed GA core (9)

Chosen because each is free or near-free, so the full lifecycle can be exercised
repeatedly in CI without a cost conversation:

`network`: **Vpc, Subnet, SecurityGroup, SecurityRule, VpcPeering, VpcPeeringRoute**
· `compute`: **KeyPair** · `project`: **Project, Folder**

`LoadBalancer` was in this list and has been **removed** — see P0-4.

### Beta

Everything requiring billable or slow provisioning: `storage` (BlockStorage,
Snapshot, Backup, Restore), `security` (Kms, Key, Kmip), `container` (Kaas,
KaasBackup, Registry), `database` (Dbaas, Database, DatabaseUser, Grant,
DatabaseBackup), `schedule`, `metering`, `baremetal/Hpc`, `network` ElasticIp and
VpnTunnel/VpnRoute.

### Experimental

`compute/CloudServer` and the `aruba-network-environment` Composition — see
blocker P0-3 — and `network/LoadBalancer`, see P0-4.

**P0-4 in detail.** The generator gives every read-only resource
`identifiers: [name]` on the assumption the name is a spec field, which is true
only when a create body defines it. Fixing it needs one of: a synthetic spec field
the user fills in to select the instance (the same capability §B4 wants for
`*SecretRef`, and not expressible from a pure OAS today); selecting by a path
parameter where the API offers one; or accepting that read-only resources are
only addressable once `status.id` is known. Until then the resource is generated
but not usable, and saying so is better than shipping it in a GA list.


## The blocked resources

Every blocked resource is blocked for a *known* reason, and none of them is blocked
by a defect in this repository. They are recorded here in full because
[coverage](coverage.md) only carries a one-line reason per resource, and two of these
have no other write-up.

### `database/DatabaseUser` — an undeclared password policy

The API rejects every create with `Password does not match the minimum requirements`.
The OAS declares `password` as a bare string: no `minLength`, no `pattern`, no
description beyond "The password to assign to the new database user".

| Value | Length | Result |
|---|---|---|
| `Ga!Test123456Ac@` | 16 | rejected |
| `Xq7#vNb2$wRt5Zk9` | 16 | rejected — no dictionary word, no sequence |
| `Prova123456789AC@` | 17 | rejected — **Aruba's own SDK example value** |

The third settles it: when the vendor's documented example fails the vendor's own
validator, the rule is not derivable from anything published. Mining Aruba's first-party
repos found a KB policy page, but its recommendation contradicted a value already
rejected live, so it does not resolve this either. Every further attempt costs a
billable reconcile against a running DBaaS.

**Unblocked by:** Aruba stating the policy — support, or the CMP console's own form.

### `database/Grant` — blocked behind DatabaseUser

A grant binds a user to a database. Nothing about `Grant` itself is known to be wrong;
it has simply never been reachable, because its user cannot be created. It has no
recorded failure of its own.

**Unblocked by:** `DatabaseUser`.

### `schedule/Job` — blocked behind CloudServer

A Job requires exactly one `steps[]` entry, and a read-only step is rejected outright:

```
Steps -> All steps must have a correct HttpVerb defined (POST, PUT, PATCH, DELETE).
Steps -> Not found step typology.
```

Aruba's metadata documentation settles what a step may be: **POST only**, and *"Only
`poweron` and `poweroff` are currently supported"*, with `body` required to be null. A
Job is therefore a power operation on a `CloudServer` and nothing else. No cloud servers
exist in the account, and CloudServer cannot currently be created —
see [#108](https://github.com/krateo-platformops/oasgen-provider/issues/108). No payload
work can unblock this.

**Unblocked by:** a CloudServer to point at.

### `network/LoadBalancer` — two independent blockers

1. **Upstream selector shape.** Its identifier is `metadata.name`, because its findby
   items are metadata-wrapped. oasgen emits that selector as a **flat key literally
   named `"metadata.name"`**, while RDC's `isInResource` performs a nested traversal
   (`spec` → `metadata` → `name`). Verified from both sides. They can never agree, so
   `findby` matches nothing. Filed as
   [#106](https://github.com/krateo-platformops/oasgen-provider/issues/106).
2. **Nothing to select.** Even once #106 lands, no load balancer can be created: the API
   has **no create verb**, and one exists only as a side effect of a Kubernetes
   `Service` of type `LoadBalancer` inside a KaaS cluster.

**Unblocked by:** #106 landing, *and* provisioning a billable KaaS cluster to make a
load balancer exist.

### What they have in common

Three of the four are **Aruba not documenting or not exposing its own API**; the fourth
is a single upstream defect, filed and small. None is a defect in the generated
RestDefinitions.

## Blockers

### P0 — must clear before any GA claim

| # | Blocker | Scope | Owner |
|---|---|---|---|
| ~~P0-4~~ | **Read-only resources have no usable identifier.** `LoadBalancer` declares `identifiers: [name]`, but a read-only resource has no create body, so no identifier field is ever materialised in its CRD spec — which holds only `configurationRef` and `projectId`. There is no way to say *which* load balancer is meant: `findby` can never match, and `get` binds `{id}` from a `status.id` nothing populates. ~~Unusable by construction.~~ **Fixed in 0.22.1** ([#75](https://github.com/krateo-platformops/oasgen-provider/issues/75)) — a `name` selector is now generated and verified accepted. | `network/LoadBalancer` | this repo + upstream |
| P0-1 | **Token expires hourly.** ESO is now installed and wired (`eso/`): a `ClusterSecretStore` webhook generator mints tokens from a stored client credential, and an `ExternalSecret` refreshes `arubacloud-token` every 20 minutes against a ~1h lifetime. The plumbing is verified — the only remaining error is the deliberately-absent credential, stored once via `scripts/eso-bootstrap.sh`. **Closed** — the credential was stored 2026-09-01 06:25 and ESO was still minting working tokens ~29 hours later with no human involvement. | all tiers | this repo |
| P0-2 | **GA-core lifecycle evidence.** At the time of writing, 4 GA + 1 beta of 9. Full lifecycles proven live: Subnet, KeyPair, Vpc, Project — the last two including out-of-band drift correction. Folder is beta: created and deleted cleanly, but drift was not exercised because neither of its mutable fields is safe to perturb. Remaining: SecurityGroup, SecurityRule, VpcPeering, VpcPeeringRoute. | GA core | this repo |
| ~~P0-5~~ | **Empty arrays in a CR spec are unenforceable.** RDC's `compareSlices` iterates only the CR's slice, so an empty one matches any remote value and the controller reports `Ready` while diverged. Emptying any list is invisible to drift detection; positional comparison makes reordering invisible too. ~~Found live.~~ **Fixed in 0.22.1** ([#76](https://github.com/krateo-platformops/oasgen-provider/issues/76)) — re-tested against the live API and corrected in ~3 min. | all tiers | upstream |
| P0-3 | **CloudServer is unproven.** Its RESTActions have never executed (they need snowplow plus `URL_SNOWPLOW`, which no chart sets), and the Composition still carries `REPLACE_…` cross-resource placeholders. | experimental | this repo + upstream |

| ~~P0-6~~ | ~~**0.22.1 regression: deletes hang forever.**~~ **Fixed in 0.22.2** ([#99](https://github.com/krateo-platformops/oasgen-provider/pull/99)) and re-verified live: delete now completes in ~17s, the CR is released, and the resource returns 404. Original text: A 404 on native DELETE is treated as an error, so once the resource is actually gone every retry 404s and the finalizer never releases. Resources cannot be deleted through Kubernetes on an async-delete API. Filed as [#98](https://github.com/krateo-platformops/oasgen-provider/issues/98). **Blocks the storage and database waves.** | all tiers | upstream |
| P0-7 | **Upgrading does not regenerate existing CRDs.** A generator fix does not reach already-deployed resources; only deleting and re-applying the RestDefinition produces the new schema. Controller Deployments *are* updated, so the gap is specific to CRD schemas. Sharper still: deleting a RestDefinition regenerates its **resource** CRD but leaves the `<Kind>Configuration` CRD in place, so that one cannot be refreshed at all short of deleting it by hand — verified by rebuilding all 34, after which every resource CRD was new and all 34 Configuration CRDs kept their original timestamp. | all tiers | upstream |

### P1 — before the GA label is durable

| # | Blocker | Note |
|---|---|---|
| ~~P1-1~~ | ~~No CI gate.~~ **Done** — `.github/workflows/validate.yaml` gates every PR on `validate.py`, generator determinism, and a kind smoke test (34/34 Ready, all 69 samples server-dry-run against their generated CRDs, provider error log clean). **Proven green in CI** — run [33418610761](https://github.com/krateo-blueprints/arubacloud-provider-kog/actions/runs/33418610761): a clean kind cluster reached 34/34 Ready, all 69 samples were accepted, and the provider logged nothing. | this repo |
| ~~P1-2~~ | ~~No upstream-spec drift detection.~~ **Done** — `.github/workflows/oas-drift.yaml` re-downloads every vendored spec weekly and files one issue on any change. **Proven green in CI**, reporting 12/12 unchanged. Building it corrected the documented source URL, which pointed at a redirect serving HTML for every filename — following the documented refresh procedure would have overwritten the specs with an error page. | this repo |
| P1-3 | **`findby` item extraction is a heuristic** — RDC returns the *first array-valued key* of the response object. Correct for Aruba today (one array), nondeterministic the day a response carries two. | upstream (§B3) |
| P1-4 | **`oasPath` regex** rejects hyphenated ConfigMap keys — [oasgen-provider#74](https://github.com/krateo-platformops/oasgen-provider/pull/74) open. | upstream |

### P2 — beta-tier quality, not GA blockers

- ~~**`DatabaseUser.password` is a plaintext spec field** (§B4)~~ — **resolved.**
  The field is dropped from the CRD and supplied at create time by oasgen's
  `secretRef` resolver. It no longer gates promoting `database`; what remains is
  lifecycle evidence, like every other resource.
- Fidelity gaps §A1, §A3–A6 (`nullable`, `readOnly`, `number`, `format`,
  constraints) — cosmetic today, real if response-body validation is ever enabled.
- Action endpoints §C1 (power on/off, attach/detach, rename) remain
  RESTAction-only.

## Exit criteria

GA is declared when **all** hold:

1. Every GA-core resource has a recorded, reproducible full lifecycle against the
   live API, with the account left as found.
2. A token-rotation path is **executed** end to end, not sketched — an install
   survives past token expiry unattended.
3. ~~CI runs `validate.py` plus a kind smoke test (all 34 apply, all reach `Ready`)
   on every PR.~~ **Met.**
4. ~~Tier labels appear per resource in `docs/coverage.md` and the README, each
   backed by linked evidence.~~ **Met** — generated from an explicit evidence table in
   `scripts/gen_samples_and_coverage.py`, so a promotion requires citing what was run.
   The current tier counts are in [coverage](coverage.md), which is generated.
5. ~~Upstream-spec drift is detected automatically, not discovered by a user.~~ **Met.**
6. No P0 open.

## Completing the remaining surface

[ga-plan](ga-plan.md) sequences every resource into waves, with the cost profile
and the structural work each wave needs.

## Sequence

**Phase 1 — prove the core.** P0-2 and P0-1: full lifecycle on the 10 GA-core
resources; make ESO rotation real and survive an expiry. Cheap resources only, per
the agreed test budget.

**Phase 2 — make it repeatable.** ~~P1-1 and P1-2: CI gate and upstream drift
detection.~~ **Done**, and deliberately done before phase 1 completes: without the
gate, phase 1's evidence decays silently as the repo changes underneath it.

**Phase 3 — label and ship.** Tier tables, per-resource evidence links, install
docs stated against the tier a user is choosing.

**Phase 4 — earn promotions.** Move resources from beta to GA as evidence
accumulates; fix P2 items to unblock `database`; resolve CloudServer.

## Explicitly out of scope for GA

Stated so absence reads as a decision rather than an oversight:

- **Full CloudServer day-2 lifecycle** (power, associations, volumes) stays
  experimental until its RESTActions are executed against the live API.
- **Cross-resource reference wiring** in the Composition — needs Krateo's
  reference resolution; today the operator supplies ids.
- **HPC async completion** — bare metal is too costly to exercise routinely;
  the async block is wired and admission-validated, but never observed reaching
  `Succeeded`.
