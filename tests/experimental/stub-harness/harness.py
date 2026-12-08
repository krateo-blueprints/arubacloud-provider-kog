#!/usr/bin/env python3
"""Shared plumbing for the stub harness (#241). Offline self-test: python3 -I harness.py --self-test
                    python3 -I harness.py pins REPO     (print the pins, or VOID)

Four things the scripts used to each do by hand, wrongly or not at all:

  read_pins     the oasgen / kind-node pins are read from validate.yaml, where CI reads them. A line
                that stops matching VOIDs (exit 2); it never falls back to a default or to "". The
                `# CURRENT PIN:` comment must agree with OASGEN_VERSION or it VOIDs too.
  take_cluster  the cluster name is a parameter (`--cluster NAME`), validated, with a per-script
                default; two concurrent runs pick two names instead of editing the source.
  create_cluster / teardown_guard
                refuse to build over an existing cluster (it would not be ours to delete), then
                delete the cluster on ANY exit path of the guarded block (exception, SystemExit,
                Ctrl-C, SIGTERM) with a Python try/finally, not a shell trap.
  idempotent_create
                `kubectl create` that survives a re-run (dry-run to YAML, then apply).
"""
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time

VOID_EXIT = 2


class Void(SystemExit):
    """The instrument cannot give an answer. Exit 2, distinct from a failed check (1)."""
    def __init__(self, msg):
        super().__init__(VOID_EXIT)
        self.msg = f"VOID: {msg}"
        print(self.msg, file=sys.stderr)

    def __str__(self):
        return self.msg


# ------------------------------------------------------------------ pins
_VER = r"\d+\.\d+\.\d+"


def _only(wf, pattern, what):
    ms = re.findall(pattern, wf, re.M)
    if len(ms) != 1:
        raise Void(f"{what}: expected exactly 1 match in validate.yaml, found {len(ms)}. "
                   f"Refusing to guess a pin (a silently empty pin measures an unidentified binary)")
    return ms[0].strip()


def read_pins(wf):
    """(oasgen_version, kind_node_image) from validate.yaml text. VOIDs, never defaults."""
    oasgen = _only(wf, rf'^\s*OASGEN_VERSION:\s*"({_VER})"\s*(?:#.*)?$', "OASGEN_VERSION")
    node = _only(wf, r'^\s*KIND_NODE_IMAGE:\s*(kindest/node:v\d+\.\d+\.\d+)\s*(?:#.*)?$', "KIND_NODE_IMAGE")
    comment = _only(wf, rf'^\s*#\s*CURRENT PIN:\s*({_VER})\b.*$', "'# CURRENT PIN:' comment")
    if comment != oasgen:
        raise Void(f"'# CURRENT PIN: {comment}' disagrees with OASGEN_VERSION {oasgen}")
    return oasgen, node


def read_pins_from_repo(repo):
    path = f"{repo}/.github/workflows/validate.yaml"
    try:
        wf = open(path).read()
    except OSError as e:
        raise Void(f"cannot read {path}: {e}")
    return read_pins(wf)


# ------------------------------------------------------------------ generation attribution (#253)
GEN_VERIFIED = "verified"
GEN_UNVERIFIABLE = "not-converged"

# Stated beside every reading, the way the image-pin guard's success line states that the registry
# was not consulted. The limit is part of the measurement.
GEN_LIMIT = ("limit: a status.observedGeneration equal to metadata.generation attributes the conditions of a "
             "CONVERGED pass to that generation; a non-converged pass carries no stamp by design, so a stale "
             "non-converged verdict cannot be told from a fresh one; the conditions themselves carry no "
             "observedGeneration (omitempty, never populated here)")


def attribute_generation(cr, label="CR"):
    """Read metadata.generation and status.observedGeneration beside the conditions. Returns
    (state, line). THREE states, not two:
      both present, equal       -> GEN_VERIFIED: conditions attributable to that generation.
      both present, different   -> VOID: a verdict that cannot be attributed to a known spec is not readable.
      observedGeneration ABSENT -> GEN_UNVERIFIABLE: the controller withholds the stamp on a pass that has not
                                   converged, so absence is NOT an error and must not VOID (it would cry wolf on
                                   every non-converged pass).
    metadata.generation absent is a VOID: there is nothing to compare against."""
    gen = (cr.get("metadata") or {}).get("generation")
    obs = (cr.get("status") or {}).get("observedGeneration")
    if gen is None:
        raise Void(f"{label}: metadata.generation is absent, so no condition can be attributed to a spec")
    if obs is not None and obs != gen:
        raise Void(f"{label}: metadata.generation={gen} but status.observedGeneration={obs}: the conditions "
                   f"describe a different spec than the one on the object; not a readable result")
    if obs is None:
        return GEN_UNVERIFIABLE, (f"{label}: metadata.generation={gen}, status.observedGeneration=absent: pass NOT "
                                  f"converged, generation attribution unavailable on this pass; {GEN_LIMIT}")
    return GEN_VERIFIED, (f"{label}: metadata.generation={gen} == status.observedGeneration={obs}: conditions "
                          f"verified at generation {gen}; {GEN_LIMIT}")


def attribute_saved(cr_txt, label="CR"):
    """attribute_generation for a CR as SAVED by a driver (the text of `kubectl get -o json`). A saved CR
    that is empty, not JSON, or not an object is a VOID (`{}` VOIDs in attribute_generation): the conditions cannot be attributed to anything,
    and an empty file must not read as 'nothing to attribute'. Returns (state, line)."""
    try:
        cr = json.loads(cr_txt)
    except (ValueError, TypeError):
        raise Void(f"{label}: the saved CR is not JSON ({len(cr_txt or '')} bytes): "
                   f"its conditions cannot be attributed to a generation")
    if not isinstance(cr, dict):
        raise Void(f"{label}: the saved CR is not a JSON object: nothing to attribute")
    return attribute_generation(cr, label)


def attribute_many(items):
    """items: [(label, saved_cr_text)]. Attributes EVERY one before deciding, so a single mismatch does not
    hide the others, then VOIDs once if any was unreadable. Returns [(label, state, line)] when none was."""
    ok, bad = [], []
    for label, txt in items:
        try:
            st, line = attribute_saved(txt, label)
            ok.append((label, st, line))
        except Void as e:
            bad.append(str(e))
    if bad:
        raise Void(f"{len(bad)} of {len(items)} saved CR(s) cannot be attributed to a generation: " + " | ".join(bad))
    return ok


# ------------------------------------------------------------------ cluster name
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


def take_cluster(argv, default, legacy_env=None, environ=os.environ):
    """Pull `--cluster NAME` out of argv. Returns (name, remaining_argv). Precedence: the flag, then
    the legacy env var (kept so existing drivers keep working), then `default`."""
    argv = list(argv)
    name = None
    if "--cluster" in argv:
        i = argv.index("--cluster")
        if i + 1 >= len(argv):
            raise Void("--cluster needs a NAME")
        name = argv[i + 1]
        del argv[i:i + 2]
    name = name or (environ.get(legacy_env) if legacy_env else None) or default
    if not _NAME.match(name):
        raise Void(f"cluster name {name!r} is not a valid kind cluster name")
    return name, argv


def take_flag(argv, flag):
    argv = list(argv)
    if flag in argv:
        argv.remove(flag)
        return True, argv
    return False, argv


# ------------------------------------------------------------------ cluster lifecycle
def _real(args):
    r = subprocess.run(args, text=True, capture_output=True)
    return r.returncode, r.stdout


def cluster_exists(name, runner=_real):
    rc, out = runner(["kind", "get", "clusters"])
    if rc:
        raise Void("`kind get clusters` failed: cannot tell whether the name is free")
    return name in out.split()


def delete_cluster(name, runner=_real):
    """Delete and VERIFY gone. Raises on a cluster that is still there."""
    runner(["kind", "delete", "cluster", "--name", name])
    if cluster_exists(name, runner):
        raise SystemExit(f"TEARDOWN INCOMPLETE: cluster {name} still exists")


@contextlib.contextmanager
def teardown_guard(name, always=False, runner=_real):
    """Delete cluster `name` when the block exits by ANY failure path; with always=True, on success
    too. Enter it only for a cluster this process created (create_cluster checks that)."""
    def term(signum, frame):
        raise SystemExit(128 + signum)
    old = None
    try:
        old = signal.signal(signal.SIGTERM, term)
    except ValueError:      # not the main thread: the try/finally below still covers exceptions
        pass
    ok = False
    try:
        yield
        ok = True
    finally:
        try:
            if always or not ok:
                print(f"teardown_guard: deleting cluster {name} ({'requested' if ok else 'run did not finish'})",
                      flush=True)
                delete_cluster(name, runner)
        finally:
            if old is not None:
                signal.signal(signal.SIGTERM, old)


def run_then_teardown(name, argv, runner=_real):
    """Run argv as a child; delete cluster `name` afterwards however the child ended (it failed, it
    was killed, or this process got Ctrl-C/SIGTERM). Returns the child's exit code."""
    with teardown_guard(name, always=True, runner=runner):
        return subprocess.run(argv).returncode


def create_cluster(name, node, runner=_real, wait="120s"):
    """kind create, refusing a name that is taken (it would not be ours to tear down)."""
    if cluster_exists(name, runner):
        raise Void(f"a kind cluster named {name!r} already exists; pick another with --cluster, "
                   f"or `down` it. Not building over it, and not deleting it")
    rc, _ = runner(["kind", "create", "cluster", "--name", name, "--image", node, "--wait", wait])
    if rc:
        # a half-built cluster IS ours (the name was free a moment ago)
        delete_cluster(name, runner)
        raise SystemExit(f"kind create cluster {name} failed; the partial cluster was deleted")


# ------------------------------------------------------------------ idempotent create
def idempotent_create(kubectl, create_args, run):
    """`kubectl create <create_args>` that a re-run survives: render with --dry-run=client and apply
    the YAML. `kubectl` is the argv prefix (incl. --context and -n); run(argv, inp=None) -> stdout,
    raising on failure."""
    yml = run([*kubectl, "create", *create_args, "--dry-run=client", "-o", "yaml"])
    return run([*kubectl, "apply", "-f", "-"], inp=yml)


# ------------------------------------------------------------------ self-test
def self_test():
    fails = []

    def arm(name, ok, detail=""):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            fails.append(name)

    def voids(fn):
        try:
            fn()
        except Void as e:
            return e.code == VOID_EXIT
        return False

    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(here, "..", "..", ".."))
    real = open(f"{repo}/.github/workflows/validate.yaml").read()
    devnull = open(os.devnull, "w")

    print("self-test: pins (#241 1) -- a line that stops matching must VOID")
    with contextlib.redirect_stderr(devnull):
        o, n = read_pins(real)
        arm("the real validate.yaml reads to a version and a node image",
            re.fullmatch(_VER, o) is not None and n.startswith("kindest/node:v"), f"{o} {n}")
        ren = re.sub(r"^(\s*)OASGEN_VERSION:", r"\1OASGEN_VER:", real, count=1, flags=re.M)
        arm("planted file differs from the real one (the rename really happened)", ren != real)
        arm("planted: OASGEN_VERSION line renamed -> VOID (not '' and not a default)", voids(lambda: read_pins(ren)))
        arm("planted: OASGEN_VERSION unquoted -> VOID",
            voids(lambda: read_pins(re.sub(r'(OASGEN_VERSION:\s*)"([^"]+)"', r"\1\2", real, count=1))))
        arm("planted: OASGEN_VERSION empty string -> VOID",
            voids(lambda: read_pins(re.sub(r'(OASGEN_VERSION:\s*)"[^"]+"', r'\1""', real, count=1))))
        arm("planted: a second OASGEN_VERSION line -> VOID (ambiguous)",
            voids(lambda: read_pins(real + '\n  OASGEN_VERSION: "9.9.9"\n')))
        arm("planted: KIND_NODE_IMAGE line removed -> VOID",
            voids(lambda: read_pins(re.sub(r"^\s*KIND_NODE_IMAGE:.*$", "", real, flags=re.M))))
        arm("planted: '# CURRENT PIN:' disagrees with OASGEN_VERSION -> VOID",
            voids(lambda: read_pins(real.replace(f"CURRENT PIN: {o}", "CURRENT PIN: 0.0.1", 1))))
        arm("planted: '# CURRENT PIN:' comment missing -> VOID",
            voids(lambda: read_pins(real.replace("CURRENT PIN:", "CURRENT:", 1))))
        arm("unreadable validate.yaml -> VOID", voids(lambda: read_pins_from_repo("/nonexistent-repo-241")))

    print("self-test: cluster name (#241 3)")
    arm("default is used when nothing is given", take_cluster(["a", "b"], "kog-x", environ={}) == ("kog-x", ["a", "b"]))
    arm("--cluster wins, and is removed from argv so positional args keep their place",
        take_cluster(["a", "--cluster", "mine", "b"], "kog-x", "E", {"E": "envname"}) == ("mine", ["a", "b"]))
    arm("legacy env var still honoured when no flag", take_cluster([], "kog-x", "E", {"E": "envname"})[0] == "envname")
    with contextlib.redirect_stderr(devnull):
        arm("an invalid name VOIDs", voids(lambda: take_cluster(["--cluster", "Bad_Name"], "kog-x", environ={})))
        arm("--cluster without a value VOIDs", voids(lambda: take_cluster(["--cluster"], "kog-x", environ={})))

    class Fake:
        """A kind that records calls. create_fails / delete_noop plant failures."""
        def __init__(self, existing=(), create_fails=False, delete_noop=False):
            self.clusters, self.calls = set(existing), []
            self.create_fails, self.delete_noop = create_fails, delete_noop

        def __call__(self, args):
            self.calls.append(tuple(args))
            if args[:3] == ["kind", "get", "clusters"]:
                return 0, "\n".join(sorted(self.clusters))
            if args[:3] == ["kind", "create", "cluster"]:
                self.clusters.add(args[args.index("--name") + 1])
                return (1 if self.create_fails else 0), ""
            if args[:3] == ["kind", "delete", "cluster"] and not self.delete_noop:
                self.clusters.discard(args[args.index("--name") + 1])
            return 0, ""

    print("self-test: teardown (#241 2) -- a try/finally, proven by dying")
    quiet = contextlib.redirect_stdout(open(os.devnull, "w"))
    f = Fake()
    create_cluster("c1", "img", f)
    try:
        with quiet, teardown_guard("c1", runner=f):
            raise RuntimeError("run died between bring-up and teardown")
    except RuntimeError:
        pass
    arm("an exception inside the guard deletes the cluster", "c1" not in f.clusters)
    f = Fake({"c2"})
    try:
        with quiet, teardown_guard("c2", runner=f):
            raise SystemExit("a script's own SystemExit(failed: ...)")
    except SystemExit:
        pass
    arm("SystemExit inside the guard deletes the cluster", "c2" not in f.clusters)
    f = Fake({"c3"})
    try:
        with quiet, teardown_guard("c3", runner=f):
            raise KeyboardInterrupt
    except KeyboardInterrupt:
        pass
    arm("Ctrl-C inside the guard deletes the cluster", "c3" not in f.clusters)
    f = Fake({"c4"})
    code = None
    try:
        with quiet, teardown_guard("c4", runner=f):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(2)
    except SystemExit as e:
        code = e.code
    arm("SIGTERM inside the guard becomes SystemExit(143)", code == 143, str(code))
    arm("... and deletes the cluster", "c4" not in f.clusters)
    f = Fake({"c5"})
    with quiet, teardown_guard("c5", runner=f):
        pass
    arm("success without always=True KEEPS the cluster (up leaves it for run)", "c5" in f.clusters)
    with quiet, teardown_guard("c5", always=True, runner=f):
        pass
    arm("success with always=True deletes it", "c5" not in f.clusters)
    f = Fake({"c6"}, delete_noop=True)
    msg = ""
    try:
        with quiet, teardown_guard("c6", always=True, runner=f):
            pass
    except SystemExit as e:
        msg = str(e)
    arm("a delete that did not delete is reported, not trusted", "TEARDOWN INCOMPLETE" in msg)
    f = Fake({"c7"})
    with quiet:
        rc = run_then_teardown("c7", [sys.executable, "-c", "raise SystemExit(3)"], f)
    arm("run_then_teardown: a child that FAILS still gets its cluster deleted, and its code is returned",
        rc == 3 and "c7" not in f.clusters, f"rc={rc}")
    f = Fake({"taken"})
    with contextlib.redirect_stderr(devnull):
        arm("create_cluster refuses a name that exists (it is not ours)", voids(lambda: create_cluster("taken", "img", f)))
    arm("... and never issued a create or a delete against it",
        not any(c[:3] in (("kind", "create", "cluster"), ("kind", "delete", "cluster")) for c in f.calls))
    f = Fake(create_fails=True)
    try:
        create_cluster("half", "img", f)
    except SystemExit:
        pass
    arm("a create that fails part-way deletes the partial cluster", "half" not in f.clusters)

    print("self-test: idempotent create (#241 4)")

    class FakeKube:
        """A cluster where `create` fails AlreadyExists for a name already made; apply never does."""
        def __init__(self):
            self.made, self.applied = {"stub-src"}, 0     # already there, as on a re-run

        def __call__(self, argv, inp=None):
            if "--dry-run=client" in argv:
                return "kind: ConfigMap\n"
            if "create" in argv:
                n = argv[argv.index("create") + 2]
                if n in self.made:
                    raise SystemExit(f"AlreadyExists: {n}")
                self.made.add(n)
                return ""
            if "apply" in argv:
                self.applied += 1
                return ""
            raise AssertionError(argv)
    fk = FakeKube()
    try:
        idempotent_create(["kubectl", "--context", "c"], ["configmap", "stub-src"], fk)
        arm("a configmap that already exists does not stop the run", fk.applied == 1)
    except SystemExit as e:
        arm("a configmap that already exists does not stop the run", False, str(e))
    try:
        FakeKube()(["kubectl", "--context", "c", "create", "configmap", "stub-src"])
        arm("positive control: the plain `create` the old code used DOES fail on that state", False)
    except SystemExit:
        arm("positive control: the plain `create` the old code used DOES fail on that state", True)

    print("self-test: generation attribution (#253) -- three states, and absence is NOT a VOID")
    mk = lambda g, o: {"metadata": {"generation": g}, "status": ({} if o is None else {"observedGeneration": o})}
    with contextlib.redirect_stderr(devnull):
        st, line = attribute_generation(mk(3, 3), "x")
        arm("equal -> verified, and the line says verified at generation 3", st == GEN_VERIFIED and "verified at generation 3" in line)
        arm("the verified line states what it cannot see (non-converged, no per-condition stamp)",
            "non-converged" in line and "carry no observedGeneration" in line)
        arm("planted mismatch (generation 3, observed 2) -> VOID", voids(lambda: attribute_generation(mk(3, 2), "x")))
        try:
            st, line = attribute_generation(mk(3, None), "x")
            absent_ok = st == GEN_UNVERIFIABLE and "NOT converged" in line and "verified at" not in line
        except Void:
            absent_ok = False       # a VOID here is the cry-wolf defect: an assertion failure, not a dead process
        arm("observedGeneration ABSENT -> NOT a VOID; reported not-converged, not 'verified'", absent_ok)
        arm("metadata.generation absent -> VOID", voids(lambda: attribute_generation({"status": {"observedGeneration": 1}}, "x")))
        arm("observedGeneration 0 vs generation 1 is a disagreement, not an absence", voids(lambda: attribute_generation(mk(1, 0), "x")))

    def _void_or_false(fn):
        """voids(), but any OTHER exception is a failed arm, not a dead process."""
        try:
            return voids(fn)
        except Exception:
            return False
    print("self-test: saved CRs (#253) -- a file is read, an empty file is not 'nothing to attribute'")
    with contextlib.redirect_stderr(devnull):
        arm("saved JSON, equal -> verified", attribute_saved(json.dumps(mk(2, 2)), "x")[0] == GEN_VERIFIED)
        arm("saved JSON, absent stamp -> not-converged, not a VOID", attribute_saved(json.dumps(mk(2, None)), "x")[0] == GEN_UNVERIFIABLE)
        arm("saved JSON, mismatch -> VOID", voids(lambda: attribute_saved(json.dumps(mk(2, 1)), "x")))
        arm("an EMPTY saved CR -> VOID", voids(lambda: attribute_saved("", "x")))
        arm("a saved `{}` -> VOID (via the absent metadata.generation; there is no separate emptiness check to mutate)",
            voids(lambda: attribute_saved("{}", "x")))
        arm("saved text that is not JSON -> VOID", voids(lambda: attribute_saved("Error from server (NotFound)", "x")))
        arm("saved JSON that is not an object (`null`, `[]`) -> VOID",
            all(_void_or_false(lambda t=t: attribute_saved(t, "x")) for t in ("null", "[]")))
        arm("attribute_many: all readable -> one result per item, states preserved",
            [r[1] for r in attribute_many([("a", json.dumps(mk(1, 1))), ("b", json.dumps(mk(1, None)))])]
            == [GEN_VERIFIED, GEN_UNVERIFIABLE])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            arm("attribute_many: ONE mismatch among three -> VOID",
                voids(lambda: attribute_many([("a", json.dumps(mk(1, 1))), ("bad", json.dumps(mk(3, 2))), ("c", "")])))
        arm("... the VOID counts 2 of 3 and names BOTH unreadable ones (the first did not hide the second)",
            "2 of 3" in err.getvalue() and "bad: metadata.generation=3" in err.getvalue() and "c: the saved CR is not JSON" in err.getvalue())

    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    if len(sys.argv) == 3 and sys.argv[1] == "pins":
        print("OASGEN_VERSION=%s KIND_NODE_IMAGE=%s" % read_pins_from_repo(sys.argv[2]))
        sys.exit(0)
    sys.exit(__doc__)
