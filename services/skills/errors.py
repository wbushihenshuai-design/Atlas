"""Structured skill lifecycle failures; no host paths are required in messages."""
from __future__ import annotations


class SkillError(Exception):
    """Base error with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": self.message, "retryable": False}


class ManifestError(SkillError):
    def __init__(self, message: str):
        super().__init__("INVALID_MANIFEST", message)


class SkillConflictError(SkillError):
    def __init__(self, message: str):
        super().__init__("CONFLICT", message)


class SkillSecurityError(SkillError):
    def __init__(self, message: str):
        super().__init__("FORBIDDEN", message)


class ApprovalRequiredError(SkillError):
    def __init__(self, message: str = "permission expansion requires user approval"):
        super().__init__("APPROVAL_INVALID", message)
