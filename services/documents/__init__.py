"""WS2b document generation, validation and preview authorization."""

from .errors import (
    DocumentError,
    DocumentSecurityError,
    DocumentValidationError,
    MissingDependencyError,
    PreviewAuthorizationError,
)
from .host_storage import ArtifactServiceStorage
from .libreoffice import LibreOfficeAdapter
from .models import ArtifactRef, GeneratedArtifact
from .preview import PreviewAuthorizer
from .security import DOCX_MIME, PDF_MIME, PPTX_MIME, XLSX_MIME, SecurityLimits, sniff_media_type
from .service import DocumentService
from .storage import ArtifactStorage, normalize_workspace_path
from .validators import validate_document

__all__ = [
    "ArtifactRef",
    "ArtifactServiceStorage",
    "ArtifactStorage",
    "DOCX_MIME",
    "DocumentError",
    "DocumentSecurityError",
    "DocumentService",
    "DocumentValidationError",
    "GeneratedArtifact",
    "LibreOfficeAdapter",
    "MissingDependencyError",
    "PDF_MIME",
    "PPTX_MIME",
    "PreviewAuthorizationError",
    "PreviewAuthorizer",
    "SecurityLimits",
    "XLSX_MIME",
    "normalize_workspace_path",
    "sniff_media_type",
    "validate_document",
]
