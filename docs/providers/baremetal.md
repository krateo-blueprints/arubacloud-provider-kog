---
type: Architecture
title: Aruba Cloud Bare Metal provider
description: Bare Metal provider reference — every resource, its verbs, identifiers and uncovered endpoints. Generated.
tags: [providers, aruba, reference]
timestamp: 2026-09-28T00:00:00Z
---

# Aruba Cloud Bare Metal provider

- **OpenAPI**: `Aruba.BaremetalProvider.Api` v1.0.0 (`openapi/baremetal-provider.json`, vendored unmodified — see [OAS policy](../oas-patches.md))
- **Security scheme**: `Bearer` (HTTP Bearer)
- **ConfigMap**: `arubacloud-baremetal-openapi` in `krateo-system`
- **Resources**: 1


| Kind | Verbs | Identifier(s) | Delegation |
|------|-------|---------------|------------|
| `Hpc` | findby, get, create | `metadata.name` | — |


## Hpc

> HPC provisioning is asynchronous. create returns 201 {monitorUri}; the controller polls GET .../hpcs/monitor/{id} (status Succeeded|Failed) via the async block in requeue mode, then finds the HPC by name to fill in status. handleParam: id binds the handle to Aruba's own parameter name, so the published OAS is used unmodified. HPC has no delete verb in the API.

| Verb | Method | Path |
|------|--------|------|
| findby | GET | `/projects/{projectId}/providers/Aruba.Baremetal/hpcs` |
| get | GET | `/projects/{projectId}/providers/Aruba.Baremetal/hpcs/{id}` |
| create | POST | `/projects/{projectId}/providers/Aruba.Baremetal/hpcs` |

status fields: `metadata.id, status.failureReason, status.error` · excluded from spec: `filter, id, limit, offset, projection, sort`

Configuration query params: `api-version, calculatePrices`

Sample: [`samples/baremetal/hpc.yaml`](../../samples/baremetal/hpc.yaml) · [`hpc-configuration.yaml`](../../samples/baremetal/hpc-configuration.yaml)

## Endpoints not exposed as a resource

Action-only, list-only or delegated endpoints (see [lifecycle-beyond-crud](../lifecycle-beyond-crud.md) and [coverage](../coverage.md)):

| Method | Path | Summary |
|--------|------|---------|
| GET | `/projects/{projectId}/providers/Aruba.Baremetal/hpcs/monitor/{id}` | Check HPC creation status |
| PUT | `/projects/{projectId}/providers/Aruba.Baremetal/hpcs/{id}/automaticrenew` | Set HPC automatic renew |
| PUT | `/projects/{projectId}/providers/Aruba.Baremetal/hpcs/{id}/name` | Rename HPC |
| GET | `/projects/{projectId}/providers/Aruba.Baremetal/hpcs/{id}/services` | Get HPC services |
