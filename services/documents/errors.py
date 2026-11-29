"""Domain errors with stable machine-readable codes."""


class DocumentError(Exception):
    """Base error suitable for a tool-result error projection."""

    code = "DOCUMENT_ERROR"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


class DocumentSecurityError(DocumentError):
    code = "DOCUMENT_SECURITY_REJECTED"


class DocumentValidationError(DocumentError):
    code = "DOCUMENT_VALIDATION_FAILED"


class MissingDependencyError(DocumentError):
    code = "DOCUMENT_DEPENDENCY_MISSING"


class PreviewAuthorizationError(DocumentError):
    code = "PREVIEW_AUTHORIZATION_FAILED"
