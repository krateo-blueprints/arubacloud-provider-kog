---
type: Decision
title: Aruba API blockers
description: DRAFT for human review, not yet sent. The seven resource kinds this provider cannot take to GA because of Aruba API or account behaviour, grouped by the question each one asks of Aruba.
tags: [aruba, kog, ga, vendor, draft]
timestamp: 2026-12-05T00:00:00Z
---

# Aruba API blockers

> **DRAFT for human review. This document has not been sent to anyone.**

This provider's maintainers publish Kubernetes custom resources for 36 Aruba Cloud resource kinds. 28 of them meet our GA bar: create, observe, drift corrected, delete, all driven through the controller. Seven of the remaining eight are blocked by API or account behaviour that nothing on our side can change. (The eighth, `Registry`, is not shown to be blocked; see the note under category C.)

The seven are **three different questions**, and they are kept apart on purpose:

| | Question | Kinds |
|---|---|---|
| **A** | The API declares no endpoint for an operation we need. Is that deliberate? | `LoadBalancer`, `AiKey`, `Hpc` |
| **B** | The endpoint exists and the operation does not complete. | `Image`, `BackupPolicyAssignment` |
| **C** | The provider or resource does not appear to be reachable on our test account. | `Hpc`, `AlertRule`, `KaasBackup` |

`Hpc` is in both A and C: its OAS has no DELETE (A), and separately its collection answers 404 on our account (C). Both are stated below.

Sources: the per-kind notes in [coverage](coverage.md) (primary), [live-cluster-test](live-cluster-test.md), [ga-readiness](ga-readiness.md), and the vendored OpenAPI documents under `openapi/`, which are unmodified copies of the documents Aruba publishes. "OAS" below means those documents. Paths use `{projectId}` for the project; no account identifiers appear here.

## What we are not claiming

- **Category A is not an allegation.** A read-only or create-less resource may be intentional product design. We are asking whether it is, not asserting an omission.
- **Category C is not an allegation of a defect.** A 404 on a provider path, or a resource that does not provision, may simply mean the provider or service is not enabled on a trial or test account. We do not know, and we are asking.
- **Category B is the only place we describe behaviour as not completing**, and even there we do not claim a mechanism. For `BackupPolicyAssignment` we state that the resource stays present; we do not claim why. An earlier, stronger statement of ours ("delete proven not to complete") was withdrawn because the recorded `400` could also be an ordinary refusal of writes during a state transition ([coverage](coverage.md), `BackupPolicyAssignment` row). What replaced it is a measurement, given below.
- Where our evidence is thin we say so in the block for that kind.

---

## A. No declared endpoint for an operation we need

For each kind the question is the same: **is the missing operation deliberate, and if so, is there another supported way to perform it?**

### `LoadBalancer` (`Aruba.Network/loadBalancers`)

- **Declared (OAS, `network-provider.json`):** `GET /projects/{projectId}/providers/Aruba.Network/loadBalancers` and `GET .../loadBalancers/{id}`. No POST, PUT or DELETE.
- **Consequence:** the provider can find and read a load balancer but never create, update or delete one ([coverage](coverage.md), `LoadBalancer` row).
- **Our understanding, not measured by us:** a load balancer comes into existence only as a side effect of a Kubernetes `Service` of type `LoadBalancer` inside a KaaS cluster ([ga-readiness](ga-readiness.md), "`network/LoadBalancer`"). We did not provision a cluster to confirm it.
- **Evidence strength:** thin. This rests on the OAS alone; no live request against this collection is recorded in the repository.

### `AiKey` (`Aruba.Profile/aiKeys`)

- **Declared (OAS, `profile.json`):** `GET` on the collection; `GET`, `PUT`, `DELETE` on `.../aiKeys/{id}`; `POST .../aiKeys/{id}/enable` and `POST .../aiKeys/{id}/disable`. **No POST on the collection.**
- **Measured:** a sweep on 2026-10-28 found zero AI keys in all five projects on the account, so there was nothing to adopt either ([coverage](coverage.md), `AiKey` row).
- **Consequence:** no sequence of API calls we know of creates one, so none of the declared operations has been exercised against a real resource.
- **Evidence strength:** the OAS declaration and the sweep are solid; there is no recorded response from the collection GET beyond "empty".

### `Hpc` (`Aruba.Baremetal/hpcs`)

- **Declared (OAS, `baremetal-provider.json`):** `POST` and `GET` on the collection; `GET` on `.../hpcs/{id}`, `.../hpcs/monitor/{id}` and `.../hpcs/{id}/services`; `PUT .../hpcs/{id}/name` and `PUT .../hpcs/{id}/automaticrenew`. **No DELETE on any path.** ([coverage](coverage.md), `Hpc` row.)
- **Consequence:** a bare-metal cluster created through the provider could not be removed through it. For that reason we created none.
- **Evidence strength:** the OAS declaration is solid. Nothing was created, so there is no live behaviour to report. The separate account-level question is in category C.

### Ask A

For each of `LoadBalancer`, `AiKey` and `Hpc`: **is the absence of the named operation (create for `LoadBalancer` and `AiKey`; delete for `Hpc`) intentional? If it is, which API or console action is the supported way to create an AI key, to create a load balancer, and to release a bare-metal cluster, so that we can document the resource as read-only or unmanageable instead of leaving it half-supported?** If it is not intentional, is an endpoint planned?

---

## B. The endpoint exists and the operation does not complete

### `Image` (`Aruba.Storage/images`)

- **Declared (OAS, `storage-provider.json`):** `GET`, `POST` on the collection; `GET`, `PUT`, `DELETE` on `.../images/{id}`.
- **Measured 2026-10-27, directly against the API ([coverage](coverage.md), `Image` row):**
  - `POST /projects/{projectId}/providers/Aruba.Storage/images` with `source: {type: Volume, value: <full volume URI>}` returned **201**.
  - The image went straight to `InCreation` and had stayed there for **78 minutes and counting** when the note was written.
  - Over that time **54 DELETEs** were issued, every one refused with `400 {"field":"Status","errorMessage":"Status is invalid"}`.
  - Its `status` never carried more than `{creationDate, state}`: no `failureReason`, no `error`, no terminal state. It never reached `Failed`.
- **A confound we removed:** the first probe deleted the source volume about 13 minutes in. A second run kept the source volume alive for the whole image delete attempt and the image still would not delete. Losing the source was not the cause.
- **Also measured:** `PUT` is refused while it sits in `InCreation`: `400 Status InCreation is invalid for Action Update`.
- **Resource ids on record (given so Aruba can look them up):** `6ae04d3e984f54e9730dfce5` (the first probe) and `6ae08924984f54e9730e0598` (the second run). Both were last recorded in `InCreation`; their current state is not recorded here.
- **Evidence strength:** strong for create-then-stuck and for the refused DELETEs. The elapsed time and count are as recorded on 2026-10-27; they are lower bounds, not a final figure. We do not claim that `400 Status is invalid` is wrong in itself: it is the state-transition refusal this API gives elsewhere. The question is why the image never leaves `InCreation`.

### `BackupPolicyAssignment` (`Aruba.Schedule/backupPolicyAssignments`)

- **Declared (OAS, `schedule-provider.json`):** `POST`, `GET` on the collection; `PUT`, `DELETE`, `GET` on `.../backupPolicyAssignments/{id}`.
- **Verified live, re-proven 2026-10-31:** create, observe, and drift correction all work ([coverage](coverage.md), `BackupPolicyAssignment` row). Only delete does not complete.
- **Measured, delete ([coverage](coverage.md), same row):**

  | assignment | time in `Deleting` | target volume | what it rules out |
  |---|---|---|---|
  | first | 56 days | deleted by hand | "it just takes a while"; but **confounded**, because the volume was removed out of order |
  | second | 8 days | still present | "you removed the volume it binds" |
  | third | 45 minutes, instrumented | present throughout the window | nothing uncontrolled |

  A separate run on 2026-10-23 waited 75 minutes with the referenced volume alive and the policy `Active` throughout. The assignment still read 200. The 45-minute run recorded: `DELETE NOT CONFIRMED after 45 min: ... still reads 200`.
- **The case that matters** is the 8-day assignment: its volume is intact and reports `NotUsed`. Its id is `6adb152d97493a7adf79529d`. The 45-minute assignment is `6ae5b316c7425cdb05e69c68`. The volume attached to the 8-day assignment was deliberately left in place so the case stays intact.
- **Consequence for the account:** while an assignment is stuck in `Deleting`, a new assignment to the same volume is refused with `400 {"fieldName":"BackupPolicyAssignment","errorMessage":"There is already a backup policy assigned to the resource"}`. The volume itself reports `NotUsed`, so nothing on the volume explains the refusal. A volume bound by a stuck assignment can still be deleted normally.
- **A control we have:** two policies on the same project and api-version, minutes apart. The one with no assignment referencing it deleted at once (404). The one referenced by a stuck assignment answered `DELETE -> 200` and went to `Deleting`. We read that as dependency order, not a defect in policy deletion.
- **Previously reported:** the repository records that this was reported to Aruba on 2026-10-31 with six resource ids. Those ids and any reply are not in the repository, so we do not repeat or cite them here.
- **Evidence strength:** strong that the assignment remains present and readable. **Thin on the raw DELETE exchange:** the recorded observation is the controller's finalizer waiting and the resource still reading 200. The repository does not record the exact status and body of the DELETE request issued against an assignment, so we do not quote one. No mechanism is claimed.

### Ask B

1. **`Image`:** for the two ids above, **what state is each in, and what is required for an image created from a volume source to leave `InCreation`? Can the two be removed on your side?** If a successful creation needs an input we did not send, which one?
2. **`BackupPolicyAssignment`:** for the two ids above, **why does `DELETE` leave the assignment in `Deleting` and still readable, with its target volume healthy, for days? Can they be removed on your side, and is there a documented precondition for a successful delete?**

---

## C. The provider or resource is not reachable on our account

None of this is claimed to be a defect. The question is whether the account is entitled to, or provisioned for, the service.

### `Hpc` (see also A)

- **Measured 2026-10-20 ([coverage](coverage.md), `Hpc` row):** `GET /projects/{projectId}/providers/Aruba.Baremetal/hpcs` returns **404**, on api-version 1.0 and on 1.1. We read that as the provider not being enabled on this account.
- **Evidence strength:** thin. The recorded result is the status code on those two versions; the response body is not recorded in the repository. No `POST` was attempted (see A for why).

### `AlertRule` (`Aruba.Insight/alertRules`)

- **Declared (OAS, `metering.json`):** `POST`, `GET` on the collection; `GET`, `PUT`, `DELETE` on `.../alertRules/{alertRulesId}`.
- **Measured 2026-10-20 ([coverage](coverage.md), `AlertRule` row):** `Aruba.Insight/alertRules` returns **404** on api-version 1.0 and 1.1. This is a collection `GET` answering 404, not an empty list. The provider name `Aruba.Metering/alertRules` is refused as `Unknown Provider`. Our findby is a collection read, so it answers 404 as well.
- **Evidence strength:** thin to moderate. Status codes and the `Unknown Provider` string are recorded; response bodies for the 404 are not. We did not attempt a create.

### `KaasBackup` (`Aruba.Container/kaas/{kaasId}/backups`)

This kind differs from the other two in C, and the difference matters: the endpoint exists and **accepts** the request, so the evidence is a provisioning failure rather than an unreachable path. We keep it here because the question we recorded for Aruba is entitlement, quota or backing service, not payload, the payloads having been exhausted ([live-cluster-test](live-cluster-test.md), "KaasBackup does not provision either"). If Aruba answers that it is an API defect, it moves to B.

- **Declared (OAS, `container-provider.json`):** `POST`, `GET` on `.../kaas/{kaasId}/backups`; `PUT`, `DELETE`, `GET` on `.../backups/{id}`.
- **Measured, with state logged on every transition ([coverage](coverage.md), `KaasBackup` row):** create is accepted and the backup reads `InCreation` at t+0s. It moves to `Failed` at **t+1631s** (run of 2026-10-31) and at **t+1637s** (run of 2026-10-23). The status carries no `failureReason` and no `error`. `PUT` against the `Failed` backup is refused with `400` `{fieldName: Status, errorMessage: Invalid status}` for every body tried.
- **What did work:** the `DELETE` is verified by a 404 with the parent cluster still alive.
- **What we ruled out:** a `billingPeriod` of `NotAPeriod` was an earlier suspect; a run sending `Hour` failed identically.
- **The comparison that makes this a question rather than a defect report:** on the same account the parent `Kaas` reaches `Active` in 266s, while `container/Registry` shows the same signature (accepted, 1818s `InCreation`, then `Failed`, no diagnostic). Registry is not one of the seven, but it is the second half of that pattern.
- **Evidence strength:** strong that the backup fails after about 27 minutes with no diagnostic, in two runs. What we cannot say is why; the account-level explanation is a hypothesis.

### Ask C

1. **`Hpc` and `AlertRule`:** **is `Aruba.Baremetal` enabled for our account, and is `Aruba.Insight/alertRules` the correct, enabled provider path for alert rules? If either needs enabling or a different api-version, what is the supported way to get it?** (`Aruba.Metering` was refused as unknown, so we need the correct name if `Insight` is not it.)
2. **`KaasBackup` (and `Registry`):** **do Kaas backups and registries require an entitlement, quota or backing service that our account lacks, and is there a way to surface that as an error instead of a silent `Failed` with no `failureReason`?** If they should provision, what in the request are we missing?

---

## Summary of the asks

| Cat. | Kinds | Ask in one line |
|---|---|---|
| A | `LoadBalancer`, `AiKey`, `Hpc` | Is the missing create/delete deliberate, and what is the supported alternative? |
| B | `Image`, `BackupPolicyAssignment` | Why does a delete or an initial creation not complete for the listed resource ids, and can they be cleared? |
| C | `Hpc`, `AlertRule`, `KaasBackup` | Is the provider enabled for our account, and what is the correct path or entitlement? |
