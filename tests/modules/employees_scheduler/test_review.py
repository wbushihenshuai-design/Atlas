"""spec §5.4 R12/R13 (0x24df9800/0x24df9d78/0x24df9f17/0x24df93dc) regression: columns and verdicts."""
from __future__ import annotations

import unittest

from services.employees.review import (
    HANDBACK_LIMIT,
    mentions_word,
    parse_verdict,
    read_columns,
    review_columns,
    truncate_handback,
)

GOOD = """结论：过
发现：
    出处：src/a.py:10 结论：这里没问题
    小问题一处，不严重
做完没有：成
经验：无
"""

CRITICAL = """结论：过
发现：
    [严重] src/a.py:10 空指针
"""

NO_CONCLUSION = """发现：
    有个小问题
做完没有：部分
"""

NO_CONCLUSION_NO_FINDINGS = """核到哪：src/a.py
"""

PROMPT_COPY = """结论：过/不过
发现：
    （位置/问题/证据/多严重）
做完没有：成/部分/没成
"""

LAST_WINS = """结论：不过
发现：
    第一遍有问题
结论：过
发现：
    第二遍改好了
做完没有：没成
做完没有：成
"""


class ColumnTests(unittest.TestCase):
    def test_findings_indent_and_quoted_headers_stay_content(self):
        columns = read_columns(GOOD)
        self.assertEqual(columns["结论"], "过")
        self.assertIn("出处：src/a.py:10 结论：这里没问题", columns["发现"])
        self.assertNotIn("出处", columns)  # 引的「出处：」「结论：」不算新栏
        self.assertEqual(columns["做完没有"], "成")

    def test_unindented_line_ends_findings_column(self):
        text = "发现：\n    第一条\n结论：过\n"
        columns = read_columns(text)
        self.assertEqual(columns["发现"], "第一条")
        self.assertEqual(columns["结论"], "过")

    def test_prompt_copies_count_as_unwritten(self):
        columns = review_columns(PROMPT_COPY)
        self.assertIsNone(columns["conclusion"])
        self.assertIsNone(columns["completion"])

    def test_last_written_occurrence_wins(self):
        columns = review_columns(LAST_WINS)
        self.assertEqual(columns["conclusion"], "过")
        self.assertEqual(columns["findings"], ["第二遍改好了"])
        self.assertEqual(columns["completion"], "done")


class VerdictTests(unittest.TestCase):
    def test_pass_requires_written_conclusion_and_no_critical(self):
        verdict = parse_verdict(GOOD)
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["completion"], "done")
        self.assertFalse(verdict["critical"])

    def test_critical_never_passes_even_with_pass_conclusion(self):
        verdict = parse_verdict(CRITICAL)
        self.assertFalse(verdict["passed"])
        self.assertTrue(verdict["critical"])
        self.assertIn("[严重]", verdict["reason"])
        fullwidth = parse_verdict("结论：过\n发现：\n    ［严重］全角也算\n")
        self.assertFalse(fullwidth["passed"])

    def test_no_conclusion_never_passes(self):
        with_findings = parse_verdict(NO_CONCLUSION)
        self.assertFalse(with_findings["passed"])
        self.assertIn("没写结论但有发现", with_findings["reason"])
        self.assertEqual(with_findings["completion"], "partial")
        without = parse_verdict(NO_CONCLUSION_NO_FINDINGS)
        self.assertFalse(without["passed"])
        self.assertIn("没写结论永远不算过", without["reason"])
        self.assertFalse(parse_verdict("")["passed"])
        self.assertFalse(parse_verdict(PROMPT_COPY)["passed"])

    def test_negative_conclusion_fails_and_completion_mapping(self):
        verdict = parse_verdict("结论：不过\n发现：\n    问题\n做完没有：没成\n")
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["completion"], "not_done")
        self.assertEqual(parse_verdict("结论：不通过\n")["passed"], False)
        self.assertEqual(parse_verdict("结论：通过\n")["passed"], True)
        unclear = parse_verdict("结论：再说\n")
        self.assertFalse(unclear["passed"])

    def test_word_boundary_failure_and_okapi_do_not_count(self):
        # spec 0x24df93dc: 英文词后面不能紧跟着字母；中文词不管.
        self.assertFalse(mentions_word("failure happened", "fail"))
        self.assertFalse(mentions_word("okapi spotted", "ok"))
        self.assertTrue(mentions_word("all ok.", "ok"))
        self.assertTrue(mentions_word("OK！", "ok"))
        self.assertTrue(mentions_word("fail: bad", "fail"))
        self.assertTrue(mentions_word("测试通过了", "通过"))
        self.assertTrue(mentions_word("x通过x", "通过"))  # 中文词不管边界


class HandbackTests(unittest.TestCase):
    def test_handback_at_most_4000_chars(self):
        self.assertEqual(HANDBACK_LIMIT, 4000)
        short = "结论：过"
        self.assertEqual(truncate_handback(short), short)
        long_text = "字" * 9000
        truncated = truncate_handback(long_text)
        self.assertEqual(len(truncated), 4000)
        self.assertTrue(truncated.endswith("（交回超4000字，后面省略）"))


if __name__ == "__main__":
    unittest.main()