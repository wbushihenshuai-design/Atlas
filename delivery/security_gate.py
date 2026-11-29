#!/usr/bin/env python3
"""Read-only tracked-file secret scan and gitignore coverage gate.

No matched secret value is printed or included in evidence. --output is restricted
to this project's delivery/evidence directory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from atlasctl import atomic_json

REPO = Path(__file__).resolve().parents[1]
EVIDENCE_DIR = REPO / "delivery" / "evidence"
SENSITIVE_SUFFIXES = (
    ".pem", ".key", ".p12", ".pfx", ".db", ".db-wal", ".db-shm",
    ".sqlite", ".sqlite3", ".log", ".pid",
)
CONTENT_RULES = {
    "private-key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "aws-access-key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "github-token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    "slack-token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    "api-token": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
}
REQUIRED_IGNORES = (
    "config.json",
    ".env.production",
    "data/atlas.db",
    "data/atlas.db-wal",
    "workspace/user-document.txt",
)


def filename_finding(relative: str) -> dict | None:
    path = Path(relative)
    name = path.name.lower()
    parts = {part.lower() for part in path.parts}
    reason = None
    if name == "config.json":
        reason = "runtime-config"
    elif name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        reason = "environment-file"
    elif "credentials" in name or "secret" in name:
        reason = "sensitive-filename"
    elif name.endswith(SENSITIVE_SUFFIXES):
        reason = "sensitive-suffix"
    elif "data" in parts or "workspace" in parts or "backups" in parts:
        reason = "runtime-data-path"
    if not reason:
        return None
    return {"path": relative, "rule": reason, "line": None, "match_sha256": None}


def scan_content(relative: str, content: bytes) -> list[dict]:
    if b"\x00" in content[:4096]:
        return []
    text = content.decode("utf-8", errors="ignore")
    findings = []
    for rule, pattern in CONTENT_RULES.items():
        for match in pattern.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            findings.append({
                "path": relative,
                "rule": rule,
                "line": line,
                "match_sha256": hashlib.sha256(match.group(0).encode("utf-8")).hexdigest(),
            })
    return findings


def scan_paths(root: Path, relative_paths: list[str]) -> tuple[list[dict], dict]:
    root = root.resolve()
    findings: list[dict] = []
    scanned = 0
    skipped_large = []
    for relative in sorted(set(relative_paths)):
        normalized = relative.replace("\\", "/").lstrip("/")
        if not normalized or normalized.startswith("../") or "/../" in normalized:
            findings.append({"path": relative, "rule": "unsafe-scan-path", "line": None, "match_sha256": None})
            continue
        path = (root / normalized).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        finding = filename_finding(normalized)
        if finding:
            findings.append(finding)
        if path.stat().st_size > 2 * 1024 * 1024:
            skipped_large.append(normalized)
            continue
        findings.extend(scan_content(normalized, path.read_bytes()))
        scanned += 1
    return findings, {"scanned_files": scanned, "skipped_large_files": skipped_large}


def _git(repo: Path, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _nul_paths(output: str) -> list[str]:
    return [item for item in output.split("\x00") if item]


def scan_repository(repo: Path) -> dict:
    tracked_result = _git(repo, "ls-files", "-z")
    if tracked_result.returncode:
        raise RuntimeError(f"git ls-files failed: {tracked_result.stderr.strip()}")
    tracked = _nul_paths(tracked_result.stdout)
    candidate_result = _git(
        repo,
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
        "--",
        "delivery",
        "tests/modules/delivery",
    )
    if candidate_result.returncode:
        raise RuntimeError(f"git candidate scan failed: {candidate_result.stderr.strip()}")
    candidates = _nul_paths(candidate_result.stdout)
    tracked_findings, tracked_stats = scan_paths(repo, tracked)
    candidate_findings, candidate_stats = scan_paths(repo, candidates)
    ignore_results = {}
    for relative in REQUIRED_IGNORES:
        result = _git(repo, "check-ignore", "-q", "--", relative)
        if result.returncode not in {0, 1}:
            raise RuntimeError(f"git check-ignore failed for {relative}: {result.stderr.strip()}")
        ignore_results[relative] = result.returncode == 0
    ok = not tracked_findings and not candidate_findings and all(ignore_results.values())
    return {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ok": ok,
        "scope": {
            "repository": "current checkout, read-only",
            "tracked_files": len(tracked),
            "delivery_candidate_files": len(candidates),
            "matched_values_redacted": True,
            "network_used": False,
        },
        "tracked": {"findings": tracked_findings, **tracked_stats},
        "delivery_candidates": {"findings": candidate_findings, **candidate_stats},
        "gitignore": {"required": ignore_results, "ok": all(ignore_results.values())},
        "limitations": [
            "High-confidence signatures and sensitive paths only; this is not an entropy scanner.",
            "Files over 2 MiB are listed as skipped and require a separate scanner.",
            "POSIX config mode 0600 is tested by delivery lifecycle tests, not by git metadata.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=REPO)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = scan_repository(args.repo.resolve())
    if args.output:
        output = args.output.resolve()
        if output.parent != EVIDENCE_DIR.resolve():
            parser.error(f"--output must be directly inside {EVIDENCE_DIR}")
        atomic_json(output, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
