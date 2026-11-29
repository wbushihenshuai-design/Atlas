"""Reviewer handback parsing from spec §5.4 R12/R13 (0x24df9800/0x24df9d78/0x24df9f17).

read_columns splits the reply into columns; review_columns interprets them;
parse_verdict decides pass/fail. No conclusion written never passes; [严重] never
passes; prompt copies count as unwritten; the last written occurrence wins.
"""
from __future__ import annotations

import re
from typing import Any

# Column names recognised at the base indent. 「出处」 is never a column (quoted inside findings).
COLUMNS = ("结论", "发现", "做完没有", "核到哪", "没把握的地方", "经验", "要记进项目日志的")
_COLUMN_SET = set(COLUMNS)
_HEADER_PATTERN = re.compile(r"^(" + "|".join(re.escape(name) for name in COLUMNS) + r")\s*[：:]\s*(.*)$")
# Prompt placeholders copied verbatim count as «not written».
_CONCLUSION_PLACEHOLDER = "过/不过"
_COMPLETION_PLACEHOLDER = "成/部分/没成"
_CRITICAL_MARKERS = ("[严重]", "［严重］")
# spec §5.4 R13: handback at most 4000 characters.
HANDBACK_LIMIT = 4000
HANDBACK_MARKER = "…（交回超4000字，后面省略）"


def _indent(line: str) -> int:
    count = 0
    for char in line:
        if char == " ":
            count += 1
        elif char == "\t":
            count += 4
        else:
            break
    return count


def read_columns(text: str) -> dict[str, str]:
    """Split a reviewer reply into columns (last occurrence of a column wins).

    A column's content is indented deeper than its header line; quoted 「出处：」/
    「结论：」 lines inside 发现 stay content and never open a new column.
    """
    occurrences: dict[str, list[str]] = {}
    current: str | None = None
    current_indent = 0
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        indent = _indent(raw)
        stripped = raw.strip()
        header = _HEADER_PATTERN.match(stripped)
        if header and indent <= current_indent and header.group(1) in _COLUMN_SET:
            current = header.group(1)
            current_indent = indent
            occurrences[current] = []
            inline = header.group(2).strip()
            if inline:
                occurrences[current].append(inline)
            continue
        if current is not None and indent > current_indent:
            occurrences[current].append(stripped)
            continue
        # Unindented non-header text ends the current column.
        current = None
        current_indent = 0
    return {name: "\n".join(lines) for name, lines in occurrences.items()}


def _clean_conclusion(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or _CONCLUSION_PLACEHOLDER in cleaned:
        return None
    return cleaned


def _clean_completion(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or _COMPLETION_PLACEHOLDER in cleaned:
        return None
    if "没成" in cleaned:
        return "not_done"
    if "部分" in cleaned:
        return "partial"
    if "成" in cleaned:
        return "done"
    return None


def review_columns(text: str) -> dict[str, Any]:
    columns = read_columns(text)
    findings_raw = columns.get("发现", "")
    findings = [line.strip() for line in findings_raw.splitlines() if line.strip()]
    return {
        "conclusion": _clean_conclusion(columns.get("结论")),
        "findings": findings,
        "completion": _clean_completion(columns.get("做完没有")),
        "checked_up_to": columns.get("核到哪") or None,
        "uncertain": columns.get("没把握的地方") or None,
        "experience": columns.get("经验") or None,
        "project_log": columns.get("要记进项目日志的") or None,
    }


def mentions_word(text: str, word: str) -> bool:
    """spec §5.4 0x24df93dc: an English word must not be immediately followed by a letter.

    「failure」 does not count as 「fail」, 「okapi」 does not count as 「ok」;
    Chinese words match as plain substrings. Matching is case-insensitive.
    """
    if not word:
        return False
    if word.isascii():
        return re.search(re.escape(word) + r"(?![A-Za-z])", text or "", re.IGNORECASE) is not None
    return word in (text or "")


def parse_verdict(text: str) -> dict[str, Any]:
    """spec §5.4 R12: [严重] fails; no conclusion never passes; findings without conclusion fail."""
    columns = review_columns(text)
    findings = columns["findings"]
    critical = any(marker in line for line in findings for marker in _CRITICAL_MARKERS)
    conclusion = columns["conclusion"]
    passed = False
    reason = ""
    if critical:
        reason = "发现里有[严重]，算不过。"
    elif conclusion is None:
        reason = "没写结论永远不算过。" if not findings else "没写结论但有发现，也算不过。"
    else:
        negative = any(marker in conclusion for marker in ("不过", "不通过", "未通过", "没通过"))
        if negative:
            reason = "结论写了不过。"
        elif "过" in conclusion or "通过" in conclusion:
            passed = True
            reason = "结论写了过，且没有[严重]。"
        else:
            reason = "结论看不出过/不过，按没写结论处理，不算过。"
    return {
        "passed": passed,
        "conclusion": conclusion,
        "critical": critical,
        "findings": findings,
        "completion": columns["completion"],
        "reason": reason,
        "columns": columns,
    }


def truncate_handback(text: str, limit: int = HANDBACK_LIMIT) -> str:
    """spec §5.4 R13: the handback itself is at most 4000 characters."""
    if len(text) <= limit:
        return text
    return text[: limit - len(HANDBACK_MARKER)] + HANDBACK_MARKER