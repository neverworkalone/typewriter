"""Supervisor process guards shared by every Line: the single-instance lock and the Start-time account check.

The refinement and Maintainer lifecycles (production, review fixes, Update-branch sync, merge and cleanup) are covered
by their own suites; the Stage 1 producer lifecycle that used to live here was removed with Stage 1 (#9933)."""
import unittest
from types import SimpleNamespace

from tests.fakes import HEAD1, refine_world
from warroom.github import GhClient, GhError, GhTransient
from warroom.shell import Result
from warroom.supervisor import acquire_lock


def review(i, head, body="-1", user="genonfire"):
    return {"id": i, "user": {"login": user}, "body": f"{body}\nHEAD: {head}\nfix it",
            "commit_id": head, "submitted_at": "2026-10-21T10:00:00Z"}


class PrCreateOutcome(unittest.TestCase):
    def test_an_unreadable_response_is_not_a_definite_rejection(self):
        """#14318: GitHub created the PR, `gh pr create` reported only a JSON decode error."""
        for stderr, expected in (("pull request create failed: unexpected end of JSON input", GhTransient),
                                 ("invalid character '<' looking for beginning of value", GhTransient),
                                 ("unknown flag: --nope", GhError)):
            with self.subTest(stderr):
                runner = SimpleNamespace(run=lambda argv, **kw: Result(1, "", stderr))
                with self.assertRaises(GhError) as raised:
                    GhClient(runner, {}, "owner/repo").create_pr("head", "master", "t", "b", [])
                self.assertIs(type(raised.exception), expected)


class UnrecordedMergedPr(unittest.TestCase):
    def test_a_paused_batch_adopts_only_its_own_merged_pr(self):
        """#14318: the PR whose create response was lost was merged while the batch was paused for that error."""
        for head, merged, expected in ((HEAD1, True, True), (HEAD1, False, False), ("f" * 40, True, False)):
            with self.subTest(head=head, merged=merged):
                w = refine_world(self)
                wt = w.paths.worktrees / "s4-codex-001"
                bid = w.store.create_batch(method="s3", producer="codex", shard="001", batch="s4",
                                           branch="s4-codex-001", worktree=str(wt))
                w.store.update(bid, state="PAUSED", paused_from="PRODUCING", pause_reason="shared_defect",
                               run_kind="s3_finalize")
                w.store.set(f"s3_commit_head_{bid}", HEAD1)
                w.git.local_head = HEAD1
                w.pr_info(7, head, state="closed" if merged else "open", merged=merged, head_ref="s4-codex-001")
                w.gh.prs[7].update(title="[S4/Codex] 001", body="Refs #9929", base_ref="master")
                w.gh.files = {7: [{"path": "data/relations/relation-001.jsonl"}]}
                w.gh.by_branch["s4-codex-001"] = [{"number": 7}]
                w.git.reg[str(wt)] = "s4-codex-001"
                w.tick()
                row = w.store.batch(bid)
                self.assertEqual((row["state"] != "PAUSED", row["pr_number"]), (expected, 7 if expected else None),
                                 (row["state"], row["error"]))


class Operations(unittest.TestCase):
    def test_blocked_on_wrong_account(self):
        w = refine_world(self)
        w.runner.account = "genonfire"
        w.start("single", "codex", "s3")
        w.tick()
        self.assertIsNone(w.store.active_batch("codex", "s3"))
        self.assertEqual(w.adapter.launches, [])
        self.assertIn("계정 불일치", w.store.line("codex", "s3")["blocked"])

    def test_single_instance_lock(self):
        w = refine_world(self)
        a = acquire_lock(w.paths.lock)
        self.assertIsNotNone(a)
        self.assertIsNone(acquire_lock(w.paths.lock))
        a.close()
        b = acquire_lock(w.paths.lock)
        self.assertIsNotNone(b)
        b.close()


if __name__ == "__main__":
    unittest.main()
