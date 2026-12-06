#!/usr/bin/env python3
"""Does the vendor SEND the shape its OAS DECLARES?  One raw GET per runnable kind (#197).

    python3 -I scripts/vendor_shape_probe.py --self-test      # offline, no network to Aruba
    python3 -I scripts/vendor_shape_probe.py --plan           # offline: what would be read
    KUBE_CONTEXT=<ctx> PROJECT=<id> python3 -I scripts/vendor_shape_probe.py     # LIVE

    python3 -I scripts/vendor_shape_probe.py --render FILE    # offline: replay a saved read
    KUBE_CONTEXT=<ctx> PROJECT=<id> python3 -I scripts/vendor_shape_probe.py --dump-bodies DIR

    --dump-bodies DIR  (live run only) also writes each read kind's RAW GET body to
      DIR/<kind>.<verb>.json (verb = findby: the collection; get: the one item the controller's
      Observe reads), the input `scripts/value_drift_compare.py --returned` wants. RAW means the
      bytes the vendor sent, parsed and re-serialised: this probe applies NO responseTransform
      anywhere (it never loads the get verb's transform), so a dumped body is upstream of it and
      shows what a transform still has to fix. READ-ONLY, like the rest of the probe: it only
      reports on resources that already exist. DIR must not exist or be empty; files are 0600.
      A body is NEVER written with a credential in it: the value of any key whose name looks
      like a secret (secret, password, token, credential, apikey, privatekey, bearer,
      authorization) is replaced by "<redacted>" and the key PATH (never the value) is listed on
      stdout, so value drift on that one key is not judged. It does not change the exit code of
      a normal run; it exits 2 (VOID) if it was asked to dump and dumped nothing.

    The live run writes the raw rows (counts, states, reasons, divergent key names; no
    values) to PROBE_OUT, default vendor_shape_probe_<UTC>.json in the cwd, BEFORE it renders
    anything, and prints the path. A rendering fault therefore never costs the read.

    env (live run only)
      KUBE_CONTEXT      required. kubectl context holding Secret default/arubacloud-token.
      PROJECT           required. Aruba project id; substituted into URLs, never printed.
      PROBE_DEADLINE_S  optional, default 900. Kinds not reached by then are reported as
                        "could not read: deadline", never as clean.
      PROBE_OUT         optional. Where the rows JSON goes.
      API_VERSION       optional. Overrides the api-version the document declares.

      exit 0  every attempted kind was read or had no resource, and at least one was read
      exit 1  at least one attempted kind failed (non-2xx, timeout, redirect, bad body):
              the result covers only the kinds that were read
      exit 2  THE RESULT MEANS NOTHING: a document, verb, schema or $ref would not resolve,
              a precondition (36 definitions, 23 attemptable, 13 excluded) did not hold, the
              token could not be read, or NO kind was read at all.

WHY THIS EXISTS. oasgen 1.8.2 decides coverage by what the vendor actually SENDS, not by
what the OAS declares. Aruba returns `nodecidr` where the document declares `nodeCidr`, and
a census of the DECLARATION (scripts/unmodelled_keys_census.py) cannot see that. This reads
one real body per kind and diffs its keys against the declared response schema.

WHAT IS COMPARED. Every key PATH at every depth, with array elements collapsed to `[]`
(`values[].metadata.id`). Both walkers go to saturation: there is no depth cap. The cap
exists only as a parameter so the sweep can PROVE saturation -- the count at cap = deepest
level + 1 must equal the uncapped count, and it is printed per kind. Declared side:
$ref resolved, allOf/oneOf/anyOf branches flattened and unioned (a resolver that does not
flatten allOf returns nothing for several schemas in these documents). Sent side: the union
of keys over every element of the page returned (up to 50), so an optional key present on
one element is seen.

THE THREE DIVERGENCES ARE KEPT APART, because they have different consequences:
  declared-but-absent   the document declares a key this response did not carry. ONE sample:
                        an optional key that is merely unpopulated here lands in this column.
                        `req` counts the ones the document marks required, which is the
                        stronger signal.
  sent-but-undeclared   the vendor sent a key the document does not declare. The CRD cannot
                        model it; under 1.8.2 this is the coverage question.
  case-only             a declared and a sent key equal ignoring case, different spelled
                        (nodeCidr / nodecidr). Reported ONCE at the key whose own spelling
                        differs; descendants that differ only because an ancestor does are
                        folded in as "implied". These pairs are REMOVED from the other two
                        columns, so the three never double-count.
Two further columns say what was NOT judged, so they are never read as agreement:
  unobs   declared keys under a sent array that was empty or a null (cannot be checked)
  open    sent keys under a declared free-form map (additionalProperties / untyped object).
          Their NAMES are customer data and are neither printed nor compared.

COULD NOT READ IS NEVER ZERO. A kind with no resource, a non-2xx, an empty body, a timeout,
a refused redirect or a body that is not JSON has NO divergence counts at all (None, printed
as "-"), contributes nothing to any total, and is listed by name with its reason in the final
line. 13 kinds' findby need a parent identifier ({dbaasId}, {vpcId}...): that is read from
the declaration and reported as a STRUCTURAL EXCLUSION naming the parameter, not attempted.

SAFETY, structurally rather than by convention
  * http_get() is the only function that touches the network and takes NO method parameter:
    the Request is built with method="GET" and no body.
  * build_url() refuses the API root, any bare host, a scheme in the path, or an unresolved
    `{param}`: https://api.arubacloud.com redirects CROSS-ORIGIN and would carry the
    Authorization header with it.
  * The opener REFUSES redirects. A 3xx is an error naming the Location (origin + path, no
    query); it is not followed. The self-test proves a second origin is never contacted.
  * The token comes from the cluster Secret exactly as scripts/status_field_census.py reads
    it, lives in one Authorization header, and is never printed, logged, written or put in a
    URL. Errors carry an HTTP code or an exception TYPE, never a body or a header.
  * Output is key NAMES and COUNTS. No value is ever printed.

READ-ONLY: GET only. Nothing is created, modified or billed.

WHAT ONE PASS CANNOT ANSWER (also in the PR): a kind with no resource in the account has
no shape to read; the 13 parent-keyed kinds are not reached; one sample cannot tell an
optional unpopulated key from one the vendor never sends; and a key the vendor sends only
in a state this account's resources are not in is invisible.
"""
import base64
import contextlib
import glob
import http.server
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import yaml
except ImportError:
    sys.exit("vendor_shape_probe: PyYAML is required (exit 2: the instrument cannot run)")

API = "https://api.arubacloud.com"
ROOT = pathlib.Path(__file__).resolve().parent.parent
EXPECTED_KINDS = 36          # restdefinitions/*/*.yaml; update with the repo if a kind is added
EXPECTED_ATTEMPT = 23        # parameterless findby (#197)
EXPECTED_EXCLUDED = 13       # findby needs a parent identifier
MAX_ITEMS = 50               # elements of one page that are walked
TIMEOUT_S = 30
RETRIES = (2, 5)             # seconds to wait before retry 1 and 2; GET is idempotent


class ShapeError(Exception):
    """A document, $ref or schema would not resolve. Never reported as zero divergence."""


# --------------------------------------------------------------------------- declared side
def resolve(doc, node):
    seen = set()
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if ref in seen:
            raise ShapeError("$ref cycle at %s" % ref)
        seen.add(ref)
        if not isinstance(ref, str) or not ref.startswith("#/"):
            raise ShapeError("non-local $ref %r" % (ref,))
        cur = doc
        for seg in ref[2:].split("/"):
            seg = seg.replace("~1", "/").replace("~0", "~")
            if not isinstance(cur, dict) or seg not in cur:
                raise ShapeError("unresolved $ref %s" % ref)
            cur = cur[seg]
        node = cur
    return node


def _wrap(old, new):
    return new if old is None else {"allOf": [old, new]}


def flatten_schema(doc, node, _seen=None):
    """One schema -> {props, required, items, types, additional}, with allOf/oneOf/anyOf
    branches (and $refs inside them) merged. props maps name -> raw sub-schema."""
    flat = {"props": {}, "required": set(), "items": None, "types": set(),
            "additional": False}
    seen = _seen if _seen is not None else set()
    if isinstance(node, dict) and "$ref" in node:
        if node["$ref"] in seen:
            return flat                      # a cycle through allOf: nothing more to add
        seen = seen | {node["$ref"]}
    node = resolve(doc, node)
    if not isinstance(node, dict):
        return flat
    t = node.get("type")
    flat["types"] |= set(t) if isinstance(t, list) else ({t} if t else set())
    for name, sub in (node.get("properties") or {}).items():
        flat["props"][name] = _wrap(flat["props"].get(name), sub)
    flat["required"] |= set(node.get("required") or [])
    if node.get("items") is not None:
        flat["items"] = _wrap(flat["items"], node["items"])
    if node.get("additionalProperties") not in (None, False):
        flat["additional"] = True
    for key in ("allOf", "oneOf", "anyOf"):
        for br in node.get(key) or []:
            sub = flatten_schema(doc, br, seen)
            for name, s in sub["props"].items():
                flat["props"][name] = _wrap(flat["props"].get(name), s)
            if key == "allOf":                # oneOf/anyOf `required` is not guaranteed
                flat["required"] |= sub["required"]
            if sub["items"] is not None:
                flat["items"] = _wrap(flat["items"], sub["items"])
            flat["types"] |= sub["types"]
            flat["additional"] = flat["additional"] or sub["additional"]
    return flat


def join(prefix, name):
    return "%s.%s" % (prefix, name) if prefix else name


def declared_paths(doc, schema, cap=None):
    """-> ({path: {depth, required}}, open_paths). No depth limit unless `cap` is given
    (the cap exists only so the sweep can show the count stops growing)."""
    out, opens = {}, set()

    def descend(node, path, depth, stack):
        ref = node.get("$ref") if isinstance(node, dict) else None
        if ref and ref in stack:
            opens.add(path)                   # recursive type: stop, and say so
            return
        stack = stack | {ref} if ref else stack
        f = flatten_schema(doc, node)
        if "array" in f["types"] or (f["items"] is not None and not f["props"]):
            if f["items"] is None:
                opens.add(path + "[]")
            else:
                descend(f["items"], path + "[]", depth, stack)
        elif f["props"]:
            for name, sub in f["props"].items():
                if cap is not None and depth + 1 > cap:
                    continue
                p = join(path, name)
                out[p] = {"depth": depth + 1, "required": name in f["required"]}
                descend(sub, p, depth + 1, stack)
            if f["additional"]:
                opens.add(path)
        elif (not f["types"]) or "object" in f["types"] or f["additional"]:
            opens.add(path)                   # free-form object or untyped node

    descend(schema, "", 0, frozenset())
    return out, opens


# ----------------------------------------------------------------------------- sent side
def sent_paths(body, cap=None):
    """-> ({path: depth}, hollow). Union over every array element. `hollow` = paths whose
    value was only ever null or an empty list: their declared children cannot be judged."""
    out, state = {}, {}

    def mark(path, hollow):
        state[path] = state.get(path, True) and hollow

    def visit(v, path, depth):
        if isinstance(v, dict):
            for k, sub in v.items():
                p = join(path, k)
                if cap is not None and depth + 1 > cap:
                    continue
                out[p] = depth + 1
                visit(sub, p, depth + 1)
        elif isinstance(v, list):
            if not v:
                mark(path, True)
            else:
                mark(path, False)
                for el in v[:MAX_ITEMS]:
                    visit(el, path + "[]", depth)
        elif v is None:
            mark(path, True)
        else:
            mark(path, False)

    visit(body, "", 0)
    return out, {p for p, h in state.items() if h and p}


# ------------------------------------------------------------------------------- the diff
def _parent(path):
    return path.rsplit(".", 1)[0] if "." in path else ""


def _last(path):
    return path.rsplit(".", 1)[-1]


def pair_case(unmatched_declared, unmatched_sent):
    """-> (counted, implied): pairs equal ignoring case. `counted` pairs differ in their OWN
    last segment; `implied` differ only because an ancestor does. Ambiguous (two on a side)
    folds are not paired."""
    by_d, by_s = {}, {}
    for p in unmatched_declared:
        by_d.setdefault(p.lower(), []).append(p)
    for p in unmatched_sent:
        by_s.setdefault(p.lower(), []).append(p)
    counted, implied = [], []
    for low in sorted(set(by_d) & set(by_s)):
        if len(by_d[low]) == 1 and len(by_s[low]) == 1:
            d, s = by_d[low][0], by_s[low][0]
            if d == s:
                continue
            (counted if _last(d) != _last(s) else implied).append((d, s))
    return counted, implied


def _under(path, base):
    return path.startswith(base + ".") or path.startswith(base + "[]")


def compare_shapes(declared, opens, sent, hollow):
    """The whole diff. Returns lists, so a caller prints names and counts and never values."""
    dset, sset = set(declared), set(sent)
    matched = dset & sset
    d_un, s_un = dset - sset, sset - dset
    unobs = {q for q in d_un if any(_under(q, h) for h in hollow)}
    d_un -= unobs
    open_cov = {p for p in s_un if any(o == "" or _under(p, o) for o in opens)}
    s_un -= open_cov
    counted, implied = pair_case(d_un, s_un)
    folded_d = {d for d, _ in counted + implied}
    folded_s = {s for _, s in counted + implied}
    absent = sorted(d_un - folded_d)
    undeclared = sorted(s_un - folded_s)
    return {
        "matched": len(matched), "absent": absent,
        "absent_required": [q for q in absent if declared[q]["required"]],
        "undeclared": undeclared, "case": sorted(counted), "case_implied": len(implied),
        "unobservable": len(unobs), "open": len(open_cov),
        "compared": len(matched) + len(absent) + len(undeclared) + len(counted) + len(implied),
    }


def depth_sweep(doc, schema, body):
    """Counts of declared and sent paths at cap = 1..deepest+1, and whether they saturate:
    the count one level past the deepest must equal the uncapped count."""
    full_d, _ = declared_paths(doc, schema)
    full_s, _ = sent_paths(body)
    top = max([v["depth"] for v in full_d.values()] + list(full_s.values()) + [0])
    rows = []
    for cap in range(1, top + 2):
        rows.append((cap, len(declared_paths(doc, schema, cap)[0]),
                     len(sent_paths(body, cap)[0])))
    last = rows[-1]
    prev = rows[-2] if len(rows) > 1 else last
    ok = (last[1], last[2]) == (len(full_d), len(full_s)) == (prev[1], prev[2])
    mono = all(a[1] <= b[1] and a[2] <= b[2] for a, b in zip(rows, rows[1:]))
    return {"rows": rows, "top": top, "saturated": bool(ok and mono)}


# ------------------------------------------------------------- reading a response (state)
def classify_response(fetched, findby):
    """-> (state, reason, body). state is "read" or "unread"; an unread response carries NO
    counts. This is the function that keeps "could not read" apart from "no divergence"."""
    if fetched.get("err"):
        return "unread", fetched["err"], None
    st = fetched.get("status")
    if st is not None and 300 <= st < 400:
        return "unread", "HTTP %d redirect refused, Location %s" % (
            st, fetched.get("location") or "(none)"), None
    if st is None or not 200 <= st < 300:
        return "unread", "HTTP %s (non-2xx)" % st, None
    raw = fetched.get("raw") or b""
    if not raw.strip():
        return "unread", "HTTP %d with an empty body" % st, None
    try:
        body = json.loads(raw)
    except ValueError:
        return "unread", "HTTP %d body is not JSON (%d bytes)" % (st, len(raw)), None
    if not isinstance(body, (dict, list)):
        return "unread", "HTTP %d JSON is neither object nor array" % st, None
    if not body:
        return "unread", "HTTP %d empty %s" % (st, "object" if isinstance(body, dict)
                                                else "array"), None
    if findby and isinstance(body, dict) and isinstance(body.get("values"), list) \
            and not body["values"]:
        return "unread", "no resource: the collection is empty", None
    return "read", "", body


def diff_response(doc, schema, fetched, findby):
    """-> row dict. counts is None unless the body was actually read."""
    state, reason, body = classify_response(fetched, findby)
    row = {"status": fetched.get("status"), "state": state, "reason": reason, "counts": None,
           "sweep": None, "secondary": None}
    if state != "read":
        return row
    if findby and isinstance(body, dict) and isinstance(body.get("values"), list):
        body = dict(body, values=body["values"][:MAX_ITEMS])
    decl, opens = declared_paths(doc, schema)
    sent, hollow = sent_paths(body)
    row["counts"] = compare_shapes(decl, opens, sent, hollow)
    row["sweep"] = depth_sweep(doc, schema, body)
    # A findby whose DECLARED response is a single object while the vendor sent a collection
    # envelope (KeyPair): the primary diff is then dominated by the envelope. Also compare the
    # items against the declared root so the item-level shape is not lost.
    if findby and isinstance(body, dict) and isinstance(body.get("values"), list) \
            and "values" not in {p.split(".")[0].split("[")[0] for p in decl}:
        items = [e for e in body["values"] if isinstance(e, dict)]
        if items:
            s2, h2 = sent_paths(items)
            row["secondary"] = compare_shapes(decl, opens, s2, h2)
            row["secondary_note"] = ("declared findby response is a single object but the "
                                     "vendor sent a collection envelope")
    return row


def summarize(rows):
    """Totals over READ rows only. With none read the totals are None, never 0."""
    read = [r for r in rows if r["state"] == "read"]
    if not read:
        return {"read": 0, "unread": len(rows), "absent": None, "absent_required": None,
                "undeclared": None, "case": None}
    return {"read": len(read), "unread": len(rows) - len(read),
            "absent": sum(len(r["counts"]["absent"]) for r in read),
            "absent_required": sum(len(r["counts"]["absent_required"]) for r in read),
            "undeclared": sum(len(r["counts"]["undeclared"]) for r in read),
            "case": sum(len(r["counts"]["case"]) for r in read)}


def reason_class(reason):
    for needle, label in (("no resource", "no resource"), ("redirect", "redirect refused"),
                          ("timeout", "timeout"), ("empty", "empty body"),
                          ("not JSON", "not JSON"), ("non-2xx", "non-2xx"),
                          ("deadline", "deadline"), ("network", "network error")):
        if needle in reason:
            return label
    return "other"


# --------------------------------------------------------------------------- the network
class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow. Returning None makes urllib surface the 3xx as an HTTPError, so the
    Authorization header goes to exactly one origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_RefuseRedirect)
_PATH_OK = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9._~/%-]*$")


def build_url(base, path, api_version):
    """A full, specific URL or ValueError. The bare root and any host-only form cannot be
    produced: the path must start with a literal segment, and `{param}` must be resolved."""
    if "{" in path or "}" in path:
        raise ValueError("unresolved parameter in path %r" % path)
    if "://" in path or not _PATH_OK.match(path):
        raise ValueError("refusing path %r: not a full specific API path" % path)
    if not re.match(r"^[0-9]+(\.[0-9]+)*$", api_version or ""):
        raise ValueError("refusing api-version %r" % (api_version,))
    return "%s%s?api-version=%s" % (base.rstrip("/"), path, api_version)


def _origin_and_path(url):
    u = urllib.parse.urlsplit(url or "")
    return "%s://%s%s" % (u.scheme, u.netloc, u.path) if u.scheme else "(unparseable)"


def http_get(base, path, api_version, token, timeout=TIMEOUT_S, retries=None):
    """The ONLY network function, and it takes no method: GET, no body. Returns
    {status, raw, err, location}; never raises, never returns a header or the token."""
    url = build_url(base, path, api_version)
    retries = RETRIES if retries is None else retries
    attempt = 0
    while True:
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token},
                                     method="GET")
        out = {"status": None, "raw": b"", "err": None, "location": None}
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                out["status"], out["raw"] = r.status, r.read()
        except urllib.error.HTTPError as e:
            out["status"] = e.code
            if 300 <= e.code < 400:
                out["location"] = _origin_and_path(e.headers.get("Location"))
        except Exception as e:                # type name only: no message, no headers
            kind = type(e).__name__
            out["err"] = "timeout (%s)" % kind if "timeout" in kind.lower() or \
                "timed out" in str(e).lower() else "network error (%s)" % kind
        retriable = out["err"] is not None or out["status"] in (429, 500, 502, 503, 504)
        if not retriable or attempt >= len(retries):
            return out
        time.sleep(retries[attempt])
        attempt += 1


def read_token(ctx):
    """Same idiom as scripts/status_field_census.py. The value is returned, never shown."""
    p = subprocess.run(["kubectl", "--context", ctx, "get", "secret", "arubacloud-token",
                        "-n", "default", "-o", "jsonpath={.data.token}"],
                       capture_output=True, text=True)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError("kubectl returned %d / empty token" % p.returncode)
    return base64.b64decode(p.stdout).decode().strip()


# ----------------------------------------------------------------------------------- plan
def load_configmaps(root):
    out = {}
    for f in sorted(glob.glob(str(root / "configmaps" / "*.yaml"))):
        cm = yaml.safe_load(open(f, encoding="utf-8"))
        if cm and (cm.get("metadata") or {}).get("name"):
            out[cm["metadata"]["name"]] = cm.get("data") or {}
    return out


def _doc(oas_path, cms, label, problems):
    parts = (oas_path or "").split("/")
    if not (oas_path or "").startswith("configmap://") or len(parts) != 5:
        problems.append("%s: cannot parse oasPath %r" % (label, oas_path))
        return None
    name, key = parts[3], parts[4]
    if name not in cms or key not in cms[name]:
        problems.append("%s: ConfigMap %s / key %s not found" % (label, name, key))
        return None
    try:
        return json.loads(cms[name][key])
    except ValueError as e:
        problems.append("%s: document %s/%s will not parse: %s" % (label, name, key, e))
        return None


def _response_schema(doc, op, label, problems):
    resps = (op or {}).get("responses") or {}
    for code in sorted(resps):
        if str(code).startswith("2"):
            r = resolve(doc, resps[code])
            content = (r or {}).get("content") or {}
            for ct in ("application/json", "text/json", "text/plain"):
                if ct in content and "schema" in content[ct]:
                    return content[ct]["schema"]
            for v in content.values():
                if "schema" in v:
                    return v["schema"]
    problems.append("%s: no 2xx response schema" % label)
    return None


def _api_version(doc, op, pathitem):
    for p in list(op.get("parameters") or []) + list(pathitem.get("parameters") or []):
        p = resolve(doc, p)
        if p.get("name") == "api-version":
            return str((p.get("schema") or {}).get("default") or "")
    return ""


def _verb_ctx(res, spec, action, cms, label, problems):
    verbs = {v.get("action"): v for v in (res.get("verbsDescription") or [])
             if isinstance(v, dict)}
    v = verbs.get(action)
    if v is None:
        problems.append("%s: no %s verb" % (label, action))
        return None
    if str(v.get("method", "")).upper() != "GET":
        problems.append("%s: the %s verb is %s, not GET -- this probe is GET-only"
                        % (label, action, v.get("method")))
        return None
    doc = _doc(v.get("oasPath") or spec.get("oasPath"), cms, label, problems)
    if doc is None:
        return None
    pathitem = (doc.get("paths") or {}).get(v.get("path"))
    op = (pathitem or {}).get("get")
    if not op:
        problems.append("%s: GET %s is not in its document" % (label, v.get("path")))
        return None
    try:
        schema = _response_schema(doc, op, label, problems)
        if schema is None:
            return None
        declared, opens = declared_paths(doc, schema)
    except ShapeError as e:
        problems.append("%s: %s verb: %s" % (label, action, e))
        return None
    if not declared:
        problems.append("%s: the %s response schema flattened to ZERO keys -- the resolver "
                        "failed, the schema is not empty" % (label, action))
        return None
    return {"verb": v, "doc": doc, "schema": schema, "declared": declared, "opens": opens,
            "api_version": _api_version(doc, op, pathitem)}


def needs_parent(template):
    """Path parameters other than {projectId}: what a parameterless probe cannot supply."""
    return [p for p in re.findall(r"\{([^}]+)\}", template) if p != "projectId"]


def build_plan(root=ROOT):
    """-> (plan, problems). plan = list of per-kind dicts. Any problem means exit 2."""
    problems = []
    files = sorted(glob.glob(str(root / "restdefinitions" / "*" / "*.yaml")))
    if len(files) != EXPECTED_KINDS:
        problems.append("restdefinitions/*/*.yaml matched %d files, expected %d. A census of "
                        "the wrong population is not a result." % (len(files), EXPECTED_KINDS))
    cms = load_configmaps(root)
    if not cms:
        problems.append("configmaps/*.yaml yielded no ConfigMaps")
    plan = []
    for f in files:
        d = yaml.safe_load(open(f, encoding="utf-8")) or {}
        if d.get("kind") != "RestDefinition":
            continue
        spec = d.get("spec") or {}
        res = spec.get("resource") or {}
        kind = res.get("kind") or f
        fb = _verb_ctx(res, spec, "findby", cms, kind, problems)
        if fb is None:
            continue
        template = fb["verb"]["path"]
        params = needs_parent(template)
        entry = {"kind": kind, "findby": fb, "template": template, "params": params,
                 "excluded": bool(params), "get": None, "get_note": ""}
        if not params:
            gb = _verb_ctx(res, spec, "get", cms, kind, problems)
            entry["get"] = gb
            if gb is not None:
                gp = needs_parent(gb["verb"]["path"])
                maps = gb["verb"].get("requestFieldMapping") or []
                src = {m.get("inPath"): m.get("inCustomResource") for m in maps}
                if len(gp) == 1 and str(src.get(gp[0], "")).startswith("status."):
                    entry["get_param"] = gp[0]
                    entry["get_id_path"] = src[gp[0]][len("status."):]
                else:
                    entry["get_note"] = ("get not attempted: cannot bind %s to an item field"
                                         % (gp,))
        plan.append(entry)
    n_ex = sum(1 for e in plan if e["excluded"])
    n_at = len(plan) - n_ex
    if len(plan) == EXPECTED_KINDS and (n_at, n_ex) != (EXPECTED_ATTEMPT, EXPECTED_EXCLUDED):
        problems.append("%d attemptable / %d excluded, expected %d / %d: the parameterless-"
                        "findby premise of #197 changed" % (n_at, n_ex, EXPECTED_ATTEMPT,
                                                            EXPECTED_EXCLUDED))
    for e in plan:
        if not e["excluded"]:
            deep = [p for p, i in e["findby"]["declared"].items() if i["depth"] >= 2]
            if not deep:
                problems.append("%s: declared findby shape has no key deeper than the "
                                "envelope -- the flattener returned a shell" % e["kind"])
    return plan, problems


def sweep_declared(e):
    """Declared-side saturation, offline, per kind."""
    f = e["findby"]
    full, _ = declared_paths(f["doc"], f["schema"])
    top = max(v["depth"] for v in full.values())
    counts = [len(declared_paths(f["doc"], f["schema"], c)[0]) for c in range(1, top + 2)]
    return top, counts, counts[-1] == counts[-2] == len(full)


def print_plan(plan):
    print("=== vendor_shape_probe plan (offline, from the vendored documents)")
    print("    %-22s %-9s %5s %5s  %s" % ("kind", "plan", "keys", "depth", "declared-key count by depth cap"))
    bad = 0
    for e in plan:
        top, counts, ok = sweep_declared(e)
        bad += not ok
        what = "EXCLUDED" if e["excluded"] else "attempt"
        print("    %-22s %-9s %5d %5d  %s%s" % (
            e["kind"], what, counts[-1], top, " ".join(map(str, counts)),
            "" if ok else "   NOT SATURATED"))
    ex = [e for e in plan if e["excluded"]]
    print()
    print("    attempt  %d   (parameterless findby)" % (len(plan) - len(ex)))
    print("    EXCLUDED %d   (findby needs a parent identifier -- structural, not attempted):"
          % len(ex))
    for e in ex:
        print("        %-20s needs {%s}" % (e["kind"], "}, {".join(e["params"])))
    nog = [e for e in plan if not e["excluded"] and not e.get("get_param")]
    if nog:
        print("    get-by-id not attempted for: %s" % ", ".join(e["kind"] for e in nog))
    return bad


# ------------------------------------------------------------------------------ live run
def _dig(item, dotted):
    cur = item
    for seg in dotted.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur[seg]
    return cur if isinstance(cur, (str, int)) and not isinstance(cur, bool) else None


CRED_KEY = re.compile(r"secret|passw|token|credential|api[-_]?key|private[-_]?key|bearer|"
                      r"authorization", re.I)
REDACTED = "<redacted>"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9]+$")


def redact(node, path=""):
    """-> (copy of node, [paths]). A string/number value under a credential-looking key is
    replaced; containers are walked, so `secretRef: {name: x}` keeps its structure."""
    hits = []
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            p = "%s.%s" % (path, k) if path else str(k)
            if CRED_KEY.search(str(k)) and isinstance(v, (str, int, float)) \
                    and not isinstance(v, bool) and v != "":
                out[k] = REDACTED
                hits.append(p)
            else:
                out[k], h = redact(v, p)
                hits += h
        return out, hits
    if isinstance(node, list):
        out = []
        for v in node:
            c, h = redact(v, path + "[]")
            out.append(c)
            hits += h
        return out, sorted(set(hits))
    return node, hits


class BodyDumper:
    """Writes raw GET bodies to DIR/<kind>.<verb>.json. Holds the token only to prove it did
    not reach a file."""

    def __init__(self, directory, token):
        self.dir = pathlib.Path(directory)
        self.token = token
        self.written = []          # filenames
        self.redacted = {}         # filename -> key paths
        self.refused = []          # kind.verb whose body held the bearer token: not written

    def prepare(self):
        if self.dir.exists() and (not self.dir.is_dir() or any(self.dir.iterdir())):
            raise ShapeError("--dump-bodies: %s exists and is not an empty directory"
                             % self.dir.name)
        self.dir.mkdir(mode=0o700, exist_ok=True)

    def __call__(self, kind, verb, body):
        if not _SAFE_NAME.match(kind) or verb not in ("findby", "get"):
            raise ShapeError("refusing to build a dump filename from kind/verb")
        clean, hits = redact(body)
        text = json.dumps(clean, indent=2, ensure_ascii=False) + "\n"
        if self.token and self.token in text:
            self.refused.append("%s.%s" % (kind, verb))     # one bad body must not cost the run
            return
        name = "%s.%s.json" % (kind, verb)
        fd = os.open(self.dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        self.written.append(name)
        if hits:
            self.redacted[name] = hits


def probe(plan, base, project, token, version_override, deadline, dump=None):
    rows = []
    for e in plan:
        if e["excluded"]:
            rows.append({"kind": e["kind"], "verb": "findby", "excluded": True,
                         "reason": "structural: needs parent id {%s}" % "}, {".join(e["params"]),
                         "state": "unread", "counts": None, "status": None})
            continue
        f = e["findby"]
        ver = version_override or f["api_version"]
        path = e["template"].replace("{projectId}", project)
        if time.time() > deadline:
            fetched = {"status": None, "raw": b"", "err": "deadline reached before this kind",
                       "location": None}
        else:
            fetched = http_get(base, path, ver, token)
        row = diff_response(f["doc"], f["schema"], fetched, True)
        row.update(kind=e["kind"], verb="findby", excluded=False)
        rows.append(row)
        if dump and row["state"] == "read":      # the body as received: no transform exists here
            dump(e["kind"], "findby", classify_response(fetched, True)[2])
        # the GET verb the controller's Observe actually calls, for the first item seen
        gb = e["get"]
        grow = {"kind": e["kind"], "verb": "get", "excluded": False, "state": "unread",
                "counts": None, "status": None, "sweep": None, "secondary": None}
        if row["state"] != "read":
            grow["reason"] = "not attempted: findby was not read"
        elif gb is None or not e.get("get_param"):
            grow["reason"] = e["get_note"] or "not attempted: no get verb"
        else:
            _, _, body = classify_response(fetched, True)
            items = body.get("values") if isinstance(body, dict) else None
            ident = _dig(items[0], e["get_id_path"]) if items and isinstance(items[0], dict) \
                else None
            if ident is None:
                grow["reason"] = "not attempted: item carries no %s" % e["get_id_path"]
            elif time.time() > deadline:
                grow["reason"] = "deadline reached before this kind"
            else:
                gpath = gb["verb"]["path"].replace("{projectId}", project).replace(
                    "{%s}" % e["get_param"], urllib.parse.quote(str(ident), safe=""))
                g = http_get(base, gpath, version_override or gb["api_version"], token)
                grow = diff_response(gb["doc"], gb["schema"], g, False)
                grow.update(kind=e["kind"], verb="get", excluded=False)
                if dump and grow["state"] == "read":
                    dump(e["kind"], "get", classify_response(g, False)[2])
        rows.append(grow)
    return rows


ROWS_SCHEMA = "vendor_shape_probe.rows/1"


def dump_rows(rows, path):
    """Persist the raw rows BEFORE anything renders them. Counts, states, reasons, statuses
    and the divergent key NAMES the table already prints -- never a response value, never a
    free-form map's key names (those are counted as `open` and discarded upstream), never the
    token. A renderer fault then costs nothing: `--render FILE` replays it."""
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"schema": ROWS_SCHEMA, "rows": rows}, fh, indent=1, sort_keys=True,
                  default=lambda o: sorted(o) if isinstance(o, set) else str(o))
    return path


def load_rows(path):
    doc = json.load(open(path, encoding="utf-8"))
    if doc.get("schema") != ROWS_SCHEMA or not isinstance(doc.get("rows"), list):
        raise ValueError("not a %s file" % ROWS_SCHEMA)
    for r in doc["rows"]:                       # JSON turns the sweep tuples into lists
        if r.get("sweep"):
            r["sweep"]["rows"] = [tuple(x) for x in r["sweep"]["rows"]]
    return doc["rows"]


def finish(rows, plan, out_path):
    """Dump first, render second. The dump is the only copy of an expensive read."""
    dump_rows(rows, out_path)
    print("rows written to %s (counts, states, reasons, key names; no values). Re-render "
          "with: python3 -I scripts/vendor_shape_probe.py --render %s" % (out_path, out_path))
    return report_and_exit_code(rows, plan)


def _cell(row, key):
    if row["counts"] is None:
        return "-"
    c = row["counts"]
    if key == "absent":
        return "%d (req %d)" % (len(c["absent"]), len(c["absent_required"]))
    if key == "case":
        return "%d%s" % (len(c["case"]), " +%d" % c["case_implied"] if c["case_implied"] else "")
    return str(len(c[key]) if isinstance(c[key], list) else c[key])


def print_rows(rows, title):
    print(title)
    print("    %-22s %-7s %-6s %9s %12s %10s %9s %5s %5s" % (
        "kind", "verb", "HTTP", "compared", "declared-", "sent-but-", "case-only",
        "unobs", "open"))
    print("    %-22s %-7s %-6s %9s %12s %10s %9s %5s %5s" % (
        "", "", "", "", "but-absent", "undeclared", "", "", ""))
    for r in rows:
        if r["state"] != "read":
            print("    %-22s %-7s %-6s  could not read: %s" % (
                r["kind"], r["verb"], r["status"] if r["status"] is not None else "-",
                r["reason"]))
            continue
        print("    %-22s %-7s %-6s %9s %12s %10s %9s %5s %5s" % (
            r["kind"], r["verb"], r["status"], _cell(r, "compared"), _cell(r, "absent"),
            _cell(r, "undeclared"), _cell(r, "case"), _cell(r, "unobservable"),
            _cell(r, "open")))


def print_detail(rows):
    first = True
    for r in rows:
        for label, c in (("", r["counts"]), (" [items vs declared root]", r.get("secondary"))):
            if c is None or not (c["absent"] or c["undeclared"] or c["case"]):
                continue
            if first:
                print("\n  divergent key NAMES (never values; free-form map keys are not listed):")
                first = False
            if label:
                print("    note: %s" % r["secondary_note"])
            print("    %s %s%s" % (r["kind"], r["verb"], label))
            for d, s in c["case"]:
                print("        case-only        declared %s   sent %s" % (d, s))
            for title, key in (("declared-but-absent", "absent"),
                               ("sent-but-undeclared", "undeclared")):
                items = c[key]
                for p in items[:40]:
                    mark = " (required)" if key == "absent" and p in c["absent_required"] else ""
                    print("        %-18s %s%s" % (title, p, mark))
                if len(items) > 40:
                    print("        %-18s ... and %d more" % (title, len(items) - 40))
    if first:
        print("\n  no divergent key in any READ response (see the denominator below)")


def report_and_exit_code(rows, plan):
    findby = [r for r in rows if r["verb"] == "findby"]
    gets = [r for r in rows if r["verb"] == "get"]
    print_rows(findby, "\n=== findby: one raw collection body per kind, vs the declared response")
    print_rows([g for g in gets], "\n=== get-by-id: the verb Observe calls, for the first item seen")
    print_detail(rows)

    print("\n  depth saturation (no cap in either walker; count at cap = deepest+1 == uncapped):")
    sat_bad = []
    for r in rows:
        if r.get("sweep"):
            s = r["sweep"]
            print("    %-22s %-7s deepest %d  declared/sent by cap: %s%s" % (
                r["kind"], r["verb"], s["top"],
                " ".join("%d:%d/%d" % x for x in s["rows"]),
                "" if s["saturated"] else "   NOT SATURATED"))
            if not s["saturated"]:
                sat_bad.append("%s %s" % (r["kind"], r["verb"]))

    excluded = [r for r in findby if r["excluded"]]
    attempted = [r for r in findby if not r["excluded"]]
    read = [r for r in attempted if r["state"] == "read"]
    unread = [r for r in attempted if r["state"] != "read"]
    classes = {}
    for r in unread:
        classes.setdefault(reason_class(r["reason"]), []).append(r["kind"])
    errors = [r for r in unread if reason_class(r["reason"]) != "no resource"]
    t = summarize(findby)
    tg = summarize(gets)
    print("\n  totals over the %s READ findby kind(s) ONLY:" % len(read))
    if t["read"] == 0 or not read:
        print("    declared-but-absent: NOT MEASURED   sent-but-undeclared: NOT MEASURED   "
              "case-only: NOT MEASURED   (nothing was read; these are not zero)")
    else:
        print("    declared-but-absent %d (of which required %d)   sent-but-undeclared %d   "
              "case-only %d" % (sum(len(r["counts"]["absent"]) for r in read),
                                sum(len(r["counts"]["absent_required"]) for r in read),
                                sum(len(r["counts"]["undeclared"]) for r in read),
                                sum(len(r["counts"]["case"]) for r in read)))
    print("    get-by-id rows read: %d of %d findby-read kinds" % (tg["read"], len(read)))
    print("\n  could not read, and why:")
    for r in excluded:
        print("    %-22s STRUCTURAL: %s" % (r["kind"], r["reason"]))
    for r in unread:
        print("    %-22s %s" % (r["kind"], r["reason"]))
    for r in gets:
        if r["state"] != "read" and not r["reason"].startswith("not attempted: findby"):
            print("    %-22s get: %s" % (r["kind"], r["reason"]))
    print()
    tot = ("absent=%d undeclared=%d case-only=%d" % (t["absent"], t["undeclared"], t["case"])
           if read else "absent/undeclared/case-only NOT MEASURED")
    print("RESULT: %d kinds | read %d | could not read %d (%s) | structurally excluded %d "
          "(findby needs a parent id) | %s, over the %d read kind(s) only; the other %d are "
          "UNKNOWN, not zero"
          % (len(findby), len(read), len(unread) + len(excluded),
             "; ".join("%s: %d" % (k, len(v)) for k, v in sorted(classes.items()))
             or "none beyond the exclusions", len(excluded), tot, len(read),
             len(findby) - len(read)))
    if not read:
        print("\nVERDICT: VOID -- no kind was read, so no statement about the vendor's shape "
              "can be made")
        if any("HTTP 401" in r["reason"] for r in unread):
            print("  HTTP 401 on a collection is usually a STALE TOKEN (ESO cannot re-mint while "
                  "its cluster is stopped). Wait, probe one collection for a 200, run again.")
        return 2
    if sat_bad:
        print("\nVERDICT: VOID -- the depth walk did not saturate for: %s" % ", ".join(sat_bad))
        return 2
    if errors:
        print("\nVERDICT: PARTIAL -- %d attempted kind(s) failed for a reason other than "
              "having no resource" % len(errors))
        return 1
    print("\nVERDICT: complete for the %d kind(s) that have a resource" % len(read))
    return 0


# ------------------------------------------------------------------------------ self-test
def _synth(declared):
    """A body carrying exactly the declared keys (self-test fixture builder). Leaves hold the
    placeholder "v", `id` leaves "ID1"."""
    root = {}
    paths = sorted(declared)
    for p in paths:
        if any(q.startswith(p + ".") or q.startswith(p + "[]") for q in paths):
            continue                                  # a container: its children create it
        cur = root
        segs = p.split(".")
        for i, seg in enumerate(segs):
            name, is_list = (seg[:-2], True) if seg.endswith("[]") else (seg, False)
            last = i == len(segs) - 1
            if last:
                cur[name] = ["v"] if is_list else ("ID1" if name == "id" else "v")
            elif is_list:
                lst = cur.setdefault(name, [{}])
                cur = lst[0]
            else:
                cur = cur.setdefault(name, {})
    return root


def _fake_vendor(plan, project, overrides):
    """Route table for a localhost fake vendor: every attemptable kind answers findby and get
    with a body synthesized from its own declaration. `overrides` maps kind -> (verb, status,
    body-or-callable) for the perturbations a given arm wants."""
    routes = {}
    for e in plan:
        if e["excluded"]:
            continue
        fb = _synth(e["findby"]["declared"])
        routes[e["template"].replace("{projectId}", project)] = (200, fb)
        if e.get("get_param"):
            gp = e["get"]["verb"]["path"].replace("{projectId}", project).replace(
                "{%s}" % e["get_param"], "ID1")
            routes[gp] = (200, _synth(e["get"]["declared"]))
    for (kind, verb), value in overrides.items():
        e = next(x for x in plan if x["kind"] == kind)
        if verb == "findby":
            key = e["template"].replace("{projectId}", project)
        else:
            key = e["get"]["verb"]["path"].replace("{projectId}", project).replace(
                "{%s}" % e["get_param"], "ID1")
        routes[key] = (200, value(routes[key][1])) if callable(value) else value
    return routes


class _Srv:
    """A throwaway localhost server recording what it was asked. Offline: nothing leaves
    this machine, and it is how the redirect refusal is proved on the REAL opener."""

    def __init__(self, handler):
        self.hits = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                outer.hits.append((self.command, self.headers.get("Authorization")))
                handler(self)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _do

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@contextlib.contextmanager
def patched(**fns):
    g = globals()
    old = {k: g[k] for k in fns}
    g.update(fns)
    try:
        yield
    finally:
        g.update(old)


def _doc_of(schemas, root):
    return {"components": {"schemas": schemas}}, {"$ref": "#/components/schemas/" + root}


def _refuse_under_optimize():
    """Bare asserts are the control layer here; `python -O` / PYTHONOPTIMIZE strips them
    and the run would exit 0 having checked nothing. A control that cannot run must not
    report success (#205). Exits 1 (never 2: 2 means VOID elsewhere in this repo)."""
    import sys as _s
    if _s.flags.optimize or not __debug__:
        _s.exit("vendor_shape_probe.py --self-test: refusing to run under python -O / PYTHONOPTIMIZE -- assert "
                "statements are stripped, so its controls would be silently skipped")


def self_test():
    """Every arm has a REAL run and a MUTANT run (the logic removed or crippled). The arm
    passes only if the real run meets the expectation AND the mutant run does not -- a
    fixture that a no-op passes is reported as FAILED."""
    _refuse_under_optimize()
    results = []
    print("  self-test (offline; localhost only): does the diff DISCRIMINATE, and would "
          "removing the logic be noticed?")

    def arm(name, measure, expect, mutants):
        ok, why, m = True, "", "(measure raised)"
        try:
            real = measure()
            expect(real)
            line = ["real -> %s" % real]
            for label, patch in mutants:
                with patched(**patch):
                    try:
                        m = measure()
                        expect(m)
                    except AssertionError:
                        line.append("%s -> %s  (fixture FAILS, as required)" % (label, m))
                        continue
                    except Exception as e:
                        line.append("%s -> raised %s (fixture FAILS, as required)"
                                    % (label, type(e).__name__))
                        continue
                raise AssertionError("fixture still PASSES with logic removed (%s): %s"
                                     % (label, m))
        except AssertionError as e:
            ok, why, line = False, str(e), []
        except Exception as e:
            ok, why, line = False, "%s: %s" % (type(e).__name__, e), []
        results.append(ok)
        print("    %s  %s" % ("PASS" if ok else "FAIL", name))
        for l in line:
            print("          %s" % l)
        if not ok:
            print("          %s" % why)

    def must(*needles):          # explicit raise: survives python -O, unlike assert
        def check(got):
            missing = [n for n in needles if n not in str(got)]
            if missing:
                raise AssertionError("missing %r in %r" % (missing, got))
        return check

    def eq(want):
        def check(got):
            assert got == want, "got %r, want %r" % (got, want)
        return check

    def has(*needles):
        def check(got):
            for n in needles:
                assert n in got, "%r not in %r" % (n, got)
        return check

    def summ(c):
        if c is None:
            return "counts=None (could not read)"
        return "absent=%d undeclared=%d case=%d(+%d implied)" % (
            len(c["absent"]), len(c["undeclared"]), len(c["case"]), c["case_implied"])

    def run(schemas, body, findby=False, status=200):
        doc, root = _doc_of(schemas, "R")
        raw = json.dumps(body).encode() if body is not None else b""
        r = diff_response(doc, root, {"status": status, "raw": raw}, findby)
        return r

    def obj(props, required=()):
        return {"type": "object", "properties": props, "required": list(required)}

    S = {"type": "string"}
    noop = lambda *a, **k: {"matched": 0, "absent": [], "absent_required": [], "undeclared": [],
                            "case": [], "case_implied": 0, "unobservable": 0, "open": 0,
                            "compared": 0}
    # a no-op diff: the strongest mutant, every fixture below must reject it
    NOOP = ("no-op diff", {"compare_shapes": noop})

    # 1 -- the known real case
    sch = {"R": obj({"properties": {"$ref": "#/components/schemas/P"}}),
           "P": obj({"nodeCidr": S, "name": S})}
    arm("case: vendor `nodecidr` vs declared `nodeCidr` (the real Aruba case)",
        lambda: summ(run(sch, {"properties": {"nodecidr": "x", "name": "y"}})["counts"]),
        eq("absent=0 undeclared=0 case=1(+0 implied)"),
        [NOOP, ("case pairing removed", {"pair_case": lambda a, b: ([], [])})])

    # 1b -- the parent differs in case, children are spelled identically: ONE case finding
    ci = {"R": obj({"properties": {"$ref": "#/components/schemas/P"}}),
          "P": obj({"nodeCidr": obj({"a": S})})}
    arm("case at a parent: child paths are folded in as `implied`, not double-counted",
        lambda: summ(run(ci, {"properties": {"nodecidr": {"a": 1}}})["counts"]),
        eq("absent=0 undeclared=0 case=1(+1 implied)"),
        [NOOP, ("case pairing removed", {"pair_case": lambda a, b: ([], [])}),
         ("implied counted as findings", {"pair_case": lambda a, b, _f=pair_case: (
             lambda c, i: (c + i, []))(*_f(a, b))})])

    # 1c -- a clean read is representable, so a zero from a READ is distinguishable from None
    arm("identical shape -> state read with zeros (a real zero exists, and is not None)",
        lambda: "%s | %s" % (run({"R": obj({"a": S})}, {"a": 1})["state"],
                             summ(run({"R": obj({"a": S})}, {"a": 1})["counts"])),
        eq("read | absent=0 undeclared=0 case=0(+0 implied)"),
        [("everything unread", {"classify_response": lambda f, fb: ("unread", "x", None)})])

    # 2 -- declared but absent
    sch = {"R": obj({"a": S, "b": S}, required=["b"])}
    def expect_absent(s):
        assert s == "absent=1 undeclared=0 case=0(+0 implied)", s
    arm("declared key the vendor omits (and it is `required`)",
        lambda: summ(run(sch, {"a": 1})["counts"]), expect_absent, [NOOP])

    def req():
        c = run(sch, {"a": 1})["counts"]
        return "required-absent=%d" % len(c["absent_required"])
    arm("  ... and is counted as required-absent", req,
        eq("required-absent=1"),
        [NOOP])

    # 3 -- sent but undeclared
    arm("vendor key the document does not declare",
        lambda: summ(run({"R": obj({"a": S})}, {"a": 1, "zzz": 2})["counts"]),
        eq("absent=0 undeclared=1 case=0(+0 implied)"),
        [NOOP])

    # 4 -- nested at depth >= 3 (here 4): declared a.b.c.d, vendor sends a.b.c.e
    deep = {"R": obj({"a": {"$ref": "#/components/schemas/A"}}),
            "A": obj({"b": {"$ref": "#/components/schemas/B"}}),
            "B": obj({"c": {"$ref": "#/components/schemas/C"}}),
            "C": obj({"d": S})}
    body = {"a": {"b": {"c": {"e": 1}}}}
    arm("nested divergence at depth 4 (declared a.b.c.d, sent a.b.c.e)",
        lambda: summ(run(deep, body)["counts"]),
        eq("absent=1 undeclared=1 case=0(+0 implied)"),
        [NOOP, ("walk capped at depth 2",
                {"declared_paths": lambda d, s, cap=None, _f=declared_paths: _f(d, s, 2),
                 "sent_paths": lambda b, cap=None, _f=sent_paths: _f(b, 2)})])

    # 5 -- saturation sweep: count grows to the deepest level then stops
    def sweep():
        doc, root = _doc_of(deep, "R")
        s = depth_sweep(doc, root, {"a": {"b": {"c": {"d": 1}}}})
        return "top=%d saturated=%s counts=%s" % (s["top"], s["saturated"],
                                                  [r[1] for r in s["rows"]])
    arm("depth sweep: 1,2,3,4,4 -- stops growing past the deepest level", sweep,
        eq("top=4 saturated=True counts=[1, 2, 3, 4, 4]"),
        [("cap ignored", {"declared_paths": lambda d, s, cap=None, _f=declared_paths: _f(d, s, None if cap is None else min(cap, 2))})])

    # 6 -- allOf flatten: properties only reachable through allOf of two $refs
    allof = {"R": {"allOf": [{"$ref": "#/components/schemas/X"}, {"$ref": "#/components/schemas/Y"}]},
             "X": obj({"x": S}), "Y": obj({"y": S})}
    arm("allOf of two $refs flattens (a non-flattening resolver sees nothing)",
        lambda: summ(run(allof, {"x": 1, "q": 1})["counts"]),
        eq("absent=1 undeclared=1 case=0(+0 implied)"),
        [("allOf not flattened",
          {"flatten_schema": lambda doc, node, _seen=None, _f=flatten_schema: (
              lambda r: dict(r, props={}) if "allOf" in resolve(doc, node) else r)(_f(doc, node))})])

    # 7 -- array union: a key present on the SECOND element only
    arr = {"R": obj({"values": {"type": "array", "items": obj({"id": S})}})}
    arm("array elements are unioned (key only on the 2nd item is seen)",
        lambda: summ(run(arr, {"values": [{"id": 1}, {"id": 2, "extra": 3}]}, findby=True)["counts"]),
        eq("absent=0 undeclared=1 case=0(+0 implied)"),
        [("first element only", {"sent_paths": lambda b, cap=None, _f=sent_paths: _f(
            dict(b, values=b["values"][:1]) if isinstance(b, dict) and b.get("values") else b, cap)})])

    # 8 -- free-form map: customer key names are neither compared nor printed
    opn = {"R": obj({"tags": {"type": "object", "additionalProperties": S}})}
    def openmap():
        r = run(opn, {"tags": {"customer-secret-name": "v"}})
        c = r["counts"]
        printed = []
        with contextlib.redirect_stdout(__import__("io").StringIO()) as buf:
            print_detail([dict(r, kind="K", verb="get")])
        assert "customer-secret-name" not in buf.getvalue(), "a map key NAME was printed"
        return "undeclared=%d open=%d" % (len(c["undeclared"]), c["open"])
    arm("free-form map keys are counted as `open`, never compared or printed", openmap,
        eq("undeclared=0 open=1"),
        [("open nodes ignored", {"declared_paths": lambda d, s, cap=None, _f=declared_paths: (_f(d, s, cap)[0], set())})])

    # 9 -- unobservable children of an empty array are not "absent"
    uo = {"R": obj({"list": {"type": "array", "items": obj({"x": S})}, "n": S})}
    def unobs():
        c = run(uo, {"list": [], "n": 1})["counts"]
        return "absent=%d unobservable=%d" % (len(c["absent"]), c["unobservable"])
    arm("children of an EMPTY array are `unobservable`, not declared-but-absent", unobs,
        eq("absent=0 unobservable=1"),
        [("hollow ignored", {"sent_paths": lambda b, cap=None, _f=sent_paths: (_f(b, cap)[0], set())})])

    # 10 -- recursion in the declared schema terminates
    rec = {"R": obj({"child": {"$ref": "#/components/schemas/R"}, "v": S})}
    def recur():
        c = run(rec, {"v": 1, "child": {"v": 2}})["counts"]
        return summ(c)
    arm("a self-referential declared schema terminates (and says so as `open`)", recur,
        eq("absent=0 undeclared=0 case=0(+0 implied)"),
        [("no recursion guard", {"declared_paths": lambda d, s, cap=None: (_ for _ in ()).throw(RecursionError("no guard"))})])

    # 11 -- an empty body is "could not read", NOT "no divergence"
    arm("empty 200 body -> could not read, counts None (not zero)",
        lambda: "%s | %s" % (run({"R": obj({"a": S})}, None)["state"],
                             summ(run({"R": obj({"a": S})}, None)["counts"])),
        eq("unread | counts=None (could not read)"),
        [("empty body parsed as {}", {"classify_response": lambda f, fb: ("read", "", {"a": 1})})])
    arm("empty JSON object `{}` -> could not read",
        lambda: run({"R": obj({"a": S})}, {})["state"],
        eq("unread"),
        [("{} treated as a read", {"classify_response": lambda f, fb: ("read", "", {"zzz": 1})})])
    arm("findby with `values: []` -> could not read: no resource",
        lambda: run(arr, {"values": []}, findby=True)["reason"],
        has("no resource"),
        [("empty collection treated as a read", {"classify_response": lambda f, fb: ("read", "", {"values": [{"id": 1}]})})])

    # 12 -- non-2xx, redirect, timeout, non-JSON
    for st in (401, 404, 500):
        arm("HTTP %d -> could not read, counts None" % st,
            lambda st=st: "%s | %s" % (run({"R": obj({"a": S})}, {"a": 1}, status=st)["state"],
                                       summ(run({"R": obj({"a": S})}, {"a": 1}, status=st)["counts"])),
            eq("unread | counts=None (could not read)"),
            [("status ignored", {"classify_response": lambda f, fb: ("read", "", json.loads(f["raw"]))})])
    arm("HTTP 204 (empty) -> could not read",
        lambda: run({"R": obj({"a": S})}, None, status=204)["state"],
        eq("unread"),
        [("status ignored", {"classify_response": lambda f, fb: ("read", "", {"a": 1})})])
    arm("a body that is not JSON -> could not read",
        lambda: diff_response(*_doc_of({"R": obj({"a": S})}, "R"),
                              {"status": 200, "raw": b"<html>nope</html>"}, False)["state"],
        eq("unread"),
        [("parse errors ignored", {"classify_response": lambda f, fb: ("read", "", {"a": 1})})])

    # 13 -- totals: unread rows contribute NOTHING and never a zero
    def totals():
        rd = run({"R": obj({"a": S, "b": S})}, {"a": 1})
        ur = run({"R": obj({"a": S})}, None)
        t = summarize([rd, ur, ur])
        t0 = summarize([ur, ur])
        return "read=%d unread=%d absent=%s | all-unread absent=%s" % (
            t["read"], t["unread"], t["absent"], t0["absent"])
    arm("totals: unread rows add nothing; all-unread gives None, not 0", totals,
        eq("read=1 unread=2 absent=1 | all-unread absent=None"),
        [("unread counted as zero", {"summarize": lambda rows: {"read": 1, "unread": 0, "absent": 0, "absent_required": 0, "undeclared": 0, "case": 0}})])

    # 14 -- structural exclusion, detected from the declaration, parameter named
    def exclusion():
        with contextlib.redirect_stdout(__import__("io").StringIO()):
            plan, problems = build_plan()
        ex = {e["kind"]: e["params"] for e in plan if e["excluded"]}
        return "problems=%d attempt=%d excluded=%d Database=%s Grant=%s Kmip=%s" % (
            len(problems), len(plan) - len(ex), len(ex), ex.get("Database"),
            ex.get("Grant"), ex.get("Kmip"))
    arm("real tree: 23 attempted, 13 excluded with the parameter named", exclusion,
        eq("problems=0 attempt=23 excluded=13 Database=['dbaasId'] Grant=['dbaasId', 'databaseName'] Kmip=['id']"),
        [("exclusion not detected", {"needs_parent": lambda template: []})])

    # 15 -- the real documents: 300 of network-provider's schemas reach their properties
    # through allOf, so a resolver that does not flatten it sees 10 keys where there are 57+
    def realdocs():
        plan, _ = build_plan()
        n = {e["kind"]: len(e["findby"]["declared"]) for e in plan
             if e["kind"] in ("Vpc", "VpnTunnel", "ElasticIp", "Snapshot")}
        return "allOf-dependent kinds %s: %s" % (
            sorted(n), "flattened" if n and min(n.values()) >= 20 else "SHELL %s" % n)
    arm("real documents: allOf-heavy kinds (Vpc, VpnTunnel, ElasticIp, Snapshot) flatten", realdocs,
        has("flattened"),
        [("allOf not flattened", {"flatten_schema": lambda doc, node, _seen=None, _f=flatten_schema: (
            lambda r: dict(r, props={}) if "allOf" in resolve(doc, node) else r)(_f(doc, node))})])

    # 16 -- URL builder cannot form the root or a bare host
    def urls():
        bad = 0
        for p in ("", "/", "//evil.example/x", "https://evil.example/", "/a/{projectId}",
                  "/x?y=1", "/../x"):
            try:
                build_url("https://api.arubacloud.com", p, "1")
            except ValueError:
                bad += 1
        ok = build_url("https://api.arubacloud.com", "/projects", "1")
        return "refused %d of 7 root/bare/unresolved forms; /projects -> %s" % (bad, ok)
    arm("build_url refuses the API root, bare hosts, unresolved params", urls,
        has("refused 7 of 7"),
        [("validation removed", {"build_url": lambda base, path, v: base + path})])

    # 17 -- the REAL opener on a localhost pair: GET only, redirect refused, no second origin
    def redirect():
        leak = _Srv(lambda h: (h.send_response(200), h.end_headers()))
        first = _Srv(lambda h: (h.send_response(302),
                                h.send_header("Location", leak.base + "/leak?secret=1"),
                                h.end_headers()))
        try:
            out = http_get(first.base, "/projects/p/thing", "1", "SELFTEST-NOT-A-TOKEN",
                           timeout=3, retries=())
            c = classify_response(out, True)
            blob = json.dumps([out["location"], c[1]])
            assert "SELFTEST-NOT-A-TOKEN" not in blob and "secret=1" not in blob
            return "first origin saw %s; second origin contacted %d time(s); %s" % (
                [m for m, _ in first.hits], len(leak.hits), c[1].split(",")[0])
        finally:
            first.close()
            leak.close()
    arm("redirect is REFUSED: Location named (no query), second origin never contacted", redirect,
        has("second origin contacted 0 time(s)", "first origin saw ['GET']"),
        [("redirects followed", {"_OPENER": urllib.request.build_opener()})])

    def timeout():
        slow = _Srv(lambda h: (time.sleep(1.5), h.send_response(200), h.end_headers()))
        try:
            out = http_get(slow.base, "/projects/p/thing", "1", "SELFTEST-NOT-A-TOKEN",
                           timeout=0.3, retries=())
            return classify_response(out, True)[1]
        finally:
            slow.close()
    arm("a timeout -> could not read (bounded by an explicit timeout)", timeout,
        has("timeout"),
        [("timeout ignored", {"classify_response": lambda f, fb: ("read", "", {"a": 1})})])

    # 18 -- structural: the module can only GET, and nothing in it sends a body
    def source():
        src = open(__file__, encoding="utf-8").read().split("# ----------------------------------------------------------------------------------- plan")[0]
        calls = re.findall(r"""method\s*=\s*["']([A-Z]+)["']""", src.split("def self_test")[0])
        data = re.findall(r"\bdata\s*=", src.split("def _wrap")[0] + src.split("def build_url")[1].split("def read_token")[0])
        return "method literals=%s body-args=%d http_get params=%s" % (
            sorted(set(calls)), len(data),
            list(http_get.__code__.co_varnames[:http_get.__code__.co_argcount]))
    arm("source: the only method literal is GET; no request body; helper has no `method` param",
        source,
        eq("method literals=['GET'] body-args=0 http_get params=['base', 'path', 'api_version', 'token', 'timeout', 'retries']"),
        [("a method parameter added", {"http_get": lambda base, path, api_version, token, method="GET": None})])

    # 19 -- the whole pipeline, plan -> probe -> report -> exit code, against a localhost fake
    # vendor whose bodies are synthesized from each kind's own declaration, then perturbed
    def e2e(overrides, label):
        plan, problems = build_plan()
        assert not problems, problems
        routes = _fake_vendor(plan, "PID", overrides)

        def handler(h):
            path = h.path.split("?")[0]
            st, body = routes.get(path, (404, {}))
            raw = b"" if body is None else json.dumps(body).encode()
            h.send_response(st)
            h.end_headers()
            h.wfile.write(raw)

        srv = _Srv(handler)
        try:
            with patched(RETRIES=()):
                rows = probe(plan, srv.base, "PID", "SELFTEST-NOT-A-TOKEN", None,
                             time.time() + 120)
            buf = __import__("io").StringIO()
            with contextlib.redirect_stdout(buf):
                rc = report_and_exit_code(rows, plan)
        finally:
            srv.close()
        out = buf.getvalue()
        assert "SELFTEST-NOT-A-TOKEN" not in out
        result = [l for l in out.splitlines() if l.startswith("RESULT:")][0]
        return rc, out, result

    def e2e_main():
        ren = lambda b: dict(b, values=[{("Metadata" if k == "metadata" else k): v
                                         for k, v in b["values"][0].items()}])
        rc, out, res = e2e({("Vpc", "findby"): ren,
                            ("Folder", "findby"): (200, {"values": []}),
                            ("Project", "findby"): (204, None),
                            ("Hpc", "findby"): (500, {}),
                            ("Kaas", "findby"): (200, {"values": [{"zzNew": 1}]})}, "mixed")
        row = lambda kind: [l for l in out.splitlines() if l.startswith("    %-22s findby" % kind)][0]
        return "rc=%d | Vpc case>=1:%s | Folder unread:%s | Project unread:%s | Hpc unread:%s | " \
               "13 excluded:%s | %s" % (
                   rc, "case-only 1" in out or "Metadata" in out,
                   "no resource" in row("Folder"), "could not read" in row("Project"),
                   "could not read" in row("Hpc") and "HTTP 500" in row("Hpc"),
                   res.count("structurally excluded 13") == 1, res.split("|")[1:3])
    arm("end to end vs a localhost fake vendor: mixed outcomes -> exit 1, unread rows hold no counts",
        e2e_main,
        has("rc=1", "Vpc case>=1:True", "Folder unread:True", "Project unread:True",
            "Hpc unread:True", "13 excluded:True"),
        [("unread reported as clean", {"classify_response": lambda f, fb: ("read", "", {"a": 1})})])

    def e2e_codes():
        r_clean = e2e({("Folder", "findby"): (200, {"values": []})}, "norsrc")[0]
        every = {(e["kind"], "findby"): (500, {}) for e in build_plan()[0] if not e["excluded"]}
        r_void = e2e(every, "all500")
        return "no-resource-only rc=%d | every-collection-500 rc=%d verdict-void=%s" % (
            r_clean, r_void[0], "VERDICT: VOID" in r_void[1])
    arm("exit codes: no-resource alone -> 0; nothing readable -> 2 (never 0)", e2e_codes,
        eq("no-resource-only rc=0 | every-collection-500 rc=2 verdict-void=True"),
        [("exit always 0", {"report_and_exit_code": lambda rows, plan: 0})])

    # 20 -- the guard in _cell(): print_rows() short-circuits unread rows before _cell() is
    # ever called, so no end-to-end arm can reach it; this arm calls it directly
    def cell_none():
        r = {"counts": None}
        return "%s|%s|%s|%s" % (_cell(r, "compared"), _cell(r, "absent"), _cell(r, "case"),
                                _cell(r, "open"))
    def _inverted_cell(row, key):
        if row["counts"] is not None:           # the guard, inverted
            return "-"
        return str(len(row["counts"][key]))
    arm("_cell() on a row with counts None renders `-` (never a number, never a crash)",
        cell_none, eq("-|-|-|-"),
        [("guard inverted", {"_cell": _inverted_cell})])

    # 21 -- persistence: the rows are on disk BEFORE rendering, so a renderer fault is free
    def persist():
        import tempfile
        plan, _ = build_plan()
        routes = _fake_vendor(plan, "PID", {("Folder", "findby"): (200, {"values": []}),
                                            ("Project", "findby"): (204, None)})

        def handler(h):
            st, body = routes.get(h.path.split("?")[0], (404, {}))
            h.send_response(st)
            h.end_headers()
            h.wfile.write(b"" if body is None else json.dumps(body).encode())
        srv = _Srv(handler)
        out = os.path.join(tempfile.mkdtemp(), "rows.json")
        try:
            with patched(RETRIES=()):
                rows = probe(plan, srv.base, "PID", "SELFTEST-NOT-A-TOKEN", None,
                             time.time() + 60)
        finally:
            srv.close()
        def boom(rows, plan):
            raise TypeError("renderer fault")
        buf = __import__("io").StringIO()
        raised = False
        with contextlib.redirect_stdout(buf), patched(report_and_exit_code=boom):
            try:
                finish(rows, plan, out)
            except TypeError:
                raised = True
        on_disk = os.path.exists(out)
        n = len(load_rows(out)) if on_disk else 0
        raw = open(out).read() if on_disk else ""
        # a fresh process replays it: same RESULT line as rendering the in-memory rows
        live, replay = __import__("io").StringIO(), __import__("io").StringIO()
        with contextlib.redirect_stdout(live):
            report_and_exit_code(rows, plan)
        with contextlib.redirect_stdout(replay):
            report_and_exit_code(load_rows(out), None)
        same = live.getvalue() == replay.getvalue()
        clean = "ID1" not in raw and "SELFTEST-NOT-A-TOKEN" not in raw and '"raw"' not in raw
        return "renderer raised=%s file written=%s rows=%d replay==live=%s no values/token=%s" % (
            raised, on_disk, n, same, clean)
    arm("rows JSON is written before rendering; a renderer fault leaves it replayable",
        persist, eq("renderer raised=True file written=True rows=59 replay==live=True "
                    "no values/token=True"),
        [("render first, dump after", {"finish": lambda rows, plan, out_path: (
            report_and_exit_code(rows, plan), dump_rows(rows, out_path))})])

    # 21 -- --dump-bodies: probe -> dump -> file -> value_drift_compare, on the real code path.
    # Explicit raises (never bare assert: python -O strips those).
    def dump_roundtrip():
        job = json.load(open(ROOT / "tests" / "value-drift" / "job_get_response.json",
                             encoding="utf-8"))
        plan, problems = build_plan()
        if problems:
            raise AssertionError("plan problems: %r" % problems)
        routes = _fake_vendor(plan, "PID", {("ScheduledJob", "get"): (200, job),
                                            ("Kaas", "get"): (200, {"id": "k1",
                                             "clientSecret": "SELFTEST-SECRET-VALUE",
                                             "echo": "SELFTEST-NOT-A-TOKEN"})})

        def handler(h):
            st, body = routes.get(h.path.split("?")[0], (404, {}))
            h.send_response(st)
            h.end_headers()
            h.wfile.write(json.dumps(body).encode())

        srv, tmp = _Srv(handler), __import__("tempfile").mkdtemp(prefix="vsp-dump-")
        d = BodyDumper(os.path.join(tmp, "out"), "SELFTEST-NOT-A-TOKEN")
        d.prepare()
        try:
            with patched(RETRIES=()):
                probe(plan, srv.base, "PID", "SELFTEST-NOT-A-TOKEN", None, time.time() + 120, d)
            leaked = d.refused == ["Kaas.get"] and "Kaas.get.json" not in d.written
        finally:
            srv.close()
        path = d.dir / "ScheduledJob.get.json"
        if not path.is_file():
            return "no ScheduledJob.get.json written (%d files)" % len(d.written)
        body = json.load(open(path, encoding="utf-8"))
        r = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "value_drift_compare.py"),
                            "--sent", str(ROOT / "tests" / "ga" / "chains" / "job.yaml"),
                            "--resource", "ga-job", "--returned", str(path)],
                           capture_output=True, text=True)
        alltext = "".join(open(d.dir / f, encoding="utf-8").read() for f in os.listdir(d.dir))
        return ("valid json=%s | vdc rc=%d actionUri=%s executeUntil=%s | files=%d | "
                "token echo refused=%s | secret value on disk=%s | mode=%s" % (
                    isinstance(body, dict), r.returncode, "actionUri" in r.stdout,
                    "executeUntil" in r.stdout, len(d.written), leaked,
                    "SELFTEST-SECRET-VALUE" in alltext,
                    oct(os.stat(path).st_mode & 0o777)))
    arm("--dump-bodies: raw body written, valid JSON, round-trips into value_drift_compare "
        "(rc 10, both findings); a token echo is refused",
        dump_roundtrip,
        must("valid json=True", "vdc rc=10", "actionUri=True", "executeUntil=True",
             "token echo refused=True", "secret value on disk=False", "mode=0o600"),
        [("dump does nothing", {"BodyDumper": type("N", (), {
            "__init__": lambda self, *a: None, "prepare": lambda self: None,
            "__call__": lambda self, *a: None, "written": [], "redacted": {}, "refused": [],
            "dir": pathlib.Path("/nonexistent-vsp")})})])

    def dump_zero():
        d = BodyDumper(os.path.join(__import__("tempfile").mkdtemp(prefix="vsp-dump-"), "o"), "t")
        buf = __import__("io").StringIO()
        with contextlib.redirect_stdout(buf):
            return "rc=%d" % _dump_verdict(d)
    arm("--dump-bodies: a dump of zero bodies exits 2, never 0", dump_zero, must("rc=2"),
        [("zero reported as success", {"_dump_verdict": lambda d: 0})])

    def redaction():
        c, h = redact({"a": {"clientSecret": "x", "secretRef": {"name": "n"}, "ok": "y"},
                       "l": [{"password": "p"}], "t": True})
        return "%s | %s" % (json.dumps(c, sort_keys=True), h)
    arm("redaction: credential-looking leaves replaced, references and others kept", redaction,
        must('"clientSecret": "<redacted>"', '"name": "n"', '"ok": "y"', '"password": "<redacted>"',
             "['a.clientSecret', 'l[].password']"),
        [("redaction disabled", {"redact": lambda n, p="": (n, [])})])

    expected = 35
    assert len(results) == expected, "self-test ran %d arms, expected %d: an arm was skipped" % (
        len(results), expected)
    n_ok = sum(results)
    print("  self-test: %d/%d arms passed -> %s" % (n_ok, expected,
                                                    "PASS" if n_ok == expected else "FAIL"))
    return 0 if n_ok == expected else 1


# ------------------------------------------------------------------------------------ main
def _dump_arg(argv):
    """-> (dir or None, error or None). A bare `--dump-bodies` is an error, never 'off'."""
    if "--dump-bodies" not in argv:
        return None, None
    i = argv.index("--dump-bodies")
    if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
        return None, "--dump-bodies needs a DIR"
    return argv[i + 1], None


def main(argv):
    dump_dir, dump_err = _dump_arg(argv)
    if dump_err or (dump_dir and any(f in argv for f in ("--self-test", "--render", "--plan"))):
        print("VOID: %s" % (dump_err or "--dump-bodies applies to a live run only (it would "
                            "dump nothing here)"))
        return 2
    if "--self-test" in argv:
        return self_test()
    if "--render" in argv:
        i = argv.index("--render")
        try:
            rows = load_rows(argv[i + 1])
        except Exception as e:
            print("VOID: cannot load rows (%s)" % type(e).__name__)
            return 2
        return report_and_exit_code(rows, None)
    plan, problems = build_plan()
    if problems:
        print("PRECONDITION FAILED: %d problem(s). Each is something that could not be read, "
              "NEVER a report of zero divergence:" % len(problems))
        for p in problems:
            print("  ! %s" % p)
        print("\nVERDICT: VOID -- the probe means nothing until these are fixed")
        return 2
    if "--plan" in argv:
        bad = print_plan(plan)
        if bad:
            print("\nVERDICT: VOID -- declared-side depth walk did not saturate")
            return 2
        print("\nPLAN OK: nothing was requested (offline). Run without --plan, with "
              "KUBE_CONTEXT and PROJECT, to read.")
        return 0
    ctx, project = os.environ.get("KUBE_CONTEXT"), os.environ.get("PROJECT")
    if not ctx or not project:
        print("VOID: KUBE_CONTEXT and PROJECT must be set for a live run (or use --plan / "
              "--self-test).")
        return 2
    dumper = BodyDumper(dump_dir, None) if dump_dir else None
    if dumper:                      # fail on a bad DIR before the token is read
        try:
            dumper.prepare()
        except (ShapeError, OSError) as e:
            print("VOID: %s" % (e if isinstance(e, ShapeError) else type(e).__name__))
            return 2
    try:
        token = read_token(ctx)
    except Exception as e:                    # type only: never the message, never the value
        print("VOID: could not read the token from Secret default/arubacloud-token (%s)"
              % type(e).__name__)
        return 2
    if dumper:
        dumper.token = token
    deadline = time.time() + float(os.environ.get("PROBE_DEADLINE_S", "900"))
    rows = probe(plan, API, project, token, os.environ.get("API_VERSION"), deadline, dumper)
    print("=== vendor shape probe: %d kinds, %d attempted, %d structurally excluded  (GET only)"
          % (len(plan), sum(not e["excluded"] for e in plan),
             sum(e["excluded"] for e in plan)))
    out_path = os.environ.get("PROBE_OUT") or time.strftime(
        "vendor_shape_probe_%Y%m%dT%H%M%SZ.json", time.gmtime())
    rc = finish(rows, plan, out_path)
    if dumper:
        rc = max(rc, _dump_verdict(dumper))
    return rc


def _dump_verdict(d):
    """Prints what was dumped; 2 if NOTHING was (a clean zero from an instrument that wrote
    nothing), else 0 so a normal run's exit code is untouched."""
    print("\n--dump-bodies: %d raw bod%s written to %s (0600)" % (
        len(d.written), "y" if len(d.written) == 1 else "ies", d.dir.name))
    for n in d.written:
        print("    %s%s" % (n, "   [credential-looking keys redacted: %s]"
                            % ", ".join(d.redacted[n]) if n in d.redacted else ""))
    for n in d.refused:
        print("    %s  NOT WRITTEN: the body contained the bearer token" % n)
    if not d.written:
        print("VOID: --dump-bodies was given and no body was dumped -- there is nothing to "
              "feed value_drift_compare.py")
        return 2
    return 0


if __name__ == "__main__":
    try:
        rc = main(sys.argv[1:])
    except SystemExit:
        raise
    except Exception as exc:     # an instrument that crashed has measured nothing: exit 2, not 1
        print("VOID: the probe crashed (%s) -- it measured nothing" % type(exc).__name__)
        rc = 2
    sys.exit(rc)
