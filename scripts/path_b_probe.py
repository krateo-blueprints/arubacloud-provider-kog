#!/usr/bin/env python3
"""Record what Aruba actually SENDS on a collection GET -- the verb a CR observes through
before its identifier is known.

WHY THIS EXISTS.  rest-dynamic-controller decides "the resource agrees with spec" from the
response body, and SIX distinct outcomes share the informal description "an empty response".
Two of them silently assert up-to-date, two are hard errors, one compares an empty object and
one fails a type assertion:

    a status in the verb's tolerateCodes   -> nil body, ASSUMED UP-TO-DATE, body never read
    0 bytes, status allows an empty body   -> nil body, ASSUMED UP-TO-DATE
    0 bytes, any other status              -> hard error, "requires a body"
    whitespace only                        -> hard error: the nil test is a BYTE-LENGTH check,
                                              so whitespace is not nil and reaches the unmarshal
    {}                                     -> compares an empty object (agrees forever)
    []                                     -> fails the map assertion, "body is not an object"

A boolean "was it empty" cannot tell the quietest of those from the loudest.  So this records
BYTES AND HEADERS, not a verdict, and classifies afterwards.

WHAT IT COSTS.  Nothing. Every request is a GET against a collection path, which answers on an
empty project. Nothing is created, modified or deleted. It is safe to re-run.

WHAT IT CANNOT COVER.  Only findby paths whose single parameter is {projectId} (plus /projects
and /folders, which take none) can be probed without a parent resource existing first. The rest
are reported as SKIPPED with the parameter that blocks them, never silently dropped.

A SECOND QUESTION, ANSWERED BY THE SAME REQUESTS AT NO EXTRA COST.  A collection GET returns the
resource items themselves, so when any resource happens to exist its keys also answer whether the
vendor SENDS the field names the document DECLARES -- the `nodeCidr` / `nodecidr` shape.  Coverage
is opportunistic by nature: a kind with no live resource reports KEYS_UNANSWERED rather than a
clean bill, because zero items is not evidence of agreement.

Run `--self-test` first: it drives the classifier over constructed inputs with no network, and
asserts that each of the six outcomes comes out DIFFERENT. A control that agrees with every arm
has not passed -- it has failed to be a control.
"""
import argparse, base64, glob, json, os, re, subprocess, sys, urllib.error, urllib.request

# The controller treats these as "a body is optional", so a zero-length body becomes nil here
# and the caller reads nil as up-to-date. 304 is in the set and is not 2xx; a bodyless 206 is
# an error instead. Taken from the client, not guessed.
STATUS_ALLOWS_EMPTY = {200, 201, 202, 203, 204, 205, 304}

NIL_BODY             = "NIL_BODY__assumed_up_to_date"
ERR_REQUIRES_BODY    = "HARD_ERROR__requires_a_body"
ERR_UNMARSHAL        = "HARD_ERROR__did_not_parse_as_json"
EMPTY_OBJECT         = "EMPTY_OBJECT__compares_equal_forever"
EMPTY_ARRAY          = "EMPTY_ARRAY__map_assertion_fails"
NORMAL               = "NORMAL__body_present_and_parses"


def classify(status, raw):
    """raw is bytes exactly as received, or None if no body was read at all."""
    if raw is None or len(raw) == 0:
        return NIL_BODY if status in STATUS_ALLOWS_EMPTY else ERR_REQUIRES_BODY
    # Deliberately NOT a trimmed check: the controller tests len(bodyBytes) == 0, so a
    # whitespace-only body is non-nil, reaches the unmarshal, and errors there.
    try:
        v = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return ERR_UNMARSHAL
    if isinstance(v, dict) and not v:
        return EMPTY_OBJECT
    if isinstance(v, list) and not v:
        return EMPTY_ARRAY
    return NORMAL


def is_clean_read(status):
    """Did this status actually ANSWER the question 'what does a success body look like'?

    A 2xx or a 304 did -- including a bodyless 204, which is exactly the case this probe exists
    to find, and a bodyless 206, which is a success status the controller nonetheless hard-errors
    on. A 404, a 500, a 401 did not: the bytes are true about THAT response and say nothing
    about the success path.
    """
    return isinstance(status, int) and (200 <= status < 300 or status == 304)


def read_outcome(status, raw):
    """The outcome to PRINT and TALLY. The body-shape class is kept separately in the record."""
    if not is_clean_read(status):
        return "UNREAD_%s__no_answer_about_success_body" % status
    return classify(status, raw)


KEY_WIDTH = 40
EXPECTED_ARMS = 37  # 11 classifier + 6 key-set + 1 real OAS + 17 new + 2 distinct/empty-list


def key_cell(kc):
    """One short cell saying whether keys were compared and what was found."""
    kc = kc or {"keys": "KEYS_UNANSWERED__no_readable_200_body"}
    if kc.get("keys") != "KEYS_COMPARED":
        return kc.get("keys", "KEYS_UNANSWERED__unknown")
    cm, ex, ms = (len(kc.get("case_mismatch") or []), len(kc.get("sent_not_declared") or []),
                  len(kc.get("declared_not_sent") or []))
    if not cm and not ex:
        return "KEYS_COMPARED_CLEAN missing=%d n=%d" % (ms, kc.get("item_count", 0))
    return "KEYS_COMPARED case=%d extra=%d missing=%d" % (cm, ex, ms)


HEADER = "  %-2s %-24s %-7s %-9s %-7s %-6s %-44s %s" % (
    "", "KIND", "status", "cl-header", "rawlen", "1st", "outcome", "key-set")


def render_record(r):
    """Printable lines for one probed kind. Pure, so the self-test can read what a human reads."""
    kind = r.get("kind", "?")
    if "error" in r:
        return ["  !! %-24s TRANSPORT ERROR: %s" % (kind, r["error"])]
    marker = "  " if r.get("clean_read") else "!!"
    lines = ["  %-2s %-24s %-7s %-9s %-7s %-6s %-44s %s" % (
        marker, kind, r["status"],
        "ABSENT" if r["content_length_header"] is None else r["content_length_header"],
        r["raw_len"], repr(r["first_non_ws_byte"])[:5] if r["first_non_ws_byte"] else "-",
        r["outcome"], key_cell(r.get("key_check")))]
    kc = r.get("key_check") or {}
    for d, a in kc.get("case_mismatch") or []:
        lines.append("        key case mismatch: declared %r, sent %r" % (d, a))
    if kc.get("sent_not_declared"):
        lines.append("        key sent, not declared: %s" % ", ".join(kc["sent_not_declared"]))
    return lines


def tally(records):
    counts = {}
    for r in records:
        k = "TRANSPORT_ERROR" if "error" in r else r["outcome"]
        counts[k] = counts.get(k, 0) + 1
    return counts


def unread_lines(records):
    """The aggregate notice, naming every flagged row rather than only counting them."""
    bad = [r for r in records if "error" in r or not r.get("clean_read")]
    if not bad:
        return []
    out = ["  NOT A CLEAN READING: %d kind(s) flagged '!!' above did not answer with a success status." % len(bad),
           "  A findby that cannot be read tells you nothing about what a readable one would return:"]
    for r in bad:
        out.append("      %-24s %s" % (r.get("kind", "?"),
                   "transport error" if "error" in r else "status %s" % r["status"]))
    return out


def count_definitions(restdefs="restdefinitions"):
    """The total, counted from the files and not from the probed/skipped split it checks."""
    return len(glob.glob(os.path.join(restdefs, "**", "*.yaml"), recursive=True))


def population_line(accounted, skipped, total):
    """Probed + skipped must be the whole population, or the assertion is decoration."""
    ok = accounted + skipped == total
    return ok, "records accounted for %d probed + %d skipped = %d of %d definitions in restdefinitions/%s" % (
        accounted, skipped, accounted + skipped, total, "" if ok else "  <-- MISMATCH")


def self_test():
    """Each case must come out DIFFERENT from the others, or the classifier cannot discriminate."""
    cases = [
        ("0 bytes, 200",            200, b"",                 NIL_BODY),
        ("0 bytes, 204",            204, b"",                 NIL_BODY),
        ("no body read at all",     200, None,                NIL_BODY),
        ("0 bytes, 206",            206, b"",                 ERR_REQUIRES_BODY),
        ("0 bytes, 500",            500, b"",                 ERR_REQUIRES_BODY),
        ("whitespace only",         200, b"  \n\t ",          ERR_UNMARSHAL),
        ("plain text",              200, b"Unauthorized",     ERR_UNMARSHAL),
        ("empty object",            200, b"{}",               EMPTY_OBJECT),
        ("empty array",             200, b"[]",               EMPTY_ARRAY),
        ("populated object",        200, b'{"values":[1]}',   NORMAL),
        ("object with empty list",  200, b'{"values":[]}',    NORMAL),
    ]
    ok = True
    arms = 0
    print("  self-test (no network): does the classifier DISCRIMINATE?")
    for name, st, raw, want in cases:
        got = classify(st, raw)
        arms += 1
        mark = "ok " if got == want else "FAIL"
        if got != want:
            ok = False
        shown = "<none>" if raw is None else repr(raw)[:22]
        print("    %-4s %-24s status=%-4s raw=%-24s -> %s" % (mark, name, st, shown, got))
    # --- the key-set check, each arm controlled with an INJECTED declared set so the
    #     pairing logic does not depend on which document happens to hold a mixed-case name.
    print("  self-test: does the key-set check discriminate?")
    P = "/projects/{projectId}/providers/Aruba.Network/vpcs"
    kcases = [
        ("empty collection is UNANSWERED", b'{"values": []}', {"nodeCidr"},
         lambda r: r["keys"] == "KEYS_UNANSWERED__zero_items_present"),
        ("exact match is clean", b'{"values": [{"nodeCidr": "x"}]}', {"nodeCidr"},
         lambda r: r["keys"] == "KEYS_COMPARED" and not r["case_mismatch"]
                   and not r["sent_not_declared"] and not r["declared_not_sent"]),
        ("THE #1064 SHAPE: casing differs", b'{"values": [{"nodecidr": "x"}]}', {"nodeCidr"},
         lambda r: r["case_mismatch"] == [("nodeCidr", "nodecidr")]
                   and not r["sent_not_declared"] and not r["declared_not_sent"]),
        ("an undeclared key is reported", b'{"values": [{"nodeCidr": 1, "surprise": 2}]}', {"nodeCidr"},
         lambda r: r["sent_not_declared"] == ["surprise"] and not r["case_mismatch"]),
        ("a missing declared key is reported", b'{"values": [{"nodeCidr": 1}]}', {"nodeCidr", "absent"},
         lambda r: r["declared_not_sent"] == ["absent"] and not r["case_mismatch"]),
        # Aruba's real shape: the field names live under `properties`, two levels down. This
        # case is the reason the comparison is flattened rather than top-level.
        ("NESTED #1064 shape, under properties",
         b'{"values": [{"metadata": {"name": "v"}, "properties": {"nodecidr": "10.0.0.0/16"}}]}',
         {"metadata", "metadata.name", "properties", "properties.nodeCidr"},
         lambda r: r["case_mismatch"] == [("properties.nodeCidr", "properties.nodecidr")]
                   and not r["sent_not_declared"] and not r["declared_not_sent"]),
    ]
    for name, body, decl, want in kcases:
        r = key_report(body, P, declared=decl)
        good = False
        arms += 1
        try:
            good = bool(want(r))
        except Exception:
            good = False
        if not good:
            ok = False
        print("    %-4s %-36s -> %s" % ("ok  " if good else "FAIL", name,
              r.get("case_mismatch") or r.get("sent_not_declared") or
              r.get("declared_not_sent") or r["keys"]))
    # and separately: does resolution against the REAL documents find an item schema at all?
    decl, doc = item_schema_keys(P)
    nested = sorted(n for n in decl if "." in n)
    # "non-empty" is NOT a sufficient control here: it passed for the whole time the resolver
    # could not descend allOf and returned only the 3 envelope keys. Require real nesting.
    good = bool(decl) and bool(nested)
    arms += 1
    print("    %-4s %-36s -> %d names (%d nested) from %s" % (
        "ok  " if good else "FAIL", "real OAS item schema resolves", len(decl), len(nested), doc))
    if nested:
        print("         e.g. %s" % ", ".join(nested[:5]))
    if not good:
        print("         FAIL: no NESTED name resolved -- the comparison cannot see field names")
        ok = False
    print()
    # --- read-cleanliness: a status that did not answer must not be described by its bytes
    print("  self-test: is a non-success status kept OUT of the body-shape tally?")
    body = b'{"values":[1]}'
    mk = lambda kind, st, raw, kc=None: {
        "kind": kind, "status": st, "content_length_header": None, "raw_len": len(raw),
        "first_non_ws_byte": "{" if raw else None, "body_shape": classify(st, raw),
        "clean_read": is_clean_read(st), "outcome": read_outcome(st, raw),
        "key_check": kc or {"keys": "KEYS_UNANSWERED__no_readable_200_body"}}
    r404, r500, r204, r206, r200 = (mk("K404", 404, body), mk("K500", 500, b""),
                                    mk("K204", 204, b""), mk("K206", 206, b""), mk("K200", 200, body))
    recs = [r404, r500, r204, r206, r200]
    t = tally(recs)
    notice = "\n".join(unread_lines(recs))
    nm = [
        ("404 with a parseable body is UNREAD, not NORMAL",
         r404["outcome"].startswith("UNREAD_404") and r404["body_shape"] == NORMAL),
        ("500 with no bytes is UNREAD, not HARD_ERROR",
         r500["outcome"].startswith("UNREAD_500") and r500["body_shape"] == ERR_REQUIRES_BODY),
        ("tally: NORMAL counts only the real 200", t.get(NORMAL) == 1),
        ("tally: no UNREAD row lands in a body-shape class",
         sum(v for k, v in t.items() if not k.startswith("UNREAD_")) == 3 and sum(t.values()) == 5),
        ("204 bodyless stays CLEAN (nil body)", r204["clean_read"] and r204["outcome"] == NIL_BODY),
        ("206 bodyless stays HARD_ERROR, clean read",
         r206["clean_read"] and r206["outcome"] == ERR_REQUIRES_BODY),
        ("304 is a clean read; 301, 401 and None are not",
         is_clean_read(304) and not is_clean_read(301) and not is_clean_read(401)
         and not is_clean_read(None)),
        ("unread row carries the !! marker, clean rows do not",
         render_record(r404)[0].lstrip().startswith("!!")
         and not render_record(r204)[0].lstrip().startswith("!!")
         and not render_record(r206)[0].lstrip().startswith("!!")),
        ("aggregate notice NAMES the flagged kinds",
         "K404" in notice and "K500" in notice and "K204" not in notice
         and unread_lines([r204, r206, r200]) == []),
    ]
    print("  self-test: does the key-set answer reach the rendered table?")
    decl = {"properties", "properties.default"}
    kmis = mk("KMIS", 200, body, key_report(b'{"values": [{"properties": {"Default": 1}}]}', P, declared=decl))
    kcln = mk("KCLN", 200, body, key_report(b'{"values": [{"properties": {"default": 1}}]}', P, declared=decl))
    kuna = mk("KUNA", 200, body)
    kex = mk("KEX", 200, body, key_report(b'{"values": [{"a": 1, "surprise": 2}]}', P, declared={"a"}))
    tx = lambda r: "\n".join(render_record(r))
    nm += [
        ("case mismatch pairs are printed in the row text",
         "properties.default" in tx(kmis) and "properties.Default" in tx(kmis) and "case=1" in tx(kmis)),
        ("compared-clean is visible and says clean", "KEYS_COMPARED_CLEAN" in tx(kcln)),
        ("clean vs unanswered vs mismatch are three different cells",
         len({key_cell(kmis["key_check"]), key_cell(kcln["key_check"]), key_cell(kuna["key_check"])}) == 3
         and "KEYS_UNANSWERED__no_readable_200_body" in tx(kuna)),
        ("key sent-not-declared names are printed", "surprise" in tx(kex)),
    ]
    print("  self-test: does the denominator assertion cover probed + skipped?")
    good_ok, good_txt = population_line(23, 13, 36)
    lost_ok, _ = population_line(23, 12, 36)
    over_ok, _ = population_line(23, 14, 36)
    nm += [
        ("23 + 13 = 36 passes and prints all three numbers",
         good_ok and "23 probed" in good_txt and "13 skipped" in good_txt and "of 36" in good_txt),
        ("a silently missing skipped kind fails", not lost_ok),
        ("a double-counted kind fails", not over_ok),
        ("total is counted from the files, nonzero", count_definitions() > 0),
    ]
    for name, good in nm:
        arms += 1
        if not good:
            ok = False
        print("    %-4s %s" % ("ok  " if good else "FAIL", name))
    print()
    distinct = {classify(st, raw) for _, st, raw, _ in cases}
    print("    distinct outcomes produced: %d (need >= 5 for the classes exercised here)" % len(distinct))
    if len(distinct) < 5:
        print("    FAIL: the classifier collapses outcomes it must separate")
        ok = False
    arms += 1
    # A populated object and an object holding an empty list must NOT collapse: the second is
    # how a collection says "no resources", which is a normal body and not an empty response.
    if classify(200, b'{"values":[]}') != classify(200, b'{"values":[1]}'):
        print("    FAIL: a collection's empty list must classify as NORMAL, like any other body")
        ok = False
    arms += 1
    # A self-test that silently skips arms must not report success: the count is a literal.
    print("    arms executed: %d (expected %d)" % (arms, EXPECTED_ARMS))
    if arms != EXPECTED_ARMS:
        print("    FAIL: arm count differs -- an arm was skipped or added without updating EXPECTED_ARMS")
        ok = False
    print("  self-test: %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def probeable_paths(restdefs="restdefinitions"):
    """Derived from the definitions, never hardcoded, so this stays correct as they change."""
    try:
        import yaml
    except ImportError:
        sys.stderr.write("PyYAML is required to read the definitions\n")
        sys.exit(9)
    free, blocked = [], []
    for f in sorted(glob.glob(os.path.join(restdefs, "**", "*.yaml"), recursive=True)):
        d = yaml.safe_load(open(f)) or {}
        res = (d.get("spec") or {}).get("resource") or {}
        kind = res.get("kind", "?")
        fb = [v for v in (res.get("verbsDescription") or []) if v.get("action") == "findby"]
        if not fb:
            blocked.append((kind, None, ["no findby declared"]))
            continue
        path = fb[0].get("path", "")
        extra = [p for p in re.findall(r"\{([^}]+)\}", path) if p != "projectId"]
        (blocked if extra else free).append((kind, path, extra))
    return free, blocked


def _schema_keys(node, oas, prefix="", depth=0, seen=None):
    """Flattened dotted property names a schema declares. Bounded, and $ref-cycle safe."""
    if depth > 6 or not isinstance(node, dict):
        return set()
    seen = seen or set()
    ref = node.get("$ref")
    if ref:
        if ref in seen:
            return set()
        seen = seen | {ref}
        target = oas
        for part in ref.lstrip("#/").split("/"):
            target = (target or {}).get(part) if isinstance(target, dict) else None
        return _schema_keys(target, oas, prefix, depth + 1, seen)
    if node.get("type") == "array" or "items" in node:
        return _schema_keys(node.get("items"), oas, prefix, depth + 1, seen)
    out = set()
    for name, sub in (node.get("properties") or {}).items():
        dotted = prefix + name
        out.add(dotted)
        out |= _schema_keys(sub, oas, dotted + ".", depth + 1, seen)
    return out


def _body_keys(value, prefix="", depth=0):
    """Flattened dotted keys actually present. Lists contribute their elements' keys."""
    if depth > 6:
        return set()
    out = set()
    if isinstance(value, dict):
        for k, v in value.items():
            out.add(prefix + k)
            out |= _body_keys(v, prefix + k + ".", depth + 1)
    elif isinstance(value, list):
        for v in value[:25]:
            out |= _body_keys(v, prefix, depth + 1)
    return out


def _resolve(node, oas, depth=0, seen=None):
    """Follow $ref to a concrete schema. Cycle-safe."""
    seen = seen or set()
    while isinstance(node, dict) and "$ref" in node and depth < 8:
        ref = node["$ref"]
        if ref in seen:
            return None
        seen = seen | {ref}
        target = oas
        for part in ref.lstrip("#/").split("/"):
            target = target.get(part) if isinstance(target, dict) else None
        node, depth = target, depth + 1
    return node


def item_schema_keys(path, oas_dir="openapi"):
    """The property names the ITEM schema declares for this collection path's GET.

    Item-level on purpose: the question is whether the vendor sends the resource FIELD names
    the document declares, so a wrapper key like `values` is noise. Resolved against EVERY
    document rather than the one a definition names, so which document holds a path is a
    result rather than an assumption.
    """
    for f in sorted(glob.glob(os.path.join(oas_dir, "*.json"))):
        try:
            oas = json.load(open(f))
        except Exception:
            continue
        op = ((oas.get("paths") or {}).get(path) or {}).get("get")
        if not op:
            continue
        for code in ("200", 200):
            resp = ((op.get("responses") or {}).get(code)) or {}
            for _ct, media in (resp.get("content") or {}).items():
                sch = _resolve(media.get("schema"), oas)
                if not isinstance(sch, dict):
                    continue
                # the item schema is either the array's items, or the items of the first
                # array-valued property (the `values` / `value` wrapper shape)
                cand = None
                if sch.get("type") == "array" or "items" in sch:
                    cand = _resolve(sch.get("items"), oas)
                else:
                    for _name, sub in (sch.get("properties") or {}).items():
                        sub = _resolve(sub, oas)
                        if isinstance(sub, dict) and (sub.get("type") == "array" or "items" in sub):
                            cand = _resolve(sub.get("items"), oas)
                            break
                if isinstance(cand, dict) and cand.get("properties"):
                    return _flat_schema(cand, oas), os.path.basename(f)
    return set(), None


def _flat_schema(node, oas, prefix="", depth=0, seen=None):
    """Dotted property names a schema declares, at every depth.

    Flattened on purpose. Aruba wraps each item as {metadata, status, properties}, so the
    resource field names -- the ones a casing difference would show up in -- are NESTED. A
    top-level-only comparison would find the three envelope keys agreeable and miss the drift
    entirely, reporting a clean bill from a check that never looked where the names live.
    """
    node = _resolve(node, oas)
    if depth > 6 or not isinstance(node, dict):
        return set()
    if node.get("type") == "array" or "items" in node:
        # an array contributes its elements' names, with no index in the path
        return _flat_schema(node.get("items"), oas, prefix, depth + 1, seen)
    out = set()
    # MEASURED: these documents wrap almost every nested object as {"allOf": [...], "nullable": true}
    # -- 485 occurrences, all in network-provider and storage-provider. Without descending into
    # allOf the declared set is just the three envelope keys, and the comparison reports a clean
    # bill from a check that never reached where the field names live.
    for member in (node.get("allOf") or []):
        out |= _flat_schema(member, oas, prefix, depth + 1, seen)
    for name, sub in (node.get("properties") or {}).items():
        dotted = prefix + name
        out.add(dotted)
        out |= _flat_schema(sub, oas, dotted + ".", depth + 1, seen)
    return out


def _flat_body(value, prefix="", depth=0):
    """Dotted keys actually present, at every depth, with no array indices."""
    if depth > 6:
        return set()
    out = set()
    if isinstance(value, dict):
        for k, v in value.items():
            out.add(prefix + k)
            out |= _flat_body(v, prefix + k + ".", depth + 1)
    elif isinstance(value, list):
        for v in value[:25]:
            out |= _flat_body(v, prefix, depth + 1)
    return out


def _items_of(body):
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for k in ("values", "value", "items", "data", "results"):
            if isinstance(body.get(k), list):
                return body[k]
    return None


def key_report(raw, path, declared=None, oas_dir="openapi"):
    """Opportunistic: only meaningful when the body carried items.

    `declared` is injectable so the pairing logic can be controlled without depending on
    whichever document happens to contain a mixed-case name.
    """
    try:
        body = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
    except Exception:
        return {"keys": "KEYS_UNANSWERED__body_did_not_parse"}
    items = _items_of(body)
    # A collection with no items cannot speak to field names. Say so rather than agreeing.
    if not items:
        return {"keys": "KEYS_UNANSWERED__zero_items_present", "item_count": 0}
    doc = None
    if declared is None:
        declared, doc = item_schema_keys(path, oas_dir)
    if not declared:
        return {"keys": "KEYS_UNANSWERED__no_declared_item_schema", "item_count": len(items)}
    actual = set()
    for it in items[:25]:
        if isinstance(it, dict):
            actual |= _flat_body(it)
    lower_actual = {k.lower(): k for k in actual}
    # THE #1064 SHAPE. Without pairing these appear as two unrelated facts -- a key the
    # vendor sent that nobody declared, and a key that was declared and never arrived.
    case_mismatch = sorted((d, lower_actual[d.lower()]) for d in declared
                           if d not in actual and d.lower() in lower_actual)
    paired = {d for d, _ in case_mismatch} | {a for _, a in case_mismatch}
    return {"keys": "KEYS_COMPARED", "item_count": len(items), "oas_doc": doc,
            "declared": len(declared), "actual": len(actual),
            "case_mismatch": case_mismatch,
            "sent_not_declared": sorted(actual - declared - paired)[:12],
            "declared_not_sent": sorted(declared - actual - paired)[:12]}


def read_token(context, secret, ns, token_file):
    """Never printed, never passed on a command line, never written to disk by us."""
    try:
        out = subprocess.run(
            ["kubectl", "--context", context, "get", "secret", secret, "-n", ns,
             "-o", "jsonpath={.data.token}"],
            capture_output=True, timeout=30)
        if out.returncode == 0 and out.stdout.strip():
            t = base64.b64decode(out.stdout.strip()).decode().strip()
            if t:
                return t, "secret %s/%s" % (ns, secret)
    except Exception:
        pass
    if token_file and os.path.isfile(token_file):
        try:
            t = open(token_file).read().strip()
        except OSError:
            return None, None
        if t:
            return t, "file %s" % token_file
    return None, None


def fetch(api, path, project, token, api_version="1.0"):
    url = api.rstrip("/") + path.replace("{projectId}", project) + "?api-version=" + api_version
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", "Bearer " + token)
    # Generic client name on purpose: no user, project or host identity goes to the vendor.
    req.add_header("User-Agent", "krateo-kog-probe")
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            raw, status, hdrs = r.read(), r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        raw, status, hdrs = e.read(), e.code, dict(e.headers)
    except Exception as e:
        return {"error": type(e).__name__ + ": " + str(e)[:120]}
    # Content-Length ABSENT is a different fact from Content-Length: 0 -- a chunked response
    # sends no length. Keep the distinction instead of defaulting it to zero.
    cl = next((v for k, v in hdrs.items() if k.lower() == "content-length"), None)
    ct = next((v for k, v in hdrs.items() if k.lower() == "content-type"), None)
    first = None
    m = re.search(rb"\S", raw or b"")
    if m:
        first = m.group(0).decode("latin-1")
    rec = {"status": status, "content_length_header": cl, "content_type": ct,
           "raw_len": len(raw or b""), "first_non_ws_byte": first,
           "body_shape": classify(status, raw), "clean_read": is_clean_read(status),
           "outcome": read_outcome(status, raw), "head": (raw or b"")[:120].decode("utf-8", "replace")}
    # Same request, second question: do the names the vendor SENDS match the ones declared?
    rec["key_check"] = key_report(raw, path) if (raw and status == 200) else {
        "keys": "KEYS_UNANSWERED__no_readable_200_body"}
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true",
                    help="drive the classifier over constructed inputs; no network, no token")
    ap.add_argument("--out", default=None, help="write the full records as JSON here")
    a = ap.parse_args()

    if a.self_test:
        return self_test()

    # The self-test always runs first: an instrument reports nothing before its control fires.
    if self_test() != 0:
        sys.stderr.write("refusing to probe: the classifier failed its own control\n")
        return 1
    print()

    project = os.environ.get("ARUBA_PROJECT")
    if not project:
        sys.stderr.write("set ARUBA_PROJECT -- there is no default: this talks to a real account\n")
        return 2
    api = os.environ.get("ARUBA_API", "https://api.arubacloud.com")
    token, src = read_token(os.environ.get("KUBE_CONTEXT", "kind-aruba-110"),
                            os.environ.get("ARUBA_TOKEN_SECRET", "arubacloud-token"),
                            os.environ.get("ARUBA_TOKEN_SECRET_NS", "default"),
                            os.environ.get("ARUBA_TOKEN_FILE", "/tmp/aruba.token"))
    if not token:
        sys.stderr.write("no usable token: the secret did not yield one and the token file is missing, empty or unreadable\n")
        return 2
    print("  token source: %s (%d bytes, value never printed)" % (src, len(token)))

    free, blocked = probeable_paths()
    print("  probeable with a project id alone : %d" % len(free))
    print("  needs a parent resource first     : %d  (SKIPPED, listed below)" % len(blocked))
    print()

    records = []
    print(HEADER)
    for kind, path, _ in free:
        r = fetch(api, path, project, token)
        r.update({"kind": kind, "path": path})
        records.append(r)
        for line in render_record(r):
            print(line)

    counts = tally(records)
    print()
    print("  === outcome tally over %d probed kinds (UNREAD_* rows are not body-shape evidence) ===" % len(free))
    for k in sorted(counts):
        print("      %-44s %d" % (k, counts[k]))
    # Assert the DENOMINATOR over the WHOLE population, not merely the probed half: a run that
    # lost a skipped kind would otherwise print a clean tally.
    accounted = sum(counts.values())
    pop_ok, pop_txt = population_line(accounted, len(blocked), count_definitions())
    print("      " + pop_txt)
    if accounted != len(free):
        pop_ok = False
        print("      WARNING: %d probed kind(s) have no tallied record" % (len(free) - accounted))
    if not pop_ok:
        print("      WARNING: the tally above does not cover the whole population")

    notice = unread_lines(records)
    if notice:
        print()
        for line in notice:
            print(line)

    if blocked:
        print()
        print("  === SKIPPED, needs a parent resource (never silently dropped) ===")
        for kind, path, extra in blocked:
            print("      %-24s blocked by %s" % (kind, "{" + ",".join(extra) + "}"))

    if a.out:
        with open(a.out, "w") as fh:
            json.dump({"project_redacted": True, "api": api, "records": records,
                       "skipped": [{"kind": k, "blocked_by": e} for k, _, e in blocked]}, fh, indent=2)
        print()
        print("  full records: %s" % a.out)
    return 0 if pop_ok else 1


if __name__ == "__main__":
    sys.exit(main())
