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
