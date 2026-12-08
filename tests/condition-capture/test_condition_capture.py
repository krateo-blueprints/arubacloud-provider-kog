#!/usr/bin/env python3
"""Positive control and empty-input tests for scripts/condition_capture.py.

    python3 tests/condition-capture/test_condition_capture.py

The positive control is what shows the detector DETECTS: a fixture with one child per
outcome, each asserted by name. The empty-input tests are what show the guard can FIRE:
every "nothing found" branch is driven and must exit 3 naming what was absent.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "..", "scripts", "condition_capture.py")
FIXTURE = os.path.join(HERE, "fixture.json")

sys.path.insert(0, os.path.join(HERE, "..", "..", "scripts"))
import condition_capture as cc  # noqa: E402


def run(path):
    return subprocess.run([sys.executable, "-I", SCRIPT, "--fixture", path],
                          capture_output=True, text=True)


def with_record(rec):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(rec, f)
    f.close()
    return f.name


def base():
    return copy.deepcopy(json.load(open(FIXTURE)))


class Control(unittest.TestCase):
    def test_verdicts(self):
        p = run(FIXTURE)
        self.assertEqual(p.returncode, 0, p.stderr)
        blocks = {}
        cur = None
        for ln in p.stdout.split("== VERDICT SUMMARY")[0].splitlines():
            if ln.startswith("  child "):
                cur = ln.split()[1].rstrip(":").rsplit("/", 1)[-1]
                blocks[cur] = []
            elif cur:
                blocks[cur].append(ln)
        txt = {k: "\n".join(v) for k, v in blocks.items()}
        self.assertEqual(len(txt), 5, "all four fixture children must be reported")
        # the two the lead asked for
        self.assertIn("PROPAGATED (", txt["vpc-prop"])
        self.assertNotIn("NOT PROPAGATED", txt["vpc-prop"])
        self.assertIn("INVISIBLE TO PARENT", txt["lb-syncedonly"])
        # D and P, with the relation stated, on every flap
        for k, v in txt.items():
            self.assertRegex(v, r"D=<?[\d.]+s\s+P=[\d.]+s", k)
            self.assertRegex(v, r"relation: D (<|>=) P", k)
        # parent already Ready=False/Creating, status never changes: only the message
        # moves "1 of 2" -> "2 of 2" and gains the child's name. lastTransitionTime is
        # outside the window, so a timestamp-only detector would say NOT PROPAGATED.
        self.assertIn("PROPAGATED (attributable", txt["db-reasononly"])
        self.assertNotIn("NOT PROPAGATED", txt["db-reasononly"])
        self.assertIn("'1 of 2 managed children are not ready: net-other'",
                      txt["db-reasononly"])
        self.assertIn("'2 of 2 managed children are not ready: net-other, db-reasononly'",
                      txt["db-reasononly"])
        # the distinction that is the deliverable
        self.assertIn("NOT SAMPLED", txt["subnet-notsampled"])
        self.assertNotIn("NOT PROPAGATED", txt["subnet-notsampled"])
        self.assertIn("NOT PROPAGATED", txt["sg-notprop"])
        self.assertNotIn("NOT SAMPLED", txt["sg-notprop"])


class ParentAlreadyDown(unittest.TestCase):
    def verdict(self, mutate):
        r = base()
        mutate(r)
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        i = [n for n, l in enumerate(lines) if l.startswith("  child") and
             l.split()[1].endswith("db-reasononly:")][0]
        return "\n".join(lines[i:i + 5])

    def test_no_attributable_change_is_not_assessable(self):
        def flat(r):  # message never changes: nothing attributable, status never moves
            for smp in r["samples"]:
                rd = smp["compositions"][0]["parent"]["ready"]
                if rd["status"] == "False" and "db-reasononly" in rd["message"]:
                    rd["message"] = "1 of 2 managed children are not ready: net-other"
        v = self.verdict(flat)
        self.assertIn("NOT ASSESSABLE", v)
        self.assertNotIn("NOT PROPAGATED", v)

    def test_unattributable_message_churn_is_not_evidence(self):
        def churn(r):  # wording churns, no name and no count change (core-provider#298)
            for smp in r["samples"]:
                rd = smp["compositions"][0]["parent"]["ready"]
                if rd["status"] == "False" and "db-reasononly" in rd["message"]:
                    rd["message"] = "1 of 2 managed children are not ready: net-other (waiting)"
        v = self.verdict(churn)
        self.assertIn("NOT ASSESSABLE", v)
        self.assertIn("does not name", v)


class EvidenceRules(unittest.TestCase):
    DB = "vpcs.network.arubacloud.com/ns/db-reasononly"

    def db_block(self, mutate):
        r = base()
        mutate(r)
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        i = [n for n, l in enumerate(lines) if l.startswith("  child") and
             l.split()[1].endswith("db-reasononly:")][0]
        return "\n".join(lines[i:i + 5])

    @staticmethod
    def msgs(r, before, after):
        """Rewrite the parent message in the db flap window: `before` until the second
        pass-write, `after` once the fixture's message has changed."""
        for smp in r["samples"]:
            rd = smp["compositions"][0]["parent"]["ready"]
            if rd["status"] == "False" and rd["lastTransitionTime"].endswith("10:06:00Z"):
                rd["message"] = after if "db-reasononly" in rd["message"] else before

    def test_count_only_change_with_sole_flapper_is_attributable(self):
        v = self.db_block(lambda r: self.msgs(
            r, "4 of 36 managed children are not ready: a, b, c (+1 more)",
            "5 of 36 managed children are not ready: a, b, c (+2 more)"))
        self.assertIn("PROPAGATED (count change attributable only because this was the "
                      "SOLE Ready flap", v)

    def test_count_only_change_with_two_flappers_is_unattributed(self):
        def two(r):
            self.msgs(r, "4 of 36 managed children are not ready: a, b, c (+1 more)",
                      "5 of 36 managed children are not ready: a, b, c (+2 more)")
            # a second child flaps Ready inside the same window
            for smp in r["samples"]:
                t = round(smp["t"] - r["samples"][0]["t"])
                if 390 <= t < 430:
                    smp["compositions"][0]["children"][
                        "vpcs.network.arubacloud.com/ns/sg-notprop"]["ready"] = {
                        "status": "False", "reason": "Creating", "message": "",
                        "lastTransitionTime": "2026-11-28T10:06:30Z"}
        v = self.db_block(two)
        self.assertIn("NOT ASSESSABLE", v)
        self.assertIn("UNATTRIBUTED COUNT CHANGE", v)
        self.assertNotIn("PROPAGATED (", v)

    def test_rv_moving_without_attributable_change_is_not_assessable(self):
        r = base()
        for smp in r["samples"]:
            if round(smp["t"] - r["samples"][0]["t"]) >= 245:
                smp["compositions"][0]["parent"]["resourceVersion"] = "999"
        p = run(with_record(r))
        sg = [l for l in p.stdout.splitlines() if "sg-notprop" in l][0]
        i = p.stdout.splitlines().index(sg)
        v = "\n".join(p.stdout.splitlines()[i:i + 5])
        self.assertIn("NOT ASSESSABLE", v)
        self.assertIn("WAS written", v)
        self.assertRegex(p.stdout, r"VERDICT SUMMARY \(\d+ flap")
        self.assertNotIn("NOT PROPAGATED", v)


class NameAttribution(unittest.TestCase):
    """Exact token equality on the parsed name list; never a substring or regex search."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(HERE, "..", "..", "scripts"))
        import condition_capture as cc
        cls.cc = cc

    def test_parse_names(self):
        pn = self.cc.parse_names
        self.assertEqual(pn("3 of 36 managed children are not ready: vpc-2, subnet-a, "
                            "db-reasononly (+33 more)"),
                         ["vpc-2", "subnet-a", "db-reasononly"])
        self.assertEqual(pn("managed children not healthy: a, b"), ["a", "b"])
        self.assertEqual(pn(""), [])
        self.assertIsNone(pn("something else entirely: vpc"))

    def test_prefixes_and_dots_do_not_match(self):
        names = self.cc.parse_names("3 of 36 managed children are not ready: "
                                    "ga-pf-folder-drifted, ga.x, cloudserver-prereqs")
        for wrong in ("ga-pf-folder", "ga", "cloudserver", "x"):
            self.assertNotIn(wrong, names)
        for right in ("ga-pf-folder-drifted", "ga.x", "cloudserver-prereqs"):
            self.assertIn(right, names)

    def run_flap(self, msg_after, second_flapper=True):
        """db-reasononly flaps while the message names something else."""
        r = base()
        for smp in r["samples"]:
            t = round(smp["t"] - r["samples"][0]["t"])
            rd = smp["compositions"][0]["parent"]["ready"]
            if rd["status"] == "False" and "db-reasononly" in rd["message"]:
                rd["message"] = msg_after
            if second_flapper and 390 <= t < 430:
                smp["compositions"][0]["children"][
                    "vpcs.network.arubacloud.com/ns/sg-notprop"]["ready"] = {
                    "status": "False", "reason": "Creating", "message": "",
                    "lastTransitionTime": "2026-11-28T10:06:30Z"}
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        i = [n for n, l in enumerate(lines) if l.startswith("  child") and
             l.split()[1].endswith("db-reasononly:")][0]
        return "\n".join(lines[i:i + 5])

    def test_colliding_pair_is_not_propagated_by_attribution(self):
        # the flapping child is db-reasononly; the message names db-reasononly-drifted
        v = self.run_flap("2 of 2 managed children are not ready: net-other, "
                          "db-reasononly-drifted")
        print("\n--- colliding pair verdict ---\n" + v)
        self.assertNotIn("PROPAGATED (", v)
        self.assertNotIn("name gained", v)
        self.assertIn("NOT ASSESSABLE", v)

    def test_unknown_message_format_is_never_a_match(self):
        v = self.run_flap("converging: db-reasononly is not ready")
        self.assertNotIn("PROPAGATED (", v)
        self.assertIn("attribution unavailable", v)
        self.assertIn("NOT ASSESSABLE", v)


class CreatePrecondition(unittest.TestCase):
    REFUSED = "vpcs.network.arubacloud.com/ns/net-refused"

    def with_refused(self, only=False):
        r = base()
        for smp in r["samples"]:
            ch = smp["compositions"][0]["children"]
            bad = {"kind": "X", "name": "net-refused", "resourceVersion": "1",
                   "ready": {"status": "False", "reason": "Creating", "message": "",
                             "lastTransitionTime": "2026-11-28T10:00:07Z"},
                   "synced": {"status": "False", "reason": "ReconcileError",
                              "message": "400 refused", "lastTransitionTime":
                              "2026-11-28T10:00:07Z"}}
            if only:
                ch.clear()
            ch[self.REFUSED] = bad
        return r

    def test_refused_child_is_excluded_and_counted(self):
        p = run(with_record(self.with_refused()))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(p.stdout, r"CREATE REFUSED\s+1\s")
        self.assertRegex(p.stdout, r"CREATE NOT ATTEMPTED\s+0\s")
        self.assertIn("PRECONDITION FAILED: create refused, nothing was measured for "
                      "this child: " + self.REFUSED, p.stdout)
        self.assertNotIn("  child " + self.REFUSED, p.stdout, "no verdicts for it")
        self.assertIn("db-reasononly", p.stdout)  # the others are still measured

    def test_every_create_refused_exits_3(self):
        p = run(with_record(self.with_refused(only=True)))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("NOTHING FOUND", p.stderr)
        self.assertIn("no child's create was confirmed, so no verdict rests on an "
                      "established create (1 refused, 0 not attempted, 0 unconfirmed",
                      p.stderr)
        self.assertNotIn("nothing was measured", p.stderr)
        self.assertEqual(p.stdout, "")

    def synced_as(self, status, reason, only=False):
        r = self.with_refused(only=only)
        for smp in r["samples"]:
            smp["compositions"][0]["children"][self.REFUSED]["synced"] = {
                "status": status, "reason": reason, "message": ""}
        return r

    def test_deferred_and_paused_are_not_attempted_and_excluded(self):
        for reason in ("ReconcileDeferred", "ReconcilePaused"):
            p = run(with_record(self.synced_as("False", reason)))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertRegex(p.stdout, r"CREATE REFUSED\s+0\s")
            self.assertRegex(p.stdout, r"CREATE NOT ATTEMPTED\s+1\s")
            self.assertIn("create not attempted, nothing was measured for this child: "
                          + self.REFUSED, p.stdout)
            self.assertIn(reason, p.stdout)
            self.assertNotIn("  child " + self.REFUSED, p.stdout)

    def test_slow_child_is_measured_and_flagged_not_excluded(self):
        p = run(with_record(self.synced_as("True", "ReconcileSuccess")))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(p.stdout, r"CREATE REFUSED\s+0\s")
        self.assertRegex(p.stdout, r"CREATE NOT ATTEMPTED\s+0\s")
        self.assertRegex(p.stdout, r"CREATE UNCONFIRMED\s+1\s")
        self.assertIn("  child " + self.REFUSED, p.stdout)
        self.assertIn("[create unconfirmed]", p.stdout)

    def test_unconfirmed_child_verdicts_carry_the_flag(self):
        # Ready never True (so unconfirmed), but Synced goes True -> False/Other -> True:
        # a flap exists, and its verdict must say the create was never confirmed.
        r = self.with_refused()
        t0 = r["samples"][0]["t"]
        for smp in r["samples"]:
            t = round(smp["t"] - t0)
            bad = smp["compositions"][0]["children"][self.REFUSED]
            bad["synced"] = ({"status": "False", "reason": "SomethingElse", "message": "",
                              "lastTransitionTime": "2026-11-28T10:01:40Z"}
                             if 100 <= t < 160 else
                             {"status": "True", "reason": "ReconcileSuccess",
                              "message": "", "lastTransitionTime": "2026-11-28T10:00:00Z"})
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        i = [n for n, l in enumerate(lines)
             if l.startswith("  child " + self.REFUSED)][0]
        block = "\n".join(lines[i:i + 6])
        self.assertIn("flap on synced", block)
        self.assertIn("verdict:", block)
        self.assertRegex(block, r"verdict:  INVISIBLE TO PARENT.*\[create unconfirmed\]")

    def test_not_attempted_only_exits_3_with_empty_stdout(self):
        p = run(with_record(self.synced_as("False", "ReconcileDeferred", only=True)))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("(0 refused, 1 not attempted, 0 unconfirmed", p.stderr)
        self.assertEqual(p.stdout, "", "an unattempted create produces nothing to show")

    def test_unconfirmed_only_exits_3_but_prints_what_was_observed(self):
        p = run(with_record(self.synced_as("True", "ReconcileSuccess", only=True)))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("NOTHING FOUND", p.stderr)
        self.assertIn("(0 refused, 0 not attempted, 1 unconfirmed", p.stderr)
        self.assertNotEqual(p.stdout, "")
        self.assertTrue(p.stdout.startswith(
            "PREMISE FAILED: no child's create was confirmed (0 refused, 0 not attempted, "
            "1 unconfirmed). The verdicts below are what was observed; none of them rests "
            "on an established create, so none should be cited as a result."), p.stdout)
        self.assertIn("Every [create unconfirmed] verdict is a Synced-only flap", p.stdout)
        self.assertIn("none of them can bear on parent propagation", p.stdout)

    def test_pending_duration_reported(self):
        r = base()
        k = "vpcs.network.arubacloud.com/ns/vpc-prop"
        t0 = r["samples"][0]["t"]
        # pending stamped at t+100 and not cleared until t+160; clearer older
        for smp in r["samples"]:
            t = round(smp["t"] - t0)
            ann = {"krateo.io/external-create-succeeded": "2026-11-28T10:00:00Z"}
            if 100 <= t < 160:
                ann["krateo.io/external-create-pending"] = "2026-11-28T10:01:40Z"
            elif t >= 160:
                ann["krateo.io/external-create-pending"] = "2026-11-28T10:01:40Z"
                ann["krateo.io/external-create-succeeded"] = "2026-11-28T10:02:40Z"
            for c in smp["compositions"][0]["children"].values():
                c["annotations"] = dict(ann) if c["name"] == "vpc-prop" else {}
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        line = [l for l in p.stdout.splitlines() if "create-pending: INCOMPLETE" in l]
        self.assertEqual(len(line), 1, p.stdout)
        self.assertIn("INCOMPLETE in 6 of 51 samples, 1 span(s)", line[0])
        self.assertIn("observed incomplete for 50s", line[0])
        self.assertIn("6 sample(s) within the 120s grace", line[0])
        self.assertIn("never incomplete in 51 samples", p.stdout)

    def test_stamp_that_stays_after_completion_is_not_pending(self):
        r = base()
        t0 = r["samples"][0]["t"]
        for smp in r["samples"]:
            for c in smp["compositions"][0]["children"].values():
                c["annotations"] = {"krateo.io/external-create-pending": "2026-11-28T10:00:00Z",
                                    "krateo.io/external-create-succeeded": "2026-11-28T10:00:00Z"}
        p = run(with_record(r))
        self.assertNotIn("INCOMPLETE", p.stdout)


class EmptyInputMustFail(unittest.TestCase):
    def expect_fail(self, rec, needle):
        p = run(with_record(rec))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("NOTHING FOUND", p.stderr)
        self.assertIn(needle, p.stderr)
        self.assertEqual(p.stdout, "", "a failure must print no report")

    def test_no_samples(self):
        r = base(); r["samples"] = []
        self.expect_fail(r, "0 samples")

    def test_one_sample(self):
        r = base(); r["samples"] = r["samples"][:1]
        self.expect_fail(r, "1 sample")

    def test_no_compositions(self):
        r = base()
        for s in r["samples"]:
            s["compositions"] = []
        self.expect_fail(r, "no compositions")

    def test_no_children(self):
        r = base()
        for s in r["samples"]:
            for c in s["compositions"]:
                c["children"] = {}
        self.expect_fail(r, "0 children")

    def test_no_cdc_lines(self):
        r = base(); r["cdc_log_lines"] = []
        self.expect_fail(r, "no cdc log lines")

    def test_cdc_lines_without_timestamps(self):
        r = base(); r["cdc_log_lines"] = ["reconciling composition chain"]
        self.expect_fail(r, "no cdc log lines")


class ManagedState(unittest.TestCase):
    def kids_gone(self, state):
        r = base()
        for s in r["samples"]:
            for c in s["compositions"]:
                c["children"] = {}
                c["managed_state"] = state
        return run(with_record(r))

    def test_absent_is_named(self):
        p = self.kids_gone("absent")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("status.managed is ABSENT", p.stderr)
        self.assertIn("InventoryNotRecorded", p.stderr)
        self.assertNotIn("EMPTY", p.stderr)
        self.assertEqual(p.stdout, "")

    def test_empty_is_named(self):
        p = self.kids_gone("empty")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("status.managed is present but EMPTY", p.stderr)
        self.assertNotIn("ABSENT", p.stderr)
        self.assertEqual(p.stdout, "")

    def test_notfound_child_is_kept_and_mismatch_stated(self):
        r = base()
        for s in r["samples"][5:9]:
            for c in s["compositions"]:
                k = "vpcs.network.arubacloud.com/ns/lb-syncedonly"
                c["children"][k] = {"absent": True, "ready": {"status": "Absent",
                                    "reason": "NotFound"}, "synced": {"status": "Absent"}}
                c["managed_recorded_but_absent"] = [k]
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("D=-", p.stdout, "a flap duration must never be negative")
        self.assertRegex(p.stdout, r"MISMATCH: recorded in status.managed but NotFound "
                                   r"live in 4 of 51 sample\(s\): .*lb-syncedonly")

    def test_sampler_mirrors_rollup_rules(self):
        sys.path.insert(0, os.path.join(HERE, "..", "..", "scripts"))
        import condition_capture as cc

        calls = []

        class R:  # a kubectl result
            def __init__(self, rc, out="", err=""):
                self.returncode, self.stdout, self.stderr = rc, out, err

        class FakeKube:
            def json(self, *a):
                return {"metadata": {"name": "chain", "namespace": "ns"}, "status": {
                    "managedChildrenCount": 3, "managed": [
                        {"apiVersion": "network.arubacloud.com/v1", "resource": "vpcs",
                         "name": "ok", "namespace": "ns"},
                        {"apiVersion": "network.arubacloud.com/v1", "resource": "vpcs",
                         "name": "gone", "namespace": "ns"},
                        {"apiVersion": "network.arubacloud.com/v1", "resource": "",
                         "name": "no-resource"},
                        {"apiVersion": "a/b/c", "resource": "x", "name": "bad-api"},
                        # schema.ParseGroupVersion accepts both: the rollup GETs them
                        {"apiVersion": "/v1", "resource": "x", "name": "slash-lead"},
                        {"apiVersion": "v1/", "resource": "y", "name": "slash-trail"}]}}

            def run(self, *a, **k):
                calls.append(a)
                if "gone" in a:
                    return R(1, err='Error from server (NotFound): vpcs "gone" not found')
                return R(0, json.dumps({"kind": "Vpc", "metadata": {"name": "ok"}}))

        out = cc.sample_once(FakeKube(), [("comps.composition.krateo.io", "ns", "chain")])
        c = out["compositions"][0]
        fetched = [x[2] for x in calls]
        self.assertEqual(fetched, ["ok", "gone", "slash-lead", "slash-trail"],
                         "only a/b/c and the empty-field entry may be skipped")
        self.assertEqual([x[1] for x in calls][2:], ["x", "y.v1"])
        self.assertEqual(c["managed_state"], "present")
        self.assertEqual(len(c["managed_skipped_no_get"]), 2)
        self.assertEqual(len(c["managed_recorded_but_absent"]), 1)
        gone = [v for k, v in c["children"].items() if k.endswith("/gone")][0]
        self.assertTrue(gone["absent"])
        self.assertEqual(gone["ready"]["status"], "Absent")


FAKE_KUBECTL = """#!/bin/sh
# Stands in for kubectl: the composition CRD exists, and listing it returns no items.
case "$*" in
  *"get crd"*) echo '{"items":[{"spec":{"group":"composition.krateo.io","names":{"plural":"comps"}}}]}' ;;
  *"get comps"*) echo '{"items":[]}' ;;
  *) echo "unexpected kubectl call: $*" >&2; exit 9 ;;
esac
"""


class CrdExistsZeroInstances(unittest.TestCase):
    def test_exit_3_naming_crd_and_zero_instances(self):
        d = tempfile.mkdtemp()
        k = os.path.join(d, "kubectl")
        open(k, "w").write(FAKE_KUBECTL)
        os.chmod(k, 0o755)
        env = dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"])
        p = subprocess.run([sys.executable, "-I", SCRIPT, "--context", "x",
                            "--duration", "1", "--interval", "1"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("NOTHING FOUND", p.stderr)
        self.assertIn("CRD(s) exist", p.stderr)
        self.assertIn("comps.composition.krateo.io", p.stderr)
        self.assertIn("0 instances", p.stderr)
        self.assertEqual(p.stdout, "")


class CadenceReporting(unittest.TestCase):
    """The ACHIEVED cadence is measured; the configured value is only a claim. The median is
    the right denominator for "should a pass have happened", and also the statistic that hides
    a DROPPED tick -- which is the pathology producing the INDETERMINATE verdict."""

    def base(self):
        with open(FIXTURE) as f:
            return copy.deepcopy(json.load(f))

    def test_go_duration_parses_and_refuses(self):
        self.assertEqual(cc.go_duration_s("3m"), 180.0)
        self.assertEqual(cc.go_duration_s("180s"), 180.0)
        self.assertEqual(cc.go_duration_s("1m30s"), 90.0)
        self.assertEqual(cc.go_duration_s("1h"), 3600.0)
        # "500ms" must NOT come back as 500 minutes: an unhandled unit returns None, so an
        # unparseable value can never become a number something compares against.
        for bad in ("500ms", "abc", "", "180", None, 180):
            self.assertIsNone(cc.go_duration_s(bad), repr(bad))

    def test_gap_summary_flags_a_dropped_tick(self):
        g = cc.gap_summary([180.0, 179.7, 180.3, 360.1, 180.0])
        self.assertEqual(g["median_s"], 180.0)
        self.assertEqual(g["max_s"], 360.1)
        self.assertEqual(g["dropped_tick_candidates"], 1)
        self.assertEqual(g["dropped_tick_gaps_s"], [360.1])

    def test_gap_summary_quiet_host_has_no_candidate(self):
        g = cc.gap_summary([180.0, 179.7, 180.3, 179.9])
        self.assertEqual(g["dropped_tick_candidates"], 0)
        self.assertEqual(g["dropped_tick_gaps_s"], [])

    def test_stock_fixture_reports_cadence_and_no_dropped_pass(self):
        p = run(FIXTURE)
        self.assertIn("achieved cadence over", p.stdout)
        self.assertNotIn("DROPPED PASS CANDIDATES", p.stdout)

    def test_no_queuedAt_falls_back_to_the_completion_clock_and_says_so(self):
        p = run(FIXTURE)
        self.assertIn("no queuedAt found", p.stdout)
        self.assertIn("scheduler passes seen: 0", p.stdout)

    def test_enqueue_times_reads_both_envelopes(self):
        json_line = '{"msg":"up to date","queuedAt":"2026-11-28T18:43:53.750913346Z"}'
        logfmt    = 'INFO up to date queuedAt=2026-11-28T18:43:53Z kind=Vpc'
        self.assertEqual(len(cc.enqueue_times([json_line, logfmt])), 2)
        # a field that merely ENDS in the name must not match
        self.assertEqual(cc.enqueue_times(["notqueuedAt=2026-11-28T18:43:53Z"]), [])
        # unparseable value is dropped, not guessed at
        self.assertEqual(cc.enqueue_times(['{"queuedAt":"never"}']), [])

    def test_lag_summary_is_enqueue_to_first_line(self):
        g = cc.lag_summary([100.0, 280.0], [100.3, 101.0, 303.84, 319.6])
        self.assertEqual(g["n"], 2)
        self.assertEqual(g["min_s"], 0.3)
        self.assertEqual(g["max_s"], 23.84)

    def test_enqueue_clock_wins_and_a_smeared_pass_is_not_a_dropped_one(self):
        """The retracted 360.1s, in one test: a pass that fired ON TIME whose LINES appeared
        late. On the completion clock that is an oversized gap and reads as a dropped pass; on
        the enqueue clock the cadence is unbroken. Every item of one pass shares the enqueue
        instant (to the millisecond in the real log), which is what makes clustering sound."""
        rec = self.base()
        out = []
        for ln in rec["cdc_log_lines"]:
            stamp = ln.split()[0]                    # 2026-11-28T10:04:01Z
            queued = stamp[:16] + ":00Z"             # one enqueue instant for the whole pass
            if stamp[:16].endswith("10:04"):         # this pass's LINES arrive 110s late
                ln = ln.replace(stamp, "2026-11-28T10:05:5" + stamp[-2] + "Z", 1)
            out.append(ln + f" queuedAt={queued}")
        rec["cdc_log_lines"] = out
        p = run(with_record(rec))
        self.assertIn("P measured on the enqueue (queuedAt) clock", p.stdout)
        self.assertIn("scheduler passes seen: 9", p.stdout)
        self.assertIn("P (median interval): 60.0s", p.stdout)
        self.assertNotIn("DROPPED PASS CANDIDATES", p.stdout)
        self.assertIn("max 60.0s", p.stdout)   # 10:04:00 enqueued, next line at 10:05:00

    def test_a_line_with_no_own_timestamp_does_not_donate_its_queuedAt(self):
        """The clock-mixing defect that found itself: strip queuedAt BEFORE looking for the
        line's own stamp, or a malformed line contributes an ENQUEUE time to the COMPLETION
        clock -- a real timestamp from the right run, in the wrong series."""
        self.assertEqual(
            cc.cdc_times(['chain observed queuedAt=2026-11-28T10:04:00Z']), [])
        self.assertEqual(
            cc.cdc_times(['{"msg":"chain","queuedAt":"2026-11-28T10:04:00Z"}']), [])
        # the line's OWN stamp is still read, and is not displaced by queuedAt
        self.assertEqual(
            cc.cdc_times(['2026-11-28T10:05:50Z chain queuedAt=2026-11-28T10:04:00Z']),
            [cc.parse_ts("2026-11-28T10:05:50Z")])

    def test_missing_pass_is_reported_as_a_dropped_pass(self):
        rec = self.base()
        rec["cdc_log_lines"] = [ln for ln in rec["cdc_log_lines"] if "10:04" not in ln]
        p = run(with_record(rec))
        self.assertIn("DROPPED PASS CANDIDATES", p.stdout)
        self.assertIn("max 120.0s", p.stdout)

    def test_configured_is_printed_beside_achieved(self):
        rec = self.base()
        rec["provenance"] = {"cdc": {"resync": {
            "value": "3m", "source": "code default (no arg or env set)"}}}
        p = run(with_record(rec))
        self.assertIn("configured 180.0s", p.stdout)
        self.assertIn("achieved median 60.0s", p.stdout)
        self.assertIn("DIVERGENT", p.stdout)

    def test_unparseable_configured_resync_is_not_compared(self):
        rec = self.base()
        rec["provenance"] = {"cdc": {"resync": {"value": "500ms", "source": "arg"}}}
        p = run(with_record(rec))
        self.assertIn("NOT compared", p.stdout)
        self.assertNotIn("vs  achieved median", p.stdout)


GOLDEN_EVENT_LIST_WARNING = (
    "  WARNING: THE EVENT LIST IS INCOMPLETE. An Event note over the apiserver's 1024 bytes "
    "is refused with 'Server rejected event (will not retry!)' and lost permanently. This "
    "applies to Events carrying EventTime (the events/v1 recorder rest-dynamic-controller "
    "uses) and is independent of the oasgen-provider pin, so the LONG notes (stuck/errored "
    "resources) of an emitter that does not clamp are the ones missing. `kubectl describe` "
    "will not show them.")
GOLDEN_THIN_LIST_LINE = (
    "  a thin event list is still not proof that nothing happened: Event notes over 1024 "
    "bytes (events carrying EventTime) are dropped by the apiserver, whatever the "
    "oasgen-provider pin")


class EventRejections(unittest.TestCase):
    """capture_events() cannot see Events the apiserver refused (note > 1024 bytes, on Events
    carrying EventTime; independent of the oasgen-provider pin). The detector reads the
    captured controller log."""
    REJ = ('2026-01-01T10:04:30Z E0101 event.go:368] "Server rejected event (will not '
           'retry!)" err="Event \\"x\\" is invalid: message: Too long: may not be more than '
           '1024 bytes" event="&Event{involvedObject:{Kind:Vpc Namespace:ns Name:chain-vpc '
           'APIVersion:network.arubacloud.com/v1alpha1},} chain"')

    def out(self, extra):
        r = base()
        r["cdc_log_lines"] = r["cdc_log_lines"] + extra
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_exact_rejection_counted_and_warned(self):
        o = self.out([self.REJ])
        self.assertIn("events REJECTED BY THE APISERVER: 1 (1 exact, 0 looser-match only)", o)
        self.assertIn("WARNING: THE EVENT LIST IS INCOMPLETE", o)
        self.assertIn("1024 bytes", o)
        # exact lines, not phrases: a negation prefix ("is NOT independent of ...") still
        # contains the phrase, so assertIn on a fragment cannot catch an inverted claim
        self.assertIn(GOLDEN_EVENT_LIST_WARNING, o.splitlines())
        self.assertNotIn("1.4.0", o)
        self.assertNotIn("0.84.0", o)
        self.assertIn("involvedObject=chain-vpc", o)

    def test_zero_line_prints_and_says_seen_not_occurred(self):
        p = run(FIXTURE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("events captured: 0  \u00b7  events REJECTED BY THE APISERVER: none "
                      "seen in the captured window", p.stdout)
        self.assertIn("does NOT show that zero occurred", p.stdout)
        self.assertNotIn("WARNING: THE EVENT LIST", p.stdout)
        self.assertIn(GOLDEN_THIN_LIST_LINE, p.stdout.splitlines())

    def test_loose_will_not_retry_is_counted_and_labelled(self):
        # deliberate: counted, because a false negative reopens the silent hole
        o = self.out(["2026-01-01T10:04:31Z chain event refused, will not retry"])
        self.assertIn("REJECTED BY THE APISERVER: 1 (0 exact, 1 looser-match only)", o)
        self.assertIn("(looser match)", o)
        self.assertIn("WARNING: THE EVENT LIST IS INCOMPLETE", o)

    def test_detector_ignores_unrelated_lines(self):
        er = cc.event_rejections(["reconciling chain", "retry later"])
        self.assertEqual((er["total"], er["samples"]), (0, []))

    def test_samples_are_capped_but_total_is_not(self):
        er = cc.event_rejections([self.REJ] * 8)
        self.assertEqual(er["total"], 8)
        self.assertEqual(len(er["samples"]), cc.REJECT_SAMPLE_CAP)


class EventRejectionSource(unittest.TestCase):
    """event_rejection_lines is read from the UNFILTERED controller log; records without the
    key fall back to the composition-filtered cdc_log_lines, whose count is only a floor."""
    # involvedObject is a child and no composition name appears anywhere in the line
    NONAME = ('2026-01-01T10:04:30Z E0101 event.go:368] "Server rejected event (will not '
              'retry!)" err="Too long: may not be more than 1024 bytes" '
              'event="&Event{involvedObject:{Kind:Disk Namespace:ns Name:zz-orphan-disk},}"')

    def rep(self, mutate):
        r = base()
        mutate(r)
        p = run(with_record(r))
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_unfiltered_rejection_counted_and_source_stated(self):
        o = self.rep(lambda r: r.update(event_rejection_lines=[EventRejections.REJ]))
        self.assertIn("APISERVER: 1 (1 exact, 0 looser-match only)", o)
        self.assertIn("WARNING: THE EVENT LIST IS INCOMPLETE", o)
        self.assertIn("count source: the UNFILTERED controller log", o)
        self.assertNotIn("FLOOR", o)

    def test_empty_unfiltered_without_coverage_claims_cdc_only(self):
        o = self.rep(lambda r: r.update(event_rejection_lines=[]))
        # a record with the key but no log_coverage predates the rdc scan: it may only
        # claim the cdc log, and must say the rdc pods were not read
        self.assertIn("APISERVER: 0 in the captured window of the composition-dynamic-"
                      "controller log ONLY", o)
        self.assertIn("rest-dynamic-controller pods", o)
        self.assertIn("NOT read", o)
        self.assertNotIn("REAL zero", o)
        self.assertNotIn("FLOOR", o)
        self.assertNotIn("none seen", o)
        self.assertNotIn("WARNING: THE EVENT LIST", o)

    def test_old_record_falls_back_and_says_floor(self):
        o = self.rep(lambda r: r.pop("event_rejection_lines", None))
        self.assertIn("none seen in the captured window (FLOOR, not a zero", o)
        self.assertIn("no event_rejection_lines", o)
        self.assertIn("does NOT show that zero occurred", o)
        self.assertNotIn("REAL zero", o)

    def test_old_record_with_rejection_labels_count_a_floor(self):
        def m(r):
            r["cdc_log_lines"] = r["cdc_log_lines"] + [EventRejections.REJ]
        o = self.rep(m)
        self.assertIn("APISERVER: 1 (1 exact", o)
        self.assertIn("count source: FLOOR", o)

    def test_child_only_rejection_counted_unfiltered_missed_by_fallback(self):
        names = [c for s in base()["samples"] for c in
                 (x["composition"] for x in s["compositions"])]
        self.assertFalse(any(n.split("/")[-1] in self.NONAME for n in names))
        # filter_cdc_lines drops it, which is the defect
        self.assertEqual(cc.filter_cdc_lines([self.NONAME],
                         [n.split("/")[-1] for n in names]), [])
        # unfiltered source: counted
        u = self.rep(lambda r: r.update(event_rejection_lines=[self.NONAME]))
        self.assertIn("APISERVER: 1 (1 exact", u)
        self.assertIn("involvedObject=zz-orphan-disk", u)
        # filtered fallback sees only the filtered lines: missed, and labelled a floor
        f = self.rep(lambda r: r.update(cdc_log_lines=r["cdc_log_lines"] +
                     cc.filter_cdc_lines([self.NONAME], [n.split("/")[-1] for n in names])))
        self.assertIn("none seen in the captured window (FLOOR", f)
        self.assertNotIn("zz-orphan-disk", f)

    def test_rejection_lines_helper_ignores_composition_filter(self):
        raw = ["unrelated", self.NONAME, "x retry later"]
        self.assertEqual(cc.rejection_lines(raw), [self.NONAME])


class FakeProc:
    def __init__(self, out="", rc=0, err=""):
        self.stdout, self.returncode, self.stderr = out, rc, err


class FakeKube:
    """pods: list of pod dicts. logs: {(pod, container, previous): FakeProc}."""
    def __init__(self, pods, logs):
        self.pods, self.logs, self.calls = pods, logs, []

    def json(self, *args):
        if args[:3] != ("get", "pods", "-A"):
            raise AssertionError(args)
        return {"items": self.pods}

    def run(self, *args, check=True):
        if args[0] != "logs":
            raise AssertionError(args)
        self.calls.append(args)
        pod, cont = args[3], args[args.index("-c") + 1]
        return self.logs.get((pod, cont, "--previous" in args),
                             FakeProc("", 1, "previous terminated container not found"))


def mkpod(name, image, restarts=0, finished=None, started=None):
    st = {"name": "c", "restartCount": restarts}
    if restarts:
        st["lastState"] = {"terminated": {"finishedAt": finished, "startedAt": started}}
    return {"metadata": {"namespace": "krateo-system", "name": name},
            "spec": {"containers": [{"name": "c", "image": image}]},
            "status": {"containerStatuses": [st]}}


CDC_IMG = "ghcr.io/krateoplatformops/composition-dynamic-controller:1.0.0"


def _pinned_oasgen_version():
    """The pin, via the shared reader in scripts/condition_capture.py (also used by
    prune_capture.py's image-pin guard), so there is one derivation, not two. No test asserts
    the tag's digits; it only has to be a well-formed RDC image reference."""
    return cc.pinned_oasgen_version()


RDC_IMG = f"{cc.RDC_IMAGE_REPO}:{_pinned_oasgen_version()}"
REJ_RDC = ('2026-01-01T10:05:00Z E0101 event_broadcaster.go:270] "Server rejected event '
           '(will not retry!)" err="Too long: may not be more than 1024 bytes" '
           'event="&Event{involvedObject:{Kind:Vpc Name:aruba-vpc-1},}"')


def capture(kube, since=600):
    """live_capture's log half, driven through the real reader and the real record shape."""
    logs = {k: cc.read_component_logs(kube, since, n, now=2_000_000_000.0)
            for k, n in cc.COMPONENTS}
    by = {k: cc.rejection_lines(v["lines"]) for k, v in logs.items()}
    return logs, {"event_rejection_lines": [ln for k in by for ln in by[k]],
                  "event_rejection_lines_by_component": by,
                  "log_coverage": {k: v["coverage"] for k, v in logs.items()}}


def render_with(extra, mutate=None):
    r = base()
    r.update(extra)
    if mutate:
        mutate(r)
    p = run(with_record(r))
    return p


class RdcRejections(unittest.TestCase):
    def test_a_rdc_pod_present_rejection_counted(self):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG), mkpod("cdc-1", CDC_IMG)],
                        {("rdc-vpc", "c", False): FakeProc(REJ_RDC + "\nother line"),
                         ("cdc-1", "c", False): FakeProc("2026-01-01T10:00:00Z ok")})
        _, rec = capture(kube)
        self.assertEqual(rec["event_rejection_lines_by_component"]["rdc"], [REJ_RDC])
        self.assertEqual(rec["event_rejection_lines_by_component"]["cdc"], [])
        p = render_with(rec)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("APISERVER: 1 (1 exact", p.stdout)
        self.assertIn("rejection coverage rdc (rest-dynamic-controller): scanned "
                      "krateo-system/rdc-vpc", p.stdout)
        self.assertIn("1 rejection line(s)", p.stdout)
        self.assertIn("rejection coverage cdc (composition-dynamic-controller): scanned "
                      "krateo-system/cdc-1", p.stdout)
        self.assertIn("deployed core-provider version UNKNOWN", p.stdout)

    def test_b_no_rdc_pod_is_not_measured_never_a_zero(self):
        kube = FakeKube([mkpod("cdc-1", CDC_IMG)],
                        {("cdc-1", "c", False): FakeProc("2026-01-01T10:00:00Z ok")})
        logs, rec = capture(kube)
        self.assertEqual(logs["rdc"]["coverage"]["pods"], [])
        er = cc.component_report(rec)
        self.assertFalse(er["rdc"]["measured"])
        self.assertIsNone(er["rdc"]["total"])
        p = render_with(rec)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("rejection coverage rdc (rest-dynamic-controller): NOT MEASURED",
                      p.stdout)
        self.assertNotIn("REAL zero", p.stdout)
        self.assertNotIn("APISERVER: 0 in the scanned logs", p.stdout)
        self.assertIn("NOT a zero", p.stdout)

    def test_zero_only_when_every_component_fully_covered(self):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG), mkpod("cdc-1", CDC_IMG)],
                        {("rdc-vpc", "c", False): FakeProc("fine"),
                         ("cdc-1", "c", False): FakeProc("fine")})
        _, rec = capture(kube)
        p = render_with(rec)
        self.assertIn("APISERVER: 0 in the scanned logs (every pod of both components", p.stdout)
        self.assertNotIn("REAL zero", p.stdout)

    def test_no_cdc_pod_cadence_path_still_raises_nothing_found(self):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG)], {("rdc-vpc", "c", False): FakeProc(REJ_RDC)})
        _, rec = capture(kube)
        p = render_with(rec)
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("no composition-dynamic-controller pod found", p.stderr)

    def test_c_cdc_drives_cadence_rdc_lines_do_not_pollute(self):
        # live_capture's cdc_log_lines is built from the cdc lines only; reproduce that and
        # show an rdc line carrying a composition name and a timestamp is not in it
        names = [c["composition"].split("/")[-1] for s in base()["samples"]
                 for c in s["compositions"]]
        rdc_line = f"2026-01-01T10:09:59Z rdc touched {names[0]}"
        cdc_line = f"2026-01-01T10:00:00Z cdc pass {names[0]}"
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG), mkpod("cdc-1", CDC_IMG)],
                        {("rdc-vpc", "c", False): FakeProc(rdc_line),
                         ("cdc-1", "c", False): FakeProc(cdc_line)})
        logs, _ = capture(kube)
        cdc_lines = cc.filter_cdc_lines(logs["cdc"]["lines"], names)
        self.assertEqual(cdc_lines, [cdc_line])
        self.assertNotIn(rdc_line, cdc_lines)
        self.assertEqual(logs["rdc"]["lines"], [rdc_line])
        # and the committed live_capture wires it that way
        src = open(SCRIPT).read()
        self.assertIn('filter_cdc_lines(logs["cdc"]["lines"]', src)
        self.assertNotIn('logs["rdc"]["lines"], [c[2]', src)

    def test_d_restart_in_window_previous_unavailable_reports_gap(self):
        fin = "2033-05-18T03:30:00Z"   # now = 2033-05-18T03:33:20Z, window 600s -> inside
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG, restarts=1, finished=fin,
                               started="2033-05-18T00:00:00Z"), mkpod("cdc-1", CDC_IMG)],
                        {("rdc-vpc", "c", False): FakeProc("current instance line"),
                         ("cdc-1", "c", False): FakeProc("fine")})
        logs, rec = capture(kube)
        cov = logs["rdc"]["coverage"]
        self.assertEqual(cov["previous_fetched"], [])
        self.assertEqual(len(cov["gaps"]), 1)
        self.assertIn("restartCount=1", cov["gaps"][0])
        self.assertTrue(any("--previous" in c for c in kube.calls))   # it WAS attempted
        rec["event_rejection_lines"] = []
        p = render_with(rec)
        self.assertIn("GAP (count is a floor for this component)", p.stdout)
        self.assertIn("NOT a zero", p.stdout)
        self.assertNotIn("APISERVER: 0 in the scanned logs", p.stdout)

    def test_restart_with_previous_available_is_fetched_and_named(self):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG, restarts=1, finished="2033-05-18T03:30:00Z",
                               started="2033-05-18T00:00:00Z")],
                        {("rdc-vpc", "c", False): FakeProc("now"),
                         ("rdc-vpc", "c", True): FakeProc(REJ_RDC)})
        logs, _ = capture(kube)
        self.assertEqual(logs["rdc"]["coverage"]["previous_fetched"], ["krateo-system/rdc-vpc/c"])
        self.assertEqual(logs["rdc"]["coverage"]["gaps"], [])
        self.assertIn(REJ_RDC, logs["rdc"]["lines"])

    def test_restart_before_window_needs_no_previous(self):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG, restarts=3, finished="2033-05-17T00:00:00Z",
                               started="2033-05-16T00:00:00Z")],
                        {("rdc-vpc", "c", False): FakeProc("x")})
        logs, _ = capture(kube)
        self.assertFalse(any("--previous" in c for c in kube.calls))
        self.assertEqual(logs["rdc"]["coverage"]["gaps"], [])

    def test_two_restarts_in_window_even_with_previous_leaves_a_gap(self):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG, restarts=2, finished="2033-05-18T03:30:00Z",
                               started="2033-05-18T03:25:00Z")],
                        {("rdc-vpc", "c", False): FakeProc("now"),
                         ("rdc-vpc", "c", True): FakeProc("prev")})
        logs, _ = capture(kube)
        cov = logs["rdc"]["coverage"]
        self.assertEqual(cov["previous_fetched"], ["krateo-system/rdc-vpc/c"])
        self.assertIn("reaches only the most recent earlier instance", cov["gaps"][0])

    def test_unreadable_current_log_is_a_gap_not_silence(self):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG)],
                        {("rdc-vpc", "c", False): FakeProc("", 1, "pod is not running")})
        logs, _ = capture(kube)
        self.assertIn("current log unreadable", logs["rdc"]["coverage"]["gaps"][0])


    def _note_for(self, cp):
        kube = FakeKube([mkpod("rdc-vpc", RDC_IMG), mkpod("cdc-1", CDC_IMG)],
                        {("rdc-vpc", "c", False): FakeProc("x"), ("cdc-1", "c", False): FakeProc("x")})
        _, rec = capture(kube)
        def m(r):
            r["provenance"] = {"core_provider": cp}
        p = render_with(rec, m)
        self.assertEqual(p.returncode, 0, p.stderr)
        return [ln for ln in p.stdout.splitlines() if ln.startswith("  note: ")][0]

    def test_cdc_cap_wording_depends_on_deployed_core_provider(self):
        n159 = self._note_for({"version": "2.13.159"})
        n160 = self._note_for({"version": "2.13.160"})
        nabs = self._note_for({"version": None, "source": "status.writtenBy is ABSENT"})
        self.assertIn("< 2.13.160", n159)
        self.assertIn("does NOT cap", n159)
        self.assertIn("not structurally zero", n159)
        self.assertNotIn("expected, not reassurance", n159)
        self.assertIn(">= 2.13.160", n160)
        self.assertIn("expected, not reassurance", n160)
        self.assertNotIn("does NOT cap", n160)
        self.assertIn("UNKNOWN", nabs)
        self.assertIn("neither expected nor meaningful", nabs)
        self.assertNotIn("does NOT cap", nabs)
        self.assertNotIn("expected, not reassurance", nabs)
        self.assertEqual(len({n159, n160, nabs}), 3)
        # garbage and v-prefixed forms
        self.assertIn("UNKNOWN", self._note_for({"version": "latest"}))
        self.assertIn(">= 2.13.160", self._note_for({"version": "v2.14.0"}))
        self.assertIn("< 2.13.160", self._note_for({"version": "v2.13.135"}))
        self.assertIn("UNKNOWN", self._note_for({}))

    # The claim "the recorded rdc images clamp their own notes" is a VALUE, not a phrase:
    # assertIn on prose cannot detect a negation of that prose (it contains the phrase), so
    # the test pins the value, pins that the note is DERIVED from it (flip it and the note
    # changes), and pins the exact clause text (any edit, including a negation, fails here).
    RDC_CLAUSE_TRUE = (
        "The rest-dynamic-controller images this repo records (scripts/rdc-image-digests.yaml) "
        "clamp their own notes (event_clamp.go), so a length refusal is NOT expected from "
        "them: an rdc zero is not explained by an unguarded length cause, and a nonzero rdc "
        "count points at another cause. This note says nothing about whether the running rdc "
        "image is one of those recorded")

    def test_rdc_clamp_claim_is_a_value_and_the_note_follows_it(self):
        # event_clamp.go is present at every recorded rdc image (rdc-image-digests.yaml starts
        # at 1.8.3; the file first exists at 1.4.0), so the value is True.
        self.assertIs(cc.RDC_CLAMPS_OWN_NOTES, True)
        self.assertEqual(cc.rdc_clamp_clause(True), self.RDC_CLAUSE_TRUE)
        self.assertNotEqual(cc.rdc_clamp_clause(False), cc.rdc_clamp_clause(True))
        rec = {"provenance": {"core_provider": {"version": "2.13.160"}}}
        for cp in ("2.13.159", "2.13.160", None):
            rec["provenance"]["core_provider"]["version"] = cp
            self.assertTrue(cc.cdc_cap_note(rec).endswith("; the patterns match a refusal from "
                            "ANY cause. " + self.RDC_CLAUSE_TRUE))
        # derivation: flipping the value changes the note, so the note cannot be hard-coded
        old = cc.RDC_CLAMPS_OWN_NOTES
        try:
            cc.RDC_CLAMPS_OWN_NOTES = False
            self.assertTrue(cc.cdc_cap_note(rec).endswith(cc.rdc_clamp_clause(False)))
            self.assertNotIn(self.RDC_CLAUSE_TRUE, cc.cdc_cap_note(rec))
        finally:
            cc.RDC_CLAMPS_OWN_NOTES = old

    def test_rendered_note_carries_the_clause_verbatim(self):
        for cp in ({"version": "2.13.159"}, {"version": "2.13.160"}, {"version": None}):
            self.assertTrue(self._note_for(cp).endswith(self.RDC_CLAUSE_TRUE))
            self.assertNotIn("0.84.0", self._note_for(cp))

    def test_child_summary_records_both_generations(self):
        # #253: the sampler records metadata.generation and status.observedGeneration beside the
        # conditions, including observedGeneration being ABSENT (recorded as None, not invented).
        obj = {"kind": "K", "metadata": {"name": "n", "generation": 3},
               "status": {"observedGeneration": 2}}
        s = cc.summarise_child(obj)
        self.assertEqual((s["generation"], s["observedGeneration"]), (3, 2))
        del obj["status"]["observedGeneration"]
        s = cc.summarise_child(obj)
        self.assertEqual((s["generation"], s["observedGeneration"]), (3, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
