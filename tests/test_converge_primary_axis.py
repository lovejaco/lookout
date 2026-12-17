"""수렴 모드: 왕복 2회부터 켜지고, 자동 모드의 1차 관점은 심층 축으로 올린다."""
import unittest

from src import db, engines, guidelines, handler

from tests.test_advanced_models import COMBOS, _DbMixin
from tests.test_handler import AUTH_DIFF, _avail_all, _codex_models

FILE = "src/auth/session.ts"
OPEN = [{"fp": "fp:a", "file": FILE, "line": "10", "title": "a"}]


class PrimaryAxisTest(_DbMixin, unittest.TestCase):
    def test_primary_axis_raises_only_first_slot(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_agy"], True)
            base = engines.auto_reviewers_for_tier(c, self.policy, "multi_agent", commit_state=False)
            deep = engines.auto_reviewers_for_tier(
                c, self.policy, "multi_agent", commit_state=False, primary_model_axis="deep")
            self.assertEqual(len(deep), 2)
            self.assertEqual(deep[0]["engine"], base[0]["engine"])
            want = engines.resolve_auto_slot(c, deep[0]["engine"], tier="multi_agent", role="primary", model_axis="deep")
            self.assertEqual((deep[0]["model"], deep[0]["effort"]), (want["model"], want["effort"]))
            self.assertNotEqual((deep[0]["model"], deep[0]["effort"]), (base[0]["model"], base[0]["effort"]))
            self.assertEqual(deep[1], base[1])


class ConvergePlanTest(unittest.TestCase):
    def _plan(self, calls, **kw):
        policy = guidelines.load_policy()

        def pick(tier, **opts):
            calls.append((tier, opts))
            return list(policy["tiers"][tier]["reviewers"])

        return handler.plan_review(
            policy, repo="zigbang/ceo-client", pr_number=200, title="feat: auth update", author="lovejaco",
            base_ref="master", head_ref="feature/x", head_sha="a" * 40, raw_diff=AUTH_DIFF,
            previous_file_hashes={FILE: "prev_hash"}, auto_reviewers_fn=pick,
            availability_fn=_avail_all, codex_models_fn=_codex_models, **kw,
        )[0]

    def test_converge_requests_deep_primary_from_second_roundtrip(self):
        calls: list = []
        plan = self._plan(calls, roundtrip_count=2, open_blocking_count=1,
                          open_blocking_files=[FILE], open_blocking_findings=OPEN)
        self.assertTrue(plan["converge_deep"])
        self.assertEqual(calls, [("multi_agent", {"converge_deep": True})])

    def test_non_converge_keeps_plain_call(self):
        calls: list = []
        plan = self._plan(calls, roundtrip_count=1, open_blocking_count=1,
                          open_blocking_files=[FILE], open_blocking_findings=OPEN)
        self.assertFalse(plan["converge_deep"])
        self.assertEqual([opts for _t, opts in calls], [{}])


if __name__ == "__main__":
    unittest.main()
