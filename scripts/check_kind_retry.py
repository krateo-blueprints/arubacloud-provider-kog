#!/usr/bin/env python3
"""Offline control for the kind bring-up retry in .github/workflows/validate.yaml.

GitHub's network cannot be made to fail on demand, so this drives the REAL workflow file:
it parses the `kind smoke test` job, finds the helm/kind-action steps, evaluates each
step's `if:` with a tiny evaluator (success(), failure(), steps.X.outcome == 'S', &&, ||)
against injected outcomes, and counts how many bring-up attempts run and what the job
concludes. continue-on-error is honoured: a failed step with it leaves the job green but
its `outcome` stays 'failure' -- the same split GitHub makes.

    python3 -I scripts/check_kind_retry.py          # run the controls

Exit 0 only if every control behaves; a miss exits 1. No bare assert (python -O).
"""
import copy
import json
import re
import sys

import yaml

WF = ".github/workflows/validate.yaml"
JOB = "smoke"
ATTEMPTS = 3
BRINGUP = "helm/kind-action"


def fail(msg):
    print("FAIL:", msg)
    sys.exit(1)


def evaluate(expr, outcomes, job_ok):
    e = expr.replace("success()", repr(job_ok)).replace("failure()", repr(not job_ok))
    e = re.sub(r"steps\.(\w+)\.outcome\s*==\s*'(\w+)'",
               lambda m: repr(outcomes.get(m.group(1), "skipped") == m.group(2)), e)
    e = e.replace("&&", " and ").replace("||", " or ")
    if re.search(r"[^\sTrueFalsandor()]", e):
        fail(f"evaluator cannot handle condition: {expr!r}")
    return bool(eval(e, {"__builtins__": {}}))  # input vetted by the regex above


def simulate(steps, bringup_results):
    """bringup_results: True/False per helm/kind-action execution, consumed in order."""
    outcomes, job_ok, ran, order = {}, True, 0, []
    it = iter(bringup_results)
    for st in steps:
        sid = st.get("id")
        cond = st.get("if")
        if cond is None:
            runs = job_ok
        else:
            runs = evaluate(cond, outcomes, job_ok)
            # GitHub wraps a condition with no status function in `success() &&`.
            if "failure()" not in cond and "success()" not in cond:
                runs = runs and job_ok
        if not runs:
            if sid:
                outcomes[sid] = "skipped"
            continue
        order.append(st.get("name"))
        if str(st.get("uses", "")).startswith(BRINGUP):
            ran += 1
            ok = next(it, None)
            if ok is None:
                fail("workflow ran more bring-up attempts than the control supplied")
        else:
            ok = True
        if sid:
            outcomes[sid] = "success" if ok else "failure"
        if not ok and not st.get("continue-on-error"):
            job_ok = False
    return job_ok, ran, outcomes, order


LITERALS = ("aruba-ci", "kindest/node")


def stray_literals(wf):
    """Raw cluster-name / node-image literals in the PARSED workflow outside the top-level
    env block (comments are not parsed, so they cannot trip this)."""
    body = {k: v for k, v in wf.items() if k != "env"}
    text = json.dumps(body, default=str)
    return [lit for lit in LITERALS if lit in text]


def main():
    wf = yaml.safe_load(open(WF))
    env = wf.get("env", {})
    if "aruba-ci" not in str(env.get("KIND_CLUSTER_NAME")) or "kindest/node" not in str(env.get("KIND_NODE_IMAGE")):
        fail("env block lacks KIND_CLUSTER_NAME / KIND_NODE_IMAGE")
    stray = stray_literals(wf)
    print("raw literals outside env:", stray)
    if stray:
        fail(f"raw literal(s) outside the env block: {stray}")
    for what, add in (("node-image", " kindest/node:v1.36.4"), ("cluster-name", " --name aruba-ci")):
        planted = copy.deepcopy(wf)
        planted["jobs"][JOB]["steps"][-1]["run"] += add
        if not stray_literals(planted):
            fail(f"plant ({what} literal re-added) was NOT detected")
    print("plants detected: node-image literal, cluster-name literal")
    job = wf["jobs"][JOB]
    if job.get("name") != "kind smoke test":
        fail(f"job name is {job.get('name')!r}; the required check needs 'kind smoke test'")
    steps = job["steps"]
    n_uses = sum(1 for s in steps if str(s.get("uses", "")).startswith(BRINGUP))
    if n_uses != ATTEMPTS:
        fail(f"expected {ATTEMPTS} {BRINGUP} steps, found {n_uses}")

    ok, n, out, order = simulate(steps, [False, False, True])
    print(f"fails-twice-then-succeeds: job_ok={ok} attempts_run={n} outcomes={out}")
    if not (ok and n == 3 and out.get("kind3") == "success"):
        fail("fails-twice-then-succeeds did not end green on attempt 3")

    ok, n, out, order = simulate(steps, [True])
    print(f"succeeds-first: job_ok={ok} attempts_run={n}")
    if not (ok and n == 1 and not any((o or "").startswith("Back off") for o in order)):
        fail("success on attempt 1 still retried")

    ok, n, out, order = simulate(steps, [False, True])
    print(f"fails-once-then-succeeds: job_ok={ok} attempts_run={n}")
    if not (ok and n == 2):
        fail("fails-once-then-succeeds wrong")

    ok, n, out, order = simulate(steps, [False] * 10)
    print(f"always-fails: job_ok={ok} attempts_run={n} (configured={ATTEMPTS}) outcomes={out}")
    if ok:
        fail("always-fails still left the job green")
    if n != ATTEMPTS:
        fail(f"always-fails ran {n} attempts, not exactly {ATTEMPTS}")
    later = [o for o in order if o in ("Install oasgen-provider", "Every RestDefinition reaches Ready")]
    if later:
        fail(f"steps after a failed bring-up still ran: {later}")

    coe = [(jn, s.get("name")) for jn, j in wf["jobs"].items() for s in j["steps"]
           if s.get("continue-on-error")]
    print("continue-on-error steps:", coe)
    allowed = {(JOB, "Create kind cluster"), (JOB, "Create kind cluster (attempt 2 of 3)")}
    if set(coe) != allowed:
        fail(f"continue-on-error outside bring-up attempts 1-2: {coe}")
    print("OK: all controls passed")


if __name__ == "__main__":
    main()
