#!/usr/bin/env python3
"""Find permanent-drift fields by TYPE across all 36 kinds, offline.

    python3 -I scripts/type_drift_sweep.py [--kind Kaas] [--quiet]
    python3 -I scripts/type_drift_sweep.py --self-test

      exit 0  the sweep ran, every control held (findings, if any, are listed; they do NOT
              change the exit code -- a finding is a result, not a failure of the method)
      exit 2  THE RESULT MEANS NOTHING: a document/verb/schema would not resolve, no
              definition was read, or a positive control (Kaas, or VpnRoute via allOf) did
              not fire (VOID)

THE DEFECT CLASS (docs/coverage.md, container/Kaas and schedule/ScheduledJob rows). RDC
compares the CR's keys against the observe response. A key present on BOTH sides with a
different TYPE can never compare equal, so the controller re-PUTs every resync (180s)
forever. A key whose NAME differs (nodeCidr vs nodecidr) is skipped by the comparison and
is harmless: this script does not look at those, because it only intersects key paths.

WHAT IT DOES NOT REACH. ScheduledJob's actionUri (`poweroff` vs `/poweroff`) and
executeUntil (`Z` vs `+00:00`) differ by VALUE FORMAT, both declared `string`. A schema
walk cannot see that; only a raw vendor body can (scripts/vendor_shape_probe.py). The
self-test asserts the sweep does NOT report them, so a future change that "finds" them by
accident is noticed rather than trusted.

WHICH DOCUMENT. Each RestDefinition's spec.oasPath (or the verb's own) is
configmap://<ns>/<name>/<key>; the document is the `data[<key>]` of ConfigMap <name> under
configmaps/, which is what the runtime loads -- NOT openapi/<basename>.

allOf IS FLATTENED and $ref resolved: without that, Vpc declares 10 properties, not 57.
Integer vs number is treated as compatible (Go decodes both to float64). A node with no
`type` and no properties (free-form) or with oneOf/anyOf is counted as UNDETERMINED and
never compared; the count is printed so that it is visible rather than silent.

MITIGATION CLASSES printed per finding:
  excluded      the write path is in excludedSpecFields, so the CR never carries it
  out-of-scope  compareScope excludes it (updatable: not in the update body;
                identifiersAndStatus: compares only identifiers and status). NOTE
                updatable is only a mitigation when the path is NOT in the update DTO --
                the Kaas row shows compareScope cannot save a field the update DTO declares
  transformed   the get verb has a responseTransform that mentions the key's leaf name
                (a textual check: confirm by reading the transform)
  NONE          nothing mitigates it
"""
import glob
import json
import os
import re
import sys

try:
    import yaml
except ImportError:
    sys.exit("type_drift_sweep: PyYAML is required")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OBSERVE_ACTIONS = ("get", "findby")
WRITE_ACTIONS = ("create", "update")
JSON_CT = ("application/json", "application/json; charset=utf-8", "text/json", "*/*")
NUMERIC = {"integer", "number"}


def load_configmaps():
    out = {}
    for f in sorted(glob.glob(os.path.join(ROOT, "configmaps", "*.yaml"))):
        with open(f, encoding="utf-8") as fh:
            cm = yaml.safe_load(fh)
        if cm and (cm.get("metadata") or {}).get("name"):
            out[cm["metadata"]["name"]] = cm.get("data") or {}
    return out


_DOCS = {}


def doc_for(oas_path, cms, problems, label):
    if not oas_path.startswith("configmap://"):
        problems.append("%s: oasPath is not a configmap:// URL: %r" % (label, oas_path))
        return None
    parts = oas_path[len("configmap://"):].split("/")
    if len(parts) != 3 or parts[1] not in cms or parts[2] not in cms[parts[1]]:
        problems.append("%s: cannot resolve oasPath %r in configmaps/" % (label, oas_path))
        return None
    key = (parts[1], parts[2])
    if key not in _DOCS:
        try:
            _DOCS[key] = json.loads(cms[parts[1]][parts[2]])
        except ValueError as exc:
            problems.append("%s: %s/%s will not parse: %s" % (label, key[0], key[1], exc))
            return None
    return _DOCS[key]


def deref(doc, node):
    seen = set()
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if ref in seen or not ref.startswith("#/"):
            return None
        seen.add(ref)
        cur = doc
        for seg in ref[2:].split("/"):
            if not isinstance(cur, dict) or seg not in cur:
                return None
            cur = cur[seg]
        node = cur
    return node


def flatten(doc, schema, depth=0):
    """Resolve $ref and merge allOf into one dict: properties, types, items, poly flag."""
    schema = deref(doc, schema)
    if not isinstance(schema, dict) or depth > 12:
        return {}
    merged = {"properties": {}, "types": set(), "items": None, "poly": False}
    if schema.get("type"):
        merged["types"].add(schema["type"])
    if schema.get("properties"):
        merged["properties"].update(schema["properties"])
        merged["types"].add("object")
    if schema.get("items") is not None:
        merged["items"] = schema["items"]
        merged["types"].add("array")
    if schema.get("oneOf") or schema.get("anyOf"):
        merged["poly"] = True
    for sub in schema.get("allOf") or []:
        f = flatten(doc, sub, depth + 1)
        if not f:
            continue
        merged["properties"].update(f["properties"])
        merged["types"] |= f["types"]
        merged["poly"] = merged["poly"] or f["poly"]
        if f["items"] is not None and merged["items"] is None:
            merged["items"] = f["items"]
    return merged


def walk(doc, schema, prefix="", depth=0, refs=(), out=None, stats=None):
    """{path: (frozenset(types), undetermined)}; arrays descend through items as `[]`."""
    out = {} if out is None else out
    f = flatten(doc, schema)
    if not f or depth > 12:
        return out
    ref = schema.get("$ref") if isinstance(schema, dict) else None
    if ref and ref in refs:
        return out  # $ref cycle
    refs = refs + ((ref,) if ref else ())
    if stats is not None:
        stats["schemas"] = stats.get("schemas", 0) + 1
    for name, sub in f["properties"].items():
        path = "%s.%s" % (prefix, name) if prefix else name
        sf = flatten(doc, sub)
        types = frozenset(sf["types"]) if sf else frozenset()
        undetermined = (not types) or (sf.get("poly", False) if sf else True)
        if undetermined and stats is not None:
            stats["undetermined"] = stats.get("undetermined", 0) + 1
        out[path] = (types, undetermined)
        if "array" in types and sf.get("items") is not None:
            itf = flatten(doc, sf["items"])
            ipath = path + "[]"
            out[ipath] = (frozenset(itf["types"]) if itf else frozenset(),
                          (not itf) or (not itf["types"]) or itf.get("poly", False))
            walk(doc, sf["items"], ipath, depth + 1, refs, out, stats)
        elif "object" in types:
            walk(doc, sub, path, depth + 1, refs, out, stats)
    return out


def op_of(doc, verb):
    return ((doc.get("paths") or {}).get(verb.get("path")) or {}).get(
        (verb.get("method") or "get").lower())


def body_schema(doc, op):
    rb = deref(doc, (op or {}).get("requestBody") or {}) or {}
    content = rb.get("content") or {}
    for ct in JSON_CT:
        if ct in content:
            return (content[ct] or {}).get("schema")
    return (list(content.values())[0] or {}).get("schema") if content else None


def response_schema(doc, op):
    resps = (op or {}).get("responses") or {}
    for code in ("200", "201", "202"):
        if code in resps:
            r = deref(doc, resps[code]) or {}
            content = r.get("content") or {}
            for ct in JSON_CT:
                if ct in content:
                    return (content[ct] or {}).get("schema")
            return (list(content.values())[0] or {}).get("schema") if content else None
    return None


def compatible(a, b):
    """Can two declared type sets ever compare equal?"""
    if a & b:
        return True
    return bool(a & NUMERIC) and bool(b & NUMERIC)


def diff_types(write, read):
    """Every path in both maps, both determined, whose type sets cannot meet."""
    found = []
    for path in sorted(set(write) & set(read)):
        (wt, wu), (rt, ru) = write[path], read[path]
        if wu or ru:
            continue
        if not compatible(set(wt), set(rt)):
            found.append((path, sorted(wt), sorted(rt)))
    return found


def mitigation(path, cfg):
    """Classify a finding. Returns (class, justification)."""
    leaf = path.replace("[]", "").split(".")[-1]
    plain = path.replace("[]", "")
    if any(plain == e or plain.startswith(e + ".") for e in cfg["excluded"]):
        return "excluded", "in excludedSpecFields, so the CR never carries it"
    scope = cfg["scope"]
    if scope == "updatable" and path not in cfg["update_paths"]:
        return "out-of-scope", "compareScope=updatable and the update body does not declare it"
    if scope == "identifiersAndStatus":
        return "out-of-scope", ("compareScope=identifiersAndStatus compares only identifiers "
                                "and status fields; verify this path is neither")
    tr = cfg["transform"]
    if tr and re.search(r"\.%s\b" % re.escape(leaf), tr):
        return "transformed", "get responseTransform mentions .%s" % leaf
    return "NONE", "nothing mitigates it" + (
        " (compareScope=%s does not exclude it)" % scope if scope else "")


def sweep(only=None):
    cms = load_configmaps()
    problems, findings, rows = [], [], []
    stats = {}
    docs_used = set()
    read = 0
    for path in sorted(glob.glob(os.path.join(ROOT, "restdefinitions", "**", "*.yaml"),
                                 recursive=True)):
        with open(path, encoding="utf-8") as fh:
            d = yaml.safe_load(fh)
        if not d or d.get("kind") != "RestDefinition":
            continue
        read += 1
        spec = d.get("spec") or {}
        res = spec.get("resource") or {}
        kind = res.get("kind") or path
        if only and kind != only:
            continue
        verbs = {v.get("action"): v for v in (res.get("verbsDescription") or [])
                 if isinstance(v, dict)}
        if not any(a in verbs for a in OBSERVE_ACTIONS):
            problems.append("%s: no get/findby verb" % kind)
            continue

        def resolve(v):
            oas = v.get("oasPath") or spec.get("oasPath") or ""
            doc = doc_for(oas, cms, problems, kind)
            if doc is None:
                return None, None
            docs_used.add(oas)
            op = op_of(doc, v)
            if not op:
                problems.append("%s: %s %s not in %s" % (kind, v.get("method"),
                                                          v.get("path"), oas))
                return None, None
            return doc, op

        reads = {}
        for a in OBSERVE_ACTIONS:
            if a not in verbs:
                continue
            doc, op = resolve(verbs[a])
            if doc is None:
                continue
            rs = response_schema(doc, op)
            if rs is None:
                problems.append("%s: %s has no 2xx JSON response schema" % (kind, a))
                continue
            m = walk(doc, rs, stats=stats)
            if a == "findby":
                # No definition declares itemsPath: the list wrapper is whatever top-level
                # array the response has. Unwrapped, findby paths read `values[].properties.x`
                # and never intersect the write paths, so findby would be silently skipped.
                ip = verbs[a].get("itemsPath")
                cands = ([ip] if ip else []) + ["values", "items", "value", "data"]
                wrap = next((c for c in cands if c in m and "array" in m[c][0]), None)
                if wrap is None:
                    arrs = [k for k, v in m.items() if "." not in k and "array" in v[0]]
                    wrap = arrs[0] if len(arrs) == 1 else None
                if wrap is not None:
                    pre = wrap + "[]."
                    m = {k[len(pre):]: v for k, v in m.items() if k.startswith(pre)}
                elif any("." not in k and "array" in v[0] for k, v in m.items()):
                    problems.append("%s: findby response has several top-level arrays and "
                                    "none is a known list wrapper" % kind)
                    continue
                # else: the document declares findby as returning one DTO (KeyPair), so the
                # response is already item-shaped and is compared as it stands.
                if not m:
                    problems.append("%s: findby resolved to zero item paths" % kind)
                    continue
            reads[a] = m
        writes, update_paths = {}, set()
        for a in WRITE_ACTIONS:
            if a not in verbs:
                continue
            doc, op = resolve(verbs[a])
            if doc is None:
                continue
            bs = body_schema(doc, op)
            if bs is None:
                problems.append("%s: %s has no JSON request body" % (kind, a))
                continue
            m = walk(doc, bs, stats=stats)
            writes[a] = m
            if a == "update":
                update_paths = set(m)
        if not writes:
            rows.append((kind, 0, sum(map(len, reads.values()))))
            continue
        tr = ((verbs.get("get") or {}).get("responseTransform") or {}).get("inline") or ""
        cfg = {"excluded": res.get("excludedSpecFields") or [],
               "scope": res.get("compareScope"), "update_paths": update_paths,
               "transform": tr}
        seen = set()
        for a, wm in writes.items():
            for rv, rm in reads.items():
                for p, wt, rt in diff_types(wm, rm):
                    if (p, rv) in seen:
                        continue
                    seen.add((p, rv))
                    cls, why = mitigation(p, cfg)
                    findings.append({"kind": kind, "path": p, "write": wt, "read": rt,
                                     "write_verb": a, "read_verb": rv,
                                     "class": cls, "why": why})
        rows.append((kind, sum(map(len, writes.values())), sum(map(len, reads.values()))))
    return {"read": read, "problems": problems, "findings": findings, "rows": rows,
            "stats": stats, "docs": docs_used}


# Mandatory positive controls: (kind, path, write types, read types, why it is here).
# Kaas lives in container.json, which has ZERO allOf, so it can never notice a broken allOf
# resolver. VpnRoute lives in network.json (300 allOf) and its cloudSubnet read type is only
# reachable through {"allOf": [{"$ref": ...VpnSubnetResponseDto}]}: with allOf dead the
# finding silently vanishes. Both must hold.
CONTROLS = (
    ("Kaas", "properties.nodePools[].instance", ("string",), ("object",), "plain $ref path"),
    ("Kaas", "properties.nodePools[].dataCenter", ("string",), ("object",), "plain $ref path"),
    ("VpnRoute", "properties.cloudSubnet", ("string",), ("object",), "allOf resolver"),
)


def check_controls(findings, controls=CONTROLS):
    """Return one failure line per control that is not among the findings."""
    got = {(f["kind"], f["path"], tuple(f["write"]), tuple(f["read"])) for f in findings}
    return ["%s control (%s): %s %s->%s NOT found" % (k, why, p, "/".join(w), "/".join(r))
            for k, p, w, r, why in controls if (k, p, w, r) not in got]


def main(argv):
    only = argv[argv.index("--kind") + 1] if "--kind" in argv else None
    quiet = "--quiet" in argv
    r = sweep(only)
    fail = list(r["problems"])
    if r["read"] == 0:
        fail.append("zero RestDefinitions read")
    if not only:
        if len(r["rows"]) != 36:
            fail.append("expected 36 kinds walked, got %d" % len(r["rows"]))
        fail.extend(check_controls(r["findings"]))
        sj = {f["path"] for f in r["findings"] if f["kind"] == "ScheduledJob"}
        if any("actionUri" in p or "executeUntil" in p for p in sj):
            fail.append("ScheduledJob value-format keys reported by a type sweep: the "
                        "instrument is not what this script claims")
    if fail:
        print("CONTROL FAILED:")
        for p in fail:
            print("  ! %s" % p)
        print("\nVERDICT: VOID -- the sweep means nothing until these are fixed")
        return 2
    if not quiet:
        print("=== type-drift sweep, offline, from configmaps/ documents")
        print("    RestDefinitions read %d, kinds walked %d, schemas walked %d,"
              " documents used %d, undetermined nodes (never compared) %d"
              % (r["read"], len(r["rows"]), r["stats"].get("schemas", 0), len(r["docs"]),
                 r["stats"].get("undetermined", 0)))
        for kind, w, rd in r["rows"]:
            print("    %-22s write paths %4d, read paths %4d" % (kind, w, rd))
        print()
    for f in r["findings"]:
        print("FINDING %-18s %-40s write=%s read=%s (%s -> %s) [%s] %s" % (
            f["kind"], f["path"], "/".join(f["write"]), "/".join(f["read"]),
            f["write_verb"], f["read_verb"], f["class"], f["why"]))
    unm = [f for f in r["findings"] if f["class"] == "NONE"]
    print("\n    findings %d, unmitigated %d" % (len(r["findings"]), len(unm)))
    if not only:
        print("CONTROL HELD: Kaas nodePools[].instance/.dataCenter and VpnRoute "
              "cloudSubnet (allOf path) string->object rediscovered; ScheduledJob value-format keys correctly out of reach")
    print("VERDICT: sweep complete, every control held")
    return 0


def _refuse_under_optimize():
    """Bare asserts are the control layer here; `python -O` / PYTHONOPTIMIZE strips them
    and the run would exit 0 having checked nothing. A control that cannot run must not
    report success (#205). Exits 1 (never 2: 2 means VOID elsewhere in this repo)."""
    import sys as _s
    if _s.flags.optimize or not __debug__:
        _s.exit("type_drift_sweep.py --self-test: refusing to run under python -O / PYTHONOPTIMIZE -- assert "
                "statements are stripped, so its controls would be silently skipped")


def self_test():
    _refuse_under_optimize()
    doc = {"components": {"schemas": {
        "Base": {"type": "object", "properties": {"a": {"type": "string"}}},
        "W": {"type": "object", "allOf": [{"$ref": "#/components/schemas/Base"}],
              "properties": {"pools": {"type": "array", "items": {"type": "object",
                             "properties": {"inst": {"type": "string"}}}}}},
        "R": {"type": "object", "allOf": [{"$ref": "#/components/schemas/Base"}],
              "properties": {"pools": {"type": "array", "items": {"type": "object",
                             "properties": {"inst": {"type": "object"},
                                            "only": {"type": "string"}}}}}}}}}
    w = walk(doc, {"$ref": "#/components/schemas/W"})
    r = walk(doc, {"$ref": "#/components/schemas/R"})
    assert "a" in w and "a" in r, "allOf was not flattened"
    assert diff_types(w, r) == [("pools[].inst", ["string"], ["object"])], diff_types(w, r)
    assert diff_types(w, w) == [], "a schema differs from itself"
    res = sweep("Kaas")
    assert res["read"] > 0 and not res["problems"], res["problems"]
    assert any(f["read_verb"] == "findby" for f in res["findings"]), \
        "findby list wrapper was not unwrapped: findby paths never intersect the write paths"
    # the control check itself must be able to fail: empty findings miss every control
    assert len(check_controls([])) == len(CONTROLS), "check_controls passes on no findings"
    # full sweep against the expectation table: a dead allOf resolver (VpnRoute) or a
    # corrupted CONTROLS entry both fail here
    full = sweep(None)
    assert not full["problems"] and len(full["rows"]) == 36, full["problems"]
    miss = check_controls(full["findings"])
    assert not miss, "VOID: %s" % miss
    sj = sweep("ScheduledJob")
    assert not sj["problems"] and sj["rows"], "ScheduledJob walk did not run"
    assert not any("actionUri" in f["path"] or "executeUntil" in f["path"]
                   for f in sj["findings"]), "type sweep reported a value-format key"
    print("self-test OK: allOf flatten, Kaas + VpnRoute(allOf) controls, ScheduledJob out of reach")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main(sys.argv[1:]))
