#!/usr/bin/env python3
"""Delete ONE named vendor resource by exact kind + exact id. Dry-run unless --delete. (#198)

    PROJECT=<id> KUBE_CONTEXT=<ctx> python3 -I scripts/delete_one.py \\
        --kind BlockStorage --id <FULL id> --name ga-bpa-vol            # dry-run
    ... same, plus --delete                                             # deletes

    python3 -I scripts/delete_one.py --self-test                        # offline

Why a separate tool: the only other delete path is scripts/ga_chain.py, which CREATES
billable resources first. This one creates and updates nothing; its only mutation is a
single DELETE, and only when --delete is given.

THE GUARDS, all checked before any DELETE is sent:
  * A resource the chains declare `held:` (tests/ga/chains/*.yaml) is refused,
    before any request, naming the file and line that holds it. The name guard below would
    pass for it -- the name genuinely matches -- so this is a separate refusal. Today:
    BlockStorage ga-bpa-vol (kind_of_hold: evidence -- no override of any kind). A
    `kind_of_hold: cost` entry (the fixture Images) is refused by default and proceeds only
    with `--override-cost-hold <its exact name>`, which prints its reason and file:line.
  * --kind must be an exact kind name with a project-level collection and a declared
    delete verb. Child kinds (needing a parent id) are refused: no wildcard, no
    "every X", no prefix. Nothing here takes a pattern.
  * --id must be the FULL id (no `* ? / % ..` or whitespace; a prefix is refused because
    the re-fetch below must return exactly that id). --name is the exact expected name.
  * The target is RE-FETCHED (GET by id). Its id must equal --id and its name must equal
    --name, byte for byte. A name mismatch is a hard error (exit 1), not a warning: it is
    the guard against an id typo deleting the wrong resource.
  * The collection is listed too, and must hold exactly one item with that name and id.
    Two resources sharing the name is a hard error; so is an unreadable listing.
  * Dry-run prints exactly what would be deleted (kind, name, id, state, URL).

AFTER --delete the resource is re-read (bounded) and the result reported: gone (404 or a
Deleted tombstone), or still present -> exit 1.

EXIT STATUS  0 dry-run printed / delete verified  1 refused, mismatch, or not confirmed
             2 usage / void (missing PROJECT or credential, no RestDefinitions)

The token is held in memory only: never printed, never in argv, never in a file, and
redirects are refused so it cannot be forwarded elsewhere. (Credential sources and the
`--context` rule are those of scripts/account_check.py.)
"""
import argparse
import io
import pathlib
import re
import sys
import time
import urllib.parse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))   # python -I drops it
import account_check as ac                                          # noqa: E402

ID_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
POLL_TRIES = 12
POLL_SECS = 10


class Refused(Exception):
    """A guard held. Exit 1; nothing was deleted."""


def targets(defs):
    """kind -> (collection path, item path template for GET, for DELETE): only kinds a
    single id fully addresses under the project."""
    out = {}
    for kind, d in defs.items():
        f, g, x = d["findby"], d["get"], d["delete"]
        if not (f and g and x):
            continue
        one = lambda p: re.findall(r"\{(\w+)\}", p)
        if one(f) != ["projectId"]:
            continue
        gp, xp = [q for q in one(g) if q != "projectId"], [q for q in one(x) if q != "projectId"]
        if len(gp) == 1 and len(xp) == 1 and g.startswith(f + "/") and x.startswith(f + "/"):
            out[kind] = (f, g, x)
    return out


def _bind(tpl, project, rid):
    n = [q for q in re.findall(r"\{(\w+)\}", tpl) if q != "projectId"]
    return tpl.replace("{projectId}", project).replace("{" + n[0] + "}",
                                                       urllib.parse.quote(rid, safe=""))


def _ident(item):
    md = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    return md.get("id") or item.get("id"), md.get("name") or item.get("name")


def _state(item):
    return (item.get("status") or {}).get("state") or (item.get("properties") or {}).get("state")


def check_held(kind, name, held, override=None, notes=None):
    """Refuse a held target. kind_of_hold=evidence is refused with NO override. A cost hold is
    refused unless `override` equals the held entry's own name (the flag names the resource,
    so it cannot authorise a different or future hold); then the reason and file:line are
    appended to `notes` for the caller to print."""
    for h in held:
        if h["kind"] == kind and h["name"] == name:
            where = f"{h['file']}:{h['line']}"
            if h["kind_of_hold"] == "cost" and override == h["name"]:
                if notes is not None:
                    notes.append(f"OVERRIDING COST HOLD on {kind} {name!r} (declared at "
                                 f"{where}): {h['reason']}")
                continue
            if h["kind_of_hold"] == "cost":
                how = (f"Refused by default; re-run with --override-cost-hold {name} to proceed "
                       "(the flag must name this exact resource).")
            else:
                how = ("EVIDENCE hold: no flag overrides it. Change the declaration "
                       "deliberately, and explain it in the diff, if that is really intended.")
            raise Refused(f"HELD ({h['kind_of_hold']}): {kind} {name!r} is declared held at "
                          f"{where} -- {h['reason']}. {how}")


def plan(kind, rid, name, defs, project, fetch, guard_name=True, held=(), guard_held=True, override=None, notes=None):
    """Validate + re-fetch. Returns (item, url) or raises Refused. Sends GETs only."""
    if guard_held:
        check_held(kind, name, held, override, notes)   # before any request
    if not isinstance(kind, str) or not kind or not re.fullmatch(r"[A-Za-z]+", kind):
        raise Refused(f"--kind {kind!r} is not a single exact kind name")
    if not isinstance(rid, str) or not ID_OK.fullmatch(rid):
        raise Refused(f"--id {rid!r} is not a full literal id (no wildcards, prefixes, "
                      "separators or whitespace; at least 8 characters)")
    if not isinstance(name, str) or not NAME_OK.fullmatch(name):
        raise Refused(f"--name {name!r} is not an exact literal name")
    t = targets(defs).get(kind)
    if t is None:
        raise Refused(f"kind {kind!r} is not deletable here: it must be a project-level "
                      "kind with get+delete verbs (child kinds and unknown kinds are "
                      "refused, as is anything resembling 'all of a kind')")
    coll, get_tpl, del_tpl = t
    code, body = fetch(_bind(get_tpl, project, rid))
    if code != 200 or not isinstance(body, dict):
        raise Refused(f"re-fetch of {kind} {rid} answered HTTP {code}: nothing to delete, "
                      "or it cannot be proven to be the intended target")
    got_id, got_name = _ident(body)
    if guard_held:
        check_held(kind, got_name, held, override, notes)  # the id may name a held resource
    if got_id != rid:
        raise Refused(f"re-fetched id {got_id!r} != requested {rid!r}")
    if guard_name and got_name != name:
        raise Refused(f"NAME MISMATCH: id {rid} is named {got_name!r}, caller expected "
                      f"{name!r}. Refusing; nothing was deleted.")
    try:
        listing = ac.read_collection(fetch, coll.replace("{projectId}", project))
    except ac.Unenumerable as e:
        raise Refused(f"cannot list the collection to prove the target is unique: {e}")
    same = [i for i in listing if _ident(i)[1] == name]
    if guard_name and len(same) != 1:
        raise Refused(f"{len(same)} {kind} resources are named {name!r}; refusing to pick")
    if guard_name and _ident(same[0])[0] != rid:
        raise Refused(f"the one {kind} named {name!r} has id {_ident(same[0])[0]!r}, "
                      f"not {rid!r}")
    return body, _bind(del_tpl, project, rid), (got_id, got_name)


def execute(kind, rid, name, defs, project, fetch, delete_fn, do_delete, out,
            guard_name=True, sleep=time.sleep, held=(), guard_held=True, override=None):
    w = lambda s: print(s, file=out)
    notes = []
    try:
        item, url, (got_id, got_name) = plan(kind, rid, name, defs, project, fetch, guard_name,
                                             held, guard_held, override, notes)
    except Refused as e:
        w(f"REFUSED: {e}")
        return 1
    for n in dict.fromkeys(notes):
        w(n)
    desc = f"{kind}  name={got_name}  id={got_id}  state={_state(item)}"
    if not do_delete:
        w(f"DRY-RUN -- would DELETE: {desc}")
        w(f"  DELETE {url}")
        w("  (nothing sent; add --delete to perform it)")
        return 0
    w(f"DELETING: {desc}")
    code = delete_fn(url)
    w(f"  DELETE answered HTTP {code}")
    if code not in (200, 202, 204):
        w("NOT DELETED: the vendor refused or did not answer; the resource may remain")
        return 1
    for i in range(POLL_TRIES):
        c, b = fetch(_bind(targets(defs)[kind][1], project, rid))
        if c == 404 or (c == 200 and isinstance(b, dict) and _state(b) == "Deleted"):
            w(f"VERIFIED GONE: {kind} {got_name} ({'404' if c == 404 else 'Deleted tombstone'})")
            return 0
        if i + 1 < POLL_TRIES:
            sleep(POLL_SECS)
    w(f"NOT CONFIRMED: DELETE was accepted but {kind} {got_name} was still readable after "
      f"{POLL_TRIES} checks (last HTTP {c}, state {_state(b) if isinstance(b, dict) else None}). "
      "It may be in a transitional state; re-run the dry-run later.")
    return 1


# ------------------------------------------------------------------------- self-test

def self_test(mutate=None):
    ck = ac.check
    defs = ac.load_defs()
    tg = targets(defs)
    held = ac.load_held()
    hv = [h for h in held if (h["kind"], h["name"]) == ("BlockStorage", "ga-bpa-vol")]
    ck(len(hv) == 1, f"the real chains do not hold ga-bpa-vol: {held}")
    ck("BlockStorage" in tg and "Image" in tg, f"BlockStorage/Image are not targetable: {sorted(tg)}")
    ck(all(k not in tg for k in ("Key", "Kmip", "Grant", "VpcPeeringRoute")),
       "a child kind is targetable")
    P = "p1"
    RID = "6adb13e47903aaaaaaaaaaaa"
    coll = f"/projects/{P}/providers/Aruba.Storage/blockStorages"
    SECRET = "SECRET-TOKEN-VALUE-123"

    class World:
        def __init__(self, items, delete_code=202, gone_after_delete=True, base=None):
            self.base = base or coll
            self.items = {i["metadata"]["id"]: i for i in items}
            self.log, self.delete_code, self.gone = [], delete_code, gone_after_delete

        def fetch(self, pathq):
            path, _, q = pathq.partition("?")
            self.log.append(("GET", path))
            if path == self.base:
                return 200, {"values": list(self.items.values()), "total": len(self.items)}
            rid = path.rsplit("/", 1)[-1]
            if path.startswith(self.base + "/") and rid in self.items:
                return 200, self.items[rid]
            return 404, None

        def delete(self, path):
            self.log.append(("DELETE", path))
            if self.delete_code in (200, 202, 204) and self.gone:
                self.items.pop(path.rsplit("/", 1)[-1], None)
            return self.delete_code

        def deletes(self):
            return [e for e in self.log if e[0] == "DELETE"]

    def vol(name, id_=RID, state="NotUsed"):
        return {"metadata": {"name": name, "id": id_}, "status": {"state": state}}

    def go(world, kind="BlockStorage", rid=RID, name="ga-test-vol", do_delete=False, **kw):
        out = io.StringIO()
        kw.setdefault("held", held)
        rc = execute(kind, rid, name, defs, P, world.fetch, world.delete, do_delete, out,
                     sleep=lambda s: None, **kw)
        return rc, out.getvalue()

    # dry-run: prints exactly the target, sends no DELETE
    w = World([vol("ga-test-vol"), vol("ga-other", "aaaaaaaaaaaaaaaaaaaaaaaa")])
    rc, text = go(w)
    ck(rc == 0 and not w.deletes(), f"dry-run rc={rc} deletes={w.deletes()}")
    ck(all(s in text for s in ("BlockStorage", "ga-test-vol", RID, "NotUsed", "DRY-RUN")), text)
    ck(len(w.items) == 2, "dry-run changed the world")

    # explicit delete: exactly one DELETE, to exactly the target URL, then verified gone
    w = World([vol("ga-test-vol"), vol("ga-other", "aaaaaaaaaaaaaaaaaaaaaaaa")])
    rc, text = go(w, do_delete=True)
    ck(rc == 0 and w.deletes() == [("DELETE", f"{coll}/{RID}")] and "VERIFIED GONE" in text,
       f"delete rc={rc} {w.deletes()} {text}")
    ck(list(w.items) == ["aaaaaaaaaaaaaaaaaaaaaaaa"], "the wrong item was removed")

    # HELD: ga-bpa-vol, exact name + exact id + --delete: refused BEFORE any request, naming
    # the holding file:line. The name matches, so the name guard alone would have deleted it.
    w = World([vol("ga-bpa-vol")])
    rc, text = go(w, name="ga-bpa-vol", do_delete=True, guard_held=(mutate != "held-guard"))
    ck(rc == 1 and not w.deletes() and not w.log and "HELD" in text
       and f"{hv[0]['file']}:{hv[0]['line']}" in text,
       f"PLANT NOT CAUGHT: held resource rc={rc} requests={w.log} {text}")
    # held by id: the caller states some other name, the id is the held volume's
    w = World([vol("ga-bpa-vol")])
    rc, text = go(w, name="ga-test-vol", do_delete=True)
    ck(rc == 1 and not w.deletes(), f"held id under another name was deleted: {text}")
    rc, text = go(w, name="ga-test-vol", do_delete=True, guard_name=False)
    ck(rc == 1 and not w.deletes() and "HELD" in text,
       f"with the name guard off the held-by-id check did not hold: {text}")
    # a held kind+name does not block a differently-named resource of the same kind
    w = World([vol("ga-test-vol")])
    rc, text = go(w, do_delete=True)
    ck(rc == 0 and len(w.deletes()) == 1, f"held entry blocked an unrelated delete: {text}")

    # HOLD KINDS. Subjects are the REAL declarations: ga-bpa-vol (evidence) and ga-image (cost),
    # so every control traverses the code path a real delete takes. The fake delete records a
    # request instead of sending one; "proceeds" means a DELETE reached the fake.
    imgcoll = f"/projects/{P}/providers/Aruba.Storage/images"
    IMG = "6ae04d3e984f54e9730dfce5"
    gi = [h for h in held if (h["kind"], h["name"]) == ("Image", "ga-image")]
    ck(len(gi) == 1 and gi[0]["kind_of_hold"] == "cost", f"ga-image is not a declared cost hold: {gi}")
    ck(hv[0]["kind_of_hold"] == "evidence", f"ga-bpa-vol is not a declared evidence hold: {hv}")

    def evidence_plant(kind, name, held, override=None, notes=None):   # PLANT: override beats evidence
        h2 = [dict(h, kind_of_hold="cost") for h in held]
        return _real_check_held(kind, name, h2, override, notes)

    def hold_arm():
        # evidence: refused even with the override flag present and correctly spelled
        w = World([vol("ga-bpa-vol")])
        rc, text = go(w, name="ga-bpa-vol", do_delete=True, override="ga-bpa-vol")
        ck(rc == 1 and not w.log and "no flag overrides" in text,
           f"evidence hold honoured an override: rc={rc} requests={w.log} {text}")
        # ... by id under another name, and with the name guard off
        w = World([vol("ga-bpa-vol")])
        rc, text = go(w, name="ga-x", do_delete=True, override="ga-bpa-vol")
        ck(rc == 1 and not w.deletes(), f"evidence hold deleted by id with override: {text}")
        rc, text = go(w, name="ga-x", do_delete=True, override="ga-bpa-vol", guard_name=False)
        ck(rc == 1 and not w.deletes(), f"evidence hold deleted with name guard off: {text}")
        # cost: refused without the flag, before any request
        w = World([vol("ga-image", IMG)], base=imgcoll)
        rc, text = go(w, kind="Image", rid=IMG, name="ga-image", do_delete=True)
        ck(rc == 1 and not w.log and "--override-cost-hold ga-image" in text,
           f"cost hold not refused by default: rc={rc} requests={w.log} {text}")
        # cost: a flag naming a DIFFERENT resource does not authorise the target
        for other in ("ga-chain-image", "ga-bpa-vol", "ga-imag", ""):
            w = World([vol("ga-image", IMG)], base=imgcoll)
            rc, text = go(w, kind="Image", rid=IMG, name="ga-image", do_delete=True, override=other)
            ck(rc == 1 and not w.deletes(), f"override {other!r} authorised ga-image: {text}")
        # cost: the exact flag proceeds as far as issuing the DELETE, and says what it overrode
        w = World([vol("ga-image", IMG)], base=imgcoll)
        rc, text = go(w, kind="Image", rid=IMG, name="ga-image", do_delete=True, override="ga-image")
        ck(rc == 0 and w.deletes() == [("DELETE", f"{imgcoll}/{IMG}")]
           and "OVERRIDING COST HOLD" in text and f"{gi[0]['file']}:{gi[0]['line']}" in text
           and "COST HOLD, not evidence" in text, f"override did not proceed visibly: rc={rc} {w.log} {text}")
        # the flag does not widen: an unrelated Image of another name is unaffected either way
        w = World([vol("ga-other-image", IMG)], base=imgcoll)
        rc, text = go(w, kind="Image", rid=IMG, name="ga-other-image", do_delete=True, override="ga-image")
        ck(rc == 0 and len(w.deletes()) == 1, f"flag broke an unheld delete: {text}")

    _real_check_held = check_held
    if mutate == "evidence-override":
        globals()["check_held"] = evidence_plant
    try:
        hold_arm()
        globals()["check_held"] = evidence_plant
        try:
            hold_arm()
            caught = False
        except ac.ControlFailure:
            caught = True
        ck(caught, "PLANT NOT CAUGHT: an evidence hold that honours --override-cost-hold passed")
    finally:
        globals()["check_held"] = _real_check_held


    # PLANT: re-fetched name differs from the caller's expected name -> hard error, no delete
    w = World([vol("ga-image-keepme")])
    rc, text = go(w, do_delete=True, guard_name=(mutate != "name-guard"))
    ck(rc == 1 and not w.deletes() and "NAME MISMATCH" in text,
       f"PLANT NOT CAUGHT: wrong-name target rc={rc} deletes={w.deletes()} {text}")

    # id typo: the server has no such id (404) / returns a different id: refuse
    w = World([vol("ga-test-vol")])
    rc, text = go(w, rid="6adb13e47903bbbbbbbbbbbb", do_delete=True)
    ck(rc == 1 and not w.deletes(), f"unknown id: rc={rc} {w.deletes()}")

    class LyingWorld(World):
        def fetch(self, pathq):
            code, body = super().fetch(pathq)
            if code == 200 and "values" not in body:
                body = vol("ga-test-vol", "cccccccccccccccccccccccc")
            return code, body
    w = LyingWorld([vol("ga-test-vol")])
    rc, text = go(w, do_delete=True)
    ck(rc == 1 and not w.deletes() and "re-fetched id" in text, f"id echo mismatch: {text}")

    # ambiguity: two resources share the name -> refuse even though the id is exact
    w = World([vol("ga-test-vol"), vol("ga-test-vol", "dddddddddddddddddddddddd")])
    rc, text = go(w, do_delete=True)
    ck(rc == 1 and not w.deletes() and "refusing to pick" in text, f"dup name: {text}")

    # unreadable listing -> refuse (uniqueness cannot be proven)
    class NoList(World):
        def fetch(self, pathq):
            if pathq.partition("?")[0] == coll:
                return 500, None
            return super().fetch(pathq)
    w = NoList([vol("ga-test-vol")])
    rc, text = go(w, do_delete=True)
    ck(rc == 1 and not w.deletes(), f"unreadable listing: {text}")

    # nothing that could match more than one resource gets past argument validation,
    # and none of these reach the network at all
    for kw in ({"name": "ga-*"}, {"name": ""}, {"name": "ga-test-vol "},
               {"name": "*"}, {"rid": "*"}, {"rid": ""},
               {"rid": RID[:-1] + "?"}, {"rid": "../" + RID}, {"rid": RID + "/x"},
               {"rid": "all"}, {"kind": "*"}, {"kind": ""}, {"kind": "Key"},
               {"kind": "Nope"}, {"kind": "Block*"}, {"kind": "BlockStorage/"}):
        w = World([vol("ga-test-vol")])
        rc, text = go(w, do_delete=True, **kw)
        ck(rc == 1 and not w.log, f"{kw}: rc={rc} requests={w.log} {text}")

    # a name PREFIX is syntactically a legal name; it dies on the exact-name comparison
    w = World([vol("ga-test-vol")])
    rc, text = go(w, name="ga-", do_delete=True)
    ck(rc == 1 and not w.deletes() and "NAME MISMATCH" in text, f"name prefix: {text}")

    # an id PREFIX (the likely real mistake: only 12 characters are known) passes the
    # character check but cannot survive the re-fetch: GETs only, no DELETE, exit 1
    w = World([vol("ga-test-vol")])
    rc, text = go(w, rid=RID[:12], do_delete=True)
    ck(rc == 1 and not w.deletes() and "answered HTTP 404" in text, f"id prefix: {text}")

    # vendor refuses the DELETE (400 transitional state): reported, exit 1
    w = World([vol("ga-test-vol")], delete_code=400)
    rc, text = go(w, do_delete=True)
    ck(rc == 1 and "NOT DELETED" in text, text)

    # DELETE accepted but the resource stays: NOT CONFIRMED, exit 1 (never "done")
    w = World([vol("ga-test-vol")], delete_code=202, gone_after_delete=False)
    rc, text = go(w, do_delete=True)
    ck(rc == 1 and "NOT CONFIRMED" in text and len(w.deletes()) == 1, text)

    # the credential never reaches stderr on a transport failure (the one place http()
    # prints), and a 3xx is returned as its code, not followed
    import contextlib
    class Boom:
        def open(self, req, timeout=None):
            raise ac.urllib.error.URLError(f"connect failed carrying {SECRET}")
    real, ac._OPENER = ac._OPENER, Boom()
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            code, _ = ac.http("GET", "/x", SECRET)
    finally:
        ac._OPENER = real
    ck(code == 0 and err.getvalue() and SECRET not in err.getvalue(),
       f"transport failure: code={code} stderr={err.getvalue()!r}")
    print("self-test OK: dry-run, single delete, held refusal, evidence/cost hold kinds, wrong-name plant, id typo, duplicate name, "
          "unreadable listing, wildcard/prefix/child refusals, vendor refusal, unconfirmed")
    return 0


def main(argv=None):
    ac._refuse_under_optimize('delete_one.py')
    ap = argparse.ArgumentParser(description="delete one resource by exact kind + id")
    ap.add_argument("--kind")
    ap.add_argument("--id")
    ap.add_argument("--name")
    ap.add_argument("--delete", action="store_true", help="actually delete (default: dry-run)")
    ap.add_argument("--override-cost-hold", metavar="NAME",
                    help="proceed on a `kind_of_hold: cost` resource; NAME must equal the "
                         "target's name. Never overrides an `evidence` hold.")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--self-test-mutate", choices=["name-guard", "held-guard", "evidence-override"],
                    help="disable one control; the self-test must then FAIL")
    a = ap.parse_args(argv)
    try:
        if a.self_test or a.self_test_mutate:
            try:
                return self_test(a.self_test_mutate)
            except ac.ControlFailure as e:
                print(f"SELF-TEST FAILED: {e}", file=sys.stderr)
                return 1
        missing = [f for f, v in (("--kind", a.kind), ("--id", a.id), ("--name", a.name))
                   if v is None]
        if missing:
            print(f"VOID: {', '.join(missing)} required (zero subjects is not a result)",
                  file=sys.stderr)
            return 2
        project = ac.os.environ.get("PROJECT") or ac.os.environ.get("ARUBA_PROJECT")
        if not project:
            raise ac.SweepVoid("set PROJECT (or ARUBA_PROJECT)")
        defs = ac.load_defs()
        tok = ac.get_token()
        return execute(a.kind, a.id, a.name, defs, project,
                       lambda p: ac.http("GET", p, tok),
                       lambda p: ac.http("DELETE", p, tok)[0], a.delete, sys.stdout, held=ac.load_held(),
                       override=a.override_cost_hold)
    except ac.SweepVoid as e:
        print(f"VOID: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
