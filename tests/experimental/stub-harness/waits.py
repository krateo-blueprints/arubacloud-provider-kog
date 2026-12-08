"""Waiting on a CONDITION, not on a clock. Imported by control.py and the #201 driver; the
self-test in capture.py exercises it with a fake clock (no sleeping, no cluster).

The failure this replaces (#241): `"/alertRules?" in r["path"] + "?"` appends the very `?` it
searches for, so it was `"/alertRules" in r["path"]`, matched every sub-path, and a fixed
`sleep(8)` stood in for "the request I need has arrived".
"""
import time


def is_request(r, method, path_suffix, query_has=None):
    """True when record r is `method` on a path that ENDS WITH path_suffix exactly (so
    /alertRules does not match /alertRules/abc or /alertRulesX), and, if query_has is given, the
    raw query contains it."""
    return (r.get("method") == method and r.get("path", "").endswith(path_suffix)
            and (query_has is None or query_has in (r.get("raw_query") or "")))


def wait_until(fetch, pred, timeout=120.0, step=4.0, clock=time.monotonic, sleep=time.sleep):
    """Poll fetch() (a list of records) until pred(records) is true. Returns (records, met).
    `met` False means the TIMEOUT fired: the caller must treat that as 'the condition never held',
    never as 'nothing was sent'. pred is evaluated once more after the deadline, so a request that
    lands during the last sleep is not lost."""
    end = clock() + timeout
    while True:
        recs = fetch()
        if pred(recs):
            return recs, True
        if clock() >= end:
            return recs, False
        sleep(step)


def parse_stub_log(text):
    """The stub's log as RECORDS. The stub is threaded and print() writes the text and the newline
    separately, so two records can land on one line: decode every JSON object on a line. A fragment
    that does not decode raises; it is never skipped (a skipped record is a missed request), and a
    count of the string "method" in the text is not a count of requests (#241 item 4)."""
    import json
    dec, recs = json.JSONDecoder(), []
    for x in text.splitlines():
        i = 0
        while i < len(x):
            if x[i] != "{":
                raise ValueError(f"stub log has an undecodable fragment: {x[i:i + 80]!r}")
            r, i = dec.raw_decode(x, i)
            recs.append(r)
    return recs


def create_followed_findby(recs, list_suffix="/alertRules"):
    """True when the log holds a findby (GET on the collection) and, LATER, the create (POST on the
    collection): the two requests the capture is for. Two records of any kind do not satisfy it."""
    for i, r in enumerate(recs):
        if is_request(r, "GET", list_suffix):
            return any(is_request(q, "POST", list_suffix) for q in recs[i + 1:])
    return False


def deploy_available(deploy_json_text, name_has):
    """True when a Deployment whose name contains `name_has` reports availableReplicas >= 1. A name
    in `get deploy -o name` is existence, not readiness. Unparseable input is False, never True."""
    import json
    try:
        items = json.loads(deploy_json_text)["items"]
    except (ValueError, KeyError, TypeError):
        return False
    return any(name_has in (i.get("metadata") or {}).get("name", "")
               and ((i.get("status") or {}).get("availableReplicas") or 0) >= 1 for i in items)
