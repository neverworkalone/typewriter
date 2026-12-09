"""Issue #1867: model profiles + per-stage assignments resolve current settings for each new run."""
import json
import unittest

from tests.test_issue_1555 import produce_and_report
from tests.test_reload import reload, stage_world, write
from warroom import control
from warroom.config import (DEFAULTS, MAINTAINER, config_problem, maintainer_id, maintainer_problem,
                            registry_problems, reload_problem, role_for, role_problem, role_view, run_spec)

STAGE4, D1 = "stage4", "d1"   # the Stage 4 and D1 specs' `role` (#9934)

PROFILES = {
    "luna-high": {"adapter": "codex", "model": "gpt-6-luna", "effort": "high", "permission_profile": "worktree", "fast": True},
    "luna-xhigh": {"adapter": "codex", "model": "gpt-6-luna", "effort": "xhigh", "permission_profile": "worktree", "fast": False},
    "sonnet-medium": {"adapter": "claude", "model": "claude-sonnet-5-5", "effort": "medium", "fast": "ignored"},
}
PRODUCERS = {
    "claude": {"label": "Sonnet", "adapter": "claude"},
    "codex": {"label": "Luna", "adapter": "codex"},
}
ASSIGN = {"stage4": {"codex": "luna-xhigh", "claude": "sonnet-medium"},
          "d1": {"codex": "luna-high", "claude": "sonnet-medium"}}


def cfg(**over):
    c = json.loads(json.dumps(DEFAULTS))
    c.update(producers=json.loads(json.dumps(PRODUCERS)), model_profiles=json.loads(json.dumps(PROFILES)),
             assignments=json.loads(json.dumps(ASSIGN)), maintainer="luna-xhigh")
    c.update(over)
    return c


def line_world(test):
    w = stage_world()
    test.addCleanup(w.tmp.cleanup)
    return w


def pin(c, producer, role):
    s = run_spec(c, producer, role)
    return s.model, s.effort, s.permission_profile


class Resolution(unittest.TestCase):
    def test_same_model_two_efforts_is_valid_and_each_role_pins_its_own(self):
        c = cfg()
        self.assertIsNone(config_problem(c))
        self.assertEqual(registry_problems(c), {})
        for b, role in (({"method": "s3", "batch": "s4", "id": 1}, STAGE4), ({"method": "drop", "batch": "d1", "id": 1}, D1),
                        ({"method": "m"}, MAINTAINER)):
            self.assertEqual(role_for(b), role)   # a refinement batch's role is its own Stage spec's
        self.assertEqual(role_for({"method": "a"}), "")   # a retired Stage 1 method resolves to no role (#9933)
        self.assertEqual(pin(c, "codex", STAGE4), ("gpt-6-luna", "xhigh", "worktree"))
        self.assertEqual(pin(c, "codex", D1), ("gpt-6-luna", "high", "worktree"))
        self.assertEqual(pin(c, "codex", MAINTAINER), ("gpt-6-luna", "xhigh", "worktree"))
        self.assertEqual(pin(c, "claude", D1), ("claude-sonnet-5-5", "medium", ""))
        self.assertIs(run_spec(c, "codex", D1).fast, True)
        self.assertIs(run_spec(c, "codex", STAGE4).fast, False)
        self.assertIsNone(run_spec(c, "claude", D1).fast)

    def test_a_stage_only_assignment_never_leaks_to_another_stage(self):
        c = cfg(assignments={D1: {"codex": "luna-high", "claude": "sonnet-medium"}})
        self.assertIsNone(config_problem(c))
        self.assertEqual(registry_problems(c), {})
        self.assertEqual(pin(c, "codex", D1), ("gpt-6-luna", "high", "worktree"))
        self.assertIsNotNone(role_problem(c, "codex", STAGE4))
        self.assertEqual(role_view(c, "codex", STAGE4)["model"], "")
        self.assertIn("unassigned", role_view(c, "codex", STAGE4))
        self.assertIn("unassigned", role_view(c, "codex", ""))      # a retired method's role shows no pin either
        self.assertEqual(role_view(c, "codex", D1)["effort"], "high")

    def test_maintainer_is_a_profile_id_or_a_legacy_producer_id(self):
        for name, m, want_producer, want_pin, ok in [
            ("luna", "luna-xhigh", "codex", ("gpt-6-luna", "xhigh", "worktree"), True),
            ("switch to claude", "sonnet-medium", "claude", ("claude-sonnet-5-5", "medium", ""), True),
            ("unknown", "nope", None, None, False),
        ]:
            with self.subTest(name):
                c = cfg(maintainer=m)
                self.assertEqual(config_problem(c) is None, ok)
                self.assertEqual(maintainer_problem(c) is None, ok)
                if ok:
                    self.assertEqual(maintainer_id(c), want_producer)
                    self.assertEqual(pin(c, want_producer, MAINTAINER), want_pin)

    def test_legacy_config_is_unchanged(self):
        c = json.loads(json.dumps(DEFAULTS))
        c["producers"] = {"claude": {"adapter": "claude", "model": "sonnet", "effort": "medium"},
                          "codex": {"adapter": "codex", "model": "gpt-6-luna", "effort": "xhigh", "fast": False}}
        c["maintainer"] = "codex"
        self.assertIsNone(config_problem(c))
        self.assertIsNone(maintainer_problem(c))
        self.assertEqual(pin(c, "codex", MAINTAINER), ("gpt-6-luna", "xhigh", ""))
        self.assertIs(run_spec(c, "codex", MAINTAINER).fast, False)
        # #9934: a refinement Stage runs only on its own `assignments.<role>`, never on the producer pin.
        self.assertIn("assignments.d1", role_problem(c, "codex", D1))
        c["producers"]["codex"]["fast"] = "true"
        self.assertIn("fast", config_problem(c))

    def test_non_codex_fast_is_ignored_even_when_its_value_is_not_boolean(self):
        c = cfg()
        self.assertIsNone(config_problem(c))
        self.assertIsNone(run_spec(c, "claude", D1).fast)

    def test_invalid_and_ambiguous_configs_fail_closed(self):
        def mut(f):
            c = cfg()
            f(c)
            return c
        two_codex = lambda c: c["producers"].update(codex2={"label": "L2", "adapter": "codex"})
        cases = [
            ("profile missing", mut(lambda c: c["assignments"]["d1"].update(codex="nope"))),
            ("producer missing", mut(lambda c: c["assignments"]["d1"].update(ghost="luna-high"))),
            ("adapter mismatch", mut(lambda c: c["assignments"]["d1"].update(codex="sonnet-medium"))),
            ("unknown stage", mut(lambda c: c["assignments"].update(stage9={"codex": "luna-high"}))),
            ("retired Stage 1 role written directly", mut(lambda c: c["assignments"].update(stage1={"codex": "luna-high"}))),
            ("bad effort", mut(lambda c: c["model_profiles"]["luna-high"].update(effort="turbo"))),
            ("no effort", mut(lambda c: c["model_profiles"]["luna-high"].pop("effort"))),
            ("no model", mut(lambda c: c["model_profiles"]["luna-high"].pop("model"))),
            ("flag-like model", mut(lambda c: c["model_profiles"]["luna-high"].update(model="--yolo"))),
            ("bad adapter", mut(lambda c: c["model_profiles"]["luna-high"].update(adapter="gemini"))),
            ("opencode profile written directly", mut(lambda c: c["model_profiles"].update(
                ds={"adapter": "opencode", "model": "x", "effort": "high"}))),
            ("permission on claude", mut(lambda c: c["model_profiles"]["sonnet-medium"].update(permission_profile="worktree"))),
            ("non-boolean codex fast", mut(lambda c: c["model_profiles"]["luna-high"].update(fast="true"))),
            ("non-string effort", mut(lambda c: c["model_profiles"]["luna-high"].update(effort=3))),
            ("profiles not object", mut(lambda c: c.update(model_profiles=[]))),
            ("assignments not object", mut(lambda c: c.update(assignments=[]))),
            ("legacy pin + assignment", mut(lambda c: c["producers"]["codex"].update(model="gpt-6-luna", effort="xhigh"))),
            ("maintainer is a governed producer id", mut(lambda c: c.update(maintainer="codex"))),
            ("maintainer in both namespaces", mut(lambda c: (c["model_profiles"].update(claude=PROFILES["sonnet-medium"]),
                                                             c.update(maintainer="claude")))),
            ("ambiguous maintainer adapter", mut(lambda c: (two_codex(c), c.update(maintainer="luna-xhigh"),
                                                            c["assignments"]["d1"].update(codex2="luna-xhigh"),
                                                            c["assignments"]["stage4"].update(codex2="luna-xhigh")))),
            ("maintainer with no unique producer", mut(lambda c: (two_codex(c), c.update(maintainer="luna-xhigh"),
                                                                  c["assignments"].update(d1={"claude": "sonnet-medium"},
                                                                                          stage4={})))),
        ]
        for name, c in cases:
            with self.subTest(name):
                self.assertIsNotNone(config_problem(c))
        # a second codex producer is fine once the profile is assigned to exactly one of them
        c = mut(lambda c: (two_codex(c), c["model_profiles"].update(**{"luna-medium": {**PROFILES["luna-high"], "effort": "medium"}}),
                           c["assignments"]["d1"].update(codex2="luna-medium"), c.update(maintainer="luna-medium")))
        self.assertIsNone(config_problem(c))
        self.assertEqual(maintainer_id(c), "codex2")


class ReloadAndRuns(unittest.TestCase):
    def world(self, **over):
        self.w = stage_world()
        self.addCleanup(self.w.tmp.cleanup)
        options = {"model_profiles": PROFILES, "assignments": ASSIGN, **over}
        write(self.w, PRODUCERS, **options)
        self.assertTrue(reload(self.w)[0])
        return self.w

    def test_reload_rejects_bad_profiles_and_keeps_old_config(self):
        w = self.world(maintainer="luna-xhigh")
        self.assertIsNone(reload_problem(w.sup.cfg, w.sup.cfg, {"codex"}))
        bad = {**ASSIGN, "d1": {**ASSIGN["d1"], "codex": "missing"}}
        write(w, PRODUCERS, model_profiles=PROFILES, assignments=bad, maintainer="luna-xhigh")
        ok, msg = reload(w)
        self.assertFalse(ok)
        self.assertIn("missing", msg)
        self.assertEqual(w.sup.cfg["assignments"]["d1"]["codex"], "luna-high")

    def test_start_is_blocked_without_a_stage_pin(self):
        w = self.world()
        write(w, PRODUCERS, model_profiles=PROFILES, assignments={"d1": ASSIGN["d1"]})
        self.assertTrue(reload(w)[0])
        w.store.set_line("claude", "s3", run=1, mode="single")   # a reservation that bypassed Start's own check
        w.tick()
        self.assertIn("시작 차단", w.store.peek_line("claude", "s3")["blocked"])
        self.assertEqual(w.adapter.launches, [])



    def test_maintainer_runs_its_profile_and_switches_by_profile_id_only(self):
        for profile, model, effort in (("luna-xhigh", "gpt-6-luna", "xhigh"), ("sonnet-medium", "claude-sonnet-5-5", "medium")):
            with self.subTest(profile):
                w = line_world(self)
                w.cfg.update(producers=json.loads(json.dumps(PRODUCERS)), model_profiles=PROFILES, assignments=ASSIGN,
                             maintainer=profile)
                self.assertIsNone(config_problem(w.cfg))
                produce_and_report(w)
                w.tick()
                launch = w.adapter.launches[-1]
                self.assertEqual((launch["model"], launch["effort"]), (model, effort))
                self.assertEqual(launch["fast"], False if profile == "luna-xhigh" else None)
                m = next(b for b in w.store.all_batches() if b["method"] == "m")
                self.assertEqual(m["producer"], maintainer_id(w.cfg))

    def test_stage4_runs_xhigh_on_the_single_shard_slot(self):
        w = line_world(self)
        w.cfg.update(producers=json.loads(json.dumps(PRODUCERS)), model_profiles=PROFILES, assignments=ASSIGN)
        self.assertTrue(control.start(w.store, "codex", "s3", "single", cfg=w.cfg)[0])
        self.assertFalse(control.start(w.store, "claude", "s3", "single", cfg=w.cfg)[0])   # one shard at a time, any model
        w.tick()
        self.assertEqual(w.store.active_batch("codex", "s3")["producer"], "codex")
        self.assertEqual((w.adapter.launches[-1]["model"], w.adapter.launches[-1]["effort"]), ("gpt-6-luna", "xhigh"))
        self.assertIs(w.adapter.launches[-1]["fast"], False)


if __name__ == "__main__":
    unittest.main()
