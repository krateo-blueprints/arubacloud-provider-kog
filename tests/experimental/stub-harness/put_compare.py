#!/usr/bin/env python3
"""Compare a CR's sentinel spec leaves with the update (PUT/PATCH) body the stub recorded (#201).

    python3 -I tests/experimental/stub-harness/put_compare.py LOG CR.json [--json-out F]
    python3 -I tests/experimental/stub-harness/put_compare.py --self-test     # offline

For every leaf under spec.metadata / spec.properties of the CR (each carries a distinct sentinel
value) the leaf is looked up BY PATH in (a) the create POST body and (b) the first update body:

  PRESENT  the update body holds that path with the CR's value
  CHANGED  the path is there with another value
  ABSENT   the path is not in the update body

and the same lookup is shown for the create body, which is the CONTRAST CONTROL: a path that is in
the POST and not in the PUT was demonstrably visible to the instrument and went missing between
the two verbs. A path ABSENT from both says the instrument (or the CR) never had it, not that it
was pruned.

      exit 0  the update body was captured and every spec leaf is PRESENT
      exit 1  the update body was captured; at least one leaf is ABSENT or CHANGED. A FINDING
      exit 2  VOID: no update record, an unparseable update body, no create record to contrast
              against, or no sentinel leaves in the CR. NOT a pass.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import capture  # noqa: E402

MISSING = object()


def leaves(o, path=""):
    """[(dotted/indexed path, value)] for every scalar leaf; empty containers are skipped (they
    carry no sentinel, so their presence or absence proves nothing)."""
    if isinstance(o, dict):
        return [x for k, v in o.items() for x in leaves(v, f"{path}.{k}" if path else k)]
    if isinstance(o, list):
        return [x for i, v in enumerate(o) for x in leaves(v, f"{path}[{i}]")]
    return [(path, o)]


def lookup(o, path):
    cur = o
    for part in path.replace("]", "").replace("[", ".").split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return MISSING
    return cur


def classify(body, path, value):
    got = lookup(body, path)
    return "ABSENT" if got is MISSING else ("PRESENT" if got == value else "CHANGED")


def compare(recs, cr, kind_path_marker):
    """-> (code, text, rows). kind_path_marker is a path fragment such as '/images'."""
    bad = capture.leaks(recs)
    if bad:
        return 2, "VOID: credential-named field(s) not redacted: " + ", ".join(bad), []
    posts = [r for r in recs if r["method"] == "POST" and kind_path_marker in r["path"]]
    puts = [r for r in recs if r["method"] in ("PUT", "PATCH") and kind_path_marker in r["path"]]
    if not puts:
        return 2, ("VOID: no PUT/PATCH was recorded. The controller never issued an update (or the "
                   "wait ended first): that says nothing about pruning"), []
    if puts[0].get("body_unparseable") or not isinstance(puts[0].get("body"), dict):
        return 2, "VOID: the first update body is unparseable or empty; there is nothing to compare", []
    if not posts or not isinstance(posts[0].get("body"), dict):
        return 2, "VOID: no create POST body to use as the contrast control", []
    spec = cr.get("spec") or {}
    sent = [(p, v) for p, v in leaves({k: spec[k] for k in ("metadata", "properties") if k in spec})]
    if not sent:
        return 2, "VOID: the CR has no spec.metadata / spec.properties leaves", []
    rows = [(p, v, classify(posts[0]["body"], p, v), classify(puts[0]["body"], p, v)) for p, v in sent]
    miss = [r for r in rows if r[3] != "PRESENT"]
    head = f"{len(puts)} update request(s) recorded; comparing the first ({puts[0]['method']} {puts[0]['path']})"
    return (1 if miss else 0), head, rows


def render(rows):
    w = max((len(r[0]) for r in rows), default=10)
    out = [f"{'path':<{w}}  {'in POST':<8} {'in PUT':<8} value"]
    out += [f"{p:<{w}}  {a:<8} {b:<8} {v!r}" for p, v, a, b in rows]
    return "\n".join(out)


def main(logp, crp, json_out=None):
    try:
        recs = capture.load(logp)
        cr = json.load(open(crp))
    except (capture.Void, OSError, ValueError) as e:
        print(f"VOID: {e}")
        return 2
    code, head, rows = compare(recs, cr, "/images")
    print(head)
    if rows:
        print(render(rows))
        pruned = [p for p, v, a, b in rows if a == "PRESENT" and b != "PRESENT"]
        print(f"\nin the create POST but not in the update PUT ({len(pruned)}): {', '.join(pruned) or 'none'}")
    if json_out:
        json.dump({"code": code, "rows": rows}, open(json_out, "w"), indent=1)
    return code


# ------------------------------------------------------------------ self-test
def self_test():
    fails = []

    def arm(name, ok, detail=""):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            fails.append(name)

    cr = {"spec": {"projectId": "p", "metadata": {"name": "n"},
                   "properties": {"description": "KEEP-1", "iconSize": 4242,
                                  "os": {"type": "PRUNE-OS"}, "users": [{"username": "PRUNE-U"}]}}}
    full = {"metadata": {"name": "n"}, "properties": {"description": "KEEP-1", "iconSize": 4242,
                                                         "os": {"type": "PRUNE-OS"},
                                                         "users": [{"username": "PRUNE-U"}]}}
    upd = {"metadata": {"name": "n"}, "properties": {"description": "KEEP-1", "iconSize": 4242}}

    def rec(method, path, body, **kw):
        return {"method": method, "path": path, "raw_query": "", "query": [], "headers": {},
                "body": body, **kw}

    base = "/projects/p/providers/Aruba.Storage/images"
    post = rec("POST", base, full)
    print("self-test: put_compare, planted request logs")
    code, _, rows = compare([post, rec("PUT", base + "/i1", upd)], cr, "/images")
    got = {p: (a, b) for p, v, a, b in rows}
    arm("planted PRUNE: os.type and users[0].username are in the POST and ABSENT from the PUT -> exit 1",
        code == 1 and got["properties.os.type"] == ("PRESENT", "ABSENT")
        and got["properties.users[0].username"] == ("PRESENT", "ABSENT"))
    arm("planted KEEP: description and iconSize reach the PUT intact -> PRESENT in both",
        got["properties.description"] == ("PRESENT", "PRESENT") and got["properties.iconSize"] == ("PRESENT", "PRESENT"))
    code, _, rows = compare([post, rec("PUT", base + "/i1", full)], cr, "/images")
    arm("a PUT that carries everything -> exit 0, no leaf missing", code == 0 and all(r[3] == "PRESENT" for r in rows))
    chg = json.loads(json.dumps(full))
    chg["properties"]["description"] = "OTHER"
    code, _, rows = compare([post, rec("PATCH", base + "/i1", chg)], cr, "/images")
    arm("a PATCH counts as an update; a changed value is CHANGED, not PRESENT",
        code == 1 and dict((p, b) for p, v, a, b in rows)["properties.description"] == "CHANGED")
    code, text, _ = compare([post], cr, "/images")
    arm("no update recorded -> VOID (exit 2), never 'nothing pruned'", code == 2 and "no PUT/PATCH" in text)
    code, _, _ = compare([post, rec("PUT", base + "/i1", None, body_unparseable=True, body_raw="{x")], cr, "/images")
    arm("an unparseable update body -> VOID", code == 2)
    code, _, _ = compare([rec("PUT", base + "/i1", upd)], cr, "/images")
    arm("no create POST to contrast against -> VOID (a missing leaf could be the instrument's)", code == 2)
    code, _, rows = compare([rec("POST", base, {"metadata": {}, "properties": {}}),
                             rec("PUT", base + "/i1", {"metadata": {}, "properties": {}})],
                            {"spec": {"properties": {"description": "KEEP-1"}}}, "/images")
    arm("a leaf absent from BOTH bodies is ABSENT/ABSENT and still a finding",
        code == 1 and rows[0][2] == "ABSENT" and rows[0][3] == "ABSENT")
    code, _, _ = compare([post, rec("PUT", "/projects/p/providers/Aruba.Other/things/1", upd)], cr, "/images")
    arm("a PUT to another resource is not mistaken for the update", code == 2)
    print("self-test: the committed evidence (evidence-prune-image/, #201 Image run at pin 1.8.3)")
    ev = os.path.join(HERE, "evidence-prune-image")
    recs = capture.load(os.path.join(ev, "requests.jsonl"))
    crj = json.load(open(os.path.join(ev, "cr.json")))
    code, _, rows = compare(recs, crj, "/images")
    got = {p: (a, b) for p, v, a, b in rows}
    census = ["bootable", "cpu", "hd", "os", "ram", "sha", "source", "users"]
    arm("evidence: every leaf under the 8 census paths is in the POST and ABSENT from the PUT",
        code == 1 and all(a == "PRESENT" and b == "ABSENT" for p, (a, b) in got.items()
                          if p.split(".")[1].split("[")[0] in census and p.startswith("properties.")))
    arm("evidence: every other leaf (the KEEP sentinels) reached the PUT intact",
        all(b == "PRESENT" for p, (a, b) in got.items()
            if not (p.startswith("properties.") and p.split(".")[1].split("[")[0] in census)))
    arm("evidence: the committed Event names the same 8 paths",
        all(("properties." + c) in next(e["message"] for e in json.load(open(os.path.join(ev, "events-image.json")))
                                        if e["reason"] == "UpdateBodyPruned") for c in census))
    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["--self-test"]:
        sys.exit(self_test())
    if len(a) in (2, 4) and (len(a) == 2 or a[2] == "--json-out"):
        sys.exit(main(a[0], a[1], a[3] if len(a) == 4 else None))
    sys.exit(__doc__)
