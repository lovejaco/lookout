import json
import unittest
from unittest import mock

from src import claude_runner


class ParseJsonTest(unittest.TestCase):
    """엔진 응답에서 완결된 JSON 을 뽑아야 한다.

    첫 ``` 와 다음 ``` 사이를 그냥 자르면 본문에 코드펜스가 들어간 순간 JSON 이
    중간에서 끊긴다. PH-1816 토론에서 제안자 응답 3개가 전부 이 경로로 실패했고,
    폴백이 300자로 잘라 다음 턴이 반쪽 입력으로 논쟁했다.
    """

    def test_code_fence_inside_a_value_survives(self):
        inner = {"claim": "A",
                 "proposal": "이렇게 고친다:\n```ts\nconst x = 1\n```\n끝",
                 "verdict": "CONTINUE"}
        raw = "```json\n" + json.dumps(inner, ensure_ascii=False) + "\n```"
        out = claude_runner.parse_json(raw)
        self.assertEqual(out["claim"], "A")
        self.assertIn("```ts", out["proposal"])       # 본문의 펜스가 보존된다
        self.assertEqual(out["verdict"], "CONTINUE")

    def test_plain_object(self):
        self.assertEqual(claude_runner.parse_json('{"a": 1}'), {"a": 1})

    def test_prose_around_the_object(self):
        self.assertEqual(claude_runner.parse_json('설명.\n{"a": 2}\n뒷말'), {"a": 2})

    def test_array_reply(self):
        self.assertEqual(claude_runner.parse_json("[1,2,3]"), [1, 2, 3])

    def test_braces_inside_strings_do_not_confuse_the_scan(self):
        raw = '{"t": "중괄호 { 와 } 가 값에 있다", "n": {"deep": 1}}'
        self.assertEqual(claude_runner.parse_json(raw)["n"]["deep"], 1)

    def test_escaped_quote_inside_a_string(self):
        raw = r'{"t": "그는 \"안 된다\" 라고 했다", "k": 1}'
        self.assertEqual(claude_runner.parse_json(raw)["k"], 1)

    def test_first_object_wins_when_two_are_present(self):
        self.assertEqual(claude_runner.parse_json('{"a":1}\n{"b":2}'), {"a": 1})

    def test_unparsable_still_raises(self):
        with self.assertRaises(claude_runner.ClaudeError):
            claude_runner.parse_json("JSON 이 아니다")

    def test_truncated_object_raises_instead_of_returning_garbage(self):
        with self.assertRaises(claude_runner.ClaudeError):
            claude_runner.parse_json('{"a": 1, "b": ')


if __name__ == "__main__":
    unittest.main()


class ParseObjTest(unittest.TestCase):
    """호출부는 dict 를 기대한다. 모델이 배열로 답하면 obj.update()/obj.get() 이
    AttributeError 로 죽는다 — 실측: PH-1816 토론의 codex 턴이 그렇게 죽었다."""

    def test_single_element_array_is_unwrapped(self):
        out = claude_runner.parse_obj('[{"claim": "A", "verdict": "AGREE"}]')
        self.assertEqual(out["verdict"], "AGREE")

    def test_first_object_in_a_mixed_array(self):
        out = claude_runner.parse_obj('[1, {"k": 2}]')
        self.assertEqual(out["k"], 2)

    def test_plain_object_passes_through(self):
        self.assertEqual(claude_runner.parse_obj('{"a": 1}'), {"a": 1})

    def test_array_without_objects_is_a_parse_failure(self):
        with self.assertRaises(claude_runner.ClaudeError):
            claude_runner.parse_obj("[1,2,3]")

    def test_fenced_array_reply(self):
        out = claude_runner.parse_obj('```json\n[{"verdict": "CONTINUE"}]\n```')
        self.assertEqual(out["verdict"], "CONTINUE")


class ClaudeRunnerIsolationTest(unittest.TestCase):
    """헤드리스 리뷰에서 Claude Code 내장 ReportFindings 등 비허용 도구·훅·MCP 노출을 차단한다."""

    def test_readonly_review_whitelists_tools_and_isolates_settings(self):
        captured = {}

        def _fake_run(args, **kwargs):
            captured["args"] = list(args)
            captured["kwargs"] = dict(kwargs)
            return mock.MagicMock(returncode=0, stdout='{"result": "{\\"lgtm\\": true, \\"findings\\": []}"}', stderr="")

        with mock.patch.object(claude_runner.subprocess, "run", side_effect=_fake_run):
            out = claude_runner.run("review this PR", cwd="/tmp", model="claude-sonnet-5-5", effort="medium")

        self.assertEqual(json.loads(out), {"lgtm": True, "findings": []})
        argv = captured["args"]
        self.assertIn("--tools", argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")
        self.assertIn("--disallowedTools", argv)
        self.assertIn("ReportFindings", argv)
        self.assertIn("--setting-sources", argv)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--no-session-persistence", argv)

    def test_input_only_keeps_empty_tools_and_stdin_prompt(self):
        captured = {}

        def _fake_run(args, **kwargs):
            captured["args"] = list(args)
            captured["kwargs"] = dict(kwargs)
            return mock.MagicMock(returncode=0, stdout='{"result": "{\\"ok\\": true}"}', stderr="")

        with mock.patch.object(claude_runner.subprocess, "run", side_effect=_fake_run):
            claude_runner.run("analyze only", cwd="/tmp", model="claude-sonnet-5-5", effort="", input_only=True)

        argv = captured["args"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertEqual(captured["kwargs"].get("input"), "analyze only")
