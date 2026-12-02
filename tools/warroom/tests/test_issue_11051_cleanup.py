"""A merged Stage 3 shard resumes only after its current approved data verifies."""
import unittest
from unittest.mock import patch

from tests.fakes import HEAD1, World
from warroom.store import STAGE3_METHOD


class MergedShardRecovery(unittest.TestCase):
    def test_cleanup_waits_for_exact_shard_verify_without_touching_source(self):
        for files in (["scripts/relation/admission.mjs"], ["tools/warroom/warroom/maintenance.py"]):
            with self.subTest(files=files):
                w = World()
                self.addCleanup(w.tmp.cleanup)
                m = w.sup.maint
                batch = {"id": 17, "method": STAGE3_METHOD, "paused_from": "CLEANUP", "batch": "all",
                         "shard": "361", "producer": "codex"}
                defect = {"id": 23, "merge_sha": HEAD1}
                envelope = {"observed": {}}
                with patch.object(m, "_envelope_of", return_value=envelope), patch.object(m, "_due", return_value=True), \
                     patch.object(m, "_fix_not_loaded", return_value=False), \
                     patch.object(m, "_runtime_not_ready", return_value=False), \
                     patch.object(w.git, "changed_files", return_value=files), \
                     patch.object(w.git, "fetch_base", return_value=HEAD1), \
                     patch.object(w.git, "verify_stage2", side_effect=[(False, "duplicate"), (True, "ok")]) as verify, \
                     patch.object(m, "_release_runtime") as release, patch.object(m, "_release_worktree") as integrate:
                    m._release_incident(defect, batch)
                    release.assert_not_called()
                    m._release_incident(defect, batch)
                    release.assert_called_once_with(defect, batch, envelope)
                    integrate.assert_not_called()
                    self.assertEqual(verify.call_args_list[0].args, (HEAD1, "shard", "361", None, None))

    def test_other_refinement_stages_do_not_use_s3_shard_gate(self):
        w = World()
        self.addCleanup(w.tmp.cleanup)
        m = w.sup.maint
        batch = {"id": 17, "method": STAGE3_METHOD, "paused_from": "CLEANUP", "batch": "s4",
                 "shard": "361", "producer": "codex"}
        defect, envelope = {"id": 23, "merge_sha": HEAD1}, {"observed": {}}
        with patch.object(m, "_envelope_of", return_value=envelope), patch.object(m, "_due", return_value=True), \
             patch.object(w.git, "changed_files", return_value=["scripts/relation/admission.mjs"]), \
             patch.object(w.git, "verify_stage2") as verify, patch.object(m, "_release_worktree") as release:
            m._release_incident(defect, batch)
            verify.assert_not_called()
            release.assert_called_once_with(defect, batch, envelope)
