"""Dependency seams matching the existing ModelGateway streaming interface."""
from __future__ import annotations

from typing import Any, AsyncIterator, Iterable, Protocol

from services.employees.models import ChildSpec, RootSpec
from services.model.gateway import ProviderConfig


class ModelGateway(Protocol):
    def stream_with_failover(
        self,
        configs: Iterable[ProviderConfig],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
    ) -> AsyncIterator[dict[str, Any]]: ...


class ModelProvider(Protocol):
    def configs(self, model_ref: str) -> list[ProviderConfig]: ...


class StaticModelProvider:
    """Maps non-secret employee model references to caller-owned provider configs."""

    def __init__(self, models: dict[str, list[ProviderConfig]]):
        self._models = {name: list(configs) for name, configs in models.items()}

    def configs(self, model_ref: str) -> list[ProviderConfig]:
        configs = self._models.get(model_ref, [])
        if not configs:
            raise ValueError(f"unknown model_ref: {model_ref}")
        return list(configs)


class ToolExecutor(Protocol):
    async def __call__(self, name: str, args: dict[str, Any], *, run_id: str) -> str: ...


class RunOrchestrator(Protocol):
    """Main-agent wiring surface; implementations own no unmanaged background work."""

    def create_root(self, spec: RootSpec) -> dict[str, Any]: ...
    def create_child(self, parent_run_id: str, spec: ChildSpec) -> dict[str, Any]: ...
    async def start(self, root_run_id: str) -> list[str]: ...
    async def wait(self, root_run_id: str, *, timeout: float | None = None) -> dict[str, Any]: ...
    async def cancel(self, run_id: str, reason: str = "requested") -> list[str]: ...
    async def review(self, run_id: str, approved: bool, reviewer: str, note: str = "") -> dict[str, Any]: ...
    async def recover(self) -> list[str]: ...
    async def aclose(self) -> None: ...
