"""단계 시간 기록에 엔진·모델·추론 강도가 함께 남는다."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from src import config, db, progress


class StageTimingEffortTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        patcher = mock.patch.dict(config.CFG, {"db_path": os.path.join(tmp, "t.sqlite")})
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init()

    def _last(self, c):
        row = c.execute("SELECT detail FROM events WHERE type='stage_timing' ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["detail"])

    def test_effort_is_stored(self):
        with db.connect() as c:
            progress.record_stage_timing(
                c, "k1", "verify", 12.3, engine="claude", model="claude-fable-5-2", effort="high")
            d = self._last(c)
        self.assertEqual((d["engine"], d["model"], d["effort"], d["elapsed_sec"]),
                         ("claude", "claude-fable-5-2", "high", 12.3))

    def test_slot_timing_passes_effort(self):
        with db.connect() as c:
            card_id = db.upsert_card(c, "rev:o/r#1:h", "review", "o/r", 1, "reviewing", "h", "main", payload={})
        progress.update_slot_progress_threadsafe(
            card_id, "rev:o/r#1:h", "primary", {"status": "done"},
            timing={"elapsed_sec": 30, "engine": "agy", "model": "gemini-4-neon-medium", "effort": "", "tier": "standard"},
        )
        progress.update_slot_progress_threadsafe(
            card_id, "rev:o/r#1:h", "adversarial", {"status": "done"},
            timing={"elapsed_sec": 40, "engine": "claude", "model": "claude-opus-5-5", "effort": "xhigh", "tier": "standard"},
        )
        with db.connect() as c:
            d = self._last(c)
        self.assertEqual((d["stage"], d["slot"], d["effort"]), ("review_slot", "adversarial", "xhigh"))


if __name__ == "__main__":
    unittest.main()
