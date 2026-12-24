#!/usr/bin/env python3
"""#243 / #247: the SAME stub-harness run at two rest-dynamic-controller versions, and the diff.

    heavy.sh python3 v1110_compare.py drive REPO OUTROOT [OLD NEW]    # OLD/NEW default 1.8.3 1.11.0
    python3 -I v1110_compare.py compare OUT_OLD OUT_NEW [--json-out F]  # offline, no cluster
    python3 -I v1110_compare.py --self-test

Measuring a version is not adopting it: `drive` sets PRUNE_KINDS_OASGEN to the SUBJECT version for
prune_kinds.py and never touches OASGEN_VERSION in validate.yaml or scripts/pins.env.

`drive`, per version, on its OWN cluster (kog-v1110-<n>, so it cannot collide with another session's):
    prune_kinds.py up + run on every kind in the table (+ Image, the positive control), then the
    image-pin guard (prune_capture.check_image_pin with an EXPLICIT pin = the subject version; its line
    is written to OUT/image-pin.txt, a VOID message too, verbatim), then teardown and its verification.
    A guard VOID stops the whole run; nothing is worked around.

`compare` reads two run directories and prints, per kind: what each PUT lost (in the POST, absent from
the PUT), whether the PUT carries a `properties` key, every UpdateBody* condition verbatim, the
UnmodelledKeysPresent Event text verbatim and what it names against what the first PUT body holds.
The headline is the pruned-set DIFF between the two versions; any difference is a regression.

      exit 0  pruned sets identical on every kind, both runs non-VOID
      exit 1  at least one kind's pruned set (or `properties`-key bit) differs
      exit 2  VOID (a run has no update/POST for a kind, or a credential-named field is unredacted)
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import harness  # noqa: E402

UNMODELLED = "UnmodelledKeysPresent"
CLAIM_RE = re.compile(r"sends each of these fields WHOLE -- (.*?)\. Whether", re.S)


def parse_claim(msg):
    """'spec.metadata: id, project, uri' -> ['metadata.id', 'metadata.project', 'metadata.uri'].
    None if the message has no such sentence (a different text is a finding, not an error)."""
    m = CLAIM_RE.search(msg or "")
    if not m:
        return None
    out = []
    for grp in m.group(1).split(";"):
        head, _, keys = grp.partition(":")
        head = head.strip()
        head = head[len("spec."):] if head.startswith("spec.") else head
        out += [f"{head}.{k.strip()}" if head else k.strip() for k in keys.split(",") if k.strip()]
    return out


def dig(body, dotted):
    cur = body
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def unmodelled_events(events, name):
    return [e for e in events if e.get("reason") == UNMODELLED
            and (e.get("involvedObject") or e.get("regarding") or {}).get("name") == name]


def judge_run(out):
    """-> (code, {kind: verdict dict}) for one run directory, with the Event text and body bit added."""
    import capture
    import prune_kinds_compare as pkc
    import prune_capture as pc
    from prune_kinds import ALL
    recs = capture.load(os.path.join(out, "requests.jsonl"))
    bad = capture.leaks(recs)
    if bad:
        print("VOID: credential-named field(s) not redacted:", ", ".join(bad))
        return 2, {}
    expected = pc.derive_expected()
    ev = json.load(open(os.path.join(out, "events.json")))
    events = ev.get("items", ev) if isinstance(ev, dict) else ev
    res, gen_void = {}, []
    for t in ALL:
        p = os.path.join(out, "cr-live", t["kind"] + ".json")
        live = json.load(open(p)) if os.path.exists(p) and os.path.getsize(p) else None
        # #253: the conditions in a saved CR are a verdict about a known spec only if the generations agree.
        # A mismatch VOIDs the run (a run is not comparable if a CR's verdict is about another spec); an
        # absent observedGeneration is NOT an error (the stamp is withheld on a non-converged pass).
        gstate = None
        if live is not None:
            try:
                gstate = harness.attribute_generation(live, f"{os.path.basename(out.rstrip('/'))}/{t['kind']}")[0]
            except harness.Void as e:
                gen_void.append(str(e))
        v = pkc.judge(t["kind"], t, recs, expected, live, events)
        v["generation"] = gstate
        if v["verdict"] not in ("VOID", "NOT_APPLICABLE"):
            name = t["spec"]["metadata"]["name"]
            pat = pkc.coll_re(t["coll"])
            puts = [r for r in recs if pat.match(r["path"]) and r["method"] in ("PUT", "PATCH")]
            v["n_puts"] = len(puts)
            v["first_put_body"] = puts[0]["body"]
            msgs = [(e.get("message") or e.get("note") or "") for e in unmodelled_events(events, name)]
            v["unmodelled_texts"] = msgs
            claims = [parse_claim(m) for m in msgs]
            v["unmodelled_claims"] = claims
            v["claim_vs_first_put"] = [
                None if c is None else {k: dig(puts[0]["body"], k) for k in c} for c in claims]
            v["claim_vs_any_put"] = [
                None if c is None else {k: any(dig(r["body"], k) for r in puts) for k in c} for c in claims]
        res[t["kind"]] = v
    if gen_void:
        print(f"VOID: {len(gen_void)} CR(s) whose conditions describe a different spec than the one on the object: "
              + " | ".join(gen_void))
    code = 2 if gen_void or any(v["verdict"] == "VOID" for v in res.values()) else 0
    return code, res


def diff_runs(a, b):
    """The headline. Per kind: pruned-set difference, `properties`-bit difference, condition difference."""
    rows = []
    for k in a:
        x, y = a[k], b.get(k)
        if y is None or "dropped" not in x or "dropped" not in y:
            rows.append({"kind": k, "status": "NOT_COMPARABLE",
                         "why": f"old={x.get('verdict')} new={(y or {}).get('verdict')}"})
            continue
        r = {"kind": k, "status": "SAME",
             "old_dropped": sorted(x["dropped"]), "new_dropped": sorted(y["dropped"]),
             "only_old": sorted(set(x["dropped"]) - set(y["dropped"])),
             "only_new": sorted(set(y["dropped"]) - set(x["dropped"])),
             "properties_key": (x["put_has_properties_key"], y["put_has_properties_key"]),
             "conditions": (x["update_body_conditions"], y["update_body_conditions"])}
        if r["only_old"] or r["only_new"] or r["properties_key"][0] != r["properties_key"][1]:
            r["status"] = "DIFFERENT"
        rows.append(r)
    return rows


def show(a, b, rows, label_a, label_b):
    diff = [r for r in rows if r["status"] == "DIFFERENT"]
    nc = [r for r in rows if r["status"] == "NOT_COMPARABLE"]
    print(f"HEADLINE: pruned set {label_a} vs {label_b}: {len(rows) - len(diff) - len(nc)} kinds identical, "
          f"{len(diff)} DIFFERENT, {len(nc)} not comparable (of {len(rows)})")
    for r in diff:
        print(f"  DIFFERENT {r['kind']}: only at {label_a}: {r['only_old'] or 'none'}; only at {label_b}: "
              f"{r['only_new'] or 'none'}; properties key {r['properties_key']}")
    for r in nc:
        print(f"  NOT COMPARABLE {r['kind']}: {r['why']}")
    for r in rows:
        k = r["kind"]
        print(f"== {k}: {r['status']}")
        if r["status"] == "NOT_COMPARABLE":
            continue
        for lab, v in ((label_a, a[k]), (label_b, b[k])):
            print(f"   [{lab}] dropped={sorted(v['dropped'])} properties_key={v['put_has_properties_key']} "
                  f"census_verdict={v['verdict']} event(UpdateBodyPruned)={v['event']} "
                  f"annotation={v['annotation']}")
            print(f"   [{lab}] UpdateBody* conditions: "
                  f"{json.dumps(v['update_body_conditions']) if v['update_body_conditions'] else 'none'}")
            for m, c, f1, fa in zip(v["unmodelled_texts"], v["unmodelled_claims"],
                                    v["claim_vs_first_put"], v["claim_vs_any_put"]):
                print(f"   [{lab}] {UNMODELLED} (verbatim): {m!r}")
                print(f"   [{lab}]   names {c}; present in first PUT: {f1}; in ANY PUT: {fa}")
            if not v["unmodelled_texts"]:
                print(f"   [{lab}] no {UNMODELLED} Event for this CR")
    same = [k for k in a if k in b and a[k].get("unmodelled_texts") and
            a[k]["unmodelled_texts"] == b[k].get("unmodelled_texts")]
    print(f"{UNMODELLED} text byte-identical across the two versions on {len(same)} kind(s): {same}")
    for lab, run_ in ((label_a, a), (label_b, b)):
        gs = [v.get("generation") for v in run_.values()]
        print(f"[{lab}] generation attribution: {gs.count(harness.GEN_VERIFIED)} verified, "
              f"{gs.count(harness.GEN_UNVERIFIABLE)} not-converged (no stamp, by design), "
              f"{gs.count(None)} without a saved CR, of {len(gs)}; {harness.GEN_LIMIT}")
    for lab, run_ in ((label_a, a), (label_b, b)):
        fires = [k for k, v in run_.items() if v.get("unmodelled_texts")]
        mis = [k for k, v in run_.items() for f in v.get("claim_vs_first_put", []) if f and not any(f.values())]
        print(f"[{lab}] {UNMODELLED} Events on {len(fires)} kinds; kinds whose Event names ONLY fields absent "
              f"from the first PUT: {sorted(set(mis))}")


def compare(out_a, out_b, json_out=None):
    ca, a = judge_run(out_a)
    cb, b = judge_run(out_b)
    if ca == 2 or cb == 2:
        return 2
    la, lb = os.path.basename(out_a.rstrip("/")), os.path.basename(out_b.rstrip("/"))
    rows = diff_runs(a, b)
    show(a, b, rows, la, lb)
    if json_out:
        json.dump({"a": a, "b": b, "diff": rows}, open(json_out, "w"), indent=1, default=list)
    return 1 if any(r["status"] != "SAME" for r in rows) else 0


# ------------------------------------------------------------------ drive
def sh(*a, env=None, check=True):
    print("+", " ".join(a)[:200], flush=True)
    r = subprocess.run(a, env=env)
    if r.returncode and check:
        raise SystemExit(f"failed ({r.returncode}): {a[:4]}")
    return r.returncode


def drive(repo, outroot, versions):
    import prune_capture as pc
    import condition_capture as cc
    pk = os.path.join(HERE, "prune_kinds.py")
    for n, ver in enumerate(versions):
        cl = f"kog-v1110-{n}"
        env = dict(os.environ, PRUNE_KINDS_CLUSTER=cl, PRUNE_KINDS_OASGEN=ver)
        out = os.path.join(outroot, ver)
        os.makedirs(out, exist_ok=True)
        void = None
        try:
            sh("python3", pk, "up", repo, env=env)
            sh("python3", pk, "run", repo, out, env=env, check=False)   # collect what exists even on a timeout
            try:
                line = pc.check_image_pin(cc.Kube(f"kind-{cl}"), pin=ver)
            except pc.Void as e:
                line, void = str(e), str(e)
            open(os.path.join(out, "image-pin.txt"), "w").write(line + "\n")
            print("IMAGE PIN GUARD", ver, "->", line, flush=True)
        finally:
            sh("python3", pk, "down", env=env, check=False)
        if void:
            raise SystemExit(f"image-pin guard VOID at {ver}: stopped, nothing worked around")


# ------------------------------------------------------------------ self-test
def self_test():
    fails = []

    def arm(name, ok, detail=""):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            fails.append(name)
    msg = ("the vendor holds keys this CR does not express. An update sends each of these fields WHOLE -- "
           "spec.metadata: id, project, uri. Whether the vendor then drops the keys ...")
    arm("claim parsed to dotted body paths", parse_claim(msg) == ["metadata.id", "metadata.project", "metadata.uri"])
    arm("two groups are split on ';'", parse_claim("x sends each of these fields WHOLE -- spec.a: p; spec.b.c: q, r. Whether")
        == ["a.p", "b.c.q", "b.c.r"])
    arm("a message without the sentence parses to None, not []", parse_claim("something else") is None)
    body = {"metadata": {"name": "n", "location": {"value": "L"}}, "properties": {"x": 1}}
    arm("dig finds present and absent paths", dig(body, "metadata.name") and not dig(body, "metadata.id")
        and dig(body, "metadata.location.value") and not dig(body, "properties.x.y"))
    mk = lambda d, pk=False: {"dropped": d, "put_has_properties_key": pk, "update_body_conditions": []}
    same = diff_runs({"K": mk(["a"])}, {"K": mk(["a"])})
    arm("identical sets -> SAME", same[0]["status"] == "SAME")
    arm("a leaf only at the new version -> DIFFERENT and named",
        diff_runs({"K": mk(["a"])}, {"K": mk(["a", "b"])})[0]["only_new"] == ["b"])
    arm("a leaf only at the old version -> DIFFERENT and named",
        diff_runs({"K": mk(["a", "b"])}, {"K": mk(["a"])})[0]["only_old"] == ["b"])
    arm("same leaves, `properties` key flips -> DIFFERENT",
        diff_runs({"K": mk(["a"], False)}, {"K": mk(["a"], True)})[0]["status"] == "DIFFERENT")
    arm("a VOID kind is NOT_COMPARABLE, never SAME",
        diff_runs({"K": {"verdict": "VOID"}}, {"K": mk([])})[0]["status"] == "NOT_COMPARABLE")
    ev = os.path.join(HERE, "evidence-v1110")
    pair = [os.path.join(ev, v) for v in ("1.8.3", "1.11.0")]
    if all(os.path.exists(os.path.join(p, "requests.jsonl")) for p in pair):
        import io
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            ca, a = judge_run(pair[0])
            cb, b = judge_run(pair[1])
        arm("evidence-v1110: both runs non-VOID, all 15 kinds judged", ca == 0 and cb == 0 and len(a) == len(b) == 15)
        arm("evidence-v1110: the control fired at 1.8.3 (an Event naming fields absent from the first PUT)",
            any(f and not any(f.values()) for v in a.values() for f in v.get("claim_vs_first_put", [])))
        arm("evidence-v1110: the pruned set is identical on all 15 kinds, and so is the `properties`-key bit",
            all(not r["only_old"] and not r["only_new"] and r["properties_key"][0] == r["properties_key"][1]
                for r in diff_runs(a, b)))
        arm("evidence-v1110: every judged kind carries a generation state; both 'verified' and 'not-converged' occur",
            all(v["generation"] in (harness.GEN_VERIFIED, harness.GEN_UNVERIFIABLE) for v in a.values())
            and {v["generation"] for v in a.values()} == {harness.GEN_VERIFIED, harness.GEN_UNVERIFIABLE})
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp(prefix="v1110-selftest-")
        try:
            mm = os.path.join(tmp, "mm")
            shutil.copytree(pair[0], mm)
            p_img = os.path.join(mm, "cr-live", "Image.json")
            cr = json.load(open(p_img))
            cr["status"]["observedGeneration"] = cr["metadata"]["generation"] + 1
            json.dump(cr, open(p_img, "w"))
            err = io.StringIO()
            with contextlib.redirect_stdout(err), contextlib.redirect_stderr(io.StringIO()):
                cm, _ = judge_run(mm)
                cmp_code = compare(mm, pair[1])
            arm("planted mismatch on ONE kind (Image: generation 1, observed 2) -> judge_run is VOID (2), and so is compare",
                cm == 2 and cmp_code == 2, f"judge_run={cm} compare={cmp_code}")
            arm("... the VOID names that CR, and only that one",
                "Image: metadata.generation=1 but status.observedGeneration=2" in err.getvalue()
                and err.getvalue().count("metadata.generation=1 but") == 2)    # judge_run's, then compare()'s
            ab = os.path.join(tmp, "ab")
            shutil.copytree(pair[0], ab)
            for k in a:
                p_k = os.path.join(ab, "cr-live", k + ".json")
                c = json.load(open(p_k))
                c.get("status", {}).pop("observedGeneration", None)
                json.dump(c, open(p_k, "w"))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ca2, a2 = judge_run(ab)
            arm("observedGeneration ABSENT on every CR -> NOT a VOID; every kind reads not-converged",
                ca2 == 0 and {v["generation"] for v in a2.values()} == {harness.GEN_UNVERIFIABLE}, f"code={ca2}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        import prune_capture as pc
        import prune_kinds_compare as pkc
        arm("evidence-v1110: at BOTH versions every kind's PUT lost exactly the wire-anchored census paths (typed in prune_capture.CENSUS) and nothing else",
            all(x["verdict"] == "AGREES" and all(any(pkc.under(d, c) for c in pc.CENSUS.get(k, ())) for d in x["dropped"])
                and all(pkc.census_state(x["rows"], c)[0] == "PRUNED" for c in pc.CENSUS.get(k, ()))
                for run_ in (a, b) for k, x in run_.items()))
        arm("evidence-v1110: the UnmodelledKeysPresent text is byte-identical at both versions on every kind, and each "
            "names only fields the first PUT does not hold (as it says: the keys the vendor was not sent)",
            all(a[k]["unmodelled_texts"] == b[k]["unmodelled_texts"] and len(b[k]["unmodelled_texts"]) == 1
                and not any(b[k]["claim_vs_first_put"][0].values()) for k in b))
        arm("evidence-v1110: no UpdateBody* condition exists at 1.8.3; at 1.11.0 SecurityRule and VpnRoute read "
            "UpdateBodyComplete=True '0 of 5 ...' while their PUT lost the whole properties section",
            all(not v["update_body_conditions"] for v in a.values())
            and all(b[k]["update_body_conditions"][0]["status"] == "True" and b[k]["update_body_conditions"][0]["message"].startswith("0 of ")
                    and b[k]["dropped"] and b[k]["put_has_properties_key"] is False for k in ("SecurityRule", "VpnRoute")))
        for v in ("1.8.3", "1.11.0"):
            t = open(os.path.join(ev, v, "image-pin.txt")).read()
            arm(f"evidence-v1110: the image-pin line at {v} is OK and names {v}",
                t.startswith("image pin OK:") and f"== pin {v};" in t)
    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["--self-test"]:
        sys.exit(self_test())
    if a[:1] == ["drive"] and len(a) in (3, 5):
        drive(a[1], a[2], a[3:5] or ["1.8.3", "1.11.0"])
    elif a[:1] == ["compare"] and len(a) in (3, 5):
        sys.exit(compare(a[1], a[2], a[4] if len(a) == 5 and a[3] == "--json-out" else None))
    else:
        sys.exit(__doc__)
