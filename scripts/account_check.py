#!/usr/bin/env python3
"""Is anything billable that this repo can create still alive on the account? (#198)

    PROJECT=<id> KUBE_CONTEXT=<ctx> python3 -I scripts/account_check.py
    PROJECT=<id> ARUBA_TOKEN=<token> python3 -I scripts/account_check.py
    python3 -I scripts/account_check.py --self-test        # offline, no network, no cluster

READ-ONLY: every request this file sends is a GET.

WHAT IT ANSWERS. The subject is the set of kinds the chains declare `billable: true`
(tests/ga/chains/*.yaml), read from the chains themselves -- a hand-copied list is how
this sweep once omitted `Aruba.Schedule/backupPolicies`, and how a 20 GB volume and two
images sat billing for six weeks under a standing report that said "kaas 0, registries 0,
CONTROL vpcs 1": three kinds, reported as if it were the account.

The output ALWAYS prints two sets, COVERED and UNCHECKED, whose sizes add up to the
requested set. A kind this script could not enumerate is UNCHECKED -- never clean, never
silently absent. The last line is the VERDICT, and it can only say CLEAN when every
requested kind was enumerated and nothing was found.

HOW A KIND IS ENUMERATED.
  direct       the RestDefinition's findby path takes only {projectId}: one paged listing.
  via parents  the path needs a parent id ({kaasId}, {vpcId}, ...). The parent collection
               is derived from the path itself (everything before the last `/{param}/seg`),
               listed, and each parent's id is substituted. This is recursive (Grant is
               three levels down). CAVEAT, printed: a child of a parent that is no longer
               listed is invisible to this method. Anything that does not fit the shape
               (an unknown parent-id field, an unreadable parent) makes the kind UNCHECKED.
  Every listing is paged with an explicit limit/offset and judged against `total`; a page
  that cannot be proven complete is not an empty page, it is UNCHECKED.

WHAT COUNTS AS RESIDUE. An item named ga-* / tm-* is RESIDUE (fixture output). Any other
item in a billable collection is UNATTRIBUTED: it is listed and, by default, also fails
the run -- a stray whose name does not look like a fixture is exactly the case a name
filter hides. --allow-unattributed demotes it to a listing (exit 0 is then only possible
when nothing fixture-named remains AND every kind was enumerated).

HELD. A resource a chain declares in its top-level `held:` block (kind, exact name,
reason) is present on purpose -- e.g. BlockStorage ga-bpa-vol, live evidence under an open
Aruba support case. It is printed in its own HELD section with the reason and the file:line
of the declaration (found by scanning the chain text, not typed), and does not fail the
run. It exempts exactly one item: a second resource with the same name is residue. A held
entry that is not found is reported, never silently dropped. scripts/delete_one.py refuses
anything held.

--include-nonbillable additionally sweeps every other kind the RestDefinitions declare
(the previous behaviour of this script), through the same machinery.

EXIT STATUS
  0  every requested kind enumerated, nothing found
  1  residue or unattributed items found, or at least one kind UNCHECKED
  2  VOID: the instrument did not run (zero chains, zero RestDefinitions, a coverage
     gap between what was asked and what was reported, missing PROJECT/credential)
A zero population is never a clean result.

CREDENTIAL. ARUBA_TOKEN (environment) or the ESO-managed Secret read with an explicit
`kubectl --context $KUBE_CONTEXT` (no default context: a bare kubectl can hit a cluster
another session selected). The token is held in memory only: never printed, never in
argv, never in a file. Redirects are refused, so it cannot be forwarded to another host.
"""
import argparse
import base64
import glob
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

import yaml

# Anchored to this file, not the cwd: a relative glob run from another directory matches
# nothing, and used to print "no fixture-named resources remain" -- a false clean on
# billable residue from a sweep that never looked.
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CHAINS_DIR = REPO_ROOT / "tests" / "ga" / "chains"
RD_DIR = REPO_ROOT / "restdefinitions"

API = os.environ.get("ARUBA_API", "https://api.arubacloud.com")
NS = os.environ.get("NS", "default")
FIXTURE = re.compile(r"^(ga|tm)-")
PAGE_LIMIT = 100        # a REQUEST, not a belief about the vendor's page size
MAX_PAGES = 100


class SweepVoid(Exception):
    """The instrument did not run or its output cannot be trusted. Exit 2."""


class CoverageGap(SweepVoid):
    """A requested kind is in neither COVERED nor UNCHECKED."""


class Unenumerable(Exception):
    """This kind cannot be listed; the reason becomes its UNCHECKED line."""


class ControlFailure(Exception):
    """A self-test control did not hold. Raised, never asserted: python -O strips asserts."""


def check(cond, msg):
    if not cond:
        raise ControlFailure(msg)


# --------------------------------------------------------------------------- transport

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect. urllib forwards the Authorization header across origins;
    the Aruba API root is known to redirect cross-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def get_token():
    tok = os.environ.get("ARUBA_TOKEN", "").strip()
    if tok:
        return tok
    ctx = os.environ.get("KUBE_CONTEXT")
    if not ctx:
        raise SweepVoid("no credential: set ARUBA_TOKEN, or KUBE_CONTEXT (there is no "
                        "default context -- a bare kubectl can hit a cluster another "
                        "session selected)")
    r = subprocess.run(["kubectl", "--context", ctx, "get", "secret", "arubacloud-token",
                        "-n", NS, "-o", "jsonpath={.data.token}"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise SweepVoid("no token in the ESO-managed Secret via the given context")
    return base64.b64decode(r.stdout).decode()


def http(method, path, tok):
    """(status, parsed-json-or-None). status 0 = transport failure / undecodable body,
    never a verdict. 3xx is returned as its code (redirects are refused)."""
    sep = "&" if "?" in path else "?"
    req = urllib.request.Request(f"{API}{path}{sep}api-version=1.0", method=method,
                                 headers={"Authorization": f"Bearer {tok}"})
    try:
        with _OPENER.open(req, timeout=30) as resp:
            raw = resp.read()
            code = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, (json.loads(raw) if raw else None)
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"  transport error on {method} {path.rsplit('/', 1)[-1]}: "
              f"{type(e).__name__}", file=sys.stderr)
        return 0, None
    if not raw:
        return code, None
    try:
        return code, json.loads(raw)
    except ValueError:
        return 0, None


# --------------------------------------------------------------------------- subjects

def derive_billable(chains_dir=CHAINS_DIR, crosscheck=True):
    """Kinds any chain declares `billable: true`, read from the chains. Cross-checked by a
    second, textual count of the same flag: a parser that drops a resource (a chain with a
    different shape, a nesting it does not look at) changes one number and not the other."""
    files = sorted(glob.glob(str(pathlib.Path(chains_dir) / "*.yaml")))
    if not files:
        raise SweepVoid(f"{chains_dir}/*.yaml matched 0 chains -- there is no billable "
                        "set to sweep; a zero population is not a clean result")
    kinds, structured, textual = set(), 0, 0
    for f in files:
        text = pathlib.Path(f).read_text()
        doc = yaml.safe_load(text)
        res = doc.get("resources") if isinstance(doc, dict) else None
        if not isinstance(res, list):
            raise SweepVoid(f"{f}: no `resources` list -- cannot read its billable flags")
        for r in res:
            if isinstance(r, dict) and r.get("billable") is True:
                structured += 1
                kinds.add(r["kind"])
        textual += len(re.findall(r"^[ \t]*(?:-[ \t]+)?billable:[ \t]*true\b", text, re.M))
    if crosscheck and structured != textual:
        raise SweepVoid(f"billable flags disagree: {structured} read structurally vs "
                        f"{textual} counted in the chain text -- a resource was dropped "
                        "from the set")
    if not kinds:
        raise SweepVoid("no chain declares a billable resource -- not a clean result")
    return kinds


HOLD_KINDS = ("evidence", "cost")


def load_held(chains_dir=CHAINS_DIR):
    """Resources that exist on the account on purpose, declared by the chains' own top-level
    `held:` block (kind, name, kind_of_hold, reason). Returns [{kind, name, reason, file, line}], where
    file:line is where the entry is declared, found by scanning the text -- not typed in.
    A held entry must be an exact literal name: a pattern here would exempt a whole class."""
    held = []
    for f in sorted(glob.glob(str(pathlib.Path(chains_dir) / "*.yaml"))):
        text = pathlib.Path(f).read_text()
        doc = yaml.safe_load(text)
        entries = doc.get("held") if isinstance(doc, dict) else None
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise SweepVoid(f"{f}: `held` must be a list")
        lines = text.splitlines()
        start = next((i for i, l in enumerate(lines) if re.match(r"^held:\s*$", l)), None)
        for e in entries:
            ok = isinstance(e, dict) and all(isinstance(e.get(k), str) and e.get(k)
                                             for k in ("kind", "name", "reason"))
            if ok and e.get("kind_of_hold") not in HOLD_KINDS:
                raise SweepVoid(f"{f}: held entry {e['name']!r} needs `kind_of_hold`, one of "
                                f"{'/'.join(HOLD_KINDS)} (required, never defaulted: got "
                                f"{e.get('kind_of_hold')!r})")
            if not ok or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", e["name"]):
                raise SweepVoid(f"{f}: malformed held entry {e!r} (needs literal kind, "
                                "name and reason; no patterns)")
            pat = re.compile(r"^\s*(?:-\s+)?name:\s*['\"]?" + re.escape(e["name"])
                             + r"['\"]?\s*$")
            at = next((i + 1 for i in range(start or 0, len(lines)) if pat.match(lines[i])),
                      None)
            if start is None or at is None:
                raise SweepVoid(f"{f}: cannot locate held entry {e['name']!r} in the text")
            try:
                shown = str(pathlib.Path(f).resolve().relative_to(REPO_ROOT))
            except ValueError:
                shown = f
            held.append({"kind": e["kind"], "name": e["name"], "kind_of_hold": e["kind_of_hold"],
                         "reason": " ".join(e["reason"].split()), "file": shown, "line": at})
    return held


def load_defs(rd_dir=RD_DIR):
    """kind -> {findby, get, delete, rd}: verb paths from the RestDefinitions."""
    files = sorted(glob.glob(str(pathlib.Path(rd_dir) / "*" / "*.yaml")))
    if not files:
        raise SweepVoid(f"{rd_dir}/*/*.yaml matched 0 RestDefinitions -- nothing to sweep")
    defs = {}
    for f in files:
        res = yaml.safe_load(pathlib.Path(f).read_text())["spec"]["resource"]
        kind = res["kind"]
        if kind in defs:
            raise SweepVoid(f"two RestDefinitions declare kind {kind}")
        verbs = {v["action"]: v["path"] for v in res.get("verbsDescription", [])}
        defs[kind] = {"findby": verbs.get("findby"), "get": verbs.get("get"),
                      "delete": verbs.get("delete"), "rd": f}
    return defs


# ------------------------------------------------------------------------ enumeration

def _items(body):
    if isinstance(body, dict):
        for k in ("values", "items", "value"):
            if isinstance(body.get(k), list):
                return body[k]
        return None
    return body if isinstance(body, list) else None


def _item_key(i):
    if isinstance(i, dict):
        return (i.get("metadata") or {}).get("id") or i.get("id") or \
            json.dumps(i, sort_keys=True, default=str)
    return json.dumps(i, sort_keys=True, default=str)


def read_collection(fetch, path):
    """Every item of a paginated collection, or Unenumerable saying why not."""
    sep = "&" if "?" in path else "?"
    items, seen, offset = [], set(), 0
    for _ in range(MAX_PAGES):
        code, body = fetch(f"{path}{sep}limit={PAGE_LIMIT}&offset={offset}")
        if code != 200 or not isinstance(body, dict):
            raise Unenumerable(f"HTTP {code} reading {path.split('/providers/')[-1]}"
                               + (f" at offset {offset}" if offset else ""))
        page = _items(body)
        if page is None:
            raise Unenumerable("response has no recognised list envelope -- cannot tell "
                               "empty from unreadable")
        total = body.get("total")
        if total is not None and (isinstance(total, bool) or not isinstance(total, int)
                                  or total < 0):
            raise Unenumerable(f"declared total {total!r} is not a count")
        fresh = [i for i in page if _item_key(i) not in seen]
        items += fresh
        seen.update(_item_key(i) for i in fresh)
        if page and not fresh:
            raise Unenumerable("offset is not being honoured (page repeated items)")
        if total is not None and len(items) >= total:
            return items
        if not page:
            if total is not None:
                raise Unenumerable(f"declared total {total} but only {len(items)} "
                                   "item(s) are retrievable")
            return items          # empty page, no total: the end is proven
        offset += len(page)
    raise Unenumerable(f"still paging after {MAX_PAGES} pages")


def _field(item, param):
    """A parent's value for a path parameter: `...Id`/`id` -> its id, `...Name` -> its name."""
    md = item.get("metadata") if isinstance(item, dict) else None
    md = md if isinstance(md, dict) else {}
    low = param.lower()
    if low.endswith("id"):
        v = md.get("id") or item.get("id")
    elif low.endswith("name"):
        v = md.get("name") or item.get("name")
    else:
        raise Unenumerable(f"parent id field for {{{param}}} is not understood")
    if not isinstance(v, str) or not v:
        raise Unenumerable(f"a listed parent has no value for {{{param}}}")
    return v


def concrete_paths(path, fetch, trace, subs=None):
    """Fully bound collection URLs for a findby path, listing parents as needed.
    `trace` collects (parents-read) so a kind's cost is reportable; `subs` collects one
    entry per parent id actually substituted into a path (the code path that assumes the
    `...Id`/`...Name` field names). A parent read that returned nothing adds to `trace`
    and never to `subs`."""
    subs = [] if subs is None else subs
    params = [p for p in re.findall(r"\{(\w+)\}", path)]
    if not params:
        return [path]
    p = params[-1]
    tail = "{" + p + "}"
    idx = path.rfind(tail)
    rest = path[idx + len(tail):]
    if not re.fullmatch(r"/\w+", rest):
        raise Unenumerable(f"path shape not understood: ...{path[idx:]}")
    parent = path[:idx].rstrip("/")
    out = []
    for ppath in concrete_paths(parent, fetch, trace, subs):
        trace.append(ppath)
        for it in read_collection(fetch, ppath):
            out.append(f"{ppath}/{urllib.parse.quote(_field(it, p), safe='')}{rest}")
            subs.append(ppath)
    return out


def enumerate_kind(kind, defs, project, fetch):
    """Result dict: status COVERED|UNCHECKED, mode, items [(name,id,state)], reason."""
    d = defs.get(kind)
    if d is None:
        return {"status": "UNCHECKED", "reason": "no RestDefinition declares this kind"}
    if not d["findby"]:
        return {"status": "UNCHECKED", "reason": "no findby verb -- no collection to list"}
    path = d["findby"].replace("{projectId}", project)
    mode = "direct" if not re.findall(r"\{(\w+)\}", path) else "via parents"
    trace, subs, items = [], [], []
    try:
        for cpath in concrete_paths(path, fetch, trace, subs):
            for it in read_collection(fetch, cpath):
                md = it.get("metadata") if isinstance(it.get("metadata"), dict) else {}
                items.append({
                    "name": md.get("name") or it.get("name"),
                    "id": md.get("id") or it.get("id"),
                    "state": (it.get("status") or {}).get("state")
                    or (it.get("properties") or {}).get("state"),
                    "where": cpath.split("/providers/")[-1]})
    except Unenumerable as e:
        return {"status": "UNCHECKED", "mode": mode, "reason": str(e)}
    return {"status": "COVERED", "mode": mode, "items": items, "parents_read": len(trace),
            "parents_substituted": len(subs)}


def sweep(requested, defs, project, fetch, reconcile=True):
    """Result per requested kind. Reconciled: every requested kind must come back with a
    status, and nothing outside the request may appear."""
    results = {}
    for kind in sorted(requested):
        results[kind] = enumerate_kind(kind, defs, project, fetch)
    if reconcile:
        reconcile_coverage(requested, results)
    return results


def reconcile_coverage(requested, results):
    missing = sorted(set(requested) - set(results))
    extra = sorted(set(results) - set(requested))
    bad = sorted(k for k, r in results.items()
                 if not isinstance(r, dict) or r.get("status") not in ("COVERED", "UNCHECKED"))
    if missing or extra or bad:
        raise CoverageGap(f"requested {len(requested)} kind(s) but the sweep reports a "
                          f"different set: missing={missing} extra={extra} no-status={bad}")


# ----------------------------------------------------------------------------- report

def classify(results, held=()):
    """-> (residue, unattributed, covered, unchecked, held_found, held_absent).
    A held entry exempts an item only when EXACTLY ONE item of that kind has that name:
    a second same-named resource cannot be told apart, so none is exempted."""
    residue, unattributed, held_found = [], [], []
    covered = {k: r for k, r in results.items() if r["status"] == "COVERED"}
    unchecked = {k: r for k, r in results.items() if r["status"] == "UNCHECKED"}
    hmap = {(h["kind"], h["name"]): h for h in held}
    seen = set()
    for kind, r in covered.items():
        for it in r["items"]:
            h = hmap.get((kind, it["name"]))
            if h and sum(1 for j in r["items"] if j["name"] == it["name"]) == 1:
                held_found.append((kind, it, h))
                seen.add((kind, it["name"]))
            else:
                (residue if FIXTURE.match(it["name"] or "") else unattributed).append((kind, it))
    held_absent = [h for h in held if (h["kind"], h["name"]) not in seen]
    return residue, unattributed, covered, unchecked, held_found, held_absent


def _mark(kind, r, residue, unattributed, held_found):
    """The summary-table annotation. Derived from the classified lists, NOT from the raw
    items: a held item matches the fixture pattern and is still not residue. Residue wins
    over HELD, so a kind holding both a held and an unheld fixture item shows residue."""
    if any(k == kind for k, _ in residue):
        return "  <-- RESIDUE"
    if any(k == kind for k, _ in unattributed):
        return "  <-- UNATTRIBUTED"
    if any(k == kind for k, _, _ in held_found):
        return "  <-- HELD"
    return ""


def _mark_ignoring_held(kind, r, residue, unattributed, held_found):
    """PLANT (self-test only): the shipped defect -- tests raw items, ignores the held set."""
    if any(FIXTURE.match(i["name"] or "") for i in r["items"]):
        return "  <-- RESIDUE"
    return "  <-- UNATTRIBUTED" if r["items"] else ""


def method_exercised(via_kinds):
    """Which code path ran, NOT coverage: a kind enumerated through an empty parent list is
    COVERED and its zero is sound, but the parent-id substitution never ran for it."""
    n = len(via_kinds)
    ex = sorted(k for k, r in via_kinds.items() if r["parents_substituted"] > 0)
    un = sorted(k for k in via_kinds if k not in ex)
    lines = [f"METHOD EXERCISED: {len(ex)} of {n} via-parents kinds resolved at least one "
             "real parent id."]
    if un:
        lines += [f"  {len(un)} enumerated through an EMPTY parent list: sound (no parents -> no "
                  "children), but the",
                  "  parent-id substitution is UNEXERCISED for them, so the field-name "
                  "assumption is untested.",
                  f"  unexercised: {', '.join(un)}"]
    return lines


def report(requested, results, allow_unattributed, out, held=()):
    residue, unattributed, covered, unchecked, held_found, held_absent = classify(results, held)
    w = lambda s="": print(s, file=out)
    n = len(requested)
    w(f"REQUESTED: {n} kind(s)")
    w(f"COVERED   ({len(covered)} of {n}) -- enumerated:")
    for k in sorted(covered):
        r = covered[k]
        cnt = len(r["items"])
        mark = _mark(k, r, residue, unattributed, held_found)
        via = (f" ({r['parents_read']} parent collection(s) read, "
               f"{r['parents_substituted']} parent id(s) substituted)"
               if r["mode"] == "via parents" else "")
        w(f"  {k:18} {r['mode']:11} {cnt} item(s){via}{mark}")
    w(f"UNCHECKED ({len(unchecked)} of {n}) -- NOT enumerated; says NOTHING about these:")
    for k in sorted(unchecked):
        w(f"  {k:18} {unchecked[k]['reason']}")
    if not unchecked:
        w("  (none)")
    via_kinds = {k: r for k, r in covered.items() if r["mode"] == "via parents"}
    if via_kinds:
        for line in method_exercised(via_kinds):
            w(line)
        w("BOUND: `via parents` kinds are enumerated through LISTED parents only. A child "
          "whose parent is no longer listed is INVISIBLE to this method; a clean result for "
          "those kinds means \"no children under the parents that still exist\".")
    if residue:
        w("\nRESIDUE (fixture-named, still on the account):")
        for kind, it in residue:
            w(f"  {kind}/{it['name']}  id={it['id']}  state={it['state']}")
    if unattributed:
        w("\nUNATTRIBUTED (not fixture-named; present in a billable collection):")
        for kind, it in unattributed:
            w(f"  {kind}/{it['name']}  id={it['id']}  state={it['state']}")
    if held_found:
        w("\nHELD (exempt, NOT counted as residue -- present on purpose):")
        for kind, it, h in held_found:
            w(f"  {kind}/{it['name']}  id={it['id']}  state={it['state']}")
            enf = ("delete_one.py refuses, no override" if h["kind_of_hold"] == "evidence"
                   else "delete_one.py refuses unless --override-cost-hold names it")
            w(f"    hold: {h['kind_of_hold']} ({enf})")
            w(f"    why: {h['reason']}")
            w(f"    declared at {h['file']}:{h['line']}")
    for h in held_absent:
        w(f"\nheld entry NOT found on the account: {h['kind']}/{h['name']} "
          f"({h['file']}:{h['line']}) -- if it should still exist, it is gone, its kind "
          "was UNCHECKED, or its name is no longer unique")
    fail_unattr = bool(unattributed) and not allow_unattributed
    if residue or fail_unattr:
        v, rc = (f"RESIDUE FOUND: {len(residue)} fixture-named, {len(unattributed)} "
                 f"unattributed; {len(covered)} of {n} kinds enumerated"
                 + (f", {len(unchecked)} UNCHECKED" if unchecked else "")), 1
    elif unchecked:
        v, rc = (f"INCOMPLETE: {len(unchecked)} of {n} billable kinds UNCHECKED -- this is "
                 f"NOT a statement about the account (nothing found in the {len(covered)} "
                 "that were enumerated)"), 1
    else:
        v, rc = (f"CLEAN: all {n} of {n} billable kinds enumerated, 0 fixture-named items"
                 + (f" ({len(unattributed)} unattributed listed, allowed)" if unattributed else
                    ", 0 unattributed")
                 + (f"; {len(held_found)} HELD resource(s) listed above, exempt" if held_found
                    else "")), 0
    w(f"\nVERDICT: {v}")
    return rc


# ------------------------------------------------------------------------- self-test

class FakeApi:
    """Collections keyed by path. Honours limit/offset with a page cap and a `total`."""

    def __init__(self, world, cap=100, honour_offset=True, with_total=True):
        self.world, self.cap, self.honour, self.with_total = world, cap, honour_offset, with_total
        self.reads, self.methods = [], []

    def __call__(self, pathq, method="GET"):
        self.methods.append(method)
        path, _, q = pathq.partition("?")
        self.reads.append(path)
        qs = urllib.parse.parse_qs(q)
        if path not in self.world:
            return 404, None
        items = self.world[path]
        off = int(qs.get("offset", ["0"])[0]) if self.honour else 0
        lim = min(int(qs.get("limit", [str(self.cap)])[0]), self.cap)
        body = {"values": items[off:off + lim]}
        if self.with_total:
            body["total"] = len(items)
        return 200, body


PROJ = "p1"
PRV = f"/projects/{PROJ}/providers/"


def _item(name, id_, state="Active"):
    return {"metadata": {"name": name, "id": id_}, "status": {"state": state}}


def fixture_world(defs, billable):
    """An account that is empty except for one parent per fan-out level, derived from the
    kinds' own findby paths so the fixture cannot drift from the RestDefinitions. Parents
    are non-fixture-named on purpose: they are not billable kinds' residue."""
    world = {}

    def build(path):                      # -> concrete collection paths, creating parents
        params = re.findall(r"\{(\w+)\}", path)
        if not params:
            world.setdefault(path, [])
            return [path]
        p = params[-1]
        idx = path.rfind("{" + p + "}")
        rest = path[idx + len(p) + 2:]
        out = []
        for pp in build(path[:idx].rstrip("/")):
            if not world[pp]:
                pid = f"{p}-1"
                world[pp].append({"metadata": {"name": pid, "id": pid},
                                  "name": pid, "id": pid})
            for it in world[pp]:
                out.append(f"{pp}/{_field(it, p)}{rest}")
                world.setdefault(out[-1], [])
        return out

    for k in billable:
        if defs[k]["findby"]:
            build(defs[k]["findby"].replace("{projectId}", PROJ))
    return world


def _run(requested, defs, world, **kw):
    fa = FakeApi(world, **kw.pop("api", {}))
    res = sweep(requested, defs, PROJ, fa, **kw)
    return res, fa


def self_test(mutate=None):
    """Offline controls. `mutate` disables ONE control so a plant gets through: the
    self-test must then FAIL, which proves the control is what catches the plant."""
    billable = derive_billable()
    defs = load_defs()
    check(len(billable) >= 21, f"billable set is {len(billable)} kinds, expected 21+: "
          f"{sorted(billable)}")
    world = fixture_world(defs, billable)           # one parent per fan-out level
    empty = {k: [] for k in world}                  # the same collections, nothing in them
    deepest = [p for p in world if p.endswith("/grants")]
    check(deepest, "fixture lacks the three-level Grant collection: the fan-out path is "
                   "not traversed by this control")

    # 1a. a genuinely empty account: every kind COVERED, verdict CLEAN
    res, fa = _run(billable, defs, empty)
    residue, unattr, covered, unchecked, _hf, _ha = classify(res)
    check(set(covered) == billable and not unchecked and not residue and not unattr,
          f"empty fixture: covered={len(covered)} unchecked="
          f"{ {k: v['reason'] for k, v in unchecked.items()} } items={residue + unattr}")
    buf = io.StringIO()
    rc = report(billable, res, False, buf)
    check(rc == 0 and "VERDICT: CLEAN: all 21 of 21" in buf.getvalue(),
          f"clean fixture verdict wrong:\n{buf.getvalue()}")
    direct = sorted(k for k, r in covered.items() if r["mode"] == "direct")
    via = sorted(k for k, r in covered.items() if r["mode"] == "via parents")
    check(direct and via and len(direct) + len(via) == len(billable),
          f"direct/via split does not partition the set: {direct} {via}")

    # 1b. with a parent at every level: the fan-out runs to the leaves, GET only
    res, fa = _run(billable, defs, world)
    residue, unattr, covered, unchecked, _hf, _ha = classify(res)
    check(set(covered) == billable and not unchecked,
          f"parents fixture: unchecked={ {k: v['reason'] for k, v in unchecked.items()} }")
    check(all(m == "GET" for m in fa.methods), "sweep sent a non-GET request")
    check(any(p.endswith("/grants") for p in fa.reads),
          "Grant's collection was never read: three-level fan-out did not run")
    check(any(p.endswith("/vpcPeeringRoutes") for p in fa.reads),
          "VpcPeeringRoute's collection was never read")
    check({k for k, _ in unattr} == {"Backup", "Database", "Dbaas", "Kaas", "Kms",
                                     "VpnTunnel"}, f"unexpected items: {unattr}")

    # 2. residue at the top level AND at depth 3 is found, exit non-zero
    w2 = {k: list(v) for k, v in world.items()}
    bs = PRV + "Aruba.Storage/blockStorages"
    w2[bs] = [_item("ga-bpa-vol", "6adb13e47903aaaaaaaaaaaa", "NotUsed")]
    w2[deepest[0]] = [_item("ga-grant", "g1")]
    res, _ = _run(billable, defs, w2)
    residue, unattr, covered, unchecked, _hf, _ha = classify(res)
    names = sorted(i["name"] for _, i in residue)
    check(names == ["ga-bpa-vol", "ga-grant"], f"residue not found: {names}")
    buf = io.StringIO()
    check(report(billable, res, False, buf) == 1, "residue did not give exit 1")
    check("ga-bpa-vol  id=6adb13e47903aaaaaaaaaaaa  state=NotUsed" in buf.getvalue(),
          "residue line lacks the full id the delete tool needs")

    # 3. a non-fixture name is UNATTRIBUTED: fails by default, listed-but-passing if allowed
    w3 = {k: list(v) for k, v in empty.items()}
    w3[bs] = [_item("someone-elses", "x1")]
    res, _ = _run(billable, defs, w3)
    check(report(billable, res, False, io.StringIO()) == 1, "unattributed item passed")
    check(report(billable, res, True, io.StringIO()) == 0, "--allow-unattributed did not allow")

    # 4. an unenumerable kind is UNCHECKED, never clean: exit 1, named in the output
    w4 = {k: v for k, v in empty.items() if k != PRV + "Aruba.Storage/images"}  # 404 (from `empty`)
    res, _ = _run(billable, defs, w4)
    residue, unattr, covered, unchecked, _hf, _ha = classify(res)
    check(list(unchecked) == ["Image"] and "Image" not in covered, f"404 collection: {list(unchecked)}")
    buf = io.StringIO()
    check(report(billable, res, False, buf) == 1, "an UNCHECKED kind gave exit 0")
    check("UNCHECKED (1 of 21)" in buf.getvalue() and "INCOMPLETE" in buf.getvalue()
          and "NOT a statement about the account" in buf.getvalue(), buf.getvalue())
    d5 = dict(defs)
    d5["Image"] = dict(defs["Image"], findby="/projects/{projectId}/providers/X/{weird}/images")
    w_x = dict(empty)
    w_x[PRV + "X"] = [_item("p", "p1")]        # parent IS listable: only {weird} is the problem
    res, _ = _run(billable, d5, w_x)
    check(res["Image"]["status"] == "UNCHECKED" and "not understood" in res["Image"]["reason"],
          f"unresolvable parent id field was not UNCHECKED for that reason: {res['Image']}")
    d6 = dict(defs)
    del d6["Image"]
    res, _ = _run(billable, d6, empty)
    check(res["Image"]["status"] == "UNCHECKED", "kind without a RestDefinition was not UNCHECKED")

    # 5. paging: an item past the vendor's page cap is found; an ignored offset is UNCHECKED
    w5 = {k: list(v) for k, v in world.items()}
    w5[bs] = [_item(f"other-{i}", f"i{i}") for i in range(230)] + [_item("ga-late", "late")]
    res, _ = _run(billable, defs, w5, api={"cap": 100})
    check(any(i["name"] == "ga-late" for i in res["BlockStorage"]["items"]),
          "an item on page 3 was missed")
    res, _ = _run(billable, defs, w5, api={"cap": 100, "honour_offset": False})
    check(res["BlockStorage"]["status"] == "UNCHECKED", "ignored offset was read as complete")

    # 5b. HELD: declared in the chain, exempt, shown with reason and file:line, never swept
    held = load_held()
    hv = [h for h in held if (h["kind"], h["name"]) == ("BlockStorage", "ga-bpa-vol")]
    check(len(hv) == 1, f"the real chains do not declare ga-bpa-vol as held: {held}")
    src = (REPO_ROOT / hv[0]["file"]).read_text().splitlines()
    check("name: ga-bpa-vol" in src[hv[0]["line"] - 1] and hv[0]["reason"],
          f"held file:line does not point at the declaration: {hv[0]}")
    wh = {k: list(v) for k, v in empty.items()}
    wh[bs] = [_item("ga-bpa-vol", "6adb13e47903aaaaaaaaaaaa", "NotUsed")]
    res, _ = _run(billable, defs, wh)
    buf = io.StringIO()
    check(report(billable, res, False, buf) == 1, "without a held declaration the volume is residue")
    buf = io.StringIO()
    check(report(billable, res, False, buf, held) == 0, f"held volume failed the run:\n{buf.getvalue()}")
    t = buf.getvalue()
    check("HELD (exempt" in t and f"{hv[0]['file']}:{hv[0]['line']}" in t and "RESIDUE (" not in t
          and "support case" in t, f"held output lacks reason/file:line:\n{t}")
    # the exemption is exact: another fixture beside it is still residue
    wh[PRV + "Aruba.Storage/images"] = [_item("ga-unheld-image", "img1")]
    res, _ = _run(billable, defs, wh)
    check(report(billable, res, False, io.StringIO(), held) == 1, "held swallowed a different resource")
    # two same-named resources cannot be told apart: neither is exempt
    wh[PRV + "Aruba.Storage/images"] = []
    wh[bs].append(_item("ga-bpa-vol", "eeeeeeeeeeeeeeeeeeeeeeee"))
    res, _ = _run(billable, defs, wh)
    check(report(billable, res, False, io.StringIO(), held) == 1, "duplicate-named held was exempted")
    # held but absent from the account: said so, not silently dropped
    res, _ = _run(billable, defs, empty)
    buf = io.StringIO()
    report(billable, res, False, buf, held)
    check("held entry NOT found on the account: BlockStorage/ga-bpa-vol" in buf.getvalue(),
          "an absent held entry was not reported")
    # a pattern or malformed held entry voids the run
    import tempfile as _tf
    with _tf.TemporaryDirectory() as td:
        for bad in ("  - {kind: BlockStorage, name: 'ga-*', reason: x}",
                    "  - {kind: BlockStorage, name: ga-a}",
                    "  - {kind: BlockStorage, name: ga-a, reason: x}",           # no kind_of_hold
                    "  - {kind: BlockStorage, name: ga-a, reason: x, kind_of_hold: soft}"):
            pathlib.Path(td, "h.yaml").write_text("held:\n" + bad + "\nresources: []\n")
            try:
                load_held(td)
            except SweepVoid:
                continue
            check(False, f"held entry accepted: {bad}")

    # 5b2. a MULTI-item held block: every entry is parsed, located and reported (a loader
    # that stops after the first entry would pass 5b, which holds a single item per file)
    def multi_arm(loader):
        import tempfile as _tf2
        with _tf2.TemporaryDirectory() as td:
            pathlib.Path(td, "m.yaml").write_text(
                "name: m\nheld:\n- kind: Image\n  name: ga-m-one\n  kind_of_hold: cost\n  reason: first\n"
                "- kind: Image\n  name: ga-m-two\n  kind_of_hold: evidence\n  reason: second\nresources: []\n")
            mh = loader(td)
        check([h["name"] for h in mh] == ["ga-m-one", "ga-m-two"],
              f"multi-item held block did not yield both entries: {mh}")
        check([h["line"] for h in mh] == [4, 8], f"multi-item held file:line wrong: {mh}")
        wi = {k: list(v) for k, v in empty.items()}
        wi[PRV + "Aruba.Storage/images"] = [_item("ga-m-one", "i1"), _item("ga-m-two", "i2")]
        res, _ = _run(billable, defs, wi)
        buf = io.StringIO()
        check(report(billable, res, False, buf, mh) == 0,
              f"two held items failed the run:\n{buf.getvalue()}")
        t = buf.getvalue()
        check("Image/ga-m-one" in t and "Image/ga-m-two" in t and "why: first" in t
              and "why: second" in t, f"both held entries must be reported with reasons:\n{t}")

    def load_held_first_only(chains_dir):             # PLANT: handles only the first entry
        return [load_held(chains_dir)[0]]

    multi_arm(load_held_first_only if mutate == "held-multi" else load_held)
    try:
        multi_arm(load_held_first_only)
        caught = False
    except ControlFailure:
        caught = True
    check(caught, "PLANT NOT CAUGHT: a loader reading only the first held entry passed")
    # the real chains hold both fixture Images, each with a cost-hold reason
    rn = {h["name"]: h for h in held if h["kind"] == "Image"}
    check(set(rn) == {"ga-chain-image", "ga-image"}, f"real chains' held Images: {sorted(rn)}")
    check(all(h["kind_of_hold"] == "cost" for h in rn.values()),
          "the real Image holds are not declared kind_of_hold: cost")
    check(hv[0]["kind_of_hold"] == "evidence", "ga-bpa-vol is not declared kind_of_hold: evidence")
    check(all("COST HOLD" in h["reason"] and "billable" in h["reason"] for h in rn.values()),
          "an Image hold reason lost its cost-hold wording")

    # 5c. summary-table annotation: a kind whose only fixture-named item is HELD reads HELD
    def held_mark_arm():
        wm = {k: list(v) for k, v in empty.items()}
        wm[bs] = [_item("ga-bpa-vol", "6adb13e47903aaaaaaaaaaaa", "NotUsed")]
        rm, _ = _run(billable, defs, wm)
        b = io.StringIO()
        report(billable, rm, False, b, held)
        row = [ln for ln in b.getvalue().splitlines() if ln.startswith("  BlockStorage ")]
        check(len(row) == 1 and row[0].endswith("<-- HELD") and "RESIDUE" not in row[0],
              f"a held-only kind is not annotated HELD: {row}")
        wm[PRV + "Aruba.Storage/images"] = [_item("ga-unheld-image", "img1")]
        rm, _ = _run(billable, defs, wm)
        b = io.StringIO()
        report(billable, rm, False, b, held)
        row = [ln for ln in b.getvalue().splitlines() if ln.startswith("  Image ")]
        check(len(row) == 1 and row[0].endswith("<-- RESIDUE"), f"unheld fixture lost RESIDUE: {row}")
        wm[bs].append(_item("ga-extra", "x9"))        # held + unheld fixture in ONE kind
        rm, _ = _run(billable, defs, wm)
        b = io.StringIO()
        report(billable, rm, False, b, held)
        row = [ln for ln in b.getvalue().splitlines() if ln.startswith("  BlockStorage ")]
        check(len(row) == 1 and row[0].endswith("<-- RESIDUE"),
              f"held+unheld in one kind must show RESIDUE: {row}")

    _real_mark = _mark
    if mutate == "held-mark":
        globals()["_mark"] = _mark_ignoring_held
    try:
        held_mark_arm()
        globals()["_mark"] = _mark_ignoring_held
        try:
            held_mark_arm()
            caught = False
        except ControlFailure:
            caught = True
        check(caught, "PLANT NOT CAUGHT: an annotation that ignores the held set passed")
    finally:
        globals()["_mark"] = _real_mark

    # 5d. METHOD EXERCISED: empty parents -> unexercised (exit unaffected); a real parent
    # whose id is substituted -> exercised
    def method_arm(sweep_world):
        rs, _ = _run(billable, defs, sweep_world)
        vk = {k: r for k, r in rs.items() if r["mode"] == "via parents"}
        b = io.StringIO()
        rc_ = report(billable, rs, False, b)
        return rs, vk, b.getvalue(), rc_

    def method_checks():
        rs, vk, t, rc_ = method_arm(empty)
        nvia = len(vk)
        check(all(r["parents_substituted"] == 0 and r["parents_read"] >= 1 for r in vk.values()),
              f"empty parents: substitution counted or parent not read: "
              f"{ {k: (r['parents_read'], r['parents_substituted']) for k, r in vk.items()} }")
        check(f"METHOD EXERCISED: 0 of {nvia} via-parents kinds" in t
              and f"{nvia} enumerated through an EMPTY parent list" in t
              and "UNEXERCISED" in t, f"empty-parent report wrong:\n{t}")
        check(rc_ == 0 and "UNCHECKED (0 of" in t and "VERDICT: CLEAN" in t,
              f"an empty parent list changed the verdict/exit (rc={rc_}) or became UNCHECKED:\n{t}")
        vpcs = PRV + "Aruba.Network/vpcs"
        check(vpcs in world, "fixture has no Vpc parent collection")
        wv = {k: list(v) for k, v in empty.items()}
        wv[vpcs] = list(world[vpcs])
        rs, vk, t, rc_ = method_arm(wv)
        exer = sorted(k for k, r in vk.items() if r["parents_substituted"] > 0)
        check(exer == ["VpcPeeringRoute"] and vk["VpcPeeringRoute"]["parents_substituted"] == 1,
              f"one real Vpc parent: exercised set wrong: {exer}")
        check(f"METHOD EXERCISED: 1 of {nvia} via-parents kinds resolved" in t
              and f"{nvia - 1} enumerated through an EMPTY parent list" in t and rc_ == 0,
              f"partial-exercise report wrong (rc={rc_}):\n{t}")
        rs, vk, t, rc_ = method_arm(world)
        check(all(r["parents_substituted"] >= 1 for r in vk.values())
              and f"METHOD EXERCISED: {nvia} of {nvia}" in t and "EMPTY parent list" not in t,
              f"full-parent report wrong:\n{t}")

    _real_enum_m = enumerate_kind

    def enumerate_miscounting(kind, *a, **k):         # PLANT: counts reads as substitutions
        r = _real_enum_m(kind, *a, **k)
        if r.get("mode") == "via parents" and r["status"] == "COVERED":
            r = dict(r, parents_substituted=r["parents_read"])
        return r

    if mutate == "subs-count":
        globals()["enumerate_kind"] = enumerate_miscounting
    try:
        method_checks()
        globals()["enumerate_kind"] = enumerate_miscounting
        try:
            method_checks()
            caught = False
        except ControlFailure:
            caught = True
        check(caught, "PLANT NOT CAUGHT: counting parent reads as substitutions passed")
    finally:
        globals()["enumerate_kind"] = _real_enum_m

    # 6. PLANT: a kind silently dropped from enumeration must be caught
    def enumerate_dropping(kind, *a, **k):
        r = _real_enumerate(kind, *a, **k)
        return None if kind == "Kmip" else r

    _real_enumerate = enumerate_kind
    globals()["enumerate_kind"] = enumerate_dropping
    try:
        caught = False
        try:
            sweep(billable, defs, PROJ, FakeApi(world), reconcile=(mutate != "reconcile"))
        except CoverageGap:
            caught = True
        check(caught, "PLANT NOT CAUGHT: a kind was dropped from enumeration and the sweep "
                      "still returned")
    finally:
        globals()["enumerate_kind"] = _real_enumerate

    # 7. PLANT: a billable resource the parser cannot see (flag nested where only the
    # text count finds it) must void the run
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        pathlib.Path(td, "a.yaml").write_text(
            "resources:\n- kind: BlockStorage\n  name: ga-a\n  billable: true\n"
            "- kind: Image\n  name: ga-b\n  spec: {billable: true}\n  billable: true\n")
        pathlib.Path(td, "b.yaml").write_text(
            "resources:\n- kind: Kms\n  name: ga-c\n  billable: true\n")
        check(derive_billable(td) == {"BlockStorage", "Image", "Kms"}, "good chains misread")
        pathlib.Path(td, "c.yaml").write_text(
            "resources:\n- kind: Snapshot\n  name: ga-d\n  billable: true\nextra:\n"
            "  - kind: Backup\n    billable: true\n")
        voided = False
        try:
            derive_billable(td, crosscheck=(mutate != "crosscheck"))
        except SweepVoid:
            voided = True
        check(voided, "PLANT NOT CAUGHT: a dropped billable resource did not void the run")

    # 8. zero subjects must be VOID, never success
    with tempfile.TemporaryDirectory() as td:
        for fn, what in ((derive_billable, "chains"), (load_defs, "RestDefinitions")):
            try:
                fn(td)
            except SweepVoid:
                continue
            check(False, f"zero {what} did not void the run")
        pathlib.Path(td, "z.yaml").write_text("resources:\n- kind: Vpc\n  name: ga-z\n")
        try:
            derive_billable(td)
        except SweepVoid:
            pass
        else:
            check(False, "a chain set with no billable resource was accepted")
    try:
        run([], {}, PROJ, FakeApi({}), False, io.StringIO())
    except SweepVoid:
        pass
    else:
        check(False, "an empty request set did not void the run")

    # 9. redirects are refused (the Authorization header must not follow one)
    check(_NoRedirect().redirect_request(None, None, 302, "", {}, "http://evil/") is None,
          "a redirect would be followed with the Authorization header")
    print("self-test OK: split, residue at depth, held exemption, multi-item held, HELD annotation, method-exercised report, UNCHECKED, paging, drop plant, parser plant, "
          "zero-subject voids")
    return 0


# ------------------------------------------------------------------------------- main

def run(requested, defs, project, fetch, allow_unattributed, out, held=()):
    if not requested:
        raise SweepVoid("zero kinds requested -- an empty sweep is not a clean result")
    results = sweep(requested, defs, project, fetch)
    return report(requested, results, allow_unattributed, out, held)


def _refuse_under_optimize(prog="account_check.py"):
    """Controls here are explicit raises, but the guard stays: under `python -O` the
    run could still lose its `__debug__`-dependent callers, and a control that cannot
    be trusted to run must not report success. Exits 1 (2 means VOID in this file)."""
    if sys.flags.optimize or not __debug__:
        sys.exit(f"{prog}: refusing to run under python -O / PYTHONOPTIMIZE -- "
                 "asserts are stripped repo-wide and its controls would be silently skipped")


def main(argv=None):
    _refuse_under_optimize()
    ap = argparse.ArgumentParser(description="read-only sweep of billable residue")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--self-test-mutate", choices=["reconcile", "crosscheck", "held-mark", "held-multi", "subs-count"],
                    help="disable one control; the self-test must then FAIL")
    ap.add_argument("--allow-unattributed", action="store_true")
    ap.add_argument("--include-nonbillable", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.self_test or a.self_test_mutate:
            try:
                return self_test(a.self_test_mutate)
            except ControlFailure as e:
                print(f"SELF-TEST FAILED: {e}", file=sys.stderr)
                return 1
        project = os.environ.get("PROJECT") or os.environ.get("ARUBA_PROJECT")
        if not project:
            raise SweepVoid("set PROJECT (or ARUBA_PROJECT) to your Aruba project id -- "
                            "there is no default: this talks to a real, billable account")
        billable = derive_billable()
        requested = set(billable)
        defs = load_defs()
        if a.include_nonbillable:
            requested = requested | set(defs)
        print(f"billable set: {len(billable)} kind(s), derived from "
              f"{CHAINS_DIR.relative_to(REPO_ROOT)}/*.yaml\n")
        tok = get_token()
        return run(requested, defs, project, lambda p: http("GET", p, tok),
                   a.allow_unattributed, sys.stdout, load_held())
    except SweepVoid as e:
        print(f"VOID: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
