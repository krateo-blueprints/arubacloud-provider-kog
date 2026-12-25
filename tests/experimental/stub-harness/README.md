# Stub harness: what does the controller actually send?

Answers "which request does the controller make for this spec?" with **zero euros and no
credentials**: a real kind cluster, the real oasgen-provider at the CI pin, one real
RestDefinition, and a stub HTTP server standing in for Aruba that logs every request.

## The one idea: `spec.serverURL`

The RestDefinition CRD has a **`spec.serverURL`** field (oasgen #374). It replaces the OAS
`servers[0]` at runtime and is **mutable on the live object, with no restart**:

```sh
kubectl patch restdefinition <name> --type=merge \
  -p '{"spec":{"serverURL":"http://aruba-stub.aruba-stub.svc.cluster.local:8080"}}'
```

That is the whole redirect. No CoreDNS rewrite, no TLS, no copy of the OAS, and nothing under
`openapi/` or any committed RestDefinition is touched: the patch lives on the cluster object
only. If you are about to reach for a DNS hack or an edited OAS, stop; this field is why none
is needed.

## Files (one concern each)

| file | concern |
|---|---|
| `up.py` | stage 1, **heavy**: kind + oasgen-provider at `OASGEN_VERSION` / `KIND_NODE_IMAGE` read from `.github/workflows/validate.yaml`, then the metering ConfigMap and the `AlertRule` RestDefinition |
| `stub.py` | the fake vendor: answers `alertRules` routes from memory, logs each request, redacts credentials |
| `run.py` | stage 2, **heavy**: deploy the stub, patch `spec.serverURL`, apply a fake token and one CR carrying sentinels, dump the stub log, the controller log and the saved CR. Waits on a CONDITION over decoded request records (findby GET then create POST) and on Deployment `availableReplicas`; a timeout or an `observedGeneration` mismatch exits 2 (VOID), an absent `observedGeneration` does not. `--self-test` is offline |
| `control.py` | positive controls on the live harness: change the Configuration's `findby`, apply a new CR, diff the findby query |
| `harness.py` | shared: strict pin reader (VOIDs), `--cluster`, create/teardown guard, idempotent create; `--self-test` is offline |
| `capture.py` | offline: read a request log, `--find VALUE`, and `--self-test` |
| `evidence/` | the run that settled the question (below) |

## Running it

```sh
# stages 1 and 2 start kind and docker: take a slot, like every heavy job here
~/krateo/heavy.sh python3 tests/experimental/stub-harness/up.py  "$PWD"
~/krateo/heavy.sh python3 tests/experimental/stub-harness/run.py "$PWD" /path/to/outdir
python3 tests/experimental/stub-harness/control.py /path/to/outdir      # needs outdir/cr.json from run.py
python3 -I tests/experimental/stub-harness/capture.py /path/to/outdir/requests.jsonl --find SENTINEL-TYPOLOGY-7f3a
kind delete cluster --name kog-stub-harness                             # or run.py ... --teardown
```

Needs `kind`, `kubectl`, `helm`, `docker`, PyYAML, and network to pull the oasgen charts from
`ghcr.io`. The cluster name defaults to `kog-stub-harness` (`kog-prune-kinds`, `kog-prune-offline`
for the prune scripts) and is a parameter: `--cluster NAME` on `up.py`, `run.py`, `control.py`,
`prune_kinds.py` and `prune_image.py`, so concurrent runs cannot collide; an existing name is
refused, never built over or deleted. A failed `up` deletes the cluster it created, and
`run.py --teardown` deletes it however the run ends (Python `finally`, SIGTERM included). Pins are
read by `harness.py`, which VOIDs (exit 2) on a pin line it cannot match. Only `capture.py`,
`control.py --self-test` and `harness.py --self-test` are cheap.

Offline, any time, no cluster and no docker:

```sh
python3 -I tests/experimental/stub-harness/capture.py --self-test
```

It starts the real stub handler on loopback, so the redaction it tests is the one that runs
in the cluster, and it re-reads the committed evidence.

## Credential rule

The stub never writes a credential. `Authorization` and every header, query parameter or JSON
body key whose name matches `authorization|token|secret|password|api[-_]?key|cookie|credential`
is logged as `<redacted:NB>`, a **byte length** (`raw_query` as `name=<redacted>`). The harness
uses a fake token (`HARNESS-FAKE-TOKEN-not-a-credential`); no real credential belongs here and
none should be pointed at it. `capture.py` re-checks every log it reads and returns VOID
(exit 2) if a credential-named field is not in redacted form. Not covered: a secret that is in
the URL **path**, or in a field whose name does not look like a credential.

## What the committed evidence shows

`evidence/requests-all.json` (and `requests.jsonl`, its first run) was captured 2026-12-07
against the AlertRule kind. A sentinel `SENTINEL-TYPOLOGY-7f3a` was set on
`spec.properties.alertInfo.serviceTypology`:

- the sentinel is in the **POST body**, and **absent from the findby GET**, which sent
  `serviceName=&serviceTypology=` empty. The spec value does not feed findby.
- control: setting `findby.serviceTypology` on the **Configuration** to `CONFIG-TYPOLOGY-C1`
  does reach the query (`serviceTypology=CONFIG-TYPOLOGY-C1`), as does `api-version=9.9`.

`capture.py --self-test` asserts these facts against the file, so the evidence cannot drift
unnoticed. `controller.log` is the controller's own view (its Authorization is
`***REDACTED***`); `cr.json` is the applied CR.

**Since #203 a Configuration can no longer set `serviceTypology` or `serviceName`.** `evidence-203/requests-all.json`
(2026-12-24, at 1.17.0) is `control.py` with those definitions: the API server drops the field, `api-version=9.9` still
reaches the query, and neither parameter is sent at all, not even empty. The same run with the definitions from before
still sent `serviceTypology=CONFIG-TYPOLOGY-C1`. `control.py --self-test` holds the new run to that and shows that the
old one fails it.

## What this cannot show

- **How the real vendor interprets a parameter.** The stub answers from memory with shapes
  taken from `openapi/metering.json`. It can prove what was *sent*, never what Aruba *does*
  with it: an empty `serviceTypology=` may mean "all" or "none" or a 400 on the real API.
- Anything that depends on real state, latency, paging limits, async readiness or error bodies.
- Update or delete beyond what the stub's routes implement (PUT returns the stored item
  unchanged; the stub does not model the vendor's immutability).
- Kinds other than AlertRule without editing the route regexes in `stub.py` and the names in
  `up.py` / `run.py`.
- The GA bar. An API probe is not create/observe/drift/delete from a chain; this is neither.


## Update-body pruning on every census kind (#201)

`prune_kinds.py` + `prune_kinds_table.py` + `prune_kinds_compare.py` measure, on ONE kind cluster
and ONE stub, what the controller at the pin of the time (rest-dynamic-controller 1.8.3, digest verified by
`scripts/prune_capture.py`'s guard) sends in the update body. A kind is a row in
`prune_kinds_table.TABLE` (route, drifted field, sentinel spec), not new code. `up` builds the cluster,
`run` drives it, `finish` redoes `run`'s kubectl-only second half, `down` tears it down and verifies.
`Image` runs in the same cluster as the positive control. Evidence: `evidence-prune-kinds/`,
re-read by `prune_kinds_compare.py --self-test`.

Result (11 kinds, every update a NATIVE PUT): 9 kinds send exactly the census-absent paths and
everything else, and each announces the same paths in the `UpdateBodyPruned` Event and the
`krateo.io/prune-announced` annotation. **`VpcPeering` and `VpcPeeringRoute` disagree with the
census**: their update schema declares no `properties` at all, so the WHOLE `properties` section is
absent from the PUT (1 and 3 sentinel leaves, all present in the POST), while the Event announces
only `metadata.location`. Not measured: what the real vendor does with the shorter body.

### #247: whole-section drops, and the census anchored to the wire

`prune_capture.py`'s first census was produced by the same rule as its derivation, so the two agreed
while both were wrong. The census is now typed path-by-path from wire measurements
(`CENSUS_BASIS`), and `prune_kinds_compare.py --self-test` re-reads the evidence and fails if a census
entry is not what the PUT lost. `evidence-prune-kinds-247/` holds the run for `Restore`,
`SecurityRule`, `VpnRoute` (+ `Image` as the positive control), 4 controllers on one cluster
(`prune_kinds.py up REPO Restore,SecurityRule,VpnRoute,Image`).

- `SecurityRule` (5 leaves) and `VpnRoute` (2): the update schema OMITS `properties`; the PUT has no
  `properties` key; every leaf was in the POST. **No Event, no `krateo.io/prune-announced`, no
  `UpdateBody*` condition, no controller log line; the CR reads Ready/Synced.** Announced nowhere.
- `Restore`: the update schema HAS `properties` but declares no sub-properties; the PUT carries the
  section **intact**. A measured clean (the original comment in `prune_capture.py` was right for this
  shape; the expectation that Restore loses a leaf was wrong).
- Not measured: what the real vendor does with the shorter body; the 13 kinds that derive zero.


### #243 / #247: the same run at 1.8.3 and at 1.11.0 (`v1110_compare.py`)

Upstream asked for two measurements at **1.11.0**, with the 1.8.3 run as the control arm. `v1110_compare.py drive`
builds one cluster per version (`kog-v1110-0`, `-1`; `PRUNE_KINDS_OASGEN` is the SUBJECT chart version, the pin in
`validate.yaml` is untouched), runs all 15 rows (14 kinds + `Image`), runs the image-pin guard with the subject as an
explicit pin (a VOID stops the run), and tears down with verification. `compare` is offline. Evidence:
`evidence-v1110/{1.8.3,1.11.0}/` and `evidence-v1110/compare.txt`, re-read by `v1110_compare.py --self-test`.

- **Control fired at 1.8.3** (15 of 15 kinds): `UnmodelledKeysPresent` names `spec.metadata: id, project, uri`; none of the
  three is in any PUT body.
- **Run 1, 1.11.0:** the Event text is **byte-identical** at both versions on all 15 kinds, and the first PUT body is
  identical too. 1.17.0 gives the same text for `Image`, `SecurityGroup` and `Subnet` (2026-12-24).
- **RETRACTED 2026-12-24: this was called a misreport, and it is not one (#243).** We read the Event as "`id`, `project`
  and `uri` are sent". It says that `spec.metadata` is sent whole, and the names after the colon are the keys the vendor
  holds and the CR does not: "whether the vendor then drops the keys it was **not sent**" comes right after. That is
  what the PUT shows. The full sentence was in our own evidence from the start; we quoted half of it.
- **Run 2, pruned set: identical on all 15 kinds** (every path the PUT lost, and the `properties`-key bit). No regression.
- **New at 1.11.0, `UpdateBody*` conditions** (none exist at 1.8.3). On the 10 kinds whose update succeeded in the stub:
  `UpdateBodyComplete=False` / `UpdateBodyPathsPruned` naming the paths, or, for **`SecurityRule` and `VpnRoute`**,
  `UpdateBodyComplete=True`, "0 of 5 request-body paths were pruned from the last update",
  while their PUT lost the WHOLE `properties` section (5 and 2 leaves, all present in the POST). This is the first
  observation of the `True` state, and it is wrong for exactly the kinds #247 found invisible.
- **Limits.** `Backup`, `BlockStorage`, `Snapshot`, `Restore`, `VpnTunnel` have no `UpdateBody*` condition at either
  version: the stub answers their PUT with 200 and the controller reports `unexpected status: 200` (identical at both
  versions), so no condition was written. `Restore`'s condition is therefore unobserved. The Event is read from ONE
  stub GET shape (`id/project/uri` present); the real vendor was not consulted.


## Controller half of #198's status fields (`status_fields.py`, `status_stub.py`)

`heavy.sh python3 status_fields.py all REPO OUTDIR [--keep]` brings up ONE kind cluster with 28 kinds and a
stub whose behaviour per CR is chosen by the CR-name suffix (`-ok`, `-failget`, `-p400`, `-p500`, `-p503`,
`-noid`), so each kind carries its positive and negative arm on one controller. `finish` / `redo` are kubectl-only
follow-ups; `down OUTDIR` tears down and writes `teardown.txt`. Evidence: `evidence-status-fields/` (the stub log
is reduced to its POST records, 1870 of 8672; the CRs, the CRD status schemas, the plan and the verdicts are whole),
re-read by `python3 status_fields.py --self-test`.

Result: 63 of 64 declarations POPULATED with their control arm clean, 1 VOID (`DatabaseBackup metadata.id`). A failed
create (400 / 500 / 503, including a body carrying the declared paths) populated nothing on any kind.

**This is controller-half evidence only.** It shows the controller lifts a declared field from a response that
contains it. It does not show Aruba sends it, which `docs/status-field-reachability.md` records separately.
