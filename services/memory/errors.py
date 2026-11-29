"""Structured failures; search errors never trigger unrelated-memory fallback."""
from __future__ import annotations

from typing import Any


class MemoryError(Exception):
    def __init__(
        self, code: str, message: str, *, status_code: int = 400,
        retryable: bool = False, details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.details = details or {}


class ValidationFailed(MemoryError):
    def __init__(self, message: str):
        super().__init__("VALIDATION_FAILED", message, status_code=400)


class Forbidden(MemoryError):
    def __init__(self, message: str = "memory access is forbidden"):
        super().__init__("FORBIDDEN", message, status_code=403)


class MemoryNotFound(MemoryError):
    def __init__(self, message: str = "memory not found"):
        super().__init__("NOT_FOUND", message, status_code=404)


class RevisionConflict(MemoryError):
    def __init__(self, message: str = "memory revision does not match If-Match"):
        super().__init__("REVISION_CONFLICT", message, status_code=409)


class IdempotencyConflict(MemoryError):
    def __init__(self) -> None:
        super().__init__(
            "IDEMPOTENCY_CONFLICT", "Idempotency-Key was already used with a different request",
            status_code=409,
        )


class ProfileConflict(MemoryError):
    def __init__(self, message: str):
        super().__init__("EMBEDDING_PROFILE_CONFLICT", message, status_code=409)


class EmbeddingUnavailable(MemoryError):
    def __init__(self, message: str):
        super().__init__("EMBEDDING_UNAVAILABLE", message, status_code=503, retryable=True)


class StorageFailure(MemoryError):
    def __init__(self, message: str = "memory storage operation failed"):
        super().__init__("STORAGE_FAILURE", message, status_code=500, retryable=True)
