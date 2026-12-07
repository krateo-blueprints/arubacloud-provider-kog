#!/usr/bin/env python3
"""Which vendored OAS documents does each checking script actually OPEN? (#205)

    python3 -I scripts/check_document_coverage.py            # measure every registered script
    python3 -I scripts/check_document_coverage.py --self-test

      exit 0  every script that claims a document-wide property opened every document in the
              scope it claims
      exit 1  FINDING -- at least one such script never opened a document in its claimed scope
      exit 2  VOID -- the instrument could not see what it measures: zero documents on disk, a
              hook that never fired, a script that did not run to its expected exit code, a
              claim quotation that is no longer in the script, or a script that references
              documents but is not in the registry. NOT a pass.

WHY. A check that walks only SOME of the documents prints a global "clean" about documents it
never opened. type_drift_sweep.py once lost a third of its findings because its resolver did
not follow `allOf`, which appears in 2 of 12 documents, and its mandatory positive control's
subject lived in one of the other ten. The control passed and the script exited 0. That is
this defect class: a clean result read as a statement about a surface the instrument never
touched. This asks the question directly, per script, from a measurement.

HOW THE OPENS ARE MEASURED. Not inferred from source. Each registered script is run, in a
child interpreter, under `sys.addaudithook` listening for the `open` event, which CPython
raises for every open() / io.open / io.open_code / Path.read_text / urllib file: fetch --
including opens inside C-level helpers a monkeypatch of `open` or `json.load` would miss.
Why not wrap `open`/`json.load`: a script that does `from pathlib import Path` or reads bytes
for a hash (validate.py hashes every document with open(..., "rb")) never calls json.load.
Why not strace/dtruss: not available unprivileged on macOS, and not portable to CI.
Python children a script spawns (validate.py runs the generators) are re-entered through this
same runner so their opens are recorded too; a non-Python spawn is listed, never followed.

LIVENESS OF THE HOOK. Every child opens a sentinel file (its own script) AFTER installing the
hook, and the parent requires that open in the log. A hook that silently failed to install
would otherwise record zero opens and read as "no gap".

SAFETY. Scripts run against a COPY of the tree, so generators write nowhere that matters.
`kubectl`, and anything else that is not git/helm/jq, is replaced by a stub that exits 127; any
socket connect or DNS lookup raises. Nothing here reaches Aruba, a cluster or the network;
check_oas_drift.py is pointed at a local file:// mirror of the documents instead of
arubacloud.github.io (its own BASE override).

WHAT "OPENED" DOES AND DOES NOT MEAN. It means the file was opened for reading. It does not
mean every part was examined (ga_chain._oas_docs() opens all of them and uses what it needs).
A document counts as opened when it is read directly (openapi/<name>.json) OR through the
ConfigMap that embeds it -- configmaps/*.yaml is what the runtime loads, and the mapping from
ConfigMap to document is MEASURED (parsed JSON equality), not by name. A ConfigMap that
matches no vendored document is reported.

WHAT A SCRIPT CLAIMS is stated in the registry below as a verbatim quotation that is checked
against the script's own text on every run, plus a scope: "vendored" (all documents on disk)
or "consumed" (documents some RestDefinition's oasPath resolves to; providers.py). A claim
is a judgement and is recorded as one, with the quotation, so a reader can disagree.
"""
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELF = os.path.abspath(__file__)

# ------------------------------------------------------------------ registry
#
# One row per script that REFERENCES the documents (see _references_documents), measured or
# not. `argv` is the invocation measured; `exit` the exit codes that count as "ran to its
# real conclusion" (anything else VOIDs the row -- a script that died early opened fewer
# documents than a real run would, and that must not read as a gap or as a pass).
# claim: None (no document-wide verdict) or (scope, verbatim quotation from the script).
# env values may contain {MIRROR}.
REGISTRY = [
    dict(script="validate.py", argv=[], exit={0},
         claim=("vendored", "the vendored Aruba OAS documents are UNMODIFIED")),
    dict(script="check_oas_drift.py", argv=[], exit={0},
         env={"OAS_DRIFT_BASE": "file://{MIRROR}"},
         claim=("vendored", "every vendored document still matches upstream byte-for-byte")),
    dict(script="type_drift_sweep.py", argv=[], exit={0},
         claim=("consumed", "across all 36 kinds")),
    dict(script="status_field_reachability.py", argv=[], exit={0},
         claim=("consumed", "the documents the runtime loads")),
    dict(script="unmodelled_keys_census.py", argv=[], exit={0},
         claim=("consumed", "all 36 kinds")),
    dict(script="assert_auth_crds.py", argv=[], exit={1},
         note="needs a cluster for the CRD half; kubectl is a stub so every CRD reads MISS "
              "(exit 1). The document is opened BEFORE the kubectl call, per provider.",
         claim=("consumed", "Assert each generated <Kind>Configuration CRD exposes EXACTLY")),
    dict(script="vendor_shape_probe.py", argv=["--plan"], exit={0},
         claim=("consumed", "One raw GET per runnable kind")),
    dict(script="ga_chain.py", argv=["--self-test"], exit={0}, claim=None),
    dict(script="path_b_probe.py", argv=["--self-test"], exit={0}, claim=None),
    dict(script="prune_capture.py", argv=["--self-test"], exit={0}, claim=None),
    dict(script="gen_composition.py", argv=["--check"], exit={0}, claim=None),
    dict(script="generate_restdefinitions.py", argv=[], exit={0}, claim=None, gen=True),
    dict(script="gen_configmaps.py", argv=[], exit={0}, claim=None, gen=True),
    dict(script="gen_samples_and_coverage.py", argv=[], exit={0}, claim=None, gen=True),
    dict(script="gen_provider_docs.py", argv=[], exit={0}, claim=None, gen=True),
]

# Scripts that reference documents but cannot be measured offline. They are listed so the
# inventory is complete, and they are NEVER counted as clean.
UNMEASURED = {
    "paging_probe.py": "--scan needs a live token and cluster; globs openapi/*.json at :92",
    "pin_verify.sh": "applies configmaps/ to a cluster; its documents are read by kubectl",
    "latch_check.py": "reads RestDefinition oasPath and ConfigMaps FROM THE CLUSTER, not the "
                      "vendored documents; --self-test is synthetic",
    "ga_cloudserver_observe.py": "live; mentions oasPath in prose only",
    "providers.py": "a data module; opens nothing",
    "check_pins.py": "names 'openapi' only at :126, inside the tuple of directories its walk SKIPS; it reads validate.yaml, docs, scripts and pins.env, and opens no document",
    "check_numeric_claims.py": 'counts openapi/*.json by glob at :121 to verify document counts written in prose; opens no document, so there is nothing to measure. It Voids on an empty glob, so the count it checks is never vacuous.',
}

_REF = re.compile(r"openapi|configmaps|oasPath|oas_dir|\bfrom providers\b")


class Void(Exception):
    """The instrument could not see what it measures."""


def _refuse_under_optimize():
    """Controls are explicit raises, but refuse -O outright so a stripped assert in a future
    edit cannot let a run report success having skipped checks (#205). Exits 1."""
    if sys.flags.optimize or not __debug__:
        sys.exit("check_document_coverage.py: refusing to run under python -O / PYTHONOPTIMIZE")


# ------------------------------------------------------------------ child (the hook)

def child(argv):
    """`--child LOG SCRIPT [ARGS...]`: install the audit hook, run SCRIPT in-process."""
    import runpy
    log, script, rest = argv[0], os.path.abspath(argv[1]), argv[2:]
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    flag_w = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

    def put(kind, text):
        os.write(fd, ("%s\t%d\t%s\n" % (kind, os.getpid(), text)).encode("utf-8", "replace"))

    def hook(event, args):
        if event == "open":
            p = args[0]
            if isinstance(p, bytes):
                p = os.fsdecode(p)
            if isinstance(p, str):
                flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
                put("W" if flags & flag_w else "R", os.path.abspath(p))
        elif event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                       "socket.bind"):
            host = args[1][0] if event in ("socket.connect", "socket.bind") and \
                isinstance(args[1], tuple) else args[0] if event != "socket.connect" else None
            if host in ("127.0.0.1", "::1", "localhost", "", None, "0.0.0.0"):
                return                      # loopback only: a self-test's own local server
            put("N", "%s %r" % (event, args[1:] if event == "socket.connect" else args))
            raise OSError("check_document_coverage: network refused")

    sys.addaudithook(hook)
    with open(script, "rb") as fh:          # the liveness sentinel
        fh.read(1)

    import subprocess as sp
    orig_init = sp.Popen.__init__
    pyname = {"python", "python3", os.path.basename(sys.executable)}

    def init(self, args, *a, **k):
        if isinstance(args, (list, tuple)) and args:
            exe = os.path.basename(str(args[0]))
            if exe in pyname:
                i = 1
                while i < len(args) and str(args[i]).startswith("-"):
                    if args[i] in ("-c", "-m"):
                        put("X", "python %s (NOT followed)" % args[i])
                        break
                    i += 1
                else:
                    if i < len(args):
                        put("X", "python %s (followed)" % args[i])
                        args = [sys.executable, "-I", SELF, "--child", log] + list(args[i:])
            elif exe in ("git", "helm", "jq"):   # jq: local compile-only, no network
                put("X", "%s (passed through)" % exe)
            else:
                put("X", "%s (REFUSED: stub exit 127)" % exe)
                args = [sys.executable, "-I", "-c", "import sys; sys.exit(127)"]
        else:
            put("X", "shell/string command (REFUSED: stub exit 127)")
            args = [sys.executable, "-I", "-c", "import sys; sys.exit(127)"]
            k["shell"] = False
        orig_init(self, args, *a, **k)

    sp.Popen.__init__ = init
    sys.argv = [script] + rest
    code = 0
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if isinstance(e.code, str):
            sys.stderr.write(e.code + "\n")
    put("E", "%d" % code)
    sys.stdout.flush()
    return code


# ------------------------------------------------------------------ parent

def documents(root):
    """name -> parsed document, from disk. The authoritative list."""
    out = {}
    for f in sorted(glob.glob(os.path.join(root, "openapi", "*.json"))):
        with open(f, "rb") as fh:
            out[os.path.basename(f)] = json.loads(fh.read())
    if not out:
        raise Void("no vendored documents under %s/openapi" % root)
    return out


def configmap_aliases(root, docs):
    """configmaps/<x>.yaml -> document name, MEASURED by parsed-JSON equality."""
    import yaml
    alias, orphans = {}, []
    for f in sorted(glob.glob(os.path.join(root, "configmaps", "*.yaml"))):
        cm = yaml.safe_load(open(f))
        hit = None
        for _k, v in (cm.get("data") or {}).items():
            try:
                parsed = json.loads(v)
            except ValueError:
                continue
            for name, d in docs.items():
                if d == parsed:
                    hit = name
        if hit:
            alias[os.path.realpath(f)] = hit
        else:
            orphans.append(os.path.basename(f))
    return alias, orphans


def consumed(root, docs):
    """Documents some RestDefinition/ConfigMap path consumes: providers.CONFIGMAP_PROVIDERS."""
    sys.path.insert(0, os.path.join(root, "scripts"))
    try:
        import importlib
        prov = importlib.import_module("providers")
        importlib.reload(prov)
        names = sorted(set(prov.CONFIGMAP_PROVIDERS.values()))
    finally:
        sys.path.pop(0)
    if not names:
        raise Void("providers.CONFIGMAP_PROVIDERS is empty")
    missing = [n for n in names if n not in docs]
    if missing:
        raise Void("providers.py names documents that are not on disk: %s" % missing)
    return names


def parse_log(path):
    ev = {"R": [], "W": [], "N": [], "X": [], "E": []}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t", 2)
            if len(parts) == 3 and parts[0] in ev:
                ev[parts[0]].append((int(parts[1]), parts[2]))
    return ev


def classify(ev, root, docs, alias, mirror):
    opened = set()
    # realpath on both sides: a script that opens a RELATIVE path is recorded under the
    # cwd's real path (/private/var/... on macOS), one that derives it from __file__ under
    # the spelled path (/var/...). Comparing the spellings loses one of them silently.
    odir = os.path.join(os.path.realpath(root), "openapi") + os.sep
    mdir = (os.path.realpath(mirror) + os.sep) if mirror else None
    for _pid, p in ev["R"]:
        p = os.path.realpath(p)
        if p.startswith(odir) and os.path.basename(p) in docs:
            opened.add(os.path.basename(p))
        elif mdir and p.startswith(mdir) and os.path.basename(p) in docs:
            opened.add(os.path.basename(p))
        elif p in alias:
            opened.add(alias[p])
    return opened


def run_one(entry, root, docs, alias, mirror, timeout=900):
    """Run one registry row; return dict(opened, exit, spawns, ev). Raises Void."""
    script = os.path.join(root, "scripts", entry["script"])
    if not os.path.isfile(script):
        raise Void("%s: no such script" % script)
    with tempfile.TemporaryDirectory() as td:
        log = os.path.join(td, "log")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": td, "LC_ALL": "C.UTF-8"}
        for k, v in (entry.get("env") or {}).items():
            env[k] = v.format(MIRROR=mirror or "")
        p = subprocess.run([sys.executable, "-I", SELF, "--child", log, script] + entry["argv"],
                           cwd=root, env=env, capture_output=True, text=True, timeout=timeout)
        if not os.path.exists(log):
            raise Void("%s: the child wrote no log at all (hook never ran?)" % entry["script"])
        ev = parse_log(log)
    # liveness: the sentinel open of the script itself must be in the log
    if not any(os.path.realpath(path) == os.path.realpath(script) for _pid, path in ev["R"]):
        raise Void("%s: the audit hook did not record the sentinel open -- it never fired"
                   % entry["script"])
    if not ev["R"]:
        raise Void("%s: zero opens recorded" % entry["script"])
    ends = [int(c) for pid, c in ev["E"]]
    code = ends[-1] if ends else None     # the outermost child writes E last
    if p.returncode not in entry["exit"] or (ends and code not in entry["exit"]):
        raise Void("%s %s: exited %s, expected one of %s -- not a real run, so its opens say "
                   "nothing about a real one.\n--- stderr tail ---\n%s"
                   % (entry["script"], " ".join(entry["argv"]), p.returncode,
                      sorted(entry["exit"]), "\n".join((p.stderr or "").splitlines()[-8:])))
    return dict(opened=classify(ev, root, docs, alias, mirror), exit=p.returncode,
                spawns=[t for _p, t in ev["X"]], net=ev["N"], writes=len(ev["W"]))


def inventory_gaps(root):
    """Scripts that reference documents and are in neither REGISTRY nor UNMEASURED."""
    known = {r["script"] for r in REGISTRY} | set(UNMEASURED)
    out = []
    for f in sorted(glob.glob(os.path.join(root, "scripts", "*"))):
        if not os.path.isfile(f) or f.endswith((".txt", ".pyc")):
            continue
        name = os.path.basename(f)
        if name == os.path.basename(SELF) or name in known:
            continue
        if _REF.search(open(f, errors="replace").read()):
            out.append(name)
    return out


def check_claims(root):
    """Every claim quotation must still be in its script (whitespace-normalised)."""
    bad = []
    for r in REGISTRY:
        if not r["claim"]:
            continue
        text = " ".join(open(os.path.join(root, "scripts", r["script"]),
                             errors="replace").read().split())
        if " ".join(r["claim"][1].split()) not in text:
            bad.append((r["script"], r["claim"][1]))
    return bad


def snapshot(dst):
    ign = shutil.ignore_patterns(".git", ".claude", "__pycache__", "*.pyc")
    shutil.copytree(ROOT, dst, ignore=ign, symlinks=True, dirs_exist_ok=True)


def measure(root, only=None):
    """Run the whole registry against `root`. Returns (rows, ctx). Raises Void."""
    docs = documents(root)
    alias, orphans = configmap_aliases(root, docs)
    if not alias:
        raise Void("no ConfigMap mapped onto any document")
    cons = consumed(root, docs)
    gaps = inventory_gaps(root)
    if gaps:
        raise Void("scripts reference documents but are in neither REGISTRY nor UNMEASURED: %s"
                   % gaps)
    stale = check_claims(root)
    if stale:
        raise Void("a claim quotation is no longer in its script (registry stale): %r" % stale)
    mirror = tempfile.mkdtemp(prefix="doccov-mirror-")
    try:
        for n in docs:
            shutil.copy(os.path.join(root, "openapi", n), os.path.join(mirror, n))
        rows = []
        # non-generators first, so a generator cannot alter what a checker then reads
        order = sorted(REGISTRY, key=lambda r: bool(r.get("gen")))
        for e in order:
            if only and e["script"] not in only:
                continue
            m = run_one(e, root, docs, alias, mirror)
            rows.append(dict(entry=e, **m))
    finally:
        shutil.rmtree(mirror, ignore_errors=True)
    if not rows:
        raise Void("zero scripts measured")
    return rows, dict(docs=sorted(docs), consumed=cons, orphans=orphans, alias=alias)


def evaluate(rows, ctx):
    """-> list of (row, scope_name, unopened) for rows whose claim leaves documents unread."""
    out = []
    for r in rows:
        c = r["entry"]["claim"]
        if not c:
            continue
        scope = ctx["docs"] if c[0] == "vendored" else ctx["consumed"]
        un = sorted(set(scope) - r["opened"])
        if un:
            out.append((r, c[0], un))
    return out


def report(rows, ctx):
    docs = ctx["docs"]
    print("documents on disk: %d   consumed (providers.CONFIGMAP_PROVIDERS): %d   vendored-not-"
          "consumed: %s" % (len(docs), len(ctx["consumed"]),
                            ", ".join(sorted(set(docs) - set(ctx["consumed"]))) or "none"))
    if ctx["orphans"]:
        print("ConfigMaps matching NO vendored document: %s" % ", ".join(ctx["orphans"]))
    print()
    for r in rows:
        e = r["entry"]
        c = e["claim"]
        label = e["script"] + (" " + " ".join(e["argv"]) if e["argv"] else "")
        un = sorted(set(docs) - r["opened"])
        print("%s" % label)
        print("  claims: %s" % ("%s -- %r" % c if c else "no document-wide verdict"))
        print("  opened %d/%d   never opened: %s" % (len(r["opened"]), len(docs),
                                                      ", ".join(un) or "none"))
        if r["spawns"]:
            print("  spawned: %s" % "; ".join(sorted(set(r["spawns"]))))
    print("\nunmeasured (listed, never counted as clean):")
    for k, v in sorted(UNMEASURED.items()):
        print("  %-28s %s" % (k, v))


# ------------------------------------------------------------------ self-test

def _fail(msg):
    raise RuntimeError("SELF-TEST FAILED: " + msg)


def _expect_void(label, thunk):
    try:
        thunk()
    except Void:
        return
    _fail("VOID arm %r returned instead of raising Void" % label)


def self_test():
    with tempfile.TemporaryDirectory() as td:
        tree = os.path.join(td, "tree")
        snapshot(tree)
        rows, ctx = measure(tree)
        base = {(r["entry"]["script"], tuple(r["entry"]["argv"])): r for r in rows}

        # 0. the measurement saw something and the hook demonstrably fired for every row
        if not any(r["opened"] for r in rows):
            _fail("no script opened any document: the instrument is blind")
        if any(r["net"] for r in rows):
            _fail("a script attempted network access: %r" % [r["net"] for r in rows if r["net"]])

        # 1. POSITIVE CONTROL, REAL SCRIPT, REAL PATH. Subject chosen from the data: a document
        #    that the baseline shows assert_auth_crds.py genuinely opened, supplied by exactly
        #    one provider directory. Remove that provider's RestDefinitions in a copy of the
        #    tree; the script still runs to the same exit as at baseline and reads one
        #    document fewer. (type_drift_sweep.py cannot be the subject: its own "expected 36
        #    kinds" guard turns a missing provider into exit 2, and the instrument VOIDs on
        #    that -- the right behaviour, but not a measurement of a completed run.)
        tds = base[("assert_auth_crds.py", ())]
        if not tds["opened"]:
            _fail("baseline assert_auth_crds.py opened nothing; cannot choose a subject")
        victim_prov = None
        for prov in sorted(os.listdir(os.path.join(tree, "restdefinitions"))):
            doc = _doc_of_provider(tree, prov, ctx)
            if doc and doc in tds["opened"] and doc not in _docs_of_other_providers(tree, prov, ctx):
                victim_prov, victim_doc = prov, doc
                break
        if not victim_prov:
            _fail("no provider whose document ONLY it supplies and that the script opened")
        t2 = os.path.join(td, "tree2")
        snapshot(t2)
        shutil.rmtree(os.path.join(t2, "restdefinitions", victim_prov))
        rows2, ctx2 = measure(t2, only={"assert_auth_crds.py"})
        r2 = [r for r in rows2 if r["entry"]["script"] == "assert_auth_crds.py"][0]
        if victim_doc in r2["opened"]:
            _fail("withheld %s but the script still opened it" % victim_doc)
        lost = tds["opened"] - r2["opened"]
        if lost != {victim_doc}:
            _fail("expected to lose exactly %s, lost %s" % (victim_doc, sorted(lost)))
        fin = evaluate(rows2, ctx2)
        if not any(r["entry"]["script"] == "assert_auth_crds.py" and victim_doc in un
                   for r, _s, un in fin):
            _fail("the instrument did not report %s unopened for a claiming script" % victim_doc)
        if main_exit(rows2, ctx2) != 1:
            _fail("withheld document did not yield exit 1")

        # 2. NEGATIVE of the same arm: the untouched tree must not report that document
        if any(victim_doc in un for r, _s, un in evaluate(rows, ctx)
               if r["entry"]["script"] == "assert_auth_crds.py"):
            _fail("baseline already reports %s unopened" % victim_doc)

        # 3. MANIFEST ARM, real path: a document on disk that CHECKSUMS.txt omits is never
        #    fetched by check_oas_drift.py. Subject: a document the baseline shows it fetched.
        drift = base[("check_oas_drift.py", ())]
        if not drift["opened"]:
            _fail("baseline check_oas_drift.py fetched nothing; cannot choose a subject")
        subject = sorted(drift["opened"])[0]
        t3 = os.path.join(td, "tree3")
        snapshot(t3)
        man = os.path.join(t3, "openapi", "CHECKSUMS.txt")
        keep = [ln for ln in open(man) if not ln.rstrip().endswith("  " + subject)]
        if len(keep) == len(open(man).readlines()):
            _fail("manifest has no line for %s" % subject)
        open(man, "w").write("".join(keep))
        rows3, ctx3 = measure(t3, only={"check_oas_drift.py"})
        r3 = rows3[0]
        if subject in r3["opened"]:
            _fail("manifest without %s but check_oas_drift.py still fetched it" % subject)
        if not any(subject in un for _r, _s, un in evaluate(rows3, ctx3)):
            _fail("document absent from the manifest was not reported")

        # 4. VOID ARMS. each must raise Void, never pass.
        e0 = dict(script="validate.py", argv=[], exit={0}, claim=None)
        empty = os.path.join(td, "empty")
        os.makedirs(os.path.join(empty, "openapi"))
        _expect_void("zero documents", lambda: documents(empty))
        _expect_void("zero scripts", lambda: _zero_scripts(tree))
        _expect_void("hook never fired", lambda: _hookless(tree))
        # a script that opens a real document and then dies: its opens are those of a
        # truncated run, so the instrument must refuse to read them as a measurement
        died = os.path.join(tree, "scripts", "_died.py")
        open(died, "w").write("import sys\nopen('openapi/profile.json').read(1)\nsys.exit(7)\n")
        _expect_void("wrong exit code", lambda: run_one(
            dict(e0, script="_died.py", exit={0}), tree, documents(tree), ctx["alias"], None))
        os.unlink(died)
        _expect_void("unregistered script", lambda: _unregistered(tree))
        _expect_void("stale claim quotation", lambda: _stale_claim(tree))

        # 5. a script that tries the network is refused, not followed
        probe = os.path.join(tree, "scripts", "_net_probe.py")
        open(probe, "w").write("import socket,sys\n"
                               "try:\n socket.getaddrinfo('example.com',80)\n"
                               "except OSError: sys.exit(0)\nsys.exit(3)\n")
        rr = run_one(dict(script="_net_probe.py", argv=[], exit={0}, claim=None),
                     tree, documents(tree), ctx["alias"], None)
        if not rr["net"]:
            _fail("network attempt was not recorded")
        os.unlink(probe)
    print("self-test OK: %d scripts measured, hook live on every row, withheld document "
          "reported unopened (real script, exit 1), manifest-omitted document reported, "
          "network refused, 6 VOID arms void" % len(rows))


def _doc_of_provider(tree, prov, ctx):
    import yaml
    for f in sorted(glob.glob(os.path.join(tree, "restdefinitions", prov, "*.yaml"))):
        d = yaml.safe_load(open(f))
        p = (d["spec"].get("oasPath") or "")
        m = re.search(r"/arubacloud-([a-z0-9]+)-openapi/", p)
        if m:
            cm = os.path.join(tree, "configmaps", m.group(1) + "-openapi.yaml")
            return ctx["alias"].get(os.path.realpath(cm))
    return None


def _docs_of_other_providers(tree, prov, ctx):
    out = set()
    for p in os.listdir(os.path.join(tree, "restdefinitions")):
        if p != prov:
            d = _doc_of_provider(tree, p, ctx)
            if d:
                out.add(d)
    return out


def _zero_scripts(tree):
    global REGISTRY
    saved = REGISTRY
    REGISTRY = []
    try:
        measure(tree)
    finally:
        REGISTRY = saved


def _hookless(tree):
    """Simulate a hook that never fired: a child whose log lacks the sentinel."""
    global SELF
    saved = SELF
    stub = os.path.join(tempfile.mkdtemp(), "nohook.py")
    open(stub, "w").write(
        "import sys, runpy\nopen(sys.argv[2], 'a').close()\nsys.argv = sys.argv[3:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    SELF = stub          # a runner that runs the script and leaves an EMPTY log: no hook
    try:
        run_one(dict(script="type_drift_sweep.py", argv=[], exit={0}, claim=None),
                tree, documents(tree), {}, None)
    finally:
        SELF = saved


def _unregistered(tree):
    p = os.path.join(tree, "scripts", "_unlisted.py")
    open(p, "w").write("import glob\nglob.glob('openapi/*.json')\n")
    try:
        measure(tree, only={"type_drift_sweep.py"})
    finally:
        os.unlink(p)


def _stale_claim(tree):
    global REGISTRY
    saved = REGISTRY
    REGISTRY = [dict(saved[0], claim=("vendored", "a sentence that is not in validate.py"))]
    try:
        measure(tree)
    finally:
        REGISTRY = saved


def main_exit(rows, ctx):
    return 1 if evaluate(rows, ctx) else 0


def main(argv):
    _refuse_under_optimize()
    if argv and argv[0] == "--child":
        return child(argv[1:])
    try:
        if "--self-test" in argv:
            self_test()
            return 0
        with tempfile.TemporaryDirectory() as td:
            tree = os.path.join(td, "tree")
            snapshot(tree)
            only = set(argv[argv.index("--only") + 1].split(",")) if "--only" in argv else None
            rows, ctx = measure(tree, only)
        report(rows, ctx)
        findings = evaluate(rows, ctx)
        if findings:
            print("\nFINDING: a script claiming a document-wide property never opened every "
                  "document in the scope it claims:", file=sys.stderr)
            for r, scope, un in findings:
                print("  %s %s  claims %r (%s) -- never opened: %s"
                      % (r["entry"]["script"], " ".join(r["entry"]["argv"]),
                         r["entry"]["claim"][1], scope, ", ".join(un)), file=sys.stderr)
            return 1
        print("\nOK: every claiming script opened every document in its claimed scope.")
        return 0
    except Void as e:
        print("VOID: %s\n  This is not a pass." % e, file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
