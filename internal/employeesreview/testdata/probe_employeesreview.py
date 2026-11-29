"""Cross-language probe for internal/employeesreview (employees review pure logic port).

Run from the repo root:
    python internal/employeesreview/testdata/probe_employeesreview.py

Executes the REAL owner code with no source modification:
  - review.py: read_columns (base-indent header rule, deeper headers stay content,
    last written occurrence wins, blank lines never close a column), review_columns
    (prompt-placeholder cleaning, 做完没有 -> done/partial/not_done mapping),
    parse_verdict (critical / no-conclusion / negative / unclear branches),
    mentions_word (ASCII word boundary + the re.IGNORECASE literal/char-class
    folding quirks), truncate_handback (code-point slicing, marker-clamped limits),
    _indent.
  - The CPython string primitives the owner relies on and that Go must therefore
    mirror: str.isspace() (which is exactly what re's ``\\s`` matches for str),
    str.splitlines() boundaries, str.strip(), and ``re`` IGNORECASE for a str
    pattern (ASCII literal folding + ``[A-Za-z]`` class folding).

review.py imports only ``re`` and ``typing`` -- no service state, no clock, no
uuid, no RNG -- so two consecutive runs are byte identical. Each case prints one
JSON line {"case","out"}; the outputs are hardcoded as Go pins by
gen_test_pins.py (canonical json.dumps(..., sort_keys=True, separators=(",",":"))).

Note on the owner's actual vocabulary: there is no approve/reject/needs_changes
enum and no numeric score/confidence in review.py. The classification this probe
pins is the owner's own: ``passed`` (结论 written and 过/通过, no [严重]) versus
not-passed, with the exact Chinese ``reason`` string, plus the
``completion`` enum done/partial/not_done/None.
"""
from __future__ import annotations

import json
import os
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

# Deterministic bytes regardless of the host locale / PYTHONIOENCODING.
sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]

from services.employees import review as R  # noqa: E402


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


# --------------------------------------------------------------------------------------
# Column fixtures. Every text below is pinned through read_columns, review_columns AND
# parse_verdict so the three layers stay aligned.
# --------------------------------------------------------------------------------------
SPEC_GOOD = (
    "结论：过\n"
    "发现：\n"
    "    出处：src/a.py:10 结论：这里没问题\n"
    "    小问题一处，不严重\n"
    "做完没有：成\n"
    "经验：无\n"
)

SPEC_CRITICAL = "结论：过\n发现：\n    [严重] src/a.py:10 空指针\n"

SPEC_NO_CONCLUSION = "发现：\n    有个小问题\n做完没有：部分\n"

SPEC_NO_CONCLUSION_NO_FINDINGS = "核到哪：src/a.py\n"

SPEC_PROMPT_COPY = (
    "结论：过/不过\n"
    "发现：\n"
    "    （位置/问题/证据/多严重）\n"
    "做完没有：成/部分/没成\n"
)

SPEC_LAST_WINS = (
    "结论：不过\n"
    "发现：\n"
    "    第一遍有问题\n"
    "结论：过\n"
    "发现：\n"
    "    第二遍改好了\n"
    "做完没有：没成\n"
    "做完没有：成\n"
)

ALL_COLUMNS = (
    "结论：过\n"
    "发现：\n"
    "    出处：src/a.py:10 结论：这里没问题\n"
    "    [严重] src/b.py:2 类型不对\n"
    "    小问题一处\n"
    "做完没有：部分\n"
    "核到哪：src/a.py:1-40\n"
    "没把握的地方：边界条件没跑\n"
    "经验：\n"
    "    先看引用处再改\n"
    "要记进项目日志的：换了索引\n"
    "    （旧数据要回填）\n"
)

COLUMN_CASES: list[tuple[str, str]] = [
    ("spec-good", SPEC_GOOD),
    ("spec-critical", SPEC_CRITICAL),
    ("spec-no-conclusion", SPEC_NO_CONCLUSION),
    ("spec-no-conclusion-no-findings", SPEC_NO_CONCLUSION_NO_FINDINGS),
    ("spec-prompt-copy", SPEC_PROMPT_COPY),
    ("spec-last-wins", SPEC_LAST_WINS),
    ("all-seven-columns", ALL_COLUMNS),
    ("empty", ""),
    ("whitespace-only", "   \n\t\n\u3000\n\u00a0\n"),
    # Header with no content at all: the column exists but joins to "".
    ("header-no-content", "结论：\n发现：\n做完没有：\n核到哪：\n没把握的地方：\n经验：\n要记进项目日志的：\n"),
    ("inline-content", "结论：过\n核到哪：src/a.py:1-40 全部看过\n"),
    # Blank lines never close a column (only unindented non-header text does).
    ("blank-lines-inside-column", "发现：\n    一\n\n    二\n"),
    ("unindented-text-ends-column", "发现：\n    一\n随便说说\n    二\n"),
    # A header indented deeper than the open column is CONTENT, not a new column.
    ("deeper-header-is-content", "结论：过\n    结论：不过\n"),
    # A header at the same indent closes the previous column and opens a new one.
    ("same-indent-header-switches", "发现：\n    第一条\n结论：过\n"),
    # _indent only counts leading spaces (1) and tabs (4); the base indent is 0, so a
    # header indented by even one space is NOT recognised and the whole reply is lost.
    ("one-space-indented-header-ignored", " 结论：过\n  发现：\n    内容\n"),
    ("tab-indented-header-ignored", "\t结论：过\n"),
    ("tab-content", "发现：\n\t第一条\n\t第二条\n"),
    ("tab-vs-two-spaces", "发现：\n  两个空格\n\t一个tab\n"),
    # Both colon forms, and re's \s* on either side.
    ("colon-variants", "结论: 过\n做完没有 :成\n经验  ：  无\n"),
    ("unicode-space-around-colon", "结论\u3000：\u3000过\n发现\u2003:\u2003\u3000一\n"),
    # str.strip()/re \s remove NBSP and \x1c..\x1f too; _indent stops on them (0).
    ("nbsp-leading-line", "\u00a0结论：过\n"),
    ("x1c-leading-line", "\x1c结论：过\n"),
    # \x0b is a splitlines boundary AND whitespace; \x1f is whitespace but NOT a boundary.
    ("x0b-separates-lines", "结论：过\x0b发现：\n    问题\n"),
    ("x1f-is-not-a-line-boundary", "结论：过\x1f发现：\n"),
    # Anchored at the start of the stripped line; a name that merely starts the line
    # must be followed by optional whitespace and a colon.
    ("not-a-header", "结论性：过\n结论为：过\nx结论：过\n结论 过\n"),
    # Last occurrence wins even when the later occurrence is empty.
    ("duplicate-conclusion-last-empty", "结论：过\n结论：\n"),
    ("duplicate-findings-last-wins", "发现：\n    第一遍\n发现：\n    第二遍\n"),
    # CRLF: splitlines strips the \r as part of the line boundary.
    ("crlf", "结论：过\r\n发现：\r\n    问题一\r\n    [严重] 也在这里\r\n做完没有：部分\r\n"),
    # An English conclusion never satisfies the 过/通过 test.
    ("ascii-conclusion", "结论：PASS\n做完没有：done\n"),
    # ---- 结论 branches (owner vocabulary: 过 / 不过 / unclear / unwritten) ----
    ("conclusion-negative-bu-guo", "结论：不过\n发现：\n    问题\n做完没有：没成\n"),
    ("conclusion-negative-bu-tong-guo", "结论：不通过\n"),
    ("conclusion-negative-wei-tong-guo", "结论：未通过\n"),
    ("conclusion-negative-mei-tong-guo", "结论：没通过\n"),
    # 「未过」 contains neither of the four negative markers, so 过 in it PASSES.
    # The owner's documented negative list is explicit; this quirk is pinned, not fixed.
    ("conclusion-negative-wei-guo-quirk", "结论：未过\n"),
    ("conclusion-positive-tong-guo", "结论：通过\n"),
    ("conclusion-positive-with-findings", "结论：过，有两处小问题\n发现：\n    小问题\n"),
    ("conclusion-unclear", "结论：再说\n"),
    ("conclusion-spaces-only", "结论：   \n"),
    # A copied prompt placeholder counts as «not written» even with real words around it.
    ("conclusion-placeholder-with-real", "结论：过/不过 其实是过\n"),
    # ---- [严重] / ［严重］ branches ----
    ("critical-fullwidth", "结论：过\n发现：\n    ［严重］全角也算\n"),
    ("critical-in-conclusion-only", "结论：[严重] 过\n发现：\n    小事\n"),
    ("critical-multiple-findings", "结论：不过\n发现：\n    一\n    [严重] 二\n"),
    ("critical-no-conclusion", "发现：\n    [严重] 空指针\n"),
    # The marker is substring-matched per finding line; split across lines it misses.
    ("critical-marker-split-across-lines", "发现：\n    [严\n    重]\n"),
    # ---- 做完没有 mapping ----
    ("completion-cheng", "做完没有：成\n"),
    ("completion-wan-cheng", "做完没有：完成\n"),
    ("completion-bu-fen", "做完没有：部分\n"),
    ("completion-bu-fen-wan-cheng", "做完没有：部分完成\n"),
    ("completion-mei-cheng", "做完没有：没成\n"),
    ("completion-mei-cheng-gong", "做完没有：没成功\n"),
    ("completion-zuo-wan-le", "做完没有：做完了\n"),
    ("completion-cha-bu-duo", "做完没有：差不多了\n"),
    ("completion-placeholder-with-real", "做完没有：成/部分/没成 实际部分\n"),
    ("completion-blank", "做完没有：\n"),
]

# --------------------------------------------------------------------------------------
# mentions_word fixtures: (label, text, word).
# --------------------------------------------------------------------------------------
MENTIONS_CASES: list[tuple[str, str, str]] = [
    ("ascii-failure", "failure happened", "fail"),
    ("ascii-okapi", "okapi spotted", "ok"),
    ("ascii-ok-punct", "all ok.", "ok"),
    ("ascii-ok-fullwidth-bang", "OK！", "ok"),
    ("ascii-fail-colon", "fail: bad", "fail"),
    ("ascii-fail-plural", "fails", "fail"),
    ("ascii-fail-dot", "fail.", "fail"),
    ("ascii-fail-digit", "fail1", "fail"),
    ("ascii-fail-underscore", "fail_", "fail"),
    ("ascii-fail-bare", "fail", "fail"),
    ("ascii-cased", "FAIL!", "fail"),
    ("ascii-word-upper", "full", "FULL"),
    ("ascii-text-upper", "FULL", "full"),
    ("ascii-prefix-only", "ful", "full"),
    ("cjk-through", "测试通过了", "通过"),
    ("cjk-embedded", "x通过x", "通过"),
    ("cjk-case-irrelevant", "X通过", "通过"),
    ("cjk-mixed-with-ascii", "通过 fail 了", "fail"),
    ("empty-word", "anything", ""),
    ("empty-text", "", "ok"),
    ("both-empty", "", ""),
    # re.IGNORECASE on a str pattern folds these four code points into the ASCII
    # ranges: U+0130/U+0131 -> i, U+017F -> s, U+212A (KELVIN SIGN) -> k. They are
    # therefore BOTH matchable by the literal AND counted by the (?![A-Za-z]) guard.
    ("re-i-long-s-guard", "fail\u017f", "fail"),
    ("re-i-kelvin-guard", "fail\u212a", "fail"),
    ("re-i-dotted-i-guard", "fail\u0130", "fail"),
    ("re-i-dotless-i-guard", "fail\u0131", "fail"),
    ("fold-s-matches-long-s", "\u017f", "s"),
    ("fold-i-matches-dotted-i", "\u0130", "i"),
    ("fold-k-matches-kelvin", "\u212a", "k"),
    ("no-multi-char-fold-sharp-s", "\u00df", "ss"),
    ("non-ascii-pattern-no-fold", "i", "\u0130"),
    # Non-letter neighbours never block the match.
    ("dash-word", "a-b", "a-b"),
    ("dash-vs-underscore", "a_b", "a-b"),
    ("space-word", "a b", "a b"),
    ("double-space-word", "a  b", "a b"),
    ("dot-word", "a.b", "a.b"),
    ("dot-word-not-any", "axb", "a.b"),
    ("plus-word", "c++11", "c++"),
    ("paren-word", "(x)", "(x)"),
    ("pipe-word", "a|b", "a|b"),
    ("class-word", "[x]", "[x]"),
    # A literal backslash followed by a letter is still blocked by the guard.
    ("backslash-then-letter", "a\\b", "\\"),
    ("backslash-then-space", "a\\ b", "\\"),
    ("dollar-then-space", "cost $ 5", "$"),
    ("newline-word", "a\nb", "a\nb"),
    ("digit-word", "v2.1", "v2"),
    ("emoji-neighbour", "fail\U0001f642", "fail"),
]

# --------------------------------------------------------------------------------------
# truncate_handback fixtures: (label, text, limit-or-None).
# --------------------------------------------------------------------------------------
TRUNCATE_CASES: list[tuple[str, str, int | None]] = [
    ("short", "结论：过", None),
    ("exact-limit", "字" * R.HANDBACK_LIMIT, None),
    ("over-limit", "字" * (R.HANDBACK_LIMIT + 1), None),
    ("way-over-limit", "字" * 9000, None),
    ("ascii-over-limit", "a" * (R.HANDBACK_LIMIT + 3), None),
    # len()/slicing are by code point, so an astral rune counts once.
    ("astral-over-limit", "\U0001f642" * (R.HANDBACK_LIMIT + 1), None),
    ("marker-only-limit", "abcdefghijklmnopqrstuvwxyz", 16),
    ("zero-limit", "abcdefghijklmnopqrstuvwxyz", 0),
    ("small-limit", "abcdefghijklmnopqrstuvwxyz", 5),
    ("negative-limit", "abcdefghijklmnopqrstuvwxyz", -5),
    ("large-limit", "abcdefghijklmnopqrstuvwxyz", 100),
]

INDENT_CASES: list[tuple[str, str]] = [
    ("none", "结论：过"),
    ("spaces", "    内容"),
    ("tab", "\t内容"),
    ("tab-then-space", "\t 内容"),
    ("space-then-tab", " \t内容"),
    ("mixed", "  \t\t 内容"),
    ("nbsp", "\u00a0 内容"),
    ("fullwidth-space", "\u3000内容"),
    ("empty", ""),
    ("only-spaces", "   "),
]


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform, "os_name": os.name})

    emit("constants", {
        "COLUMNS": list(R.COLUMNS),
        "CONCLUSION_PLACEHOLDER": R._CONCLUSION_PLACEHOLDER,
        "COMPLETION_PLACEHOLDER": R._COMPLETION_PLACEHOLDER,
        "CRITICAL_MARKERS": list(R._CRITICAL_MARKERS),
        "HANDBACK_LIMIT": R.HANDBACK_LIMIT,
        "HANDBACK_MARKER": R.HANDBACK_MARKER,
        "HANDBACK_MARKER_LEN": len(R.HANDBACK_MARKER),
    })

    # The exact CPython whitespace / line-boundary sets (drive pyIsSpace/pySplitLines).
    emit("isspace-codepoints", [cp for cp in range(0x110000) if chr(cp).isspace()])
    emit("splitlines-codepoints", [
        cp for cp in range(0x110000) if len(("a" + chr(cp) + "b").splitlines()) == 2
    ])
    # Sample texts are emitted as code-point arrays: U+0085/U+2028/U+2029 are raw
    # (unescaped) in UTF-8 JSON output and would both break line-oriented reading and
    # be escaped by Go's encoding/json, so the pin never carries them as text.
    splitlines_samples = [
        "",
        "\n",
        "a\nb",
        "a\n",
        "a\r\nb",
        "a\rb",
        "a\x0bb\x0cc\x1cd\x1de\x1ef\x85g\u2028h\u2029i",
        "a\x1fb",
        "a\U0001f642b",
    ]
    emit("splitlines-samples", [
        [[ord(c) for c in text], [[ord(c) for c in part] for part in text.splitlines()]]
        for text in splitlines_samples
    ])
    # str.strip() samples (kept free of U+2028/U+2029 for the same reason; the
    # isspace-codepoints pin above already proves those two are stripped).
    emit("strip-samples", [
        ["  结论：过  ", "结论：过"],
        ["\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u202f\u205f\u3000x", "x"],
        ["x\x1f\x1c\u3000\u00a0 ", "x"],
        ["\u3000", ""],
        ["a b", "a b"],
    ])

    for label, text in INDENT_CASES:
        emit("indent[" + label + "]", R._indent(text))

    for label, text in COLUMN_CASES:
        emit("columns[" + label + "]", R.read_columns(text))
        emit("review[" + label + "]", R.review_columns(text))
        emit("verdict[" + label + "]", R.parse_verdict(text))

    for label, text, word in MENTIONS_CASES:
        emit("mentions[" + label + "]", R.mentions_word(text, word))

    for label, text, limit in TRUNCATE_CASES:
        if limit is None:
            result = R.truncate_handback(text)
        else:
            result = R.truncate_handback(text, limit)
        # Long handbacks (and the astral fixture) would bloat the generated Go file,
        # so the pin keeps the length plus the 8-code-point head/tail: the head proves
        # the code-point slice offset, the tail proves the marker survived intact.
        if len(result) <= 64:
            emit("truncate[" + label + "]", {"len": len(result), "text": result})
        else:
            emit("truncate[" + label + "]", {
                "len": len(result), "head": result[:8], "tail": result[-8:],
            })


if __name__ == "__main__":
    main()