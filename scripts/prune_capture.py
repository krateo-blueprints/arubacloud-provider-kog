#!/usr/bin/env python3
"""Capture the controller's own announcement of an update-body prune (#201), per kind.

    KUBE_CONTEXT=<ctx> python3 -I scripts/prune_capture.py [-n NS] [--since 3600] [--kinds A,B]
    python3 -I scripts/prune_capture.py --derive        # offline: print the expected paths
    python3 -I scripts/prune_capture.py --self-test     # offline: plant every outcome

      exit 0  every examined kind is MATCH
      exit 1  FINDING -- some kind DIFFERS or announced NOTHING (and nothing says why)
      exit 2  VOID -- the instrument could not see what it measures (zero Events listed,
              the refusal channel unmeasured, an Event REFUSED by the apiserver, an Event whose
              list is capped and cannot be completed, an unparseable message, or expected-path
              data that no longer reproduces the census, or -- VOID_IMAGE_PIN -- a running
              rest-dynamic-controller whose image is not the pinned one). NOT a pass, and
              wins over exit 1.

WHAT IS CAPTURED. rest-dynamic-controller (oasgen-provider, go/rest-dynamic-controller/
internal/controllers/prune_announce.go, read at TAG 1.8.3; the Event was re-read at 1.17.0 on 15 kinds and parses the same) emits, when an update
body had nested fields removed, a Kubernetes Warning Event with reason `UpdateBodyPruned`
(or `UpdateBodyObjectEmptied` when the prune left an object as `{}`), once per CHANGE of the
removed set (annotation krateo.io/prune-announced), and a log line carrying the FULL list.
It is an Event, NOT a status condition from this script's point of view (an
UpdateBodyComplete-style condition also exists; it is not read here).

WHICH BINARY (VOID_IMAGE_PIN). Everything above describes the controller AT THE PIN. Before
any per-kind row is produced, live() lists EVERY pod and partitions it (#238 item 2):
  EXAMINED  a container image names rest-dynamic-controller, OR the pod's name is a controller
            Deployment's pod for one of OUR RestDefinitions (`<metadata.name>[-v<ver>]-controller-..`,
            names read from restdefinitions/*/*.yaml, none typed here). The second rule is what
            finds a hand-built image under any name: the controller for our kinds is deployed
            under our RestDefinition's name whatever its image is called. A by-name pod with no
            rdc-named container has ALL its containers examined.
  SKIPPED   everything else, COUNTED and its first names listed in every success line and every
            VOID message ("N pods listed, E examined (by image a, by name b, by both c), S
            skipped (...)"). A bare `-controller` suffix is deliberately NOT a rule: it would
            sweep in every composition-dynamic-controller and VOID on a healthy fleet.
Widening what is examined can only add VOIDs; it never accepts anything. NOT closed: a controller
for our kinds deployed by hand under a name that is neither ours nor carries an rdc image, and
that states no emitter on its Events, is invisible. Nothing offline can enumerate "every process
that may write an Event": any client with RBAC can, kubectl included. Closing it needs the
apiserver's audit log (a cluster read this guard refuses to make) and is not worth it, because
the census Events are only ever produced by the controllers our RestDefinitions create.
Every examined container must be exactly `<repo>:<pin>` by TAG, with the running digest verified
(next section). It is VOID, naming the tag found and the pin expected, when: no examined pod
exists, a container has no readable image or no tag, the tag is not a version (`110-test`,
`108-live`), the tag is another version, or the repository is not the canonical one AND the running
digest is not a recorded one (below). A NO_EVENT from a hand-built image says nothing about
pruning at the pin. There is deliberately NO flag to measure an unpinned image.

MIRRORS (#238 item 4). The repository string is not the identity; the digest is. A pull-through
cache or mirror (`mirror.corp:5000/proxy/ghcr.io/krateo-platformops/rest-dynamic-controller:1.8.3`)
is accepted ONLY when the kubelet's running digest is a recorded digest of the pin, and the success
line says the repository differed and that the digest decided. With an unrecorded digest, an
attestation digest, another version's digest or another tag, it is VOID exactly as before. A mirror
that re-encodes manifests changes the digest and so VOIDs: it cannot be shown to be the same bytes.

EMISSION ORDER (#238 item 3). The pods are read when the capture runs; the Events vouched for were
spoken earlier and outlive pods by about an hour. Emission time is not readable afterwards, so
check_emission_order() asserts what is: no examined container started after the first occurrence
(firstTimestamp, not the advancing lastTimestamp) of any in-window UpdateBody* Event, every such
Event is dated, every examined container's start is readable, and no Event names as its emitter a
pod discovery skipped. A roll or restart between chain and capture therefore VOIDs ("re-run the
chain against the settled controller"). NOT established: it is one global comparison, not per
controller (one restart anywhere voids the run); an emitter naming no current pod is COUNTED, not
refused (the field is client-asserted and what this controller writes there is unconfirmed offline);
startedAt (kubelet clock) and the Event stamps are different clocks. The absence claims cover only
the time since the examined containers started, which the report prints beside the window.

DIGEST (issue #238). Every container's `status.containerStatuses[].imageID` digest must be
readable (an unreadable one is VOID: the binary is unidentified), all pods must run ONE digest,
a digest written in the pod's own image field must equal the running one, and the running
digest must be one of the digests RECORDED for the pinned version in
scripts/rdc-image-digests.yaml (data, with the registry commands that produced it): the
published INDEX digest first (what containerd reports for a normal multi-arch pull), else a
per-platform manifest digest (an explicit-platform pull, or a mirror that flattened the
index). A recorded BUILD ATTESTATION digest (provenance/SBOM) is refused by name; any other
digest is refused as unrecognised. The running digest is printed in the success line and in
every VOID message.
DECISION when the pinned version has NO recorded digest: VOID, never a fallback to the old
tag-plus-report. A fallback would be a way to report a clean result against a binary the tool
cannot verify, and it would be taken exactly when someone bumps the pin and forgets the data.
The brittleness is bounded: the --self-test (run in CI by check_document_coverage.py) has an
arm that fails while the pin has no record, so a bump without the data edit fails in CI, not
in a credential window. The message says which file to edit.

THREE RESIDUAL LIMITS, each judged (#238), none fixable inside an offline guard:
  1. The recorded data is trusted: a wrong digest typed into the file is accepted. INHERENT to
     "offline". Closing it means re-deriving the digests from the registry (or verifying a
     signature) at run time -- a network call this guard exists not to make -- or in a separate
     scheduled CI job, which is a different tool. Not worth it for a file of 3 versions whose
     entries were pulled by two parties and are held by an independent second copy in the
     self-test (arm y; that copy is NOT independent for versions added later). Note the asymmetry:
     a wrong ATTESTATION entry cannot admit bad bytes; a wrong index/platform entry can.
  2. A tag moved in the registry after the data was recorded is invisible. This one fails SAFE:
     the guard compares DIGESTS, so the cluster running the re-pushed tag reports a digest the
     file does not list and VOIDs; it can never pass a binary that is not a recorded one. What is
     lost is only the knowledge that the pin now resolves elsewhere. The one false pass is a tag
     already moved BEFORE the data was recorded, which is limit 1.
  3. imageID is the kubelet's claim: a tampered node or a writer of pod status can forge it.
     INHERENT: reading the bytes themselves means hashing the image from the node's content
     store, which needs node access. Not worth it: whoever can forge pod status can equally forge
     the Events and logs this tool reads, so the guard's threat model is a mistaken setup (a stale
     tag, a local build, a mirror), not an adversary, and that is what it catches.

THE THREE OUTCOMES, never conflated
  (a) MATCH      announced paths == the expected paths for the kind
  (b) DIFFERS    announced paths differ; BOTH directions are printed:
                   announced-not-expected  (a prune the census did not predict)
                   expected-not-announced  (see "what this does not establish": a CR that
                                            did not set a field cannot have it pruned)
                 an `UpdateBodyObjectEmptied` Event also lands here, named
  (c) NO PRUNE ANNOUNCED, split into two that must never share a label:
      (c1) NO_EVENT          no Event AND the rdc log was read AND it holds no Event refusal
      (c2) VOID_REFUSED      no Event AND the rdc log holds `Server rejected event` that is
                             this kind's (or that cannot be attributed to another kind).
                             The Event may have existed and been REFUSED by the apiserver
                             (1024-byte note limit): `kubectl get events` cannot show it.
                             A VOID, not a pass, not "pruning is not happening".
      VOID_UNMEASURED        no rdc pod found, so a refusal cannot be excluded: also VOID.

HOW A REFUSAL IS TOLD FROM AN ABSENCE. Reused, not reimplemented, from condition_capture.py:
Kube, read_component_logs (every rest-dynamic-controller pod, current + --previous, with its
coverage gaps), rejection_lines / event_rejections (client-go's `Server rejected event
(will not retry!)`). A refusal line is attributed to a kind by the `Kind:"X"` in client-go's
dump of the Event; a line that names another kind or a non-UpdateBody reason is NOT this
kind's; a line that names neither is conservatively EVERY silent kind's.

CLAMPED IS NOT REFUSED. event_clamp.go (present from 1.4.0, so at 1.8.3) cuts a note over
1024 bytes with ` ... [truncated N bytes]`, and the prune message budgets itself to 1000
bytes with ` (+N more, see the controller log)`. Both leave a PRESENT but INCOMPLETE Event.
That list is completed from the controller log line's full `removed` list when one is
found; otherwise the kind is VOID (incomplete), never "missing paths".

EXPECTED PATHS ARE DERIVED, not typed in: derive_expected() walks, for each RestDefinition
that has both a create and an update verb, the vendored OAS create-body schema against the
update-body schema and lists nested properties the create declares and the update omits
(arrays normalised to `[]`). THE RULE (#247, measured on the wire at the pin): when the update
schema OMITS an object the create declares (SecurityRule, VpcPeering, VpcPeeringRoute, VpnRoute:
`properties`), the controller never assembles it and the WHOLE section is absent from the PUT, so
EVERY LEAF the create declares under it is pruned -- and for SecurityRule and VpnRoute nothing
announces it. A key that is PRESENT in the update but declares no sub-properties (Restore) is NOT
pruned: measured, its PUT carries the section intact. (An earlier reading of #247 expected Restore
to lose its leaf; the wire refuted that, so the original "declares NO properties is not pruned"
holds for that shape and is what WIRE_CLEAN records.) A top-level scalar key (Key.algorithm) stays
outside the census: that boundary is a choice, not a measurement. Checked on EVERY run against
CENSUS below.

CENSUS: exact per-kind PATH lists, each anchored to a wire measurement (CENSUS_BASIS), NOT
generated by derive_expected(): a census produced by the rule it checks agrees with it whatever
the rule says. 14 kinds, 51 field paths. If the derivation stops reproducing it -- an OAS
document moved, a RestDefinition changed verbs, or the rule above is wrong -- the run is VOID: the
expectations are no longer evidence.

READS ONLY: kubectl get events / pods / logs. Every kubectl carries --context; there is no
default context.
"""
import argparse
import glob
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))     # -I drops the script dir from sys.path

import yaml  # noqa: E402
import condition_capture as cc  # noqa: E402  (Kube, read_component_logs, rejection_lines)
from providers import PROVIDERS  # noqa: E402

REASONS = ("UpdateBodyPruned", "UpdateBodyObjectEmptied")
RDC_NEEDLE = dict(cc.COMPONENTS)["rdc"]

# 2026-12-05 / 2026-12-07 measurements (issues #201, #247): kind -> exact pruned field paths.
# What would invalidate it: a vendored OAS document change, a RestDefinition verb change, or a
# change in the prune rule. derive_expected() must reproduce it exactly or the run is VOID.
#
# #247: the census is NOT generated by derive_expected(). The first census was produced from the
# same rule the derivation implements, so the two agreed while both were wrong for five kinds
# (an agreement between a derivation and a census it generated carries no information). Every
# entry below is the exact path set the PUT body was MEASURED to lack (POST-versus-PUT contrast),
# read off the committed evidence; CENSUS_BASIS says where, per kind, and
# tests/experimental/stub-harness/prune_kinds_compare.py --self-test re-reads that evidence and
# fails if a census entry is not what the wire showed. A kind may be added here as "schema"
# (derived, not yet on the wire) -- the self-test refuses that basis for any shipped entry.
CENSUS = {
    "Backup": ("properties.retentionDays", "properties.sourceVolume", "properties.type"),
    "BlockStorage": ("properties.backup", "properties.bootable", "properties.image",
                     "properties.snapshot", "properties.type"),
    "Image": ("properties.bootable", "properties.cpu", "properties.hd", "properties.os",
              "properties.ram", "properties.sha", "properties.source", "properties.users"),
    "Kaas": ("properties.autoscalerProfile", "properties.identity", "properties.nodeCidr",
             "properties.podCidr", "properties.preset", "properties.securityGroup",
             "properties.subnet", "properties.vpc"),
    "KaasBackup": ("properties.retentionDays", "properties.type"),
    "Registry": ("properties.adminUser", "properties.blockStorage", "properties.preset",
                 "properties.securityGroup", "properties.subnet"),
    "SecurityGroup": ("properties.preset",),
    "Snapshot": ("properties.volume",),
    "Subnet": ("properties.dhcp", "properties.network", "properties.type"),
    "VpnTunnel": ("properties.billingPlan", "properties.ipConfigurations"),
    # whole `properties` section dropped (update schema cannot carry it): every create leaf
    "VpcPeering": ("metadata.location", "properties.remoteVpc.uri"),
    "VpcPeeringRoute": ("metadata.location", "properties.billingPlan.billingPeriod",
                        "properties.localNetworkAddress", "properties.remoteNetworkAddress"),
    "SecurityRule": ("properties.direction", "properties.port", "properties.protocol",
                     "properties.target.kind", "properties.target.value"),
    "VpnRoute": ("properties.cloudSubnet", "properties.onPremSubnet"),
}
CENSUS_BASIS = {
    **{k: "wire #246 (evidence-prune-kinds): 9 kinds, exactly these paths absent from the PUT"
       for k in ("Backup", "BlockStorage", "Image", "Kaas", "KaasBackup", "Registry",
                 "SecurityGroup", "Snapshot", "Subnet", "VpnTunnel")},
    "VpcPeering": "wire #246 (evidence-prune-kinds)",
    "VpcPeeringRoute": "wire #246 (evidence-prune-kinds)",
    **{k: "wire #247 (evidence-prune-kinds-247)" for k in ("SecurityRule", "VpnRoute")},
}
# Kinds the wire shows are CLEAN although a schema-reading argument said they would lose a section.
# A clean is only admissible when it is recorded here with its evidence; an unrecorded empty list
# is the re-blinding. Restore: its update HAS `properties` with no sub-properties, and the PUT
# carries properties.destinationVolume.uri intact (4 PUTs, 0 Events, no annotation).
WIRE_CLEAN = {"Restore": "wire #247 (evidence-prune-kinds-247): PUT carries `properties` intact"}

V_MATCH, V_DIFFERS, V_NO_EVENT = "MATCH", "DIFFERS", "NO_EVENT"
V_VOID_REFUSED, V_VOID_UNMEASURED = "VOID_REFUSED", "VOID_UNMEASURED"
V_VOID_INCOMPLETE, V_VOID_UNPARSEABLE = "VOID_INCOMPLETE", "VOID_UNPARSEABLE"
V_VOID_IMAGE_PIN = "VOID_IMAGE_PIN"      # run-level: raised before any per-kind row exists
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
DIGEST_FULL_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


DIGESTS_FILE = os.path.join(ROOT, "scripts", "rdc-image-digests.yaml")


class Void(Exception):
    """The instrument could not see what it measures."""


def load_rdc_digests(path=None):
    """The recorded rest-dynamic-controller digests: {version: {"index": d, "platforms":
    {platform: d}, "attestations": [d, ..]}}. Raises Void on anything malformed (a file the
    guard cannot trust is not a file it can verify against): unreadable or unparseable file,
    a repository that is not the rest-dynamic-controller one (the oasgen-provider image is a
    different artifact), a non-version key, a digest that is not `sha256:` + 64 hex, a missing
    index, or ANY digest recorded twice (an attestation also listed as runnable would turn
    the by-name refusal into an acceptance)."""
    path = path or DIGESTS_FILE
    try:
        with open(path) as fh:
            doc = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError) as e:
        raise Void(f"{V_VOID_IMAGE_PIN}: the recorded digests cannot be read ({e}), so the "
                   f"running bytes cannot be verified")
    where = os.path.relpath(path, ROOT) if path.startswith(ROOT) else path
    if not isinstance(doc, dict) or doc.get("repository") != cc.RDC_IMAGE_REPO \
            or not isinstance(doc.get("versions"), dict):
        raise Void(f"{V_VOID_IMAGE_PIN}: {where} must name repository {cc.RDC_IMAGE_REPO} and "
                   f"hold a `versions` map")
    out = {}
    for ver, rec in doc["versions"].items():
        ver = str(ver)
        if not VERSION_RE.match(ver) or not isinstance(rec, dict):
            raise Void(f"{V_VOID_IMAGE_PIN}: {where}: `{ver}` is not a version with a record")
        plats = rec.get("platforms") or {}
        atts = rec.get("attestations") or []
        if not isinstance(plats, dict) or not isinstance(atts, list):
            raise Void(f"{V_VOID_IMAGE_PIN}: {where}: {ver}: platforms must be a map and "
                       f"attestations a list")
        seen = {}
        for role, d in [("index", rec.get("index"))] + \
                [(f"platform {k}", v) for k, v in plats.items()] + \
                [("attestation", v) for v in atts]:
            if not isinstance(d, str) or not DIGEST_FULL_RE.match(d):
                raise Void(f"{V_VOID_IMAGE_PIN}: {where}: {ver}: {role} `{d}` is not a "
                           f"sha256:<64 hex> digest")
            if d in seen:
                raise Void(f"{V_VOID_IMAGE_PIN}: {where}: {ver}: {d} is recorded as both "
                           f"{seen[d]} and {role}")
            seen[d] = role
        out[ver] = {"index": rec["index"], "platforms": dict(plats), "attestations": list(atts)}
    return out


def classify_digest(running, rec):
    """(kind, problem) for a running digest against one version's record. kind is
    `index` or `platform <os/arch>` when accepted (problem None); otherwise kind is None and
    problem says why. Order matters: the attestation refusal comes first so a digest can never
    be waved through as merely 'unfamiliar'."""
    if running in rec["attestations"]:
        return None, (f"{running} is a build ATTESTATION (provenance/SBOM) manifest of the "
                      f"published image, not a runnable image: something is wrong with what "
                      f"this pod resolved")
    if running == rec["index"]:
        return "index", None
    for plat, d in sorted(rec["platforms"].items()):
        if running == d:
            return f"platform {plat}", None
    return None, (f"{running} matches no digest recorded for this version (index "
                  f"{rec['index']}, platforms {', '.join(sorted(rec['platforms'].values()))}): "
                  f"these are not the published bytes")


# ------------------------------------------------------------------ expected paths
def _deref(doc, node, depth=0):
    if not isinstance(node, dict) or depth > 12:
        return node if isinstance(node, dict) else {}
    if "$ref" in node:
        return _deref(doc, doc["components"]["schemas"][node["$ref"].split("/")[-1]], depth + 1)
    if "allOf" in node:
        merged = {"properties": {}}
        for sub in node["allOf"]:
            sub = _deref(doc, sub, depth + 1)
            merged["properties"].update(sub.get("properties") or {})
            for k in ("type", "items"):
                if k in sub:
                    merged[k] = sub[k]
        for k in ("type", "items"):
            if k in node:
                merged[k] = node[k]
        merged["properties"].update(node.get("properties") or {})
        return merged
    return node


def _body(doc, path, method):
    op = (doc["paths"].get(path) or {}).get(method.lower())
    schema = (((op or {}).get("requestBody") or {}).get("content") or {}) \
        .get("application/json", {}).get("schema")
    return _deref(doc, schema) if schema else None


def _leaves(doc, node, prefix, depth=0):
    """Every leaf the create schema declares under `node`: scalars, and arrays of scalars as
    `x[]`. An object is expanded, never reported whole (the census counts what the PUT loses)."""
    node = _deref(doc, node)
    if depth > 12:
        return [prefix]
    if "items" in node:
        sub = _deref(doc, node["items"])
        return _leaves(doc, sub, prefix + "[]", depth + 1) if sub.get("properties") else [prefix]
    props = node.get("properties") or {}
    if not props:
        return [prefix]
    out = []
    for key, sub in props.items():
        out += _leaves(doc, sub, f"{prefix}.{key}", depth + 1)
    return out


def _walk(doc, create, update, prefix, out, depth):
    """THE RULE (#247, measured on the wire at the pin). When the update schema OMITS an object the
    create declares, the controller never assembles it: the WHOLE section is absent from the PUT, so
    every leaf the create declares under it is pruned (SecurityRule, VpcPeering, VpcPeeringRoute,
    VpnRoute: `properties` absent from the update schema). The earlier comment here said an update
    that declares nothing is not pruned; that is true ONLY for the other shape, and the wire says
    so: Restore's update HAS `properties` but declares no sub-properties, and its PUT carries the
    whole section intact (the object is treated as free-form), so a key PRESENT with no
    sub-properties yields nothing. Omitted -> every leaf; present-but-empty -> nothing.
    A top-level key that is a SCALAR (Key.algorithm) stays outside the census, as before."""
    create, update = _deref(doc, create), _deref(doc, update)
    if "items" in create:
        if "items" in update:
            _walk(doc, create["items"], update["items"], prefix + "[]", out, depth)
        return
    uprops = update.get("properties")
    if not uprops:              # key PRESENT, declaring nothing: passed through intact (Restore, measured)
        return
    for key, sub in (create.get("properties") or {}).items():
        path = f"{prefix}.{key}" if prefix else key
        if key not in uprops:
            if depth > 0:       # nested: reported as the omitted subtree's root, as always
                out.append(path)
            elif _deref(doc, sub).get("properties"):
                out.extend(_leaves(doc, sub, path))     # a whole top-level SECTION is absent: every leaf
            continue
        _walk(doc, sub, uprops[key], path, out, depth + 1)


def derive_expected(root=ROOT):
    """{kind: sorted pruned paths} for every kind that has a create and an update body."""
    docs = {}
    out = {}
    for f in sorted(glob.glob(os.path.join(root, "restdefinitions", "*", "*.yaml"))):
        prov = os.path.basename(os.path.dirname(f))
        with open(f) as fh:
            res = yaml.safe_load(fh)["spec"]["resource"]
        verbs = {v["action"]: v for v in res["verbsDescription"]}
        if "create" not in verbs or "update" not in verbs:
            continue
        if prov not in docs:
            with open(os.path.join(root, "openapi", PROVIDERS[prov])) as fh:
                docs[prov] = json.load(fh)
        doc = docs[prov]
        cb = _body(doc, verbs["create"]["path"], verbs["create"]["method"])
        ub = _body(doc, verbs["update"]["path"], verbs["update"]["method"])
        if not cb or not ub:
            continue
        found = []
        _walk(doc, cb, ub, "", found, 0)
        out[res["kind"]] = sorted(set(found))
    if not out:
        raise Void("derive_expected found no RestDefinition with both a create and an update "
                   "body: zero kinds derived is not 'zero prune expected'")
    return out


# Kinds whose update schema OMITS `properties` (#247). Their derived list was EMPTY once, which
# made them absent from every census and every MATCH/MISMATCH line; an empty list for any of them
# is the re-blinding, and is refused by name rather than left to the census comparison alone.
MUST_DERIVE_NONEMPTY = ("SecurityRule", "VpcPeering", "VpcPeeringRoute", "VpnRoute")


# Kinds that derive ZERO and have NOT been put on the wire. Listed so a new empty kind cannot appear
# unnoticed (the self-test fails on an unrecorded one); being listed is not a clean, it is a debt.
NOT_MEASURED_EMPTY = ("AlertRule", "BackupPolicy", "BackupPolicyAssignment", "Dbaas", "ElasticIp",
                      "Folder", "Key", "Kmip", "Kms", "Project", "ScheduledJob", "Vpc")


def expected_all_derived(root=ROOT):
    """Every kind with a create+update body, INCLUDING those that derive zero (expected_checked()
    drops them; this is the unfiltered view the self-test needs)."""
    return derive_expected(root)


def census_diff(derived, census=CENSUS):
    """Disagreements between the derivation and the recorded census, compared PATH BY PATH (a count
    can agree while the paths differ); [] means it reproduces. A kind in MUST_DERIVE_NONEMPTY with
    an empty derived list is reported by name even if the census were emptied to match."""
    got = {k: tuple(sorted(v)) for k, v in derived.items() if v}
    out = [f"{k}: derived an EMPTY path list (re-blinded: its update schema cannot carry "
           f"`properties`, so every create leaf under it is pruned)"
           for k in MUST_DERIVE_NONEMPTY if k in derived and not derived[k]]
    for k in sorted(set(census) | set(got)):
        c, g = tuple(sorted(census.get(k, ()))), got.get(k, ())
        if c != g:
            out.append(f"{k}: census {len(c)} path(s), derived {len(g)}; census-only "
                       f"{sorted(set(c) - set(g))}, derived-only {sorted(set(g) - set(c))}")
    return out


def expected_checked(root=ROOT):
    derived = derive_expected(root)
    bad = census_diff(derived)
    if bad:
        raise Void("expected-path derivation no longer reproduces the wire-anchored census ("
                   + "; ".join(bad) + "): the expectations are not evidence until reconciled")
    return {k: v for k, v in derived.items() if v}, len(derived)


# ------------------------------------------------------------------ message parsing
_MORE = re.compile(r"\s*\(\+(\d+) more, see the controller log\)\s*$")
_CLAMP = re.compile(r"\s*… \[truncated \d+ bytes\]\s*$")
_OMITS = re.compile(r"The update request omits (\d+) field\(s\): (.*?)(?:\. Not sent because|$)",
                    re.S)
_EMPTIED = re.compile(r"OBJECT SENT EMPTY: (.*?) sent as \{\}", re.S)


def _split_list(text):
    """-> (items, n_more). Items are separated by ', ' exactly as the controller joins them."""
    more = 0
    m = _MORE.search(text)
    if m:
        more, text = int(m.group(1)), text[:m.start()]
    text = text.strip()
    return ([p for p in text.split(", ") if p] if text else []), more


def parse_message(msg):
    """Parse an UpdateBody* Event note. Never guesses: parsed=False when the shape is absent."""
    clamped = bool(_CLAMP.search(msg or ""))
    m = _OMITS.search(_CLAMP.sub("", msg or ""))
    if not m:
        return {"parsed": False, "clamped": clamped}
    removed, more = _split_list(m.group(2))
    emptied, emore = ([], 0)
    e = _EMPTIED.search(msg)
    if e:
        emptied, emore = _split_list(e.group(1))
    declared = int(m.group(1))
    return {"parsed": True, "removed": removed, "declared": declared, "more": more,
            "emptied": emptied, "emptied_more": emore, "clamped": clamped,
            "incomplete": bool(more or emore or clamped or len(removed) + more != declared)}


def norm_path(p):
    return p[len("spec."):] if p.startswith("spec.") else p


# ------------------------------------------------------------------ controller log
_LOG_REMOVED = re.compile(r'''"?removed"?\s*[=:]\s*"?([^"\s}]*)''')
_LOG_KIND = re.compile(r'''"?kind"?\s*[=:]\s*"?([A-Za-z0-9]+)''')
_LOG_MARK = "omits fields the update schema does not list"


def log_removed_lists(lines):
    """{kind: set(paths)} from the controller's own Info line (the FULL list, uncapped).
    The logger's text format is not verified offline, so this is a tolerant reader and is only
    used to COMPLETE a capped Event or to inform a refusal; it never overrides an Event."""
    out = {}
    for ln in lines:
        if _LOG_MARK not in ln:
            continue
        r, k = _LOG_REMOVED.search(ln), _LOG_KIND.search(ln.split(_LOG_MARK, 1)[1])
        if r and k and r.group(1):
            out.setdefault(k.group(1), set()).update(p for p in r.group(1).split(",") if p)
    return out


_RJ_REASON = re.compile(r'Reason:"([^"]*)"')
_RJ_KIND = re.compile(r'Kind:"([^"]*)"')


def refusal_for(kind, rejections):
    """Rejection lines that may be this kind's. A line naming another kind, or a reason that
    is not ours, is excluded; a line naming neither is conservatively everyone's."""
    mine = []
    for ln in rejections:
        reason, k = _RJ_REASON.search(ln), _RJ_KIND.search(ln)
        if reason and reason.group(1) not in REASONS:
            continue
        if k and k.group(1) != kind:
            continue
        mine.append(ln)
    return mine


def window_split(ours, now, since):
    """(in-window events, count outside the window, count undated) for UpdateBody* Events. An
    undated Event is kept IN the window (counted, never dropped). The ONE window rule: analyse()
    and check_emission_order() both read it, so the Events a verdict covers and the Events the
    emission-order check vouches for are the same set."""
    inwin, outwin, undated = [], 0, 0
    for e in ours:
        ts = cc._parse_ts(e.get("ts"))
        if ts is None:
            undated += 1
            inwin.append(e)
        elif ts >= now - since:
            inwin.append(e)
        else:
            outwin += 1
    return inwin, outwin, undated


# ------------------------------------------------------------------ analysis
def analyse(events, total_events, rdc_lines, rdc_measured, expected, requested, n_kinds_total,
            now=None, since=3600, rdc_gaps=()):
    """events: normalised dicts {kind, ns, name, reason, message, ts}. Pure function."""
    now = time.time() if now is None else now
    rej = cc.rejection_lines(rdc_lines)
    rej_summary = cc.event_rejections(rdc_lines, cc.SRC_UNFILTERED)
    logged = log_removed_lists(rdc_lines)
    ours = [e for e in events if e["reason"] in REASONS]
    inwin, outwin, undated = window_split(ours, now, since)
    by_kind = {}
    for e in inwin:
        by_kind.setdefault(e["kind"], []).append(e)
    rows = []
    for kind in sorted(set(requested) | {k for k in by_kind if k not in requested}):
        exp = set(expected.get(kind, []))
        evs = by_kind.get(kind, [])
        row = {"kind": kind, "expected": sorted(exp), "events": len(evs), "announced": [],
               "unexpected": [], "missing": [], "note": [], "emptied": []}
        if kind not in requested:
            row["note"].append("kind is outside the requested set; the census predicts no prune for it")
        if not evs:
            refused = refusal_for(kind, rej)
            if not rdc_measured:
                row["verdict"] = V_VOID_UNMEASURED
                row["note"].append("no rest-dynamic-controller pod was read, so an Event REFUSED "
                                   "by the apiserver cannot be excluded")
            elif refused:
                row["verdict"] = V_VOID_REFUSED
                row["note"].append(f"{len(refused)} 'Server rejected event' line(s) attributable "
                                   "to this kind: the announcement may have existed and been "
                                   "refused")
                if kind in logged:
                    row["note"].append("the controller log's own list (informational only): "
                                       + ", ".join(sorted(logged[kind])))
            else:
                row["verdict"] = V_NO_EVENT
                row["note"].append("no Event in the window and no refusal in the rdc log; an "
                                   "Event is spoken once per CHANGE of the removed set, so this "
                                   "is not proof that no update ran")
            rows.append(row)
            continue
        parsed = [parse_message(e["message"]) for e in evs]
        if not all(p["parsed"] for p in parsed):
            row["verdict"] = V_VOID_UNPARSEABLE
            row["note"].append("an UpdateBody* Event did not match the message shape this "
                               "script reads; first: " + repr(evs[0]["message"][:160]))
            rows.append(row)
            continue
        ann, incomplete = set(), False
        for p in parsed:
            ann.update(norm_path(x) for x in p["removed"])
            row["emptied"] += [norm_path(x) for x in p["emptied"]]
            incomplete = incomplete or p["incomplete"]
        if incomplete:
            full = {norm_path(x) for x in logged.get(kind, ())}
            if full and ann <= full:
                row["note"].append("Event list was capped or clamped; completed from the "
                                   "controller log's full list")
                ann, incomplete = full, False
            else:
                row["note"].append("Event list is capped or clamped and the controller log "
                                   "holds no full list to complete it")
        row["announced"] = sorted(ann)
        row["unexpected"] = sorted(ann - exp)
        row["missing"] = sorted(exp - ann)
        if row["unexpected"]:
            row["verdict"] = V_DIFFERS
        elif incomplete:
            row["verdict"] = V_VOID_INCOMPLETE
        elif row["emptied"] or row["missing"]:
            row["verdict"] = V_DIFFERS
        else:
            row["verdict"] = V_MATCH
        if row["emptied"]:
            row["note"].append("UpdateBodyObjectEmptied: an object was sent as {} (a vendor that "
                               "replaces wholesale reads that as 'clear it'): "
                               + ", ".join(sorted(set(row["emptied"]))))
        if row["missing"] and row["verdict"] == V_DIFFERS:
            row["note"].append("expected-not-announced is also what a driven CR that never set "
                               "the field looks like")
        rows.append(row)
    n_req = len(requested)
    return {"rows": rows,
            "controls": {"events_listed": total_events, "events_ours": len(ours),
                         "events_in_window": len(inwin), "events_outside_window": outwin,
                         "events_undated": undated, "since_s": since,
                         "kinds_examined": n_req,
                         "kinds_skipped": n_kinds_total - n_req,
                         "rdc_measured": rdc_measured, "rdc_gaps": list(rdc_gaps),
                         "rejections": rej_summary["total"], "rejections_exact": rej_summary["exact"],
                         "rejections_loose": rej_summary["loose_only"]}}


def exit_code(report):
    c, verdicts = report["controls"], {r["verdict"] for r in report["rows"]}
    if c["events_listed"] == 0 or c["kinds_examined"] == 0:
        return 2
    if any(v.startswith("VOID") for v in verdicts):
        return 2
    return 0 if verdicts == {V_MATCH} else 1


def render(report, skipped_reason=""):
    c, out = report["controls"], []
    for r in report["rows"]:
        out.append(f"{r['kind']:<16} {r['verdict']}   events={r['events']}")
        out.append(f"    announced:  {', '.join(r['announced']) or '-'}")
        out.append(f"    expected:   {', '.join(r['expected']) or '-'}")
        if r["unexpected"]:
            out.append(f"    ANNOUNCED-NOT-EXPECTED: {', '.join(r['unexpected'])}")
        if r["missing"] and r["events"]:
            out.append(f"    EXPECTED-NOT-ANNOUNCED: {', '.join(r['missing'])}")
        out += [f"    note: {n}" for n in r["note"]]
    out.append(
        f"controls: events examined={c['events_listed']} (UpdateBody*={c['events_ours']}, in "
        f"{c['since_s']}s window={c['events_in_window']}, outside={c['events_outside_window']}, "
        f"undated={c['events_undated']}) · kinds examined={c['kinds_examined']} · kinds skipped="
        f"{c['kinds_skipped']}{skipped_reason} · rdc log measured={c['rdc_measured']} · events "
        f"REJECTED BY THE APISERVER: {c['rejections']} ({c['rejections_exact']} exact, "
        f"{c['rejections_loose']} loose)")
    for g in c["rdc_gaps"]:
        out.append(f"  rdc log gap: {g}")
    for k in ("image_pin", "emission_order"):
        if c.get(k):
            out.append(f"  {c[k]}")
    if c["events_listed"] == 0:
        out.append("VOID: zero Events listed -- the instrument read nothing, which is not 'no prune'")
    out.append({0: "RESULT: all examined kinds MATCH", 1: "RESULT: FINDING",
                2: "RESULT: VOID -- not a pass"}[exit_code(report)])
    return "\n".join(out)


# ------------------------------------------------------------------ live collection
def collect_events(kube, namespace):
    nsarg = ["-n", namespace] if namespace else ["-A"]
    d = kube.json("get", "events", *nsarg)
    out = []
    for e in d["items"]:
        inv = e.get("involvedObject") or e.get("regarding") or {}
        # first_epoch is the EARLIEST time the Event is known to have been spoken: a repeated
        # Event keeps its first occurrence in firstTimestamp while lastTimestamp advances, and an
        # ordering check against the controller's start time must use the first, not the last.
        firsts = [t for t in (cc._parse_ts(e.get(k)) for k in
                              ("firstTimestamp", "eventTime", "lastTimestamp")) if t is not None]
        out.append({"kind": inv.get("kind"), "ns": inv.get("namespace"), "name": inv.get("name"),
                    "reason": e.get("reason"), "message": e.get("message") or e.get("note") or "",
                    "ts": e.get("lastTimestamp") or e.get("eventTime")
                    or (e.get("series") or {}).get("lastObservedTime"),
                    "first_epoch": min(firsts) if firsts else None,
                    # who SAID it, as the Event states it (a client-asserted string the apiserver
                    # does not verify): None when the Event carries none
                    "emitter": e.get("reportingInstance") or (e.get("source") or {}).get("host")
                    or None})
    return out, len(d["items"])


def restdefinition_names(root=None):
    """metadata.name of every RestDefinition under restdefinitions/: the names oasgen-provider
    derives each controller Deployment from (`<name>[-v<ver>]-controller`). Read from the repo,
    never typed here. Raises Void when none can be read, because discovery by name would then be
    silently OFF -- the invisible-skip defect this exists to remove."""
    root = root or ROOT
    names = []
    for f in sorted(glob.glob(os.path.join(root, "restdefinitions", "*", "*.yaml"))):
        try:
            with open(f) as fh:
                d = yaml.safe_load(fh)
            n = (d.get("metadata") or {}).get("name")
        except (OSError, yaml.YAMLError, AttributeError):
            n = None
        if not isinstance(n, str) or not n:
            raise Void(f"{V_VOID_IMAGE_PIN}: {os.path.relpath(f, root)} has no readable "
                       f"metadata.name, so controllers cannot be discovered by Deployment name")
        names.append(n)
    if not names:
        raise Void(f"{V_VOID_IMAGE_PIN}: no RestDefinition found under {root}/restdefinitions, "
                   f"so controllers cannot be discovered by Deployment name (an image-only "
                   f"discovery would skip a differently-named build silently)")
    return names


def discover_controllers(pods, rd_names):
    """Partition EVERY pod into examined / skipped. A pod is examined when EITHER
      - a container image names rest-dynamic-controller (by image), OR
      - its name is a RestDefinition controller Deployment's pod (`<rd name>[-v<ver>]-controller-..`,
        names from restdefinitions/) -- by name. This is what finds a hand-built image under any
        repository name: the controller for OUR kinds is deployed under OUR RestDefinition name
        whatever its image is called.
    Widening what is EXAMINED can only add VOIDs, never accept anything. The name rule is anchored by
    re.match plus the required `-controller` (`arubacloud-network-vpc` does not claim `arubacloud-network-vpcpeering-...`) and does not match
    a bare `-controller` suffix, which would sweep in every composition-dynamic-controller.
    A by-name pod with no rdc-named container has ALL its containers examined (which one is the
    controller is unknowable); a by-image pod has only its rdc-named containers examined.
    Returns {"examined": [{"pod", "full", "by", "containers"}], "skipped": [ns/name], "listed": n}."""
    alt = "|".join(re.escape(n) for n in sorted(rd_names, key=len, reverse=True))
    name_re = re.compile(rf"(?:{alt})(?:-v[0-9]+(?:-[0-9]+)*)?-controller(?:-|$)") if alt else None
    examined, skipped = [], []
    for p in pods:
        md = p.get("metadata") or {}
        full = f"{md.get('namespace')}/{md.get('name')}"
        conts = (p.get("spec") or {}).get("containers") or []
        by_img = [c for c in conts if RDC_NEEDLE in (c.get("image") or "")]
        by_name = bool(name_re and name_re.match(md.get("name") or ""))
        if by_img:
            examined.append({"pod": p, "full": full, "by": "image+name" if by_name else "image",
                             "containers": [c.get("name") for c in by_img]})
        elif by_name:
            examined.append({"pod": p, "full": full, "by": "name",
                             "containers": [c.get("name") for c in conts]})
        else:
            skipped.append(full)
    return {"examined": examined, "skipped": sorted(skipped), "listed": len(pods)}


def discovery_line(d):
    """The statement of what was looked at: counts, and WHY the rest was skipped. Printed in
    the success line and in every VOID message, so a skipped pod is never silent."""
    by = {k: sum(1 for e in d["examined"] if e["by"] == k) for k in ("image", "name", "image+name")}
    sk = d["skipped"]
    first = f"; first {min(len(sk), 5)}: {', '.join(sk[:5])}" if sk else ""
    return (f"discovery: {d['listed']} pods listed, {len(d['examined'])} examined (by image "
            f"{by['image']}, by RestDefinition controller name {by['name']}, by both "
            f"{by['image+name']}), {len(sk)} skipped (no container image names {RDC_NEEDLE} and "
            f"the pod name is no RestDefinition controller Deployment's{first})")


def verify_controllers(kube, pin=None, digests=None, rd_names=None):
    """The guard proper. Returns (line, discovery) when every examined controller container runs
    exactly the pinned version AND the kubelet reports the digest of the bytes it ran; raises
    Void(VOID_IMAGE_PIN ...) otherwise, always naming the tag found, the pin expected, the running
    digest(s) and what discovery looked at. check_image_pin() is this, minus the discovery dict.

    WHAT IS VERIFIED. The tag is checked against the pin, and the running imageID digest against
    the digests recorded for the pin in scripts/rdc-image-digests.yaml (`digests`, for tests,
    replaces that file's content): index first, then a per-platform manifest; a recorded
    attestation digest is refused by name, any other digest as unrecognised. A pin with no
    recorded version is VOID (see the module docstring). A container whose digest cannot be read
    is VOID: the binary is unidentified.

    THE REPOSITORY STRING IS NOT THE IDENTITY (#238 item 4). An image pulled through a mirror or
    pull-through cache has another repository and the same bytes; it is accepted ONLY when its
    running digest is a recorded digest of the pin, and the line says the repository differed. With
    an unrecorded digest the repository mismatch is a problem again. Nothing is accepted on name."""
    if pin is None:
        try:
            pin = cc.pinned_oasgen_version()
        except (OSError, ValueError) as e:
            raise Void(f"{V_VOID_IMAGE_PIN}: the pin cannot be read ({e}), so no image can be "
                       f"matched against it")
    want_repo = cc.RDC_IMAGE_REPO
    if digests is None:
        digests = load_rdc_digests()
    if rd_names is None:
        rd_names = restdefinition_names()
    rec = digests.get(pin)
    disc = discover_controllers(kube.json("get", "pods", "-A")["items"], rd_names)
    dline = discovery_line(disc)
    expect = f"pin expected: {pin} ({want_repo}:{pin})"
    if not disc["examined"]:
        raise Void(f"{V_VOID_IMAGE_PIN}: tag found: none; running digest: none -- no pod with a "
                   f"`{RDC_NEEDLE}` container image and no RestDefinition controller pod was "
                   f"found; {expect}; {dline}")
    found, problems, running_set, how, notes = {}, [], set(), {}, []
    if rec is None:
        problems.append(f"no digest is recorded for rest-dynamic-controller {pin}, so the running "
                        f"bytes cannot be verified; record it in "
                        f"{os.path.relpath(DIGESTS_FILE, ROOT)} (provenance commands are in that "
                        f"file's header)")
    for ex in disc["examined"]:
        p, pod = ex["pod"], ex["full"]
        for c in p["spec"].get("containers", []):
            if c.get("name") not in ex["containers"]:
                continue
            img = c.get("image") or ""
            found.setdefault(img, []).append(pod)
            repo, tag, spec_digest = cc.parse_image_ref(img)
            if ex["by"] == "name":
                notes.append(f"{pod}: found by Deployment name, not by image ({img or 'empty'})")
            if not img:
                problems.append("image unreadable (empty)")
            elif tag is None:
                problems.append(f"{img}: no tag (digest-only or bare image), not a version")
            elif not VERSION_RE.match(tag):
                problems.append(f"{img}: tag `{tag}` is not a version")
            elif tag != pin:
                problems.append(f"{img}: tag `{tag}` is version {tag}, not the pin {pin}")
            running = cc.running_digest(p, c.get("name"))
            accepted = None
            if running is None:
                problems.append(f"{pod}: no readable imageID digest in containerStatuses, so the "
                                f"binary is unidentified")
            else:
                running_set.add(running)
                if rec is not None:
                    accepted, why = classify_digest(running, rec)
                    if accepted:
                        how[running] = accepted
                    else:
                        problems.append(f"{pod}: {why}")
                if spec_digest and spec_digest != running:
                    problems.append(f"{pod}: image field names {spec_digest} but the kubelet "
                                    f"reports {running} running")
            if tag == pin and repo != want_repo:
                if accepted:
                    notes.append(f"{img}: repository `{repo}` is not {want_repo}; accepted ONLY "
                                 f"because the running digest {running} is the recorded {accepted} "
                                 f"digest -- the digest is the identity, the repository string "
                                 f"carried no weight")
                else:
                    problems.append(f"{img}: tag matches the pin but the repository is not "
                                    f"{want_repo} and the running digest is not a recorded one, "
                                    f"so nothing says these are the published bytes")
    if len(running_set) > 1:
        problems.append(f"{len(running_set)} different digests are running under the pin")
    summary = "; ".join(f"{i} x{len(v)}" for i, v in sorted(found.items())) or "none"
    tags = ", ".join(sorted({cc.parse_image_ref(i)[1] or "<none>" for i in found})) or "<none>"
    dig = ", ".join(sorted(running_set)) or "none"
    if problems or not found:
        raise Void(f"{V_VOID_IMAGE_PIN}: tag(s) found: {tags} [{summary}]; running digest(s): "
                   f"{dig}; {expect}; {'; '.join(problems) or 'no container image matched'}; "
                   f"{'; '.join(notes) + '; ' if notes else ''}{dline}. "
                   f"Per-kind outcomes for this binary say nothing about the pin and are not "
                   f"produced")
    matched = ", ".join(f"{d} = recorded {k} digest" for d, k in sorted(how.items()))
    return (f"image pin OK: {summary} == pin {pin}; running digest {matched} VERIFIED against "
            f"{os.path.relpath(DIGESTS_FILE, ROOT)} (offline: as trustworthy as the provenance "
            f"recorded there; the registry was not consulted); "
            f"{'; '.join(notes) + '; ' if notes else ''}{dline}"), disc


def check_image_pin(kube, pin=None, digests=None, rd_names=None):
    """The one-line description of what was verified, or Void. See verify_controllers."""
    return verify_controllers(kube, pin, digests, rd_names)[0]


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def check_emission_order(disc, events, now=None, since=3600):
    """#238 item 3. The guard reads the pods when the capture RUNS; the Events it vouches for were
    spoken earlier, and Events outlive pods by about an hour. Emission time is not readable
    afterwards, so this asserts the strongest thing that is: a container cannot have spoken an
    Event before it started. Returns a one-line statement; raises Void when

      - an in-window UpdateBody* Event is undated (it cannot be ordered), or
      - an examined container's start time is unreadable (it cannot be shown to precede), or
      - an examined container started AFTER the earliest in-window Event's FIRST occurrence (a
        controller was rolled or restarted between the chain and the capture, so the image read
        now is not shown to be the image that spoke), or
      - an in-window Event names, as its emitter, a pod that discovery SKIPPED (the evidence came
        from a binary nothing here examined).

    NOT established: this is one global comparison, not per controller (a restart anywhere voids
    the run, because attributing an Event to its controller needs an emitter the Event may not
    carry); startedAt is the kubelet's clock and the Event stamps the controller's or apiserver's,
    so a skew of a few seconds could misorder an Event spoken at the instant of start; an emitter
    that names no current pod is counted, not refused (the field is client-asserted and its content
    for this controller has not been confirmed offline)."""
    now = time.time() if now is None else now
    ours = [e for e in events if e["reason"] in REASONS]
    vouched, _, _ = window_split(ours, now, since)
    starts = {}
    for ex in disc["examined"]:
        statuses = {s.get("name"): s for s in (ex["pod"].get("status") or {}).get("containerStatuses") or []}
        for cn in ex["containers"]:
            run = ((statuses.get(cn) or {}).get("state") or {}).get("running") or {}
            starts[f"{ex['full']}/{cn}"] = cc._parse_ts(run.get("startedAt"))
    known = [t for t in starts.values() if t is not None]
    since_txt = (f"; the examined containers have been running since {_iso(max(known))} "
                 f"(window began {_iso(now - since)})") if known and len(known) == len(starts) else ""
    if not vouched:
        return f"emission order: no UpdateBody* Event in the window, so none is vouched for{since_txt}"
    undated = [e for e in vouched if e.get("first_epoch") is None]
    if undated:
        raise Void(f"{V_VOID_IMAGE_PIN}: {len(undated)} in-window UpdateBody* Event(s) carry no "
                   f"timestamp, so they cannot be shown to postdate the controller they are "
                   f"attributed to")
    blind = sorted(k for k, t in starts.items() if t is None)
    if blind:
        raise Void(f"{V_VOID_IMAGE_PIN}: the start time of {', '.join(blind)} is unreadable "
                   f"(not in state running), so it cannot be shown to precede the {len(vouched)} "
                   f"Event(s) it is vouched for")
    first = min(e["first_epoch"] for e in vouched)
    late = sorted((t, k) for k, t in starts.items() if t > first)
    if late:
        raise Void(f"{V_VOID_IMAGE_PIN}: {late[-1][1]} started at {_iso(late[-1][0])}, AFTER the "
                   f"earliest in-window UpdateBody* Event ({_iso(first)}): the controller was "
                   f"rolled or restarted between the chain and this capture, so the image read now "
                   f"is not shown to be the one that produced the evidence. Re-run the chain "
                   f"against the settled controller")
    skipped = set(d.split("/", 1)[-1] for d in disc["skipped"])
    examined = {ex["full"].split("/", 1)[-1] for ex in disc["examined"]}
    named = [e["emitter"] for e in vouched if e.get("emitter")]
    hit = sorted({n for n in named if n in skipped})
    if hit:
        raise Void(f"{V_VOID_IMAGE_PIN}: UpdateBody* Event(s) name pod(s) {', '.join(hit)} as their "
                   f"emitter, and discovery SKIPPED them: the evidence came from a binary nothing "
                   f"here examined")
    ok = sum(1 for n in named if n in examined)
    return (f"emission order: all {len(starts)} examined container(s) started at or before the "
            f"earliest in-window UpdateBody* Event ({_iso(first)}, {len(vouched)} Event(s)); "
            f"emitter stated on {len(named)} ({ok} an examined pod, {len(named) - ok} naming no "
            f"current pod -- unverified), not stated on {len(vouched) - len(named)}{since_txt}")


def live(kube, namespace, since, requested, expected, n_kinds_total, pin=None, digests=None,
         rd_names=None, now=None):
    pin_line, disc = verify_controllers(kube, pin, digests, rd_names)   # BEFORE any Event is read
    events, total = collect_events(kube, namespace)
    order_line = check_emission_order(disc, events, now=now, since=since)
    logs = cc.read_component_logs(kube, since, RDC_NEEDLE)
    cov = logs["coverage"]
    rep = analyse(events, total, logs["lines"], bool(cov["pods"]), expected, requested,
                  n_kinds_total, now=now, since=since, rdc_gaps=cov["gaps"])
    rep["controls"]["image_pin"], rep["controls"]["emission_order"] = pin_line, order_line
    return rep


# ------------------------------------------------------------------ Go port (test fixture only)
# Transcribed from oasgen-provider TAG 1.8.3 (event_clamp.go: capList, splitRoom; prune_announce.go:
# pruneEventMessage, renderPruneMessage). NOT executed against Go; it exists to PRODUCE the exact
# message shapes the parser must read, including the capped and emptied ones.
def go_cap_list(items, room):
    full = ", ".join(items)
    if len(full) <= room:
        return full
    room -= len(" (+%d more, see the controller log)" % 99999)
    b, shown = "", 0
    for it in items:
        add = len(it) + (2 if shown else 0)
        if len(b) + add > room:
            break
        b += (", " if shown else "") + it
        shown += 1
    return b + " (+%d more, see the controller log)" % (len(items) - shown)


def go_render(has_emptied, emptied_text, n_removed, removed_text):
    head = ""
    if has_emptied:
        head = ("OBJECT SENT EMPTY: %s sent as {} because every key the CR carried under it was "
                "removed. An empty object is not the same request as an absent key, and a vendor "
                "that replaces an object wholesale will clear it. " % emptied_text)
    tail = "Not sent because the update schema does not list them; add them to it if they must be sent."
    return "%sThe update request omits %d field(s): %s. %s" % (head, n_removed, removed_text, tail)


def go_prune_message(removed, emptied=()):
    has = bool(emptied)
    room = 1000 - len(go_render(has, "", len(removed), ""))
    et = ""
    if has:
        need_e, need_r = len(", ".join(emptied)), len(", ".join(removed))
        a = room // 2
        if need_r < room - a:
            a = room - need_r
        if need_e < a:
            a = need_e
        et = go_cap_list(list(emptied), max(a, 0))
        room -= len(et)
    return ("UpdateBodyObjectEmptied" if has else "UpdateBodyPruned",
            go_render(has, et, len(removed), go_cap_list(list(removed), room)))


# ------------------------------------------------------------------ self-test
class FakeKube:
    """Answers the exact kubectl calls live() makes, from canned data. Never spawns anything."""
    def __init__(self, events, pods, logs):
        self.events, self.pods, self.logs, self.calls = events, pods, logs, []

    def json(self, *a):
        self.calls.append(a)
        if a[:2] == ("get", "events"):
            return {"items": self.events}
        if a[:2] == ("get", "pods"):
            return {"items": self.pods}
        raise AssertionError(f"unexpected kubectl call {a}")

    def run(self, *a, check=True):
        self.calls.append(a)
        if a[0] != "logs":
            raise AssertionError(f"unexpected kubectl call {a}")

        class R:
            returncode, stderr = 0, ""
            stdout = "\n".join(self.logs)
        return R()


def self_test():
    expected, n_total = expected_checked()
    fails, now = [], 1_800_000_000.0
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200))
    req = sorted(CENSUS)
    verdict = {}

    def ev(kind, paths=None, msg=None, reason=None, ts=None, emptied=()):
        if msg is None:
            r, msg = go_prune_message(paths, emptied)
            reason = reason or r
        return {"kind": kind, "ns": "ns", "name": kind.lower(), "reason": reason, "message": msg,
                "ts": ts or stamp}

    def run(label, events, lines=(), measured=True, requested=req, total=None, want=None,
            kind=None, since=3600, note_has=None):
        rep = analyse(events, len(events) if total is None else total, list(lines), measured,
                      expected, requested, n_total, now=now, since=since)
        rows = {r["kind"]: r for r in rep["rows"]}
        got = rows[kind]["verdict"] if kind else None
        ok = (got == want) if kind else True
        if note_has and ok:
            ok = any(note_has in n for n in rows[kind]["note"])
        print(f"  [{'ok' if ok else 'FAIL'}] {label}: {kind} -> {got} (wanted {want})")
        if not ok:
            fails.append(label)
        return rep, rows

    print("self-test: expected-path derivation")
    n = sum(len(v) for v in expected.values())
    ok = len(expected) == 14 and n == 51
    print(f"  [{'ok' if ok else 'FAIL'}] derived {len(expected)} kinds, {n} paths vs census 14/51")
    fails += [] if ok else ["derivation"]
    mut = {k: list(v) for k, v in expected.items()}
    mut["Kaas"].pop()
    caught = bool(census_diff(mut))
    print(f"  [{'ok' if caught else 'FAIL'}] planted: one derived path dropped -> census_diff "
          f"says {census_diff(mut)}")
    fails += [] if caught else ["census mutation"]
    caught = bool(census_diff({}))
    print(f"  [{'ok' if caught else 'FAIL'}] planted: empty derivation does not pass the census")
    fails += [] if caught else ["empty derivation"]

    print("self-test: re-blinding (#247) -- a clean report for a whole-section kind is a defect")
    for k in MUST_DERIVE_NONEMPTY:
        ok = bool(expected.get(k))
        print(f"  [{'ok' if ok else 'FAIL'}] {k} derives a NON-EMPTY path list: {expected.get(k)}")
        fails += [] if ok else [f"re-blinded {k}"]
    for k in MUST_DERIVE_NONEMPTY:
        mut = {kk: list(v) for kk, v in expected.items()}
        mut[k] = []
        caught = any("EMPTY" in d and d.startswith(k) for d in census_diff(mut))
        print(f"  [{'ok' if caught else 'FAIL'}] planted: {k} derived as [] -> census_diff names it EMPTY")
        fails += [] if caught else [f"empty {k} not caught"]
    # the census emptied of the kind as well (what the first census was: produced by the rule):
    mut = {kk: list(v) for kk, v in expected.items()}
    mut["SecurityRule"] = []
    cen = {kk: v for kk, v in CENSUS.items() if kk != "SecurityRule"}
    caught = any("EMPTY" in d for d in census_diff(mut, cen))
    print(f"  [{'ok' if caught else 'FAIL'}] planted: derivation AND census both lack SecurityRule "
          f"(the original blindness) -> still reported")
    fails += [] if caught else ["census-agreement blindness"]
    bad = [k for k in CENSUS if not str(CENSUS_BASIS.get(k, "")).startswith("wire")]
    ok = not bad and set(CENSUS_BASIS) == set(CENSUS)
    print(f"  [{'ok' if ok else 'FAIL'}] every CENSUS entry is anchored to a wire measurement "
          f"(none schema-derived only): {bad or 'all wire'}")
    fails += [] if ok else ["census basis"]
    synth = {"components": {"schemas": {}}}
    cre = {"type": "object", "properties": {"metadata": {"type": "object", "properties": {"name": {"type": "string"}}},
           "properties": {"type": "object", "properties": {"a": {"type": "string"},
                          "b": {"type": "object", "properties": {"c": {"type": "string"}}}}}}}
    for label, upd, want in (
            ("update OMITS the key", {"type": "object", "properties": {"metadata": cre["properties"]["metadata"]}},
             ["properties.a", "properties.b.c"]),
            ("update HAS the key, declares no sub-properties (Restore, wire: PUT intact)",
             {"type": "object", "properties": {"metadata": cre["properties"]["metadata"],
                                               "properties": {"type": "object"}}}, [])):
        got = []
        _walk(synth, cre, upd, "", got, 0)
        ok = sorted(got) == want
        print(f"  [{'ok' if ok else 'FAIL'}] walk, {label}: {sorted(got)} (wanted {want})")
        fails += [] if ok else [f"walk {label}"]
    ok = expected_all_derived().get("Restore") == [] and "Restore" in WIRE_CLEAN and "Restore" not in CENSUS
    print(f"  [{'ok' if ok else 'FAIL'}] Restore derives ZERO and that zero is a RECORDED wire clean "
          f"(WIRE_CLEAN), not an unexamined empty")
    fails += [] if ok else ["restore wire clean"]
    unrecorded = sorted(k for k, v in expected_all_derived().items()
                        if not v and k not in WIRE_CLEAN and k not in NOT_MEASURED_EMPTY)
    print(f"  [{'ok' if not unrecorded else 'FAIL'}] every kind that derives zero is either a recorded wire clean "
          f"or explicitly listed as NOT MEASURED: unrecorded {unrecorded or 'none'}")
    fails += [] if not unrecorded else ["unrecorded empty"]
    got = []
    _walk(synth, {"type": "object", "properties": {"x": {"type": "string"}}},
          {"type": "object", "properties": {"y": {"type": "string"}}}, "", got, 0)
    ok = got == []
    print(f"  [{'ok' if ok else 'FAIL'}] walk: a top-level SCALAR missing from the update stays outside the census")
    fails += [] if ok else ["walk top-level scalar"]

    print("self-test: the three outcomes, each planted")
    refusal_kaas = ('E1207 event.go:368] "Server rejected event (will not retry!)" err="Event '
                    '"kaas.1" is invalid: note: Too long" event=&Event{InvolvedObject:'
                    'ObjectReference{Kind:"Kaas",Name:"k1"},Reason:"UpdateBodyPruned"}')
    run("(a) exact match", [ev("Registry", expected["Registry"])], kind="Registry", want=V_MATCH)
    rep, rows = run("(b) one extra, one missing",
                    [ev("Subnet", expected["Subnet"][1:] + ["properties.notInCensus"])],
                    kind="Subnet", want=V_DIFFERS)
    ok = rows["Subnet"]["unexpected"] == ["properties.notInCensus"] and \
        rows["Subnet"]["missing"] == [expected["Subnet"][0]]
    print(f"  [{'ok' if ok else 'FAIL'}] (b) both directions reported: "
          f"+{rows['Subnet']['unexpected']} -{rows['Subnet']['missing']}")
    fails += [] if ok else ["(b) directions"]
    run("(c1) no Event, log read, no refusal", [], kind="Backup", want=V_NO_EVENT, total=5)
    # (c2) the refused Event: nothing for Kaas in `get events`, the refusal only in the log
    rep, rows = run("(c2) no Event + attributable refusal", [ev("Registry", expected["Registry"])],
                    lines=[refusal_kaas], kind="Kaas", want=V_VOID_REFUSED)
    print(f"      naive Event-only reader on this plant: {V_NO_EVENT} ('pruning is not happening'); "
          f"instrument: {rows['Kaas']['verdict']}; exit {exit_code(rep)}")
    ok = exit_code(rep) == 2
    fails += [] if ok else ["(c2) exit"]
    run("(c2) refusal does NOT void another kind", [], lines=[refusal_kaas], kind="Backup",
        want=V_NO_EVENT, total=5)
    run("(c2) unattributable refusal voids every silent kind", [],
        lines=['E1 "Server rejected event (will not retry!)" err="too long"'], kind="Backup",
        want=V_VOID_REFUSED, total=5)
    run("(c2) refusal of an unrelated reason is not ours", [],
        lines=['"Server rejected event (will not retry!)" Reason:"Other",Kind:"Backup"'],
        kind="Backup", want=V_NO_EVENT, total=5)
    run("(c) rdc log not read -> cannot exclude a refusal", [], measured=False, kind="Backup",
        want=V_VOID_UNMEASURED, total=5)

    print("self-test: an oversized Event (pre-clamp controller shape) is REFUSED, and a "
          "1.8.3-shaped one is CAPPED")
    huge = ["properties.field%03d.subField%03d" % (i, i) for i in range(60)]
    raw = go_render(False, "", len(huge), ", ".join(huge))
    reason, capped = go_prune_message(huge)
    ok = len(raw.encode()) > 1024 and len(capped.encode()) <= 1000
    print(f"  [{'ok' if ok else 'FAIL'}] uncapped note {len(raw.encode())} B > 1024 (apiserver "
          f"refuses); 1.8.3 budget keeps {len(capped.encode())} B")
    fails += [] if ok else ["oversize premise"]
    run("oversized Event refused -> no Event, refusal in log", [], lines=[refusal_kaas],
        kind="Kaas", want=V_VOID_REFUSED)
    big = {**expected, "Image": huge}          # only so a 1.8.3-shaped capped Event is planted
    rep = analyse([ev("Image", msg=capped, reason=reason)], 1, [], True, big, ["Image"], n_total,
                  now=now)
    got = rep["rows"][0]["verdict"]
    print(f"  [{'ok' if got == V_VOID_INCOMPLETE else 'FAIL'}] capped Event, no log list -> {got} "
          f"(not 'missing paths')")
    fails += [] if got == V_VOID_INCOMPLETE else ["capped void"]
    logline = ('time=T level=INFO msg="The update request omits fields the update schema does not '
               'list" kind=Image name=i1 removed=' + ",".join(huge) + ' objectsSentEmpty=')
    rep = analyse([ev("Image", msg=capped, reason=reason)], 1, [logline], True, big, ["Image"],
                  n_total, now=now)
    got = rep["rows"][0]["verdict"]
    print(f"  [{'ok' if got == V_MATCH else 'FAIL'}] capped Event + controller-log full list -> {got}")
    fails += [] if got == V_MATCH else ["capped completed"]
    clamp_msg = "The update request omits 3 field(s): a.b, c.d" + " … [truncated 20 bytes]"
    p = parse_message(clamp_msg)
    ok = p["parsed"] and p["incomplete"] and p["clamped"]
    print(f"  [{'ok' if ok else 'FAIL'}] clamp-truncated note parsed as incomplete: {p['removed']}")
    fails += [] if ok else ["clamp parse"]

    print("self-test: other planted conditions")
    run("UpdateBodyObjectEmptied is named, not a match",
        [ev("Registry", expected["Registry"], emptied=["properties.adminUser"])],
        kind="Registry", want=V_DIFFERS, note_has="UpdateBodyObjectEmptied")
    run("unexpected kind announcing", [ev("Database", ["properties.x"])], kind="Database",
        want=V_DIFFERS)
    run("unparseable UpdateBody* message", [ev("Backup", msg="pruned something", reason=REASONS[0])],
        kind="Backup", want=V_VOID_UNPARSEABLE)
    run("Event outside the window is not read", [ev("Backup", expected["Backup"], ts=old)],
        kind="Backup", want=V_NO_EVENT)
    run("kind prefixed spec. paths are normalised",
        [ev("SecurityGroup", ["spec." + p for p in expected["SecurityGroup"]])],
        kind="SecurityGroup", want=V_MATCH)

    print("self-test: zero examined is VOID, not a pass")
    rep = analyse([], 0, [], True, expected, req, n_total, now=now)
    ok = exit_code(rep) == 2
    print(f"  [{'ok' if ok else 'FAIL'}] zero Events listed -> exit {exit_code(rep)}")
    fails += [] if ok else ["zero events"]
    rep = analyse([ev("Backup", expected["Backup"])], 1, [], True, expected, [], n_total, now=now)
    ok = exit_code(rep) == 2
    print(f"  [{'ok' if ok else 'FAIL'}] zero kinds requested -> exit {exit_code(rep)}")
    fails += [] if ok else ["zero kinds"]
    rep = analyse([ev(k, expected[k]) for k in req], 14, [], True, expected, req, n_total, now=now)
    ok = exit_code(rep) == 0
    print(f"  [{'ok' if ok else 'FAIL'}] positive control: all 14 planted matching -> exit "
          f"{exit_code(rep)}")
    fails += [] if ok else ["all match"]
    rep = analyse([ev(k, expected[k]) for k in req[1:]], 11, [], True, expected, req, n_total, now=now)
    ok = exit_code(rep) == 1
    print(f"  [{'ok' if ok else 'FAIL'}] one kind silent among 11 matches -> exit {exit_code(rep)}")
    fails += [] if ok else ["one silent"]

    pin = cc.pinned_oasgen_version()
    pinned_img = f"{cc.RDC_IMAGE_REPO}:{pin}"

    # Planted digests (NOT the real ones): the arms must not break when the pin moves. DIG_A is
    # the planted index; DIG_B is recorded nowhere. The real file is exercised by its own arms.
    DIG_A, DIG_B = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    DIG_AMD, DIG_ARM = "sha256:" + "c" * 64, "sha256:" + "d" * 64
    DIG_ATT1, DIG_ATT2 = "sha256:" + "e" * 64, "sha256:" + "f" * 64
    table = {pin: {"index": DIG_A, "platforms": {"linux/amd64": DIG_AMD, "linux/arm64": DIG_ARM},
                   "attestations": [DIG_ATT1, DIG_ATT2]}}

    START = _iso(now - 1800)     # planted pods have been running for 30 minutes at `now`

    def mkpod(img, name="rdc-1", image_id=DIG_A, started=START, ns="krateo-system"):
        return {"metadata": {"namespace": ns, "name": name},
                "spec": {"containers": [{"name": "c", "image": img}]},
                "status": {"containerStatuses": [dict(
                    {"name": "c", "restartCount": 0,
                     "state": {"running": {"startedAt": started}} if started else {"waiting": {}}},
                    **({"imageID": image_id} if image_id else {}))]}}

    RD = ["arubacloud-network-vpc", "arubacloud-compute-cloudserver"]   # planted names, not the repo's
    HAND = "arubacloud-network-vpc-v1-0-controller-5d8c7-abcde"          # a controller pod for OUR kind

    def arm(label, fn):
        """One arm. An arm that RAISES is a FAILED arm that says so; it must never crash the run
        (a crash would read as 'caught') nor be skipped."""
        try:
            ok, msg = fn()
        except Exception as e:      # noqa: BLE001 -- deliberate: any exception is a failed arm
            ok, msg = False, f"ARM RAISED {type(e).__name__}: {e}"
        print(f"  [{'ok' if ok else 'FAIL'}] {label}\n      -> {msg}")
        if not ok:
            fails.append(label)

    print(f"self-test: image-pin guard (the pin is derived: {pin}); each VOID message verbatim")

    def pin_arm(label, pods, want_void, must=(), digests=None, must_not=()):
        digests = table if digests is None else digests
        fk = FakeKube([], pods, [])
        try:
            msg, void = check_image_pin(fk, pin, digests, rd_names=RD), False
        except Void as e:
            msg, void = str(e), True
        except Exception as e:      # noqa: BLE001 -- an arm that raises FAILS, it does not crash
            print(f"  [FAIL] {label}\n      -> ARM RAISED {type(e).__name__}: {e}")
            fails.append(label)
            return
        ok = (void == want_void) and all(m in msg for m in must) \
            and not any(m in msg for m in must_not)
        if not void:    # a pass must name the binary it measured
            ok = ok and "running digest sha256:" in msg and "VERIFIED against" in msg \
                and "REPORTED" not in msg
        if void:        # the guard sits in front of Event collection: no Event call may precede it
            try:
                live(fk, None, 3600, ["Backup"], expected, n_total, digests=digests, rd_names=RD)
                ok = False
            except Void:
                ok = ok and not any(c[:2] == ("get", "events") for c in fk.calls)
        print(f"  [{'ok' if ok else 'FAIL'}] {label}\n      -> {msg}")
        if not ok:
            fails.append(label)

    pin_arm("(a) tag equals the pin -> proceeds", [mkpod(pinned_img)], False)
    other = "1.8.2" if pin != "1.8.2" else "1.8.1"
    pin_arm("(b) tag is a different version -> VOID naming both",
            [mkpod(f"{cc.RDC_IMAGE_REPO}:{other}")], True, must=(other, pin, V_VOID_IMAGE_PIN))
    pin_arm("(c) tag is 110-test -> VOID as not a version",
            [mkpod("local/rest-dynamic-controller:110-test")], True,
            must=("110-test", "not a version", pin))
    pin_arm("(d) no controller deployment/pod found -> VOID", [], True,
            must=("none", pin, V_VOID_IMAGE_PIN))
    pin_arm("(e) pinned tag from another repository (a local retag) with UNRECORDED bytes -> VOID",
            [mkpod(f"local/rest-dynamic-controller:{pin}", image_id=DIG_B)], True,
            must=("repository", pin, "not a recorded one"))
    pin_arm("(f) mixed fleet, one pod pinned and one 108-live -> VOID",
            [mkpod(pinned_img, "rdc-1"), mkpod(f"{cc.RDC_IMAGE_REPO}:108-live", "rdc-2")], True,
            must=("108-live", pin))
    pin_arm("(g) digest-only image, no tag -> VOID", [mkpod(f"{cc.RDC_IMAGE_REPO}@sha256:ab")],
            True, must=("no tag", pin))
    pin_arm("(h) empty image field is not read as a controller -> VOID", [mkpod("")], True, must=())
    pin_arm("(j) pinned tag, imageID digest unreadable (empty) -> VOID, binary unidentified",
            [mkpod(pinned_img, image_id="")], True, must=("no readable imageID", pin))
    pin_arm("(k) pinned tag, imageID not a sha256 digest -> VOID",
            [mkpod(pinned_img, image_id="local/rest-dynamic-controller:110-test")], True,
            must=("no readable imageID",))
    pin_arm("(l) pinned tag but two pods run different digests -> VOID naming both",
            [mkpod(pinned_img, "rdc-1", DIG_A), mkpod(pinned_img, "rdc-2", DIG_B)], True,
            must=(DIG_A, DIG_B, "different digests"))
    pin_arm("(m) image field pins a digest the kubelet did not run -> VOID naming both",
            [mkpod(f"{pinned_img}@{DIG_B}", image_id=DIG_A)], True, must=(DIG_A, DIG_B))
    pin_arm("(n) image field digest equals the running digest -> proceeds",
            [mkpod(f"{pinned_img}@{DIG_A}", image_id=DIG_A)], False)
    pin_arm("(o) bare `sha256:` imageID (the runtime names no repository) is read as a digest",
            [mkpod(pinned_img, image_id=DIG_A)], False)
    pin_arm("(p) pinned name, repository and tag, DIFFERENT bytes (a digest recorded nowhere) "
            "-> VOID, refused as unrecognised",
            [mkpod(pinned_img, image_id=f"{cc.RDC_IMAGE_REPO}@{DIG_B}")], True,
            must=(DIG_B, "matches no digest recorded", "not the published bytes"))
    pin_arm("(q) running digest is the recorded INDEX digest -> proceeds, says `index`",
            [mkpod(pinned_img, image_id=f"{cc.RDC_IMAGE_REPO}@{DIG_A}")], False,
            must=("recorded index digest",))
    pin_arm("(r) running digest is the linux/amd64 manifest digest -> proceeds, says so",
            [mkpod(pinned_img, image_id=DIG_AMD)], False,
            must=("recorded platform linux/amd64 digest",))
    pin_arm("(s) running digest is the linux/arm64 manifest digest -> proceeds, says so",
            [mkpod(pinned_img, image_id=DIG_ARM)], False,
            must=("recorded platform linux/arm64 digest",))
    for n, att in enumerate((DIG_ATT1, DIG_ATT2), 1):
        pin_arm(f"(t{n}) running digest is build attestation {n} -> VOID naming it as an "
                f"attestation, not as unfamiliar",
                [mkpod(pinned_img, image_id=att)], True,
                must=(att, "ATTESTATION", "provenance/SBOM", "not a runnable image"))
    pin_arm("(u) the pinned version has NO recorded digest -> VOID (no fallback to tag-only), "
            "naming the file to edit",
            [mkpod(pinned_img, image_id=DIG_A)], True,
            must=(f"no digest is recorded for rest-dynamic-controller {pin}",
                  "rdc-image-digests.yaml"), digests={})
    pin_arm("(v) a digest recorded for ANOTHER version does not verify this pin -> VOID",
            [mkpod(pinned_img, image_id=DIG_A)], True, must=("no digest is recorded",),
            digests={"0.0.1": table[pin]})
    real = load_rdc_digests()
    pin_arm("(w) the REAL recorded data: the pinned version's own index digest -> proceeds",
            [mkpod(pinned_img, image_id=real[pin]["index"] if pin in real else DIG_A)],
            pin not in real, must=("no digest is recorded",) if pin not in real else (),
            digests=real)
    ok = pin in real
    print(f"  [{'ok' if ok else 'FAIL'}] (x) the pin {pin} HAS a record in "
          f"{os.path.relpath(DIGESTS_FILE, ROOT)} (a pin bump without the data edit fails here, "
          f"in CI, not in a credential window)")
    fails += [] if ok else ["pin has no recorded digest"]
    want_real = {"1.8.3": ("sha256:66581ecb2ef2f8472074142c1e1dfa5b46c83825b38aacfe59895c9e506e55ea",
                           "sha256:e08fc8945de007e14b8caaec07c41175ab0dfd9e617ec0cdf421bff9290ab8f4",
                           "sha256:b58e9e1b25dbb82361f1956b12a391565259a01564e76a66c65280da045ed92c",
                           ("sha256:a67086f15ffc1a9bcb91f03ef738939a6c87547f2cf13aae36a8a39f0e7acb06",
                            "sha256:ba38c085c2858e28f1c69761a01684861c681f05ad1f0da45d771214caa7841f")),
                 "1.10.0": ("sha256:065dc5d35e02c6028fafb9e06f2ecf490b2fa9a5fcbe28321ab5ca37ac69eaff",
                            "sha256:46603ca591e7e4ed2fc727536f6d9e480786d6c4bb60b9a1b2fe41fd4bf1771b",
                            "sha256:78997b98bd61538a4d2ac1a6ec22090e7c7e5fede36e5c4051a540dddf47a492",
                            ("sha256:5c2b538d04b1388226f8e8f4363023b1e57cbf04bd07fd6ae5a9c00c38a26b37",
                             "sha256:c24ba3f88588070b187cbe319ffd513141c67939b7fe688e18f49d08e8bac22f")),
                 "1.11.0": ("sha256:8ca52ad9d17d503991791af16bd78cf694718d8ce2d44afc6298f10c8e4eef25",
                            "sha256:da4e94d5593f83e9cced79365287ff322edcebf96f416e19a20e71f03a74ba7c",
                            "sha256:8954aceb3a2b225db4682fa12d2d05e6702fc999357368b1244eeaaa05e456f0",
                            ("sha256:471e0cf651d0a7d7cb770306157863c20fd035bf01361df786d0a024b0a4f03a",
                             "sha256:7a89f693c4a15655f2c449b0e303fc5c26fa3e38399e5037d648cabd26f3aa21")),
                 "1.12.0": ("sha256:52f40e297553ed05ada418dd72a7e9aa4d759e1916770e245d920c0219d91607",
                            "sha256:fb71f69625e6891f8c824b8361ca28680ed509e45f7ac6216324b574e00e323d",
                            "sha256:20d7e394ae404951391b438f85f667704b4663f8a0db7db08637808fc6acd725",
                            ("sha256:f49405b8577eeebf889fac9199252d2ffdc8bf51c4cac3fa905682da3ad00db9",
                             "sha256:bfe2b50c57525d737d241999673af724d6c5eee897bc651ce737532f290bec7f")),
                 "1.13.0": ("sha256:9dd2ddd23dee5798d0fe0bca5fce8a1df4439f51cdac111c459a7ae9280eaaf7",
                            "sha256:1d0d326575d442f2c932928d32d5d8fdb15405575fb4886658b03c27fb35c8ef",
                            "sha256:6dcdfea9938447238051d36fc4cc0add8d2701dd708b2e9fd0e2d1166f447d20",
                            ("sha256:0bc58adc4c5e88d40382ebd11f874ac50b80434d915cbfe9ce501fa1e9cf2fcc",
                             "sha256:19430cbc678f7dee02252b403786d93d169a7d814cad13f92f091622ed2b96b4")),
                 "1.14.0": ("sha256:6a8b44cb126843319ee5c1ef6884daf17c4941f2cfd62a9ca874fc4538bf9e83",
                            "sha256:ded3b2fddd27df6da0a775fa5a7cab86d69d0287fcf3ecab4308dacc976395ea",
                            "sha256:5f31d4e2d6e4f44dd7274706d2595715735ed6db55f80c1d833081bbd820a806",
                            ("sha256:de06e9b6ebcddadbdbdcb2a874bc969b8412c56d5546373a352e7a1af72166c0",
                             "sha256:303db7c0c7d51bf4d7ab8d30a405347b1c41725ca12aabc1c3e29efb0de7cd6a")),
                 "1.15.0": ("sha256:5d5c6678261d9d3be0438ea62e59fb18275839aeb96a2d7d213e40301e7b4e21",
                            "sha256:3b20c1f9eb2de68c504ccef1a3e162ec2848d9f8a00da6f7f167475b853d768e",
                            "sha256:49e8d5cc7fb1c60554ebd4a722542b171ebf1cfbaa135de4975c867fc9485250",
                            ("sha256:2805bf5668d07c5da3e99a9424337d1e192fe2f07b08e135aa9c433bc2a9d64d",
                             "sha256:3b66f98fbb791091116c928d42b679c2a623604d9e068938200ae3d01ada011a")),
                 "1.17.0": ("sha256:135c98d2b9f12d1b1cc7ff0890419b4e557927115168bdbd76bb2c77bab812cd",
                            "sha256:80ec61f1ef0e982c3bc1f92db6dc1f2ef35b1e25b6b8be230d116b527ef0db93",
                            "sha256:43303c73f3b5dd57b25ef27c06835181efc99f98705f179ece3c8e48660c6ccd",
                            ("sha256:10fe93dc3e9d9f24acdb12a2b38a0ef48a91bf2f9552e7d12f8b44f149e7458a",
                             "sha256:a2a480203f2389de671d39da40a56b3c6a41c756561099014d897d0ceffe474d")),
                 "1.24.0": ("sha256:b5b38a53655adae591a3d5a114a8b7cc8f65f3fca108adf5917bf7b5e1c80837",
                            "sha256:0794c08c95e557adcd431c2c32764eb3983fcb06912c5a9a02691a8ab6b78b8f",
                            "sha256:155e1d63b242f1bc6925dd401f08c5bd6d318e12789cfed72c4b1ab3342980ee",
                            ("sha256:81bf4ad9f7e3ed940762cda7a2829d4ff3b0b8ddc4b5eef8769ce0f515780da5",
                             "sha256:d006e76d6c1d2d6e6b150ff87358058c5540c167d1284d504efd0c351686c58a"))}
    # An independent second copy of what was pulled from the registry on 2026-12-07: a typo in the
    # data file fails here. A regression check for these versions, not a source of truth; a new
    # version is a data edit plus one entry here.
    #
    # PROVENANCE IS NOT UNIFORM, and the difference is deliberate rather than an oversight:
    #   1.8.3, 1.10.0 (index + platforms), 1.11.0 (all),
    #   1.12.0 (all)                                   -- TWO parties pulled them independently
    #                                                       and every value matched. For 1.12.0 the
    #                                                       upstream handoff carried only the INDEX
    #                                                       digest; the platforms and attestations
    #                                                       were pulled here FIRST and confirmed by
    #                                                       upstream afterwards, so the two readings
    #                                                       are genuinely independent rather than one
    #                                                       copied from the other.
    #   1.10.0 attestations                              -- ONE party. They were absent from the
    #                                                       file until 2026-12-07 and were added so
    #                                                       that a 1.10.0 attestation VOIDs as an
    #                                                       ATTESTATION rather than as merely
    #                                                       unrecognised. Nobody has confirmed them
    #                                                       against a second pull. They are no
    #                                                       weaker as an EXCLUSION -- a wrong value
    #                                                       here cannot admit bad bytes, only fail
    #                                                       to name them -- which is why one party
    #                                                       was judged sufficient for these two and
    #                                                       would NOT be for an index or platform
    #                                                       digest, where a wrong value ADMITS.
    got_real = {v: (real[v]["index"], real[v]["platforms"].get("linux/amd64"),
                    real[v]["platforms"].get("linux/arm64"), tuple(real[v]["attestations"]))
                if v in real else None for v in want_real}
    ok = got_real == want_real
    print(f"  [{'ok' if ok else 'FAIL'}] (y) recorded 1.8.3, 1.10.0, 1.11.0, 1.12.0, 1.13.0, 1.14.0, 1.15.0, 1.17.0 and 1.24.0 digests equal the "
          f"values pulled from the registry (1.8.3/1.10.0/1.11.0 on 2026-12-07, 1.12.0 and "
          f"1.13.0 and 1.14.0 on 2026-12-08, 1.15.0 on 2026-12-09; 1.14.0 cross-checked by a second reader, "
                 f"5 of 5 identical, and 1.15.0 likewise 5 of 5; 1.10.0's attestations, all of 1.17.0 (2026-12-21) and all of 1.24.0 (2026-12-26) are one party only)")
    fails += [] if ok else ["recorded digests differ from the pulled values"]

    def loader_arm(label, body, want):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
            fh.write(body)
        try:
            load_rdc_digests(fh.name)
            msg = ""
        except Void as e:
            msg = str(e)
        finally:
            os.unlink(fh.name)
        ok = bool(msg) and want in msg
        print(f"  [{'ok' if ok else 'FAIL'}] {label}\n      -> {msg or 'ACCEPTED (wrong)'}")
        if not ok:
            fails.append(label)

    hdr = f"repository: {cc.RDC_IMAGE_REPO}\nversions:\n  \"9.9.9\":\n"
    loader_arm("(z1) loader refuses an attestation digest also recorded as a platform",
               hdr + f"    index: {DIG_A}\n    platforms: {{linux/amd64: {DIG_ATT1}}}\n"
               f"    attestations: [{DIG_ATT1}]\n", "recorded as both")
    loader_arm("(z2) loader refuses a digest that is not sha256:<64 hex>",
               hdr + "    index: sha256:abc\n", "not a sha256:<64 hex> digest")
    loader_arm("(z3) loader refuses a file for another repository (the oasgen-provider image)",
               f"repository: ghcr.io/krateo-platformops/oasgen-provider\nversions: {{}}\n",
               "must name repository")
    loader_arm("(z4) loader refuses a record with no index",
               hdr + f"    platforms: {{linux/amd64: {DIG_AMD}}}\n", "not a sha256:<64 hex> digest")

    print("self-test: discovery (#238 item 2) -- what is examined, what is skipped, and why")
    pods_ok = [mkpod(pinned_img, "rdc-ok")]
    pin_arm("(D1) a hand-built image under ANOTHER name, in a pod named for one of OUR "
            "RestDefinitions, beside a genuine pinned controller -> VOID naming it (an image-only "
            "discovery never examined it)",
            pods_ok + [mkpod(f"corp.example/mything:{pin}", HAND, image_id=DIG_B)], True,
            must=(HAND, "found by Deployment name", "by RestDefinition controller name 1",
                  "2 pods listed, 2 examined"))
    pin_arm("(D2) the same hand-built name but the RECORDED bytes -> proceeds, and says it was "
            "found by Deployment name (the digest is the identity, in both directions)",
            pods_ok + [mkpod(f"corp.example/mything:{pin}", HAND, image_id=DIG_A)], False,
            must=("by RestDefinition controller name 1", "found by Deployment name"))
    pin_arm("(D3) unrelated pods are SKIPPED and COUNTED: coredns, a composition-dynamic-controller "
            "whose name ends -controller, and a name that only starts like a RestDefinition's",
            pods_ok + [mkpod("registry.k8s.io/coredns:v1", "coredns-1", ns="kube-system"),
                       mkpod("ghcr.io/krateo-platformops/composition-dynamic-controller:1.0.0",
                             "foo-controller-7c9-xyz"),
                       mkpod("corp.example/other:1", "arubacloud-network-vpcpeering-v1-0-controller-1-a")],
            False, must=("4 pods listed, 1 examined", "3 skipped", "first 3:", "coredns-1"))
    pin_arm("(D4) no controller at all: the VOID states what was looked at (1 listed, 0 examined, "
            "1 skipped)", [mkpod("registry.k8s.io/coredns:v1", "coredns-1", ns="kube-system")], True,
            must=("1 pods listed, 0 examined", "1 skipped", V_VOID_IMAGE_PIN))
    import tempfile
    real_names = restdefinition_names()
    n_files = len(glob.glob(os.path.join(ROOT, "restdefinitions", "*", "*.yaml")))
    d5 = discover_controllers([mkpod("corp.example/x:1", f"{n}-v1-0-controller-aa-bb")
                               for n in real_names], real_names)
    arm("(D5) every REAL RestDefinition name is read (one per file, all distinct) and each one "
        "finds a controller pod by name",
        lambda: (len(real_names) == n_files and len(set(real_names)) == n_files > 0
                 and len(d5["examined"]) == n_files and not d5["skipped"],
                 f"{len(real_names)} names for {n_files} files, {len(set(real_names))} distinct, "
                 f"{len(d5['examined'])} examined"))

    def names_void(files):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "restdefinitions", "x"))
            for fn, body in files.items():
                with open(os.path.join(td, "restdefinitions", "x", fn), "w") as fh:
                    fh.write(body)
            try:
                restdefinition_names(td)
            except Void as e:
                return True, str(e)
        return False, "ACCEPTED (wrong): discovery by name would be silently off"
    arm("(D6) no RestDefinition files -> VOID, never an empty (silently off) name rule",
        lambda: names_void({}))
    arm("(D7) one RestDefinition file with no metadata.name among good ones -> VOID (it must not be "
        "skipped: its controller would then be undiscoverable by name)", lambda: names_void(
        {"a.yaml": "kind: RestDefinition\nmetadata: {name: arubacloud-x-y}\n",
         "b.yaml": "kind: RestDefinition\nmetadata: {}\n"}))

    print("self-test: mirrors (#238 item 4) -- the digest is the identity, the repository string is not")
    MIRROR = f"mirror.corp:5000/proxy/{cc.RDC_IMAGE_REPO}"
    pin_arm("(M1) a pull-through mirror (other repository, pinned tag) running the RECORDED index "
            "digest -> proceeds, says the repository differed and that the digest decided",
            [mkpod(f"{MIRROR}:{pin}")], False,
            must=(f"repository `{MIRROR}` is not {cc.RDC_IMAGE_REPO}", "recorded index digest",
                  "the digest is the identity"))
    pin_arm("(M2) the same mirror running an UNRECORDED digest -> VOID (never accepted on name)",
            [mkpod(f"{MIRROR}:{pin}", image_id=DIG_B)], True,
            must=("not a recorded one", "matches no digest recorded"))
    pin_arm("(M3) the mirror running a build ATTESTATION digest -> VOID as an attestation",
            [mkpod(f"{MIRROR}:{pin}", image_id=DIG_ATT1)], True, must=("ATTESTATION",))
    pin_arm("(M4) the mirror with the right digest but another TAG -> VOID (a tag that contradicts "
            "the digest is a mirror misconfigured, not the pin)",
            [mkpod(f"{MIRROR}:{other}")], True, must=(other, "not the pin"))
    pin_arm("(M5) the mirror running a digest recorded for ANOTHER version -> VOID",
            [mkpod(f"{MIRROR}:{pin}", image_id=DIG_B)], True, must=("matches no digest recorded",),
            digests={pin: table[pin], "0.0.1": {"index": DIG_B, "platforms": {}, "attestations": []}})

    print("self-test: emission order (#238 item 3) -- a container cannot have spoken before it started")
    NOW = now

    def oev(first=None, last=None, reason="UpdateBodyPruned", emitter=None, dated=True):
        f = NOW - 600 if first is None else first
        l = f if last is None else last
        return {"kind": "Kaas", "ns": "ns", "name": "k", "reason": reason, "message": "m",
                "ts": _iso(l) if dated else None, "first_epoch": f if dated else None,
                "emitter": emitter}

    def disc_of(*pods, extra_skipped=()):
        d = discover_controllers(list(pods) + [mkpod("registry.k8s.io/coredns:v1", n)
                                               for n in extra_skipped], RD)
        return d

    def order(events, *pods, expect_void=None, must=(), extra_skipped=()):
        d = disc_of(*pods, extra_skipped=extra_skipped)
        try:
            msg, void = check_emission_order(d, events, now=NOW, since=3600), False
        except Void as e:
            msg, void = str(e), True
        return (void == expect_void) and all(m in msg for m in must), msg

    good = mkpod(pinned_img)
    arm("(O1) the Event is later than the container's start -> ordered, stated",
        lambda: order([oev()], good, expect_void=False, must=("emission order: all 1 examined",)))
    arm("(O2) the container started AFTER the earliest in-window Event (a roll between chain and "
        "capture) -> VOID naming both times",
        lambda: order([oev(first=NOW - 3000)], good, expect_void=True,
                      must=("AFTER", _iso(NOW - 1800), _iso(NOW - 3000), "rolled or restarted")))
    arm("(O3) a REPEATED Event: last seen after the start, FIRST seen before it -> VOID (the "
        "first occurrence decides, not lastTimestamp)",
        lambda: order([oev(first=NOW - 3000, last=NOW - 100)], good, expect_void=True,
                      must=("AFTER",)))
    arm("(O4) the container's start is unreadable (not running) while an Event is vouched for "
        "-> VOID", lambda: order([oev()], mkpod(pinned_img, started=None), expect_void=True,
                                 must=("unreadable",)))
    arm("(O5) nothing in the window to order -> no VOID even with an unreadable start, and it "
        "says nothing is vouched for",
        lambda: order([], mkpod(pinned_img, started=None), expect_void=False,
                      must=("none is vouched for",)))
    arm("(O6) an Event OUTSIDE the window is not vouched for, whatever its time",
        lambda: order([oev(first=NOW - 7200)], good, expect_void=False,
                      must=("none is vouched for",)))
    arm("(O7) an undated in-window Event cannot be ordered -> VOID",
        lambda: order([oev(dated=False)], good, expect_void=True, must=("no timestamp",)))
    arm("(O8) an Event spoken in the very second the container started is NOT refused",
        lambda: order([oev(first=NOW - 1800)], good, expect_void=False, must=("emission order",)))
    arm("(O9) an Event whose emitter is a pod discovery SKIPPED -> VOID naming it",
        lambda: order([oev(emitter="shadow-ctl-1")], good, expect_void=True, extra_skipped=("shadow-ctl-1",),
                      must=("shadow-ctl-1", "SKIPPED")))
    arm("(O10) an emitter that is an examined pod is counted as such; one naming no current pod "
        "is counted as unverified, not refused",
        lambda: order([oev(emitter="rdc-1"), oev(emitter="gone-pod-9")], good, expect_void=False,
                      must=("emitter stated on 2 (1 an examined pod, 1 naming no current pod",)))
    arm("(O11) a non-UpdateBody Event is not vouched for (a Scheduled Event before the start is "
        "irrelevant)", lambda: order([oev(first=NOW - 3000, reason="Scheduled")], good,
                                     expect_void=False, must=("none is vouched for",)))

    def live_roll():
        t = time.time()
        iso = lambda x: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(x))
        raw = [{"involvedObject": {"kind": "Registry", "name": "r", "namespace": "ns"},
                "reason": "UpdateBodyPruned", "lastTimestamp": iso(t - 600),
                "message": go_prune_message(expected["Registry"])[1]}]
        fk2 = FakeKube(raw, [mkpod(pinned_img, started=iso(t - 20))], [])   # rolled 20s ago
        try:
            live(fk2, "ns", 3600, ["Registry"], expected, n_total, digests=table, rd_names=RD)
        except Void as e:
            read_events = any(c[:2] == ("get", "events") for c in fk2.calls)
            read_logs = any(c[0] == "logs" for c in fk2.calls)
            return read_events and not read_logs and "AFTER" in str(e), \
                f"events read={read_events}, logs read={read_logs}: {str(e)[:150]}"
        return False, "live() produced a report across a roll"
    def collect_fields():
        raw = [{"involvedObject": {"kind": "Kaas", "name": "k"}, "reason": "UpdateBodyPruned",
                "firstTimestamp": "2026-12-08T09:00:00Z", "lastTimestamp": "2026-12-08T10:00:00Z",
                "reportingInstance": "rdc-1", "message": "m"},
               {"involvedObject": {"kind": "Kaas", "name": "k"}, "reason": "UpdateBodyPruned",
                "eventTime": "2026-12-08T10:30:00Z", "source": {"host": "rdc-2"}, "message": "m"},
               {"involvedObject": {"kind": "Kaas", "name": "k"}, "reason": "UpdateBodyPruned",
                "message": "m"}]
        got, _ = collect_events(FakeKube(raw, [], []), None)
        f = [(e["first_epoch"], e["emitter"]) for e in got]
        want = [(cc._parse_ts("2026-12-08T09:00:00Z"), "rdc-1"),
                (cc._parse_ts("2026-12-08T10:30:00Z"), "rdc-2"), (None, None)]
        return f == want, f"{f}"
    arm("(O13) collect_events carries the EARLIEST of firstTimestamp/eventTime/lastTimestamp, and "
        "the emitter from reportingInstance or source.host, None when absent", collect_fields)
    arm("(O12) through live(): a controller rolled after the Event -> VOID before any log is read "
        "and before any verdict row exists", live_roll)

    tag_forms = [
        ("repo:tag", "repo:1.8.3", ("repo", "1.8.3", None)),
        ("repo@sha256", f"repo@{DIG_A}", ("repo", None, DIG_A)),
        ("repo:tag@sha256", f"repo:1.8.3@{DIG_A}", ("repo", "1.8.3", DIG_A)),
        ("bare repo", "repo", ("repo", None, None)),
        ("registry with port", "host:5000/repo:1.8.3", ("host:5000/repo", "1.8.3", None)),
        ("registry with port, no tag", "host:5000/repo", ("host:5000/repo", None, None)),
        ("registry with port, digest only", f"host:5000/repo@{DIG_A}",
         ("host:5000/repo", None, DIG_A)),
        ("empty", "", (None, None, None)),
        ("None", None, (None, None, None)),
    ]
    for label, ref, want in tag_forms:
        got = cc.parse_image_ref(ref)
        ok = got == want and cc.tag_of(ref) == want[1]
        print(f"  [{'ok' if ok else 'FAIL'}] tag_of/parse_image_ref: {label}: {ref!r} -> "
              f"{got} (tag_of {cc.tag_of(ref)!r})")
        if not ok:
            fails.append(f"tag_of {label}")

    try:
        cc.pinned_oasgen_version(root=os.path.join(ROOT, "scripts"))
        ok = False
    except (OSError, ValueError):
        ok = True
    print(f"  [{'ok' if ok else 'FAIL'}] (i) pin unreadable -> the reader raises, never returns a default")
    fails += [] if ok else ["pin unreadable"]

    print("self-test: end to end through the reused Kube/read_component_logs path (fake kubectl)")
    pod = mkpod(pinned_img, started='2020-01-01T00:00:00Z')   # real-time arm: a start in the real past
    raw_ev = [{"involvedObject": {"kind": "Kaas", "name": "k"}, "reason": "Scheduled",
               "message": "m", "lastTimestamp": stamp},
              {"involvedObject": {"kind": "Registry", "name": "r", "namespace": "ns"},
               "reason": "UpdateBodyPruned", "lastTimestamp": time.strftime(
                   "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "message": go_prune_message(expected["Registry"])[1]}]
    fk = FakeKube(raw_ev, [pod], [refusal_kaas])
    try:
        rep = live(fk, "ns", 3600, ["Kaas", "Registry"], expected, n_total, digests=table, rd_names=RD)
    except Exception as e:      # noqa: BLE001 -- the end-to-end arm FAILS, it does not crash the run
        rep = None
        print(f"  [FAIL] end to end: ARM RAISED {type(e).__name__}: {e}")
        fails.append("end to end")
    if rep is not None:
        rows = {r["kind"]: r["verdict"] for r in rep["rows"]}
        text = render(rep, " (from the OAS-derived total of 36)")
        ok = rows == {"Kaas": V_VOID_REFUSED, "Registry": V_MATCH} and \
            rep["controls"]["events_listed"] == 2 and rep["controls"]["rejections"] == 1
        print(f"  [{'ok' if ok else 'FAIL'}] {rows}, controls events={rep['controls']['events_listed']} "
              f"rejections={rep['controls']['rejections']}")
        fails += [] if ok else ["end to end"]
        ok = "image pin OK:" in text and "discovery:" in text and "emission order:" in text
        print(f"  [{'ok' if ok else 'FAIL'}] the rendered report PRINTS the image-pin line, the "
              f"discovery counts and the emission-order statement (live() once discarded the first)")
        fails += [] if ok else ["render omits the guard lines"]
        print("\n" + text)
    print(f"\nself-test: {'FAILED: ' + ', '.join(fails) if fails else 'all plants detected'}")
    return 1 if fails else 0


# ------------------------------------------------------------------ main
def main(argv=None):
    if sys.flags.optimize or not __debug__:
        sys.exit("prune_capture.py: refusing to run under python -O")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--derive", action="store_true", help="print the derived expected paths (offline)")
    ap.add_argument("--context", default=os.environ.get("KUBE_CONTEXT"))
    ap.add_argument("-n", "--namespace", default=None, help="Event namespace (default: all)")
    ap.add_argument("--since", type=int, default=3600,
                    help="window in seconds; Events age out of the apiserver after about an hour")
    ap.add_argument("--kinds", default=None, help="comma list; default: the 14 census kinds")
    ap.add_argument("--json-out", default=None)
    a = ap.parse_args(argv)
    try:
        if a.self_test:
            return self_test()
        expected, n_total = expected_checked()
        if a.derive:
            for k in sorted(expected):
                print(f"{k} ({len(expected[k])}): {', '.join(expected[k])}")
            print(f"total: {sum(len(v) for v in expected.values())} paths, {len(expected)} kinds "
                  f"of {n_total} with a create+update body (wire-anchored census: 51 / 14)")
            # A kind that derives ZERO is a statement the instrument makes, not a silent drop: the
            # `if v` filter in expected_checked() once made Restore unexaminable by construction.
            zero = sorted(k for k, v in derive_expected().items() if not v)
            print(f"derive ZERO paths ({len(zero)}, stated, not dropped): {', '.join(zero)}")
            return 0
        if not a.context:
            print("VOID: no kube context. Set KUBE_CONTEXT or pass --context; there is no default "
                  "(a bare kubectl can read a cluster another session selected).", file=sys.stderr)
            return 2
        requested = [k for k in (a.kinds.split(",") if a.kinds else sorted(CENSUS))]
        unknown = [k for k in requested if k not in expected]
        if unknown:
            raise Void(f"requested kind(s) with no census expectation: {unknown}")
        n_kinds = len(glob.glob(os.path.join(ROOT, "restdefinitions", "*", "*.yaml")))
        rep = live(cc.Kube(a.context), a.namespace, a.since, requested, expected, n_kinds)
    except Void as e:
        print(f"VOID: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"VOID: kubectl failed, so nothing was measured: {e}", file=sys.stderr)
        return 2
    print(render(rep, f" ({n_kinds - len(requested)}: not requested or not census-affected)"))
    if a.json_out:
        with open(a.json_out, "w") as fh:
            json.dump(rep, fh, indent=1)
    return exit_code(rep)


if __name__ == "__main__":
    sys.exit(main())
