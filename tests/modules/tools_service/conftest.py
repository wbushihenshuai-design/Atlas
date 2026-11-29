"""Shared fixtures for the tools/artifacts contract regression suite.

Everything here is synthetic: temporary storage roots, contract-shaped identifiers
and fake downstream owners. No real user files, credentials or network endpoints.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from services.artifacts.service import ArtifactService
from services.tools.legacy import LegacyAdapter
from services.tools.models import ToolCall
from services.tools.registry import ToolRegistry
from services.tools.sandbox import ProcessSandbox
from services.tools.service import ToolService

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA_DIR = REPO_ROOT / "contracts" / "schemas"
FAKES_DIR = REPO_ROOT / "contracts" / "fakes"

WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
OTHER_WORKSPACE_ID = "ws_019b0000-0000-7000-8000-0000000000ff"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"
USER_ID = "usr_019b0000-0000-7000-8000-000000000005"
SERVICE_ID = "svc_019b0000-0000-7000-8000-000000000007"

FULL_SCOPES = ["tools:execute", "artifacts:read", "artifacts:write",
               "memory:read", "memory:write", "web:read"]


def user_principal(scopes: list[str] | None = None) -> dict[str, Any]:
    return {"principal_id": USER_ID, "kind": "user", "scopes": list(scopes if scopes is not None else FULL_SCOPES)}


def service_principal(scopes: list[str] | None = None) -> dict[str, Any]:
    return {"principal_id": SERVICE_ID, "kind": "service", "scopes": list(scopes if scopes is not None else FULL_SCOPES)}


def make_call(name: str, arguments: dict[str, Any], *, principal: dict[str, Any] | None = None,
              workspace_id: str = WORKSPACE_ID, run_id: str = RUN_ID, timeout_ms: int = 20000,
              idempotency_key: str | None = None, attempt: int = 1,
              approval_ref: dict[str, Any] | None = None) -> ToolCall:
    return ToolCall.create(name=name, arguments=arguments, workspace_id=workspace_id, run_id=run_id,
                           principal=principal or user_principal(), timeout_ms=timeout_ms,
                           idempotency_key=idempotency_key, attempt=attempt, approval_ref=approval_ref)


@pytest.fixture(scope="session")
def schema_registry() -> Registry:
    resources = []
    for path in sorted(SCHEMA_DIR.glob("*.schema.json")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        resources.append((schema["$id"], Resource.from_contents(schema)))
    return Registry().with_resources(resources)


@pytest.fixture(scope="session")
def validate_schema(schema_registry: Registry):
    def _validate(instance: Any, schema_name: str) -> None:
        schema = json.loads((SCHEMA_DIR / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema, registry=schema_registry,
                                         format_checker=Draft202012Validator.FORMAT_CHECKER)
        errors = sorted(validator.iter_errors(instance), key=lambda error: list(error.absolute_path))
        assert not errors, "; ".join(
            f"{list(error.absolute_path)}: {error.message}" for error in errors[:5])
    return _validate


@pytest.fixture(scope="session")
def fake_payload():
    def _load(name: str) -> Any:
        return json.loads((FAKES_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return _load


@pytest.fixture
def artifacts(tmp_path: Path) -> ArtifactService:
    return ArtifactService(tmp_path / "artifact-store")


@pytest.fixture
def sandbox() -> ProcessSandbox:
    return ProcessSandbox()


@pytest.fixture
def adapter(artifacts: ArtifactService, sandbox: ProcessSandbox) -> LegacyAdapter:
    return LegacyAdapter(artifacts, sandbox)


@pytest.fixture
def service(adapter: LegacyAdapter) -> ToolService:
    return ToolService(adapter, ToolRegistry())


async def approve_pending(service: ToolService, result, *, approved_by: str = USER_ID) -> dict[str, Any]:
    """Drive the contract approval lifecycle from an approval_required result."""
    assert result.status == "approval_required", result.to_dict()
    approval_id = result.error["details"]["approval_id"]
    return await service.approve(approval_id, approved_by=approved_by)


@pytest.fixture
def new_workspace() -> str:
    return f"ws_{uuid.uuid4()}"
