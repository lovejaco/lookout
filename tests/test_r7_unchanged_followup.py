"""R7: 지난 리뷰 이후 바뀌지 않은 줄에서 새로 나온 차단 지적을 참고 의견으로 낮춘다."""
import json
import os
import tempfile
import unittest
from unittest import mock

from src import commenter, config, db, guidelines, handler, reviewer, verifier

from tests.test_handler import AUTH_DIFF, _avail_all, _codex_models

FILE = "src/auth/session.ts"
PREV_HASHES = {FILE: "0" * 64}


def _finding(**over):
    f = {
        "file": FILE, "line": "11", "rule": "token-null",
        "blocking_level": "blocking", "severity": "high", "confidence": "high",
        "evidence_level": "code_verified", "unverified_assumptions": [],
        "exit_criteria": "null 토큰 분기 처리",
        "title": "토큰 누락", "evidence": "const token = refreshToken();",
        "problem": "p", "fix": "f",
    }
    f.update(over)
    return f


class R7SynthesizeTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(config.CFG, {"reviews_dir": os.path.join(self.tmp.name, "reviews")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def _plan(self, **kw):
        defaults = dict(
            repo="zigbang/ceo-client", pr_number=200, title="feat: auth update", author="lovejaco",
            base_ref="main", head_ref="feat/auth", head_sha="a" * 40, raw_diff=AUTH_DIFF,
            availability_fn=_avail_all, codex_models_fn=_codex_models,
        )
        defaults.update(kw)
        return handler.plan_review(self.policy, **defaults)[0]

    def _syn(self, plan, findings, **kw):
        return handler.synthesize_review(
            self.policy, plan, {"primary": {"findings": findings}, "adversarial": {"findings": []}},
            raw_diff=AUTH_DIFF, **kw,
        )

    def _marked(self, syn):
        f = syn["findings"][0]
        return handler.R7_PENDING_REASON in (f.get("rule_demote_reasons") or [])

    def test_marks_new_blocking_on_lines_untouched_since_last_review(self):
        plan = self._plan(previous_file_hashes=PREV_HASHES)
        self.assertTrue(plan["is_followup_turn"])
        syn = self._syn(plan, [_finding()], post_review_changed_hunks={FILE: []})
        self.assertEqual(syn["findings"][0]["blocking_level"], "blocking")
        self.assertNotIn("rule_demoted_from", syn["findings"][0])
        self.assertTrue(self._marked(syn))
        self.assertNotIn("_unchanged_since_review", syn["findings"][0])

    def test_keeps_blocking_unmarked_when_line_changed_or_file_never_reviewed(self):
        plan = self._plan(previous_file_hashes=PREV_HASHES)
        for hunks in ({FILE: [(10, 12)]}, {}, {"other.ts": []}, None):
            with self.subTest(hunks=hunks):
                syn = self._syn(plan, [_finding()], post_review_changed_hunks=hunks)
                self.assertEqual(syn["findings"][0]["blocking_level"], "blocking")
                self.assertFalse(self._marked(syn))

    def test_first_turn_and_existing_ledger_finding_are_not_marked(self):
        first = self._plan()
        self.assertFalse(first["is_followup_turn"])
        self.assertFalse(self._marked(self._syn(first, [_finding()], post_review_changed_hunks={FILE: []})))

        plan = self._plan(previous_file_hashes=PREV_HASHES)
        fp = self._syn(plan, [_finding()])["findings"][0]["fp"]
        ledger = [{"fp": fp, "file": FILE, "status": "posted", "blocking_level": "blocking",
                   "head_sha": "b" * 40, "decision_file_hash": None}]
        syn = self._syn(plan, [_finding()], post_review_changed_hunks={FILE: []}, existing_findings=ledger)
        self.assertFalse(self._marked(syn))

    def test_same_fp_from_two_slots_unmarks_when_either_touches_changed_line(self):
        plan = self._plan(previous_file_hashes=PREV_HASHES)
        syn = handler.synthesize_review(
            self.policy, plan,
            {"primary": {"findings": [_finding(line="11")]},
             "adversarial": {"findings": [_finding(line="13")]}},
            raw_diff=AUTH_DIFF, post_review_changed_hunks={FILE: [(13, 13)]},
        )
        self.assertEqual(len(syn["findings"]), 1)
        self.assertFalse(self._marked(syn))

    def test_cap_rejection_records_blocking_level(self):
        plan = self._plan()
        findings = [_finding(rule=f"r{i}") for i in range(self.policy["budgets"]["max_findings"] + 1)]
        capped = [r for r in self._syn(plan, findings)["rejected"] if r["reason"] == "max_findings_cap"]
        self.assertEqual([r["blocking_level"] for r in capped], ["blocking"])


class R7VerifierTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()

    def _verify(self, c, card, fp, harm, *, marked=True, score=92):
        detail = {"rule_demote_reasons": [handler.R7_PENDING_REASON]} if marked else {}
        db.upsert_finding(c, card["id"], "o/r", 1, "abc", fp, fp, json.dumps(detail), "test.py", 2,
                          "high", "high", "pending_verify", blocking_level="blocking")
        f = [r for r in db.findings_for_card(c, card["id"], status="pending_verify") if r["fp"] == fp][0]
        item = dict(finding=f, detail=detail, engine="claude", opts={}, blocking_level="blocking")
        verdict = dict(confirmed=True, harm_class=harm, signal_score=score)
        verifier._apply_verify_result(c, card, item, verdict, 0.2, hybrid=True,
                                      done_count=1, total=1, item_durs=[], gpolicy=self.policy)
        return c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()

    def test_demotes_marked_blocking_except_security_and_unclassified(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite")}
        ):
            db.init()
            with db.connect() as c:
                cid = db.upsert_card(c, "o/r#1", "review", "o/r", 1, "verifying", "abc", "main", payload={})
                card = {"id": cid, "key": "o/r#1"}
                for harm in ("functional", "data_loss_or_duplicate", "unrecoverable_state"):
                    row = self._verify(c, card, f"demote-{harm}", harm)
                    self.assertEqual((row["status"], row["blocking_level"]), ("confirmed", "non_blocking"), harm)
                    body = json.loads(row["body"])
                    self.assertEqual(body["demoted_from"], "blocking")
                    self.assertEqual(body["demote_category"], verifier.UNCHANGED_DEMOTE_CATEGORY)
                    rendered = commenter._hybrid_non_blocking_item(row, "o/r", "abc")
                    self.assertIn(verifier.UNCHANGED_DEMOTE_REASON, rendered)
                for fp, harm, marked in (("keep-security", "security_privacy", True),
                                         ("keep-unknown", "unknown", True),
                                         ("keep-unmarked", "functional", False)):
                    row = self._verify(c, card, fp, harm, marked=marked)
                    self.assertEqual((row["status"], row["blocking_level"]), ("confirmed", "blocking"), fp)


class R7BaselineTest(unittest.TestCase):
    def test_baseline_is_latest_completed_attempt_that_packed_the_file(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite")}
        ):
            db.init()
            with db.connect() as c:
                def attempt(aid, head, included, status="completed"):
                    db.reserve_attempt(c, aid, None, "o/r", 1, head)
                    c.execute(
                        "UPDATE review_attempts SET status=?, included_file_hashes=? WHERE attempt_id=?",
                        (status, json.dumps(included) if included is not None else None, aid),
                    )
                attempt("t1", "h1", {"a.py": "x", "b.py": "x", "gone.py": "x"})
                attempt("t2", "h2", {"a.py": "y"})
                attempt("t3", "h3", {"b.py": "z"}, status="partial_failed")
                attempt("t4", "h4", None)
                attempt("other-pr", "h9", {"c.py": "x"})
                c.execute("UPDATE review_attempts SET pr_number=2 WHERE attempt_id='other-pr'")

                calls = []

                def fake_hunks(repo, a, b):
                    calls.append((a, b))
                    return {"h1": {"b.py": [(3, 4)]}, "h2": {}}.get(a)

                with mock.patch.object(reviewer.worktree, "changed_hunks_between", fake_hunks):
                    out = reviewer._changed_hunks_since_last_review(c, "o/r", 1, "head")
                self.assertEqual(out, {"a.py": [], "b.py": [(3, 4)], "gone.py": []})
                self.assertCountEqual(calls, [("h1", "head"), ("h2", "head")])

                with mock.patch.object(reviewer.worktree, "changed_hunks_between", lambda *a: None):
                    self.assertEqual(reviewer._changed_hunks_since_last_review(c, "o/r", 1, "head"), {})

                # 직전 완료 턴이 상한 때문에 차단 후보를 버렸으면 이번 턴은 강등하지 않는다
                db.log_event(c, "hybrid_blocking_capped", "t1", {"fps": ["x"]})
                with mock.patch.object(reviewer.worktree, "changed_hunks_between", fake_hunks):
                    self.assertNotEqual(reviewer._changed_hunks_since_last_review(c, "o/r", 1, "head"), {})
                    db.log_event(c, "hybrid_blocking_capped", "t4", {"fps": ["x"]})
                    self.assertEqual(reviewer._changed_hunks_since_last_review(c, "o/r", 1, "head"), {})


if __name__ == "__main__":
    unittest.main()
