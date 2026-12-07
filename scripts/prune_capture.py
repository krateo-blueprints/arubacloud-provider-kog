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
internal/controllers/prune_announce.go, read at TAG 1.8.3, our pin) emits, when an update
body had nested fields removed, a Kubernetes Warning Event with reason `UpdateBodyPruned`
(or `UpdateBodyObjectEmptied` when the prune left an object as `{}`), once per CHANGE of the
removed set (annotation krateo.io/prune-announced), and a log line carrying the FULL list.
It is an Event, NOT a status condition from this script's point of view (an
UpdateBodyComplete-style condition also exists; it is not read here).

WHICH BINARY (VOID_IMAGE_PIN). Everything above describes the controller AT THE PIN. Before
any per-kind row is produced, live() reads the image of every container whose image names
rest-dynamic-controller and requires each to be exactly
`ghcr.io/krateo-platformops/rest-dynamic-controller:<pin>`, the pin being OASGEN_VERSION in
.github/workflows/validate.yaml read by condition_capture.pinned_oasgen_version() (the same
reader the condition-capture test uses; there is no second copy). It is VOID, naming the tag
found and the pin expected, when: no such pod exists, a container has no readable image or
no tag, the tag is not a version (`110-test`, `108-live`), the tag is another version, or the
repository is not the pinned one (a `local/...:1.8.3` retag). A NO_EVENT from a hand-built
image says nothing about pruning at the pin. There is deliberately NO flag to measure an
unpinned image.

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
WHAT THIS STILL DOES NOT ESTABLISH: it compares against the recorded data, which is as good as
its provenance (a wrong digest typed into the file is trusted), and the tool makes no
network call, so it cannot see a tag that was moved in the registry after the data was
recorded. A digest the data does not list is refused; one it lists is accepted.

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
(arrays normalised to `[]`; an update object that declares NO properties is not pruned,
which is what excludes Storage Restore). It is checked on EVERY run against CENSUS below.

CENSUS: per-kind counts measured 2026-12-05 (12 of 36 kinds, 40 field paths). If the
derivation stops reproducing it -- an OAS document moved, a RestDefinition changed verbs,
or the rule above is wrong -- the run is VOID: the expectations are no longer evidence.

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

# 2026-12-05 measurement (the census issue #201 cites): kind -> number of pruned field paths.
# What would invalidate it: a vendored OAS document change, a RestDefinition verb change, or a
# change in the prune rule. derive_expected() must reproduce it exactly or the run is VOID.
CENSUS = {"Backup": 3, "BlockStorage": 5, "Image": 8, "Kaas": 8, "KaasBackup": 2, "Registry": 5,
          "SecurityGroup": 1, "Snapshot": 1, "Subnet": 3, "VpcPeering": 1,
          "VpcPeeringRoute": 1, "VpnTunnel": 2}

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


def _walk(doc, create, update, prefix, out, depth):
    create, update = _deref(doc, create), _deref(doc, update)
    if "items" in create:
        if "items" in update:
            _walk(doc, create["items"], update["items"], prefix + "[]", out, depth)
        return
    uprops = update.get("properties")
    if not uprops:              # an update object declaring nothing is not pruned (Restore)
        return
    for key, sub in (create.get("properties") or {}).items():
        path = f"{prefix}.{key}" if prefix else key
        if key not in uprops:
            if depth > 0:       # nested only: a top-level key is not part of the census
                out.append(path)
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


def census_diff(derived, census=CENSUS):
    """Disagreements between the derivation and the recorded census; [] means it reproduces."""
    pruned = {k: len(v) for k, v in derived.items() if v}
    return [f"{k}: census {census.get(k, 0)}, derived {pruned.get(k, 0)}"
            for k in sorted(set(census) | set(pruned)) if census.get(k, 0) != pruned.get(k, 0)]


def expected_checked(root=ROOT):
    derived = derive_expected(root)
    bad = census_diff(derived)
    if bad:
        raise Void("expected-path derivation no longer reproduces the 2026-12-05 census ("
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


# ------------------------------------------------------------------ analysis
def analyse(events, total_events, rdc_lines, rdc_measured, expected, requested, n_kinds_total,
            now=None, since=3600, rdc_gaps=()):
    """events: normalised dicts {kind, ns, name, reason, message, ts}. Pure function."""
    now = time.time() if now is None else now
    rej = cc.rejection_lines(rdc_lines)
    rej_summary = cc.event_rejections(rdc_lines, cc.SRC_UNFILTERED)
    logged = log_removed_lists(rdc_lines)
    ours = [e for e in events if e["reason"] in REASONS]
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
        out.append({"kind": inv.get("kind"), "ns": inv.get("namespace"), "name": inv.get("name"),
                    "reason": e.get("reason"), "message": e.get("message") or e.get("note") or "",
                    "ts": e.get("lastTimestamp") or e.get("eventTime")
                    or (e.get("series") or {}).get("lastObservedTime")})
    return out, len(d["items"])


def check_image_pin(kube, pin=None, digests=None):
    """Establish WHICH binary is being measured. Returns the one-line description of what was
    found when every rest-dynamic-controller container runs exactly the pinned image AND the
    kubelet reports the digest of the bytes it ran; raises Void(VOID_IMAGE_PIN ...) otherwise,
    always naming the tag found, the pin expected and the running digest(s).

    WHAT IS VERIFIED. The tag and repository are checked against the pin, and the running
    imageID digest against the digests recorded for the pin in scripts/rdc-image-digests.yaml
    (`digests`, for tests, replaces that file's content): index first, then a per-platform
    manifest; a recorded attestation digest is refused by name, any other digest as
    unrecognised. A pin with no recorded version is VOID (see the module docstring). A
    container whose digest cannot be read is VOID: the binary is unidentified."""
    if pin is None:
        try:
            pin = cc.pinned_oasgen_version()
        except (OSError, ValueError) as e:
            raise Void(f"{V_VOID_IMAGE_PIN}: the pin cannot be read ({e}), so no image can be "
                       f"matched against it")
    want_repo = cc.RDC_IMAGE_REPO
    if digests is None:
        digests = load_rdc_digests()
    rec = digests.get(pin)
    pods = cc.pods_by_image(kube, RDC_NEEDLE)
    expect = f"pin expected: {pin} ({want_repo}:{pin})"
    if not pods:
        raise Void(f"{V_VOID_IMAGE_PIN}: tag found: none; running digest: none -- no pod with a "
                   f"`{RDC_NEEDLE}` container image was found; {expect}")
    found, problems, running_set, how = {}, [], set(), {}
    if rec is None:
        problems.append(f"no digest is recorded for rest-dynamic-controller {pin}, so the running "
                        f"bytes cannot be verified; record it in "
                        f"{os.path.relpath(DIGESTS_FILE, ROOT)} (provenance commands are in that "
                        f"file's header)")
    for p in pods:
        pod = f"{p['metadata'].get('namespace')}/{p['metadata'].get('name')}"
        for c in p["spec"].get("containers", []):
            img = c.get("image") or ""
            if RDC_NEEDLE not in img:
                continue
            found.setdefault(img, []).append(pod)
            repo, tag, spec_digest = cc.parse_image_ref(img)
            if not img:
                problems.append("image unreadable (empty)")
            elif tag is None:
                problems.append(f"{img}: no tag (digest-only or bare image), not a version")
            elif not VERSION_RE.match(tag):
                problems.append(f"{img}: tag `{tag}` is not a version")
            elif tag != pin:
                problems.append(f"{img}: tag `{tag}` is version {tag}, not the pin {pin}")
            elif repo != want_repo:
                problems.append(f"{img}: tag matches the pin but the repository is not {want_repo}")
            running = cc.running_digest(p, c.get("name"))
            if running is None:
                problems.append(f"{pod}: no readable imageID digest in containerStatuses, so the "
                                f"binary is unidentified")
            else:
                running_set.add(running)
                if rec is not None:
                    kind, why = classify_digest(running, rec)
                    if kind:
                        how[running] = kind
                    else:
                        problems.append(f"{pod}: {why}")
                if spec_digest and spec_digest != running:
                    problems.append(f"{pod}: image field names {spec_digest} but the kubelet "
                                    f"reports {running} running")
    if len(running_set) > 1:
        problems.append(f"{len(running_set)} different digests are running under the pin")
    summary = "; ".join(f"{i} x{len(v)}" for i, v in sorted(found.items())) or "none"
    tags = ", ".join(sorted({cc.parse_image_ref(i)[1] or "<none>" for i in found})) or "<none>"
    dig = ", ".join(sorted(running_set)) or "none"
    if problems or not found:
        raise Void(f"{V_VOID_IMAGE_PIN}: tag(s) found: {tags} [{summary}]; running digest(s): "
                   f"{dig}; {expect}; {'; '.join(problems) or 'no container image matched'}. "
                   f"Per-kind outcomes for this binary say nothing about the pin and are not "
                   f"produced")
    matched = ", ".join(f"{d} = recorded {k} digest" for d, k in sorted(how.items()))
    return (f"image pin OK: {summary} == pin {pin}; running digest {matched} VERIFIED against "
            f"{os.path.relpath(DIGESTS_FILE, ROOT)} (offline: as trustworthy as the provenance "
            f"recorded there; the registry was not consulted)")


def live(kube, namespace, since, requested, expected, n_kinds_total, pin=None, digests=None):
    check_image_pin(kube, pin, digests)      # BEFORE any Event is read or any row produced
    events, total = collect_events(kube, namespace)
    logs = cc.read_component_logs(kube, since, RDC_NEEDLE)
    cov = logs["coverage"]
    return analyse(events, total, logs["lines"], bool(cov["pods"]), expected, requested,
                   n_kinds_total, since=since, rdc_gaps=cov["gaps"])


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
    ok = len(expected) == 12 and n == 40
    print(f"  [{'ok' if ok else 'FAIL'}] derived {len(expected)} kinds, {n} paths vs census 12/40")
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
    rep = analyse([ev(k, expected[k]) for k in req], 12, [], True, expected, req, n_total, now=now)
    ok = exit_code(rep) == 0
    print(f"  [{'ok' if ok else 'FAIL'}] positive control: all 12 planted matching -> exit "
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

    def mkpod(img, name="rdc-1", image_id=DIG_A):
        return {"metadata": {"namespace": "krateo-system", "name": name},
                "spec": {"containers": [{"name": "c", "image": img}]},
                "status": {"containerStatuses": [dict(
                    {"name": "c", "restartCount": 0},
                    **({"imageID": image_id} if image_id else {}))]}}

    print(f"self-test: image-pin guard (the pin is derived: {pin}); each VOID message verbatim")

    def pin_arm(label, pods, want_void, must=(), digests=None):
        digests = table if digests is None else digests
        fk = FakeKube([], pods, [])
        try:
            msg, void = check_image_pin(fk, pin, digests), False
        except Void as e:
            msg, void = str(e), True
        ok = (void == want_void) and all(m in msg for m in must)
        if not void:    # a pass must name the binary it measured
            ok = ok and "running digest sha256:" in msg and "VERIFIED against" in msg \
                and "REPORTED" not in msg
        if void:        # the guard sits in front of Event collection: no Event call may precede it
            try:
                live(fk, None, 3600, ["Backup"], expected, n_total, digests=digests)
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
    pin_arm("(e) pinned tag from another repository (a local retag) -> VOID",
            [mkpod(f"local/rest-dynamic-controller:{pin}")], True, must=("repository", pin))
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
                             "sha256:7a89f693c4a15655f2c449b0e303fc5c26fa3e38399e5037d648cabd26f3aa21"))}
    # An independent second copy of what was pulled from the registry on 2026-12-07: a typo in the
    # data file fails here. A regression check for these versions, not a source of truth; a new
    # version is a data edit plus one entry here.
    #
    # PROVENANCE IS NOT UNIFORM, and the difference is deliberate rather than an oversight:
    #   1.8.3, 1.10.0 (index + platforms), 1.11.0 (all)  -- TWO parties pulled them independently
    #                                                       and every value matched.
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
    print(f"  [{'ok' if ok else 'FAIL'}] (y) recorded 1.8.3, 1.10.0 and 1.11.0 digests equal the "
          f"values pulled from the registry on 2026-12-07 (1.10.0's attestations: one party only)")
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
    pod = mkpod(pinned_img)
    raw_ev = [{"involvedObject": {"kind": "Kaas", "name": "k"}, "reason": "Scheduled",
               "message": "m", "lastTimestamp": stamp},
              {"involvedObject": {"kind": "Registry", "name": "r", "namespace": "ns"},
               "reason": "UpdateBodyPruned", "lastTimestamp": time.strftime(
                   "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "message": go_prune_message(expected["Registry"])[1]}]
    fk = FakeKube(raw_ev, [pod], [refusal_kaas])
    rep = live(fk, "ns", 3600, ["Kaas", "Registry"], expected, n_total, digests=table)
    rows = {r["kind"]: r["verdict"] for r in rep["rows"]}
    ok = rows == {"Kaas": V_VOID_REFUSED, "Registry": V_MATCH} and \
        rep["controls"]["events_listed"] == 2 and rep["controls"]["rejections"] == 1
    print(f"  [{'ok' if ok else 'FAIL'}] {rows}, controls events={rep['controls']['events_listed']} "
          f"rejections={rep['controls']['rejections']}")
    fails += [] if ok else ["end to end"]
    print("\n" + render(rep, " (from the OAS-derived total of 36)"))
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
    ap.add_argument("--kinds", default=None, help="comma list; default: the 12 census kinds")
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
                  f"of {n_total} with a create+update body (census 2026-12-05: 40 / 12)")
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
