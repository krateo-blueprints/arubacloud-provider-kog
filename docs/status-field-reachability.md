---
type: Decision
title: Status-field reachability
description: Which declared additionalStatusFields the declarations can reach, which are merely unobserved, and the counts behind issue 198.
tags: [aruba, kog, status-fields, census]
timestamp: 2026-12-07T00:00:00Z
---

# Status-field reachability

Answers the second branch of issue #198's acceptance check: *"reclassified as unreachable with the
declaration reason recorded per field."* Computed offline from `restdefinitions/` and the response
schemas of the documents the runtime loads, by `scripts/status_field_reachability.py`. No credential,
cluster or billable resource was used for that. The last column of the per-field table is different: it is
**controller-half evidence from a stub** (see "Controller half" below), not a reading of Aruba.

## The headline, stated plainly

**No declared status field is unreachable by declaration.** All 88 declarations resolve in the
response schema of both the `get` and the `findby` verb of their kind. #198's premise that the
remaining fields are "unreachable with the current declarations" is **too strong**: what is left is
unobserved, and that is a scheduling question (a live resource of a given kind has not existed), not a
declaration question. The one exception is a vendor question, not a declaration one: two kinds whose
collection answers 404 (below).

## The denominator

#198's title and body used three different pairings. Measured from the definitions:

| Quantity | Value |
|---|---|
| kinds (RestDefinitions) | 36 |
| `additionalStatusFields` declarations | 88, on 33 kinds |
| distinct field names | 5: `metadata.id`, `status.failureReason`, `status.error`, `id`, `keyId` |
| kinds with a parameterless findby (`{projectId}` only) | 23, and all 23 declare fields |
| kinds whose findby needs a parent identifier | 13, of which 10 declare fields (26 declarations) |

- **"23" in the body is a count of KINDS, not fields.** It is the parameterless-findby population.
- **The title is right and the body is wrong.** 12 of those 23 kinds were read in the 2026-11-14
  census, which leaves **11** unread, not 12. The title's "13 + 11" is those two populations.
- The count of unobserved *declarations* is a third number: **76 of 88**. 12 identifier declarations
  were observed (one per read kind); 55 declarations are failure-only; 21 identifier declarations
  belong to kinds not read (11 unread parameterless kinds, 10 parent-scoped kinds).

## Groups and dispositions

| Group | Declarations | Disposition |
|---|---|---|
| observed identifier (12 read kinds) | 12 | done |
| reachable; failure-only (`status.error`, `status.failureReason`) | 55, on 28 kinds | needs a deliberately FAILED resource; absence on a healthy one is correct |
| reachable; needs a live resource, parameterless findby | 9 | scheduling: create (mostly billable) or find an existing resource |
| declared and unserved: vendor 404 (`AlertRule`, `Hpc`) | 2 | vendor question, Arubacloud/api#24 |
| reachable; needs a live parent and child, parent-scoped findby | 10 | scheduling: a parent must exist first |
| **unreachable by declaration** | **0** | would be a declaration question; none exists |

The 13 parent-scoped kinds were called "structurally unreachable" on #198. That is a fact about the
parameterless census, not about the declarations: every parent identifier in those findby paths
(`{vpcId}`, `{dbaasId}`, `{kaasId}`, `{backupId}`, `{vpnTunnelId}`, `{securityGroupId}`,
`{vpcPeeringId}`, `{databaseName}`, and the `{id}` of `Key` and `Kmip`) is a spec path parameter that
is **not** in `excludedSpecFields`, so a CR supplies it once a parent exists. They are reachable
through the controller. The census script does not follow them, which is the instrument's limit.

## Limits of "reachable"

"Reachable" here means the path is present in the declared response schema, which the existing gate
`verify_status_fields_exist_in_response_schema` already enforces. **Declared is not sent**: Aruba
returns `nodecidr` for a declared `nodeCidr`, so a schema-reachable field can still be empty on the
wire. Only a live read settles that, and that is the part that stays scheduling.

The census outcome (which 11 kinds were unread, and why) cannot be re-derived offline. It is carried
in the script as `RECORDED_UNREAD`, with each fact labelled `declared` (re-checked on every run, for
example that `AiKey` and `LoadBalancer` declare no create verb, and that `CloudServer`, `Dbaas` and
`Kaas` are billable chain resources) or `recorded` (a live or decision fact).

## Controller half: what a stub run shows, and what it does not

**#198 stays open with its acceptance unmet.** This section records evidence for **64 of the 76**
unobserved declarations (55 failure-only + 9 identifiers of unread parameterless kinds), produced by
`tests/experimental/stub-harness/status_fields.py` against rest-dynamic-controller 1.8.3, the pin
at the time (image-pin guard OK), with a stub in place of Aruba. A re-run on 2026-12-21 gave the same 63 of 64 at 1.17.0. **The 64 are computed from the definitions, not
typed**: the count agrees (55 on 28 kinds, 9, and the 12 left out are 10 parent-scoped + 2 vendor-404).

What a row in the last column means, exactly: **the controller lifted the field out of a response that the
stub made to contain it, and left it empty when the stub's response did not.** It is evidence about the
controller. It is **not** evidence that Aruba sends the field. Aruba returns `nodecidr` for a declared
`nodeCidr` and transmits `linkedResources`, which no document declares; a stub that sends exactly the
declared name cannot reproduce that. Acceptance (observed against a live install, or reclassified with a
reason) is therefore not touched by anything below.

| Group | Declarations | Positive arm | Negative arm | Result |
|---|---|---|---|---|
| failure-only, 28 kinds | 55 | `-failget`: create succeeds, the item reads back `Failed` WITH `failureReason` / `error{message,reason}` | `-ok`: create succeeds, the item carries neither | 55 POPULATED. `status.failureReason` lands at `status.failureReason`, `status.error` at `status.error.message`, on every kind. The `-ok` CR stayed empty on every one of those kinds, so no value is a default |
| identifier, 9 unread kinds | 9 | `-ok`: `status.metadata.id` must equal the id the stub issued | `-noid`: the stub omits `metadata.id` | 8 POPULATED. **1 VOID: `DatabaseBackup`**, whose `-noid` CR was never observed (the controller kept re-creating it: "absence was inferred from an unmatched findby listing") |
| create FAILS (`-p400`, `-p500`, `-p503`), 26 kinds with a create verb | 51 (recorded per field, outside the verdict) | a 400 problem-details body, a 500 body that carries the DECLARED paths, a 503 body with top-level keys | | **Empty on every kind under all three.** A failed POST stores no resource, so there is nothing to read back; a body that carries `status.failureReason` and `status.error` did not populate them. `AiKey` and `LoadBalancer` have no create verb and were observed through pre-seeded items only |

Three things this changes about how #198 reads:

- **"Empty because unreachable" and "empty because the stub did not send it" are different, and both were
  measured apart.** Every field is reachable by declaration (0 of 88 unreachable). Where the stub withheld
  it (`-ok`, `-noid`) the field stayed empty; where it sent it (`-failget`, `-ok` id) the field filled. The
  row verdict `EMPTY-STUB-SENT` (sent, not lifted) never occurred.
- **A failure-only field is populated from the READ-BACK of a resource that exists in a failed state, never
  from a failed create.** A deliberately failed create on the real vendor does not, by this evidence, put
  anything in these fields: to see them live a resource must be created, then reach `Failed`.
- **The identifier fields are the weakest rows.** A stub serving an invented item shows the controller
  lifts an identifier from a response; it says nothing about what Aruba returns for these nine kinds.

Not established by any of this: that Aruba sends `status.error` or `status.failureReason` under the declared
names, or at all, for any kind; that it sends `metadata.id` for the 9 unread kinds; the shape of a real
failed-resource body (the stub invents `error{message,reason}` from the OAS `StatusErrorResponseDto`);
anything about the 12 declarations left out. `scripts/status_field_reachability.py --check-doc` fails when the
column below drifts from `tests/experimental/stub-harness/evidence-status-fields/results.json`, which the
stub-harness self-test recomputes from the committed CRs.

Run caveat, recorded because it cost the first two collections: oasgen provisions each kind's
credential-Secret Role lazily (27 of 28 after about 90 minutes at host load 60). Some CRs stayed on
`krateo.io/external-create-pending`. We blamed the missing Role; that was wrong (#255, 2026-12-24): a CR that is only
too early recovers by itself, one whose create was interrupted waits
([troubleshooting](troubleshooting.md)). The driver's `redo`
waits until every controller can read the token, recreates the unobserved CRs, and a CR with `Ready=Unknown`
/ `ObserveFailed` counts as NOT observed (the first judging counted it as observed and printed 46 false
`EMPTY` verdicts; the planted arm now catches that).

## Per-field table

Every unobserved declaration, 76 rows; the last column is the stub run above, for the 64 in scope. Generated by
`python3 -I scripts/status_field_reachability.py --markdown`; the same script's `--check-doc` fails
when this block drifts from the definitions.

<!-- BEGIN status-field-table -->

| Kind | Field path | Group | Declaration fact | Controller half (stub; NOT Aruba) |
|---|---|---|---|---|
| `Hpc` | `metadata.id` | declared and unserved: vendor 404 | resolves in the get and findby response schemas, and the path is declared in the OAS; the vendor answers 404 for the collection on every project (Arubacloud/api#24), a vendor question and not a declaration one | not exercised (vendor 404) |
| `Hpc` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource; the collection also answers 404 (Arubacloud/api#24) | POPULATED (`failget` vs `ok`) |
| `Hpc` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource; the collection also answers 404 (Arubacloud/api#24) | POPULATED (`failget` vs `ok`) |
| `CloudServer` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; billable chain resource; excluded as expensive (owner decision, 2026-11-14) | POPULATED (`ok` vs `noid`) |
| `CloudServer` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `CloudServer` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `KeyPair` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `KeyPair` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Kaas` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; billable chain resource; excluded as expensive (owner decision, 2026-11-14) | POPULATED (`ok` vs `noid`) |
| `Kaas` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Kaas` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `KaasBackup` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{kaasId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `KaasBackup` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `KaasBackup` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Registry` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; its chain (tests/ga/chains/registry.yaml) needs a VPC, a Subnet and a SecurityGroup | POPULATED (`ok` vs `noid`) |
| `Registry` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Registry` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `DatabaseBackup` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; its chain builds a Dbaas first | VOID (`ok` vs `noid`) |
| `DatabaseBackup` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `DatabaseBackup` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Dbaas` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; billable chain resource; excluded as expensive (owner decision, 2026-11-14) | POPULATED (`ok` vs `noid`) |
| `Dbaas` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Dbaas` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `AlertRule` | `id` | declared and unserved: vendor 404 | resolves in the get and findby response schemas, and the path is declared in the OAS; the vendor answers 404 for the collection on every project (Arubacloud/api#24), a vendor question and not a declaration one | not exercised (vendor 404) |
| `ElasticIp` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `ElasticIp` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `LoadBalancer` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; declares no create verb, so a CR can never create one; readable only if the account already holds one | POPULATED (`ok` vs `noid`) |
| `LoadBalancer` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `LoadBalancer` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `SecurityGroup` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{vpcId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `SecurityGroup` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `SecurityGroup` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `SecurityRule` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{vpcId}`, `{securityGroupId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `SecurityRule` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `SecurityRule` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Subnet` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{vpcId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `Subnet` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Subnet` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Vpc` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Vpc` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpcPeering` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{vpcId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `VpcPeering` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpcPeering` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpcPeeringRoute` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{vpcId}`, `{vpcPeeringId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `VpcPeeringRoute` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpcPeeringRoute` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpnRoute` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{vpnTunnelId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `VpnRoute` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpnRoute` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpnTunnel` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; its chain (tests/ga/chains/vpn.yaml) needs a PSK secret | POPULATED (`ok` vs `noid`) |
| `VpnTunnel` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `VpnTunnel` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `AiKey` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; declares no create verb, so a CR can never create one; readable only if the account already holds one | POPULATED (`ok` vs `noid`) |
| `AiKey` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `AiKey` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `BackupPolicy` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `BackupPolicy` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `BackupPolicyAssignment` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `BackupPolicyAssignment` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `ScheduledJob` | `metadata.id` | reachable; needs a live resource | resolves in the get and findby response schemas; its chain (tests/ga/chains/job.yaml) needs a CloudServer | POPULATED (`ok` vs `noid`) |
| `ScheduledJob` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `ScheduledJob` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Key` | `keyId` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{id}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `Kmip` | `id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{id}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `Kms` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Backup` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Backup` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `BlockStorage` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `BlockStorage` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Image` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Image` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Restore` | `metadata.id` | reachable; needs a live parent and child | resolves in the get and findby response schemas; findby path needs `{backupId}`, which are spec path parameters (settable once a parent exists), not excluded | not exercised (parent-scoped) |
| `Restore` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Restore` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Snapshot` | `status.failureReason` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |
| `Snapshot` | `status.error` | reachable; failure-only | resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource | POPULATED (`failget` vs `ok`) |

<!-- END status-field-table -->

## Counting controls

`python3 -I scripts/status_field_reachability.py` prints, and exits 2 (VOID) rather than 0 when any
is violated: kinds examined (36), declarations examined (88 on 33 kinds), skipped (0), a response-schema
walk of zero nodes, zero definitions, and the two controls (a known field resolves; an invented field is
reported unreachable). `--self-test` plants an undeclared field, an empty tree and an edited table.

## What this bears on

- **#234, question 3** (how `spec` is derived for a `createApiRef`-only kind): nothing here settles it.
  `createApiRef` appears in none of the 36 definitions. Question 1 (does `fieldMapping[].inPath` behave
  like `requestFieldMapping[].inPath`) is touched only in that `AlertRule` is the one kind with a
  findby `fieldMapping`; its declared `id` resolves in the unmapped schema, so the reachability result
  does not depend on the answer.
- **#208** (`deleteApiRef` orphan risk): `CloudServer` is one of the unread kinds (3 declarations) and
  its delete is delegated. Closing those fields needs a billable create whose teardown rests on the
  path #208 says has no end-to-end guarantee. Do not close them without a residue check.
