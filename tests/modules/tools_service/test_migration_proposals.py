"""MigrationSpec proposals must validate against the frozen contract schema."""
from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_tools_migration_proposal_validates(validate_schema):
    proposal = json.loads((REPO_ROOT / "services" / "tools" / "migration-proposal.json").read_text(encoding="utf-8"))
    validate_schema(proposal, "migration-spec")
    assert proposal["service"] == proposal["schema_name"] == "tools"
    assert proposal["to_version"] == proposal["from_version"] + 1
    assert proposal["phase"] == "expand"
    assert proposal["destructive"] is False and proposal["requires_downtime"] is False


def test_artifacts_migration_proposal_validates(validate_schema):
    proposal = json.loads((REPO_ROOT / "services" / "artifacts" / "migration-proposal.json").read_text(encoding="utf-8"))
    validate_schema(proposal, "migration-spec")
    assert proposal["service"] == proposal["schema_name"] == "artifacts"
    assert proposal["to_version"] == proposal["from_version"] + 1
    assert proposal["phase"] == "expand"
    assert proposal["destructive"] is False and proposal["requires_downtime"] is False
