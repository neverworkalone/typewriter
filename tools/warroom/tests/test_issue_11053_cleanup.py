"""A merged Stage 2 Part resumes cleanup only after the repaired master passes its exact verify."""
import unittest
from unittest.mock import patch

from tests.fakes import HEAD1, World
from warroom.store import STAGE2_METHOD


class MergedPartRecovery(unittest.TestCase):
    def test_cleanup_waits_for_verified_master_without_integrating_the_production_worktree(self):
        w = World()
        self.addCleanup(w.tmp.cleanup)
        m = w.sup.maint
        batch = {"id": 17, "method": STAGE2_METHOD, "paused_from": "CLEANUP", "batch": "02-01",
                 "shard": "370", "producer": "codex"}
        defect = {"id": 23, "merge_sha": HEAD1}
        envelope = {"observed": {}}
        with patch.object(m, "_envelope_of", return_value=envelope), patch.object(m, "_due", return_value=True), \
             patch.object(m, "_fix_not_loaded", return_value=False), \
             patch.object(w.git, "changed_files", return_value=["scripts/relation/polish-cli.mjs"]), \
             patch.object(w.git, "fetch_base", return_value=HEAD1), \
             patch.object(w.git, "verify_stage2", side_effect=[(False, "duplicate"), (True, "ok")]) as verify, \
             patch.object(m, "_release_runtime") as release, patch.object(m, "_release_worktree") as integrate:
            m._release_incident(defect, batch)
            release.assert_not_called()
            m._release_incident(defect, batch)
            release.assert_called_once_with(defect, batch, envelope)
            integrate.assert_not_called()
            self.assertEqual(verify.call_args_list[0].args, (HEAD1, "part", "370", "02", "01"))
