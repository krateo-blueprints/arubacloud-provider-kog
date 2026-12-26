#!/usr/bin/env python3
"""Version pins that are restated rather than referenced (issue #205's last blind spot).

A pin written in several places drifts: nothing evaluates a sentence like "CI verifies on
kindest/node:v1.36.4" or a shell default like NODE_IMAGE="${NODE_IMAGE:-kindest/node:v1.36.4}".
Order of preference, and where each pin landed:

  1. SINGLE-SOURCE  scripts/pins.env holds the shell-side pins used by more than one script
                    (snowplow, authn, the curl probe image). This script fails if a consumer
                    re-declares a literal default, so the duplication cannot grow back.
                    chart/ carries the CHART_VERSION placeholder; this script fails on a literal.
  2. DERIVE         the authorities are read from where CI reads them: OASGEN_VERSION and
                    KIND_NODE_IMAGE from the `env:` block of .github/workflows/validate.yaml,
                    CORE_PROVIDER_VERSION from scripts/composition_rollup_probe.sh.
  3. CHECK          what cannot be collapsed (prose, shell defaults that must stay runnable
                    standalone, `uses:` refs across workflows) is compared to the authority,
                    and the finding names FILE:LINE.

A PIN is a value something is built or tested against now. A HISTORICAL record ("the pin was
0.67.0 until 2026-11-18", "measured at the 0.67.0 pin", validate.yaml's floor history, the
HISTORICAL_DOCS) is deliberately NOT matched: only present-tense assertion forms are. See
PROSE_FORMS. That is also why this is a finite list of forms and not a "find any version
number" sweep: the sweep would be wrong in exactly the direction that rewrites history.

    python3 -I scripts/check_pins.py [--root DIR]
    python3 -I scripts/check_pins.py --self-test

Exit codes:  0 clean   1 stale pin found   2 self-test failure / bad usage
             3 VOID: the instrument could not see what it is meant to check (an authority
               unreadable or ambiguous, zero files scanned, a pin class with zero hits).
               VOID is NOT clean: "found nothing" must never read as "all clean".
             4 refused to run under python -O.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

EXIT_OK, EXIT_STALE, EXIT_SELFTEST, EXIT_VOID, EXIT_OPT = 0, 1, 2, 3, 4

# Docs that are DATED EVIDENCE or a changelog. Same list as scripts/validate.py's
# HISTORICAL_DOCS (kept literal here so this script stands alone; the self-test asserts the
# two agree). They are scanned only for the forms in HISTORICAL_DOC_FORMS.
HISTORICAL_DOCS = ("docs/live-cluster-test.md", "docs/log.md",
                   "docs/oasgen-provider-evolution.md", "docs/release.md")

V = r"(\d+\.\d+\.\d+)"
WF_DIR = ".git" + "hub"   # the only dot-directory _walk descends into

# Present-tense assertions of the CURRENT oasgen-provider pin. Name -> (regex, group).
# THREE categories, not two: a PIN (built/tested against now), HISTORY (what was true then),
# and a FLOOR (present-tense, current, and legitimately NOT the pin: the README "Minimum"
# column's oasgen-provider row says 1.16.0 on purpose, with a stated rationale). Floors are
# never inferred from wording ("hard floor" also appears on rows that equal the pin); they are
# DECLARED with the marker below, and a declared line is skipped by every pin form. Also
# deliberately not matched: any `>= X` / `≥ X` statement, which is floor-shaped.
FLOOR_MARK = "<!-- pins:floor -->"
# A declared floor row: `| `ghcr.io/krateo-platformops/<component>` | <!-- pins:floor -->**X** |`.
# Floors are exempt from the pin forms, so nothing else compares them: the SAME component's
# floor restated in two documents must agree, or the exemption hides drift (usage.md said
# 0.84.0 while README said 0.52.0, because usage.md tracked the pin and was never declared).
FLOOR_ROW = re.compile(r"^\|\s*`ghcr\.io/krateo-platformops/([\w.-]+)`\s*\|\s*" +
                       re.escape(FLOOR_MARK) + r"\s*\*\*" + V + r"\*\*")
# Deliberately absent: "at the X pin", "the X pin", "was pinned", "X is now this repository's
# pin" -- evidence/history shapes whose version is allowed to differ from today's.
PROSE_FORMS = {
    "the-pin-is":      re.compile(r"\bthe pin is (?:now )?\W{0,3}" + V),
    "x-is-the-pin":    re.compile(V + r"\W{0,3} is the pin\b", re.I),
    "we-pin":          re.compile(r"\bwe pin (?:oasgen-provider )?" + V, re.I),
    "pinned-at":       re.compile(r"\bpinned at \W{0,3}" + V),
    "current-pin":     re.compile(r"\bcurrent pin:\W{0,3}" + V, re.I),
    "env-default":     re.compile(r"\bOASGEN_VERSION:-" + V),
    "upgrade-chart-to": re.compile(r"\bupgrade the provider chart to \*{0,2}" + V),
    "sh-is-the-pin":   re.compile(r"#\s*" + V + r" is the PIN\b"),
    "component-row":   re.compile(
        r"^\|[^|]*(?:ghcr\.io/krateo-platformops/(?:oasgen-provider|rest-dynamic-controller)"
        r"|charts/oasgen-provider)[^|]*\|\s*\*{0,2}" + V),
}
# The one form that is unambiguous enough to apply inside a HISTORICAL doc: docs/release.md
# says "the pin is **X**" in the present tense, and a stale one there is a live defect.
HISTORICAL_DOC_FORMS = ("the-pin-is",)

# Python files are scanned too: a stale present-tense claim in a script's report text or
# docstring is as live as one in a doc (condition_capture.py printed "we pin 0.84.0" at 1.8.3
# because .py was never walked). Only the PROSE assertion forms apply. Excluded on purpose:
# env-default / sh-is-the-pin (shell syntax), component-row (markdown table), and current-pin
# (the `# CURRENT PIN:` workflow comment, which validate.py and the stub harness already check
# and whose regex self-tests carry literal old versions as fixtures).
PY_FORMS = ("the-pin-is", "x-is-the-pin", "we-pin", "pinned-at", "upgrade-chart-to")
# Files that hold old versions as TEST DATA for this guard. A named exemption, scanned for
# nothing: unlike HISTORICAL_DOCS (which still checks the-pin-is) its fixtures include that
# very form, and HISTORICAL_DOCS must stay in step with validate.py's md-only list.
PY_FIXTURE_FILES = ("scripts/check_pins.py",)

# Install snippets: `helm install|upgrade ... charts/oasgen-provider[-crds] ... --version X`.
# The version sits on the chart line or within the next two (the same 3-line window
# validate.py's verify_documented_pin uses). Both `--version X` and `--version=X` are read;
# an indirection (`--version "$TO"`, `"${OASGEN_VERSION}"`) is counted but never compared,
# because it cannot go stale. Historical docs are not scanned: release.md:364 quotes a
# dated `helm show chart ... --version 0.84.0` transcript, which is evidence, not an install.
INSTALL_CHART = re.compile(r"charts/oasgen-provider(?:-crds)?\b")
INSTALL_VER = re.compile(r"--version(?:\s+|=)[\"']?(\$|" + V + r")")

CORE_PROSE = re.compile(r"composition_rollup_probe\.sh` pins\s+" + V)
NODE_LIT = re.compile(r"kindest/node:v(\d+\.\d+\.\d+)")

# Floors on how many sightings each class must have, below which the instrument is
# declared VOID rather than clean. Lowering one is a deliberate act with a visible diff.
MINIMUMS = {
    "live-md-files": 20, "sh-files": 4, "workflow-files": 5,
    "oasgen-prose": 8, "py-files": 20, "node-image-literals": 3, "core-provider-prose": 1,
    "install-version-literal": 6, "shell-consumers": 4, "uses-refs": 10, "python-version": 3, "chart-placeholder": 3,
}


class Void(Exception):
    pass


def _refuse_under_optimize():
    """A stripped assert elsewhere would still be silent; refuse -O outright so the run
    cannot report success having skipped checks (#205). Exits 4 (3 is VOID here)."""
    if sys.flags.optimize or not __debug__:
        print("check_pins.py: refusing to run under python -O / PYTHONOPTIMIZE", file=sys.stderr)
        sys.exit(EXIT_OPT)


def _read(root, rel):
    p = os.path.join(root, rel)
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise Void(f"authoritative/required file unreadable: {rel} ({e.strerror})")


def _unique(root, rel, regex, what, flags=re.M):
    text = _read(root, rel)
    hits = list(re.finditer(regex, text, flags))
    if len(hits) != 1:
        raise Void(f"{rel}: expected exactly one {what}, found {len(hits)}")
    return hits[0]


def _walk(root, suffixes):
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if (not x.startswith(".") or x == WF_DIR) and x not in
                         ("openapi", "restdefinitions", "node_modules"))
        rel_d = os.path.relpath(d, root)
        for fn in sorted(files):
            if fn.endswith(suffixes):
                out.append(os.path.normpath(os.path.join(rel_d, fn)))
    return out


def _lines(root, rel):
    with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
        return f.read().splitlines()


def authorities(root):
    a = {}
    a["oasgen"] = _unique(root, ".github/workflows/validate.yaml",
                          r'^\s*OASGEN_VERSION:\s*"' + V + '"', "OASGEN_VERSION").group(1)
    m = _unique(root, ".github/workflows/validate.yaml",
                r"^\s*KIND_NODE_IMAGE:\s*kindest/node:v(\d+)\.(\d+)\.(\d+)\s*$", "KIND_NODE_IMAGE")
    a["node"] = "%s.%s.%s" % m.groups()
    env = {}
    for line in _read(root, "scripts/pins.env").splitlines():
        km = re.match(r"^([A-Z_]+)=(\S+)$", line)
        if km:
            env[km.group(1)] = km.group(2)
    for k in ("SNOWPLOW_VERSION_DEFAULT", "AUTHN_VERSION_DEFAULT", "CURL_IMAGE_DEFAULT"):
        if k not in env:
            raise Void(f"scripts/pins.env: {k} missing")
    a["env"] = env
    a["core"] = _unique(root, "scripts/composition_rollup_probe.sh",
                        r'^CORE_PROVIDER_VERSION="\$\{CORE_PROVIDER_VERSION:-' + V + r'\}"',
                        "CORE_PROVIDER_VERSION default").group(1)
    return a


def run(root="."):
    """Returns (findings, counters). Raises Void if the instrument could not see its target."""
    _refuse_under_optimize()
    a = authorities(root)
    findings, n = [], {k: 0 for k in MINIMUMS}
    n["declared-floors"] = n["floor-pairs"] = 0   # informational: floors are not required to exist
    floors = {}   # component -> [(value, rel, line)]: every declared floor row, compared below

    def bad(path, line, msg):
        findings.append(f"{path}:{line}: {msg}")

    md_all = _walk(root, (".md",))
    md_live = [f for f in md_all if f.replace(os.sep, "/") not in HISTORICAL_DOCS]
    md_hist = [f for f in md_all if f.replace(os.sep, "/") in HISTORICAL_DOCS]
    sh = _walk(root, (".sh",))
    py = [f for f in _walk(root, (".py",)) if f.replace(os.sep, "/") not in PY_FIXTURE_FILES]
    n["live-md-files"], n["sh-files"], n["py-files"] = len(md_live), len(sh), len(py)

    # --- prose assertions of the oasgen pin ------------------------------------------------
    for rel in md_live + sh:
        for i, line in enumerate(_lines(root, rel), 1):
            if FLOOR_MARK in line:
                n["declared-floors"] += 1
                fm = FLOOR_ROW.match(line)
                if fm:
                    floors.setdefault(fm.group(1), []).append((fm.group(2), rel, i))
                continue
            for name, rx in PROSE_FORMS.items():
                if rel.endswith(".sh") and name not in ("sh-is-the-pin", "env-default"):
                    continue
                if name == "sh-is-the-pin" and not rel.endswith(".sh"):
                    continue
                for m in rx.finditer(line):
                    n["oasgen-prose"] += 1
                    if m.group(1) != a["oasgen"]:
                        bad(rel, i, f"[{name}] says the oasgen-provider pin is {m.group(1)} but "
                                    f"OASGEN_VERSION in .github/workflows/validate.yaml is {a['oasgen']}")
    for rel in py:
        for i, line in enumerate(_lines(root, rel), 1):
            for name in PY_FORMS:
                for m in PROSE_FORMS[name].finditer(line):
                    n["oasgen-prose"] += 1
                    if m.group(1) != a["oasgen"]:
                        bad(rel, i, f"[{name}] says the oasgen-provider pin is {m.group(1)} but "
                                    f"OASGEN_VERSION in .github/workflows/validate.yaml is {a['oasgen']}")
    for rel in md_hist:
        for i, line in enumerate(_lines(root, rel), 1):
            for name in HISTORICAL_DOC_FORMS:
                for m in PROSE_FORMS[name].finditer(line):
                    n["oasgen-prose"] += 1
                    if m.group(1) != a["oasgen"]:
                        bad(rel, i, f"[{name}] present-tense pin {m.group(1)} but OASGEN_VERSION "
                                    f"is {a['oasgen']} (this doc is historical; only this form is checked)")

    # --- declared floors of one component must agree across documents -----------------------
    for comp, sites in sorted(floors.items()):
        if len(sites) > 1:
            n["floor-pairs"] += len(sites) - 1   # informational
        for val, rel, ln in sites:
            ref_val, ref_rel, ref_ln = sites[0]
            if val != ref_val:
                bad(rel, ln, f"[floor-disagreement] declares the {comp} floor {val} but "
                             f"{ref_rel}:{ref_ln} declares {ref_val}")

    # --- install snippets: the chart --version must equal the pin --------------------------
    n["install-version-indirect"] = 0   # informational: cannot go stale
    for rel in md_live + sh + [w for w in _walk(root, (".yaml", ".yml"))
                               if w.replace(os.sep, "/").startswith(".github/workflows/")]:
        lines_ = _lines(root, rel)
        for i, line in enumerate(lines_):
            if not INSTALL_CHART.search(line):
                continue
            for j in range(i, min(i + 3, len(lines_))):
                m = INSTALL_VER.search(lines_[j])
                if not m:
                    continue
                if m.group(1) == "$":
                    n["install-version-indirect"] += 1
                else:
                    n["install-version-literal"] += 1
                    if m.group(2) != a["oasgen"]:
                        bad(rel, j + 1, f"[install-version] installs the oasgen-provider chart at "
                                        f"{m.group(2)} but OASGEN_VERSION in "
                                        f".github/workflows/validate.yaml is {a['oasgen']}")
                break

    # --- kind node image literals ----------------------------------------------------------
    for rel in md_live + sh:
        for i, line in enumerate(_lines(root, rel), 1):
            for m in NODE_LIT.finditer(line):
                n["node-image-literals"] += 1
                if m.group(1) != a["node"]:
                    bad(rel, i, f"kindest/node:v{m.group(1)} but KIND_NODE_IMAGE in "
                                f".github/workflows/validate.yaml is v{a['node']}")

    # --- core-provider pin prose -----------------------------------------------------------
    for rel in md_live:
        for i, line in enumerate(_lines(root, rel), 1):
            for m in CORE_PROSE.finditer(line):
                n["core-provider-prose"] += 1
                if m.group(1) != a["core"]:
                    bad(rel, i, f"says composition_rollup_probe.sh pins {m.group(1)} but its "
                                f"CORE_PROVIDER_VERSION default is {a['core']}")

    # --- shell consumers of pins.env: must source it and must not re-declare a literal ------
    consumers = ["scripts/pin_verify.sh", "tests/experimental/snowplow-911/snowplow_rig.sh",
                 "tests/experimental/snowplow-911/call_probe.sh", "scripts/composition_rollup_probe.sh"]
    for rel in consumers:
        if "pins.env" not in _read(root, rel):
            bad(rel, 1, "does not source scripts/pins.env (its snowplow/authn/curl defaults must "
                        "come from there)")
        else:
            n["shell-consumers"] += 1
    redecl = re.compile(r'\b(?:SNOWPLOW|AUTHN)_VERSION="?\$?\{?(?:[A-Z_]+:-)?\d+\.\d+|curlimages/curl:\d')
    for rel in sh:
        if rel == "scripts/pins.env":
            continue
        for i, line in enumerate(_lines(root, rel), 1):
            if redecl.search(line.split("#", 1)[0]):
                bad(rel, i, "re-declares a snowplow/authn/curl literal; the default lives in "
                            "scripts/pins.env (SNOWPLOW_VERSION_DEFAULT / AUTHN_VERSION_DEFAULT / "
                            "CURL_IMAGE_DEFAULT)")

    # --- workflows: python-version and `uses:` refs agree across files -----------------------
    wfs = [f for f in _walk(root, (".yaml", ".yml")) if f.replace(os.sep, "/").startswith(".github/workflows/")]
    n["workflow-files"] = len(wfs)
    py, refs, shas = {}, {}, {}
    uses_rx = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s@]+)@(\S+)(?:\s+#\s*(\S+))?")
    for rel in wfs:
        for i, line in enumerate(_lines(root, rel), 1):
            m = re.match(r'^\s*(?:-\s+)?python-version:\s*"?([\d.]+)"?\s*$', line)
            if m:
                n["python-version"] += 1
                py.setdefault(m.group(1), []).append((rel, i))
            u = uses_rx.match(line)
            if u and not u.group(1).startswith("./"):
                n["uses-refs"] += 1
                refs.setdefault(u.group(1), {}).setdefault(u.group(2), []).append((rel, i))
                if re.fullmatch(r"[0-9a-f]{40}", u.group(2)):
                    if not u.group(3):
                        bad(rel, i, f"{u.group(1)}@<sha> carries no `# <tag>` comment")
                    else:
                        shas.setdefault(u.group(2), {}).setdefault(u.group(3), []).append((rel, i))
    if len(py) > 1:
        maj = max(py, key=lambda k: len(py[k]))
        for v, locs in py.items():
            if v != maj:
                for rel, i in locs:
                    bad(rel, i, f"python-version {v} but the other workflows use {maj}")
    for name, by_ref in refs.items():
        if len(by_ref) > 1:
            maj = max(by_ref, key=lambda k: len(by_ref[k]))
            for ref, locs in by_ref.items():
                if ref != maj:
                    for rel, i in locs:
                        bad(rel, i, f"{name}@{ref[:12]} but other workflows use @{maj[:12]}")
    for sha, tags in shas.items():
        if len(tags) > 1:
            for t, locs in tags.items():
                for rel, i in locs:
                    bad(rel, i, f"{sha[:12]} is labelled `# {t}` here but carries a different "
                                f"label elsewhere: {sorted(tags)}")

    # --- chart version placeholders --------------------------------------------------------
    for rel, rx in (("chart/Chart.yaml", r"^(version|appVersion):\s*(.*?)\s*$"),
                    ("chart/compositiondefinition.yaml", r"^\s+(version):\s*(.*?)\s*$")):
        for i, line in enumerate(_read(root, rel).splitlines(), 1):
            m = re.match(rx, line)
            if m:
                n["chart-placeholder"] += 1
                if m.group(2).strip("\"'") != "CHART_VERSION":
                    bad(rel, i, f"{m.group(1)}: {m.group(2)} is a literal; it must be the "
                                f"CHART_VERSION placeholder the release workflow substitutes")

    low = [f"{k}: saw {n[k]}, need >= {MINIMUMS[k]}" for k in MINIMUMS if n[k] < MINIMUMS[k]]
    if low:
        raise Void("the instrument saw too little to call this clean -- " + "; ".join(low))
    return findings, n, a


def main_check(root):
    try:
        findings, n, a = run(root)
    except Void as e:
        print(f"VOID: {e}")
        return EXIT_VOID
    print("authorities: oasgen=%s node=v%s core-provider=%s snowplow=%s authn=%s" % (
        a["oasgen"], a["node"], a["core"], a["env"]["SNOWPLOW_VERSION_DEFAULT"],
        a["env"]["AUTHN_VERSION_DEFAULT"]))
    print("sightings: " + ", ".join(f"{k}={v}" for k, v in sorted(n.items())))
    for f in findings:
        print("STALE PIN  " + f)
    if findings:
        print(f"{len(findings)} stale pin(s)")
        return EXIT_STALE
    print("OK: every restated pin matches its authority")
    return EXIT_OK


# ---------------------------------------------------------------------------------------
# self-test: every arm, against COPIES of the real tree (plants never touch the original)
# ---------------------------------------------------------------------------------------
def _clone(src, dst):
    keep = [f for f in _walk(src, (".md", ".sh", ".yaml", ".yml", ".env", ".py"))]
    for rel in keep:
        os.makedirs(os.path.dirname(os.path.join(dst, rel)) or dst, exist_ok=True)
        shutil.copy(os.path.join(src, rel), os.path.join(dst, rel))


def _edit(root, rel, old, new, count=1):
    p = os.path.join(root, rel)
    t = open(p, encoding="utf-8").read()
    if t.count(old) < 1:
        raise RuntimeError(f"self-test plant site not found: {rel}: {old!r}")
    open(p, "w", encoding="utf-8").write(t.replace(old, new, count))


def _append(root, rel, text):
    with open(os.path.join(root, rel), "a", encoding="utf-8") as f:
        f.write(text)


def self_test(src):
    fails = []
    import io
    import contextlib

    def go(root):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main_check(root)
        return rc, buf.getvalue()

    def expect(label, rc_want, root, must=(), mustnot=()):
        rc, out = go(root)
        ok = rc == rc_want and all(m in out for m in must) and not any(m in out for m in mustnot)
        print(("PASS " if ok else "FAIL ") + label + f"  [rc={rc}]")
        if not ok:
            fails.append(label)
            print(out)
        return out

    with tempfile.TemporaryDirectory() as td:
        base = os.path.join(td, "base")
        _clone(src, base)

        def fresh(name):
            d = os.path.join(td, name)
            shutil.copytree(base, d)
            return d

        # the two HISTORICAL_DOCS lists agree
        vp = open(os.path.join(src, "scripts", "validate.py"), encoding="utf-8").read()
        m = re.search(r"HISTORICAL_DOCS = \(([^)]*)\)", vp, re.S)
        theirs = tuple(re.findall(r'"([^"]+)"', m.group(1))) if m else None
        if theirs != HISTORICAL_DOCS:
            fails.append("HISTORICAL_DOCS drifted from validate.py")
            print("FAIL HISTORICAL_DOCS differs from validate.py:", theirs)
        else:
            print("PASS HISTORICAL_DOCS agrees with scripts/validate.py")

        # 1. the real, correct state passes
        expect("correct tree passes", EXIT_OK, base, must=("OK:",))
        # the validate.yaml env: history (0.23.0, 0.25.0, 0.28.0 ...) is present and untouched
        wf = open(os.path.join(base, ".github/workflows/validate.yaml")).read()
        if not all(x in wf for x in ("0.23.0  #109", "0.25.0  #146", "0.28.0  #178")):
            fails.append("validate.yaml floor history not found in the clone")

        def at(rel, old):
            """`file:line:` of the first `old`. Found, never written down: an edit that moves
            the line must not break the plant."""
            text = open(os.path.join(base, rel), encoding="utf-8").read()
            return f"{rel}:{text.partition(old)[0].count(chr(10)) + 1}:"

        # 2. plants: each on a real inventory site; each must fail naming file:line
        plants = [
            ("prose component-row (docs/usage.md)", "docs/usage.md",
             "| `ghcr.io/krateo-platformops/rest-dynamic-controller` | **1.24.0** |",
             "| `ghcr.io/krateo-platformops/rest-dynamic-controller` | **0.83.1** |"),
            ("README rdc row (lockstep) stale", "README.md",
             "| `ghcr.io/krateo-platformops/rest-dynamic-controller` | **1.24.0** |",
             "| `ghcr.io/krateo-platformops/rest-dynamic-controller` | **0.52.0** |"),
            ("prose `We pin` (getting-started)", "docs/getting-started.md",
             "We pin oasgen-provider 1.24.0", "We pin oasgen-provider 0.83.1"),
            ("prose node image (getting-started)", "docs/getting-started.md",
             "`kindest/node:v1.36.4`", "`kindest/node:v1.36.3`"),
            ("shell NODE_IMAGE default (pin_verify.sh)", "scripts/pin_verify.sh",
             'NODE_IMAGE:-kindest/node:v1.36.4}', 'NODE_IMAGE:-kindest/node:v1.36.3}'),
            ("shell NODE_IMAGE default (snowplow rig)", "tests/experimental/snowplow-911/snowplow_rig.sh",
             'kindest/node:v1.36.4}', 'kindest/node:v1.36.3}'),
            ("shell comment `X is the PIN`", "scripts/pin_verify.sh",
             "# 1.24.0 is the PIN", "# 0.83.1 is the PIN"),
            ("snowplow literal re-declared in the rig", "tests/experimental/snowplow-911/snowplow_rig.sh",
             'SNOWPLOW_VERSION="${SNOWPLOW_VERSION:-$SNOWPLOW_VERSION_DEFAULT}"',
             'SNOWPLOW_VERSION="${SNOWPLOW_VERSION:-1.12.57}"'),
            ("curl image re-declared in call_probe", "tests/experimental/snowplow-911/call_probe.sh",
             "image: ${CURL_IMAGE}", "image: curlimages/curl:8.11.1"),
            ("core-provider prose (safe-observation)", "docs/safe-observation.md",
             "`scripts/composition_rollup_probe.sh` pins 2.13.114",
             "`scripts/composition_rollup_probe.sh` pins 2.13.113"),
            ("python-version in oas-drift.yaml", ".github/workflows/oas-drift.yaml",
             'python-version: "3.12"', 'python-version: "3.11"'),
            ("literal chart version", "chart/Chart.yaml",
             "version: CHART_VERSION\n", "version: 0.3.8\n"),
            ("present-tense pin inside a HISTORICAL doc (release.md)", "docs/release.md",
             "the pin is **1.24.0**", "the pin is **0.83.1**"),
        ]
        # a stale present-tense claim in a .py file (the scope gap): bare `we pin X`, the
        # long form, and the-pin-is must each fail naming file:line; historical phrasing must not
        for label, text in [("bare `we pin X`", "we pin 0.84.0"),
                            ("`We pin oasgen-provider X`", "We pin oasgen-provider 0.84.0"),
                            ("`the pin is X`", "the pin is 0.84.0")]:
            d = fresh("py")
            _append(d, "scripts/condition_capture.py", "\n# " + text + "\n")
            n_ = len(open(os.path.join(d, "scripts/condition_capture.py"), encoding="utf-8").read().splitlines())
            expect("plant: .py " + label, EXIT_STALE, d, must=(f"scripts/condition_capture.py:{n_}:",))
            shutil.rmtree(d)
        d = fresh("py2")
        _append(d, "scripts/condition_capture.py",
                "\n# The pin was 0.84.0 until 2026-12-01; measured at the 0.84.0 pin.\n")
        expect("history: past-tense/at-the-pin phrasing in a .py file does not trip", EXIT_OK, d)
        shutil.rmtree(d)
        d = fresh("py3")
        _append(d, "scripts/check_pins.py", "\n# we pin 0.84.0\n")
        expect("fixture: PY_FIXTURE_FILES (check_pins.py's own test data) is exempt", EXIT_OK, d)
        shutil.rmtree(d)

        # Dependabot rewrites these two refs, so they are read from the file, never written
        # here: a literal broke this self-test on every bump (#267/#268, #270/#273).
        def site(rel, rx):
            hits = [(i, mm) for i, line in enumerate(_lines(base, rel), 1)
                    for mm in [re.search(rx, line)] if mm]
            if not hits:
                raise RuntimeError(f"self-test plant site not found: {rel}: {rx!r}")
            return hits[0]

        rel = ".github/workflows/lint.yaml"
        ln, mm = site(rel, r"actions/checkout@\S+")
        d = fresh("ref")
        _edit(d, rel, mm.group(0), "actions/checkout@v0")
        expect("plant: action ref divergence in lint.yaml", EXIT_STALE, d, must=(f"lint.yaml:{ln}:",))
        shutil.rmtree(d)

        # The finding is a DISAGREEMENT, so it needs a second line with the same SHA. The plant
        # adds its own: whether another workflow shares this SHA changes with every bump.
        rel = ".github/workflows/security.yml"
        ln, mm = site(rel, r"@([0-9a-f]{40}) # (\S+)")
        partner = f"jobs:\n  p:\n    uses: self/test/.github/workflows/partner.yaml{mm.group(0)}\n"
        d = fresh("sha")
        _append(d, ".github/workflows/zz-partner.yaml", partner)
        expect("control: the same SHA with the same tag in a second workflow passes", EXIT_OK, d)
        _edit(d, rel, mm.group(0), f"@{mm.group(1)} # 0.0.0")
        expect("plant: SHA labelled with another tag (security.yml)", EXIT_STALE, d,
               must=(f"security.yml:{ln}: {mm.group(1)[:12]} is labelled `# 0.0.0`",))
        shutil.rmtree(d)

        for label, rel, old, new in plants:
            d = fresh("p")
            _edit(d, rel, old, new)
            out = expect("plant: " + label, EXIT_STALE, d, must=(at(rel, old),))
            shutil.rmtree(d)

        # 2b. install-snippet `--version`: both spellings, on the continuation line and in a shell file
        for label, rel, old, new in [
            ("install --version on a continuation line (README)", "README.md",
             "  --version 1.24.0 --namespace krateo-system --create-namespace",
             "  --version 0.83.1 --namespace krateo-system --create-namespace"),
            ("install --version=X spelling (usage.md)", "docs/usage.md",
             "  --version 1.24.0 --namespace krateo-system\n",
             "  --version=0.83.1 --namespace krateo-system\n"),
            ("install --version literal in a shell file (upgrade_axis.sh)", "scripts/upgrade_axis.sh",
             '"oci://ghcr.io/krateo-platformops/charts/oasgen-provider" --version "$TO"',
             '"oci://ghcr.io/krateo-platformops/charts/oasgen-provider" --version 0.83.1'),
        ]:
            d = fresh("iv")
            _edit(d, rel, old, new)
            expect("plant: " + label, EXIT_STALE, d, must=(at(rel, old), "[install-version]"))
            shutil.rmtree(d)
        d = fresh("iv2")
        _edit(d, "docs/release.md", "oasgen-provider --version 0.84.0", "oasgen-provider --version 0.1.0")
        expect("history: a dated `helm show chart --version` transcript in release.md does not trip",
               EXIT_OK, d)
        shutil.rmtree(d)

        d = fresh("iv3")
        for f in _walk(d, (".md", ".sh")):
            pth = os.path.join(d, f)
            t = open(pth, encoding="utf-8", errors="replace").read()
            open(pth, "w", encoding="utf-8").write(t.replace("--version", "--vers"))
        expect("VOID: install-snippet class going dark (no --version seen) is not clean",
               EXIT_VOID, d, must=("install-version-literal",))
        shutil.rmtree(d)

        # 3. HISTORY must not trip it
        d = fresh("h1")
        _append(d, "docs/getting-started.md",
                "\nThe pin was 0.67.0 until 2026-11-18; the former pin, 0.67.0, was replaced.\n"
                "Measured at the 0.67.0 pin, on kindest/node:v1.36.4 (dated 2026-11-18).\n")
        _edit(d, "docs/adding-a-resource.md", "at the 0.84.0 pin", "at the 0.67.0 pin")
        expect("history: dated/past-tense mentions in a live doc do not trip", EXIT_OK, d)
        shutil.rmtree(d)
        d = fresh("h2")
        _append(d, "docs/live-cluster-test.md",
                "\n0.67.0 is the pin; kindest/node:v1.33.12; pinned at 0.27.1; we pin oasgen-provider 0.27.1\n")
        _append(d, "docs/oasgen-provider-evolution.md", "\n0.54.1 is the pin. We pin oasgen-provider 0.54.1\n")
        expect("history: HISTORICAL_DOCS stale-looking lines do not trip", EXIT_OK, d)
        shutil.rmtree(d)
        d = fresh("h3")
        _append(d, ".github/workflows/validate.yaml", "\n  #   0.19.0  a floor-history line, 0.99.9 is the PIN of nothing\n")
        expect("history: yaml comment history is not scanned", EXIT_OK, d)
        shutil.rmtree(d)

        # 3b. FLOORS: present-tense, current, and not the pin. A declared floor that differs
        # from the pin must be rc=0; the arm that removes the marker proves the MARKER, not
        # blindness, is what exempts it (same file:line must then be flagged).
        rd = open(os.path.join(base, "README.md"), encoding="utf-8").read().splitlines()
        fl = [i for i, l in enumerate(rd, 1) if FLOOR_MARK in l and "oasgen-provider`" in l]
        if len(fl) != 1:
            fails.append("floor control: README.md oasgen-provider row carries no single floor marker")
            print("FAIL floor control: expected exactly one declared floor row in README.md, saw", fl)
        else:
            ln = fl[0]
            fv = re.search(r"\*\*" + V + r"\*\*", rd[ln - 1]).group(1)
            a_ = authorities(base)
            differs = fv != a_["oasgen"]
            print(("PASS " if differs else "FAIL ") + f"floor control premise: README.md:{ln} floor {fv} differs from pin {a_['oasgen']}")
            if not differs:
                fails.append("floor control premise")
            expect(f"floor: declared floor README.md:{ln} ({fv} != pin) is rc=0, not flagged",
                   EXIT_OK, base, mustnot=(f"README.md:{ln}:",))
            # floor agreement: plant a disagreement in the second document
            ul = [i for i, l in enumerate(open(os.path.join(base, "docs/usage.md"), encoding="utf-8")
                  .read().splitlines(), 1) if FLOOR_MARK in l and "oasgen-provider`" in l]
            if len(ul) != 1:
                fails.append("floor agreement: docs/usage.md has no single declared floor row")
                print("FAIL floor agreement premise: docs/usage.md declared floor rows:", ul)
            else:
                d = fresh("fa")
                _edit(d, "docs/usage.md", FLOOR_MARK + "**" + fv + "**", FLOOR_MARK + "**0.84.0**")
                out = expect("floor agreement: disagreeing floors fail, naming both files and lines",
                             EXIT_STALE, d, must=(f"docs/usage.md:{ul[0]}:", f"README.md:{ln}",
                                                  "[floor-disagreement]"))
                shutil.rmtree(d)
                d = fresh("fb")
                _edit(d, "docs/usage.md", FLOOR_MARK, "")
                expect(f"floor agreement: an UNdeclared copy is not exempt (docs/usage.md:{ul[0]} flagged as a pin)",
                       EXIT_STALE, d, must=(f"docs/usage.md:{ul[0]}:",))
                shutil.rmtree(d)
            d = fresh("f1")
            _edit(d, "README.md", FLOOR_MARK, "")
            expect(f"floor: same row WITHOUT the marker is flagged at README.md:{ln}", EXIT_STALE, d,
                   must=(f"README.md:{ln}:",))
            shutil.rmtree(d)
            d = fresh("f2")
            _edit(d, "README.md", FLOOR_MARK + "**" + fv + "**", FLOOR_MARK + "**0.40.0**")
            _edit(d, "docs/usage.md", FLOOR_MARK + "**" + fv + "**", FLOOR_MARK + "**0.40.0**")
            expect(f"floor: declared floors may move freely TOGETHER (-> 0.40.0), rc=0", EXIT_OK, d)
            shutil.rmtree(d)
        d = fresh("f3")
        _append(d, "docs/getting-started.md",
                "\nNeeds oasgen-provider **\u2265 0.36.0** and rest-dynamic-controller, **\u2265 0.36.0**.\n")
        expect("floor: `>= X` statements are floor-shaped and not matched", EXIT_OK, d)
        shutil.rmtree(d)
        d = fresh("f4")
        _append(d, "docs/getting-started.md", "\nthe pin is 0.1.0 " + FLOOR_MARK + "\n")
        expect("floor: a declared line is skipped by every pin form", EXIT_OK, d)
        shutil.rmtree(d)

        # 4. VOID arms: distinct exit code, never clean
        d = fresh("v1")
        os.remove(os.path.join(d, ".github/workflows/validate.yaml"))
        expect("VOID: authoritative file unreadable", EXIT_VOID, d, must=("VOID",))
        shutil.rmtree(d)
        d = fresh("v2")
        _edit(d, ".github/workflows/validate.yaml", 'OASGEN_VERSION: "1.24.0"', "OASGEN_VERSION: 1.24.0")
        expect("VOID: authority pin not found (unquoted form)", EXIT_VOID, d, must=("OASGEN_VERSION",))
        shutil.rmtree(d)
        d = fresh("v3")
        _edit(d, ".github/workflows/validate.yaml", "  KIND_NODE_IMAGE: kindest/node:v1.36.4\n",
              "  KIND_NODE_IMAGE: kindest/node:v1.36.4\n  KIND_NODE_IMAGE: kindest/node:v1.36.4\n")
        expect("VOID: authority ambiguous (two definitions)", EXIT_VOID, d, must=("exactly one",))
        shutil.rmtree(d)
        d = fresh("v4")
        for f in _walk(d, (".md",)):
            os.remove(os.path.join(d, f))
        expect("VOID: zero docs scanned", EXIT_VOID, d, must=("live-md-files",))
        shutil.rmtree(d)
        d = fresh("v5")
        for f in _walk(d, (".sh",)):
            if f != "scripts/pin_verify.sh" and f != "scripts/composition_rollup_probe.sh":
                os.remove(os.path.join(d, f))
        expect("VOID: zero shell consumers visible", EXIT_VOID, d, must=("VOID",))
        shutil.rmtree(d)
        d = fresh("v6")
        _edit(d, "scripts/pins.env", "AUTHN_VERSION_DEFAULT=0.27.3\n", "")
        expect("VOID: pins.env missing a key", EXIT_VOID, d, must=("AUTHN_VERSION_DEFAULT",))
        shutil.rmtree(d)
        d = fresh("v7")
        t = open(os.path.join(d, "README.md")).read()
        # blind the prose pattern class: no present-tense assertions anywhere
        for f in _walk(d, (".md",)):
            p = os.path.join(d, f)
            s = open(p, encoding="utf-8", errors="replace").read()
            s = re.sub(r"(?i)\bthe pin is\b|\bis the pin\b|\bpinned at\b|\bwe pin\b|\bcurrent pin\b|≥|\| \*\*",
                       "XX", s)
            open(p, "w", encoding="utf-8").write(s)
        expect("VOID: a pin class with too few sightings", EXIT_VOID, d, must=("oasgen-prose",))
        shutil.rmtree(d)

        # 5. -O refusal
        r = subprocess.run([sys.executable, "-I", "-O", os.path.abspath(__file__), "--root", base],
                           capture_output=True, text=True)
        ok = r.returncode == EXIT_OPT
        print(("PASS " if ok else "FAIL ") + f"refuses under python -O  [rc={r.returncode}]")
        if not ok:
            fails.append("-O refusal")

    print("self-test: " + ("ALL ARMS PASS" if not fails else "FAILED: " + "; ".join(fails)))
    return EXIT_OK if not fails else EXIT_SELFTEST


def main(argv=None):
    _refuse_under_optimize()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=".")
    ap.add_argument("--self-test", action="store_true")
    ns = ap.parse_args(argv)
    if ns.self_test:
        return self_test(ns.root)
    return main_check(ns.root)


if __name__ == "__main__":
    sys.exit(main())
