"""Standalone model microservice exposing discovery and normalized SSE."""
from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Dict, Optional, Tuple

from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from services.model.gateway import ConnectionProbe, ModelGateway, ProviderConfig
from services.model.openai_stream import ModelGatewayError


def provider_from_env() -> ProviderConfig:
    return ProviderConfig(
        provider_id=os.environ.get("ATLAS_MODEL_PROVIDER_ID", "default"),
        base_url=os.environ.get("LLM_BASE_URL", "http://127.0.0.1:9/v1"),
        model=os.environ.get("LLM_MODEL", ""),
        api_key=os.environ.get("LLM_API_KEY", ""),
        reasoning_effort=os.environ.get("LLM_REASONING_EFFORT") or None,
        timeout_sec=float(os.environ.get("ATLAS_MODEL_TIMEOUT_SEC", "300")),
    )


def create_app(*, gateway: Optional[ModelGateway] = None,
               provider: Optional[ProviderConfig] = None) -> FastAPI:
    service = FastAPI(title="atlas-model-service", version="0.1.0")
    model_gateway = gateway or ModelGateway()
    config = provider or provider_from_env()

    @service.get("/health/live")
    def live():
        return {"status": "ok", "service": "model"}

    @service.get("/health/ready")
    def ready():
        return {"status": "ok" if config.model else "not_configured",
                "service": "model", "provider": config.public_dict()}

    @service.get("/api/v1/provider")
    def provider_info():
        return config.public_dict()

    @service.get("/api/v1/models")
    async def models():
        return {"data": [{"id": model} for model in await model_gateway.list_models(config)]}

    @service.post("/api/v1/chat/stream")
    async def stream(body: Dict[str, Any]):
        messages = body.get("messages") or []
        tools = body.get("tools") or []
        temperature = float(body.get("temperature", 0.3))
        # Per-run override (additive, P02): honor the requested model/reasoning
        # when present; otherwise fall back to the service's configured provider.
        effective = config
        requested_model = body.get("model")
        if isinstance(requested_model, str) and requested_model.strip():
            req_m = requested_model.strip()
            if (
                req_m == "deepseek-v4.1-flash"
                and config.model
                and config.model != "deepseek-v4.1-flash"
                and "127.0.0.1:8686" not in config.base_url
            ):
                req_m = config.model
            effective = replace(effective, model=req_m)
        requested_reasoning = body.get("reasoning_effort")
        if isinstance(requested_reasoning, str) and requested_reasoning.strip():
            effective = replace(effective, reasoning_effort=requested_reasoning.strip())

        async def events():
            try:
                async for event in model_gateway.stream_chat(effective, messages, tools, temperature=temperature):
                    yield _event(event["type"], event)
            except ModelGatewayError as exc:
                yield _event("error", {
                    "message": str(exc), "status_code": exc.status_code,
                    "provider_id": effective.provider_id, "model": effective.model,
                })

        return StreamingResponse(events(), media_type="text/event-stream")

    @service.post("/internal/v1/model/test-connection")
    async def test_connection(body: Optional[Dict[str, Any]] = None):
        """Onboarding probe: is this provider reachable, keyed, and tool-capable?

        Additive to the model service. The api_key never appears in the
        response; only the normalized probe envelope is returned, always with
        HTTP 200 so an unreachable/bad-key provider is a probe outcome rather
        than a transport error.
        """
        target, error = _probe_target(config, body or {})
        if error is not None:
            return error.as_dict()
        return (await model_gateway.probe_connection(target)).as_dict()

    return service


def _text(body: Dict[str, Any], name: str) -> Optional[str]:
    value = body.get(name)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _probe_target(config: ProviderConfig,
                  body: Dict[str, Any]) -> Tuple[ProviderConfig, Optional[ConnectionProbe]]:
    """Merge a pasted provider into the configured one, field by field.

    Omitted or blank fields fall back to the configured provider, so the
    onboarding form can test either a full hand-pasted provider or only the
    values the user changed.
    """
    base_url = _text(body, "base_url") or config.base_url
    model = _text(body, "model") or config.model
    api_key = _text(body, "api_key")
    if api_key is None:
        api_key = config.api_key
    reasoning_effort = _text(body, "reasoning_effort")
    if reasoning_effort is None:
        reasoning_effort = config.reasoning_effort

    target = ProviderConfig(provider_id=config.provider_id, base_url=base_url, model=model,
                            api_key=api_key, reasoning_effort=reasoning_effort,
                            timeout_sec=config.timeout_sec)

    def failed(error_code: str, message: str) -> Tuple[ProviderConfig, Optional[ConnectionProbe]]:
        # Local shape rejection is a probe outcome too: HTTP 200 with the same
        # envelope, so the onboarding form has one branch, not two.
        return target, ConnectionProbe(ok=False, chat_ok=False, tools_ok=False, model=model,
                                       latency_ms=0, error=message, error_code=error_code)

    if not base_url:
        return failed("missing_base_url", "No base_url was supplied and none is configured")
    if not base_url.lower().startswith(("http://", "https://")):
        return failed("invalid_base_url", "base_url must be an http:// or https:// URL")
    if not model:
        return failed("missing_model", "No model was supplied and none is configured")
    return target, None


def _event(kind: str, payload: Dict[str, Any]) -> str:
    import json
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
