"""Main-agent-facing orchestration for generation, validation and previews."""

from __future__ import annotations

from io import BytesIO
from typing import Any, Callable, Mapping

from .errors import DocumentError, DocumentValidationError
from .generators import generate_docx, generate_pdf, generate_pptx, generate_xlsx
from .libreoffice import LibreOfficeAdapter
from .models import ArtifactRef, GeneratedArtifact, validate_workspace_run, verify_artifact_bytes
from .preview import PreviewAuthorizer, preview_descriptor
from .security import (
    DOCX_MIME,
    PDF_MIME,
    PPTX_MIME,
    XLSX_MIME,
    SecurityLimits,
    sniff_media_type,
)
from .storage import ArtifactStorage, normalize_workspace_path
from .validators import validate_document


class DocumentService:
    """A deep module whose only persistence dependency is ``ArtifactStorage``."""

    def __init__(
        self,
        storage: ArtifactStorage,
        *,
        preview_secret: bytes | None = None,
        preview_authorizer: PreviewAuthorizer | None = None,
        preview_ttl_seconds: int = 300,
        libreoffice: LibreOfficeAdapter | None = None,
        limits: SecurityLimits | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if preview_secret is not None and preview_authorizer is not None:
            raise ValueError("Configure preview_secret or preview_authorizer, not both")
        self.storage = storage
        self.limits = limits or SecurityLimits()
        self.libreoffice = libreoffice or LibreOfficeAdapter(limits=self.limits)
        self.previews = preview_authorizer
        if preview_secret is not None:
            kwargs = {"clock": clock} if clock is not None else {}
            self.previews = PreviewAuthorizer(
                preview_secret, ttl_seconds=preview_ttl_seconds, **kwargs
            )

    def _store(
        self,
        data: bytes,
        media_type: str,
        *,
        workspace_id: str,
        run_id: str,
        path: str,
        validation: Mapping[str, Any] | None = None,
    ) -> GeneratedArtifact:
        validate_workspace_run(workspace_id, run_id)
        path = normalize_workspace_path(path)
        report = dict(validation or validate_document(data, media_type, self.limits))
        stored = self.storage.put_bytes(
            workspace_id=workspace_id,
            path=path,
            data=data,
            media_type=media_type,
            created_by_run_id=run_id,
            expected_revision=None,
        )
        artifact = ArtifactRef.from_value(stored)
        if (
            artifact.workspace_id != workspace_id
            or artifact.created_by_run_id != run_id
            or artifact.media_type != media_type
        ):
            raise DocumentValidationError("Storage returned mismatched artifact metadata", code="ARTIFACT_REF_INVALID")
        verify_artifact_bytes(artifact, data)
        return GeneratedArtifact(path, artifact, report, preview_descriptor(artifact, report))

    @staticmethod
    def _render(renderer: Callable[[], bytes]) -> bytes:
        """Run a generator, mapping a wrong-shaped payload to a 4xx, never a 500.

        The document payload is caller-supplied JSON (a model or the UI), so a
        ``chart.series`` of numbers instead of ``{"values": [...]}`` must be a
        validation error. Before this guard such a shape escaped as AttributeError
        and the HTTP face answered 500 with a stack trace (seen on VM202 for pptx).
        """
        try:
            return renderer()
        except DocumentError:
            raise
        except (AttributeError, TypeError, KeyError, IndexError, ValueError) as exc:
            raise DocumentValidationError(
                f"document payload does not match the expected shape: {type(exc).__name__}",
                code="INVALID_DATA",
            ) from exc

    def generate_docx(
        self,
        brief: Mapping[str, Any],
        data: Mapping[str, Any],
        *,
        workspace_id: str,
        run_id: str,
        path: str = "documents/brief.docx",
    ) -> GeneratedArtifact:
        return self._store(
            self._render(lambda: generate_docx(brief, data)), DOCX_MIME,
            workspace_id=workspace_id, run_id=run_id, path=path,
        )

    def generate_pptx(
        self,
        brief: Mapping[str, Any],
        data: Mapping[str, Any],
        *,
        workspace_id: str,
        run_id: str,
        path: str = "documents/brief.pptx",
    ) -> GeneratedArtifact:
        return self._store(
            self._render(lambda: generate_pptx(brief, data)), PPTX_MIME,
            workspace_id=workspace_id, run_id=run_id, path=path,
        )

    def generate_xlsx(
        self,
        data: Mapping[str, Any],
        *,
        workspace_id: str,
        run_id: str,
        path: str = "documents/brief.xlsx",
    ) -> GeneratedArtifact:
        return self._store(
            self._render(lambda: generate_xlsx(data)), XLSX_MIME,
            workspace_id=workspace_id, run_id=run_id, path=path,
        )

    def generate_pdf(
        self,
        brief: Mapping[str, Any],
        data: Mapping[str, Any],
        *,
        workspace_id: str,
        run_id: str,
        path: str = "documents/brief.pdf",
    ) -> GeneratedArtifact:
        return self._store(
            self._render(lambda: generate_pdf(brief, data)), PDF_MIME,
            workspace_id=workspace_id, run_id=run_id, path=path,
        )

    def generate_bundle(
        self,
        brief: Mapping[str, Any],
        data: Mapping[str, Any],
        *,
        workspace_id: str,
        run_id: str,
        output_prefix: str = "documents/brief",
    ) -> dict[str, GeneratedArtifact]:
        """Generate all four formats. Earlier artifacts remain committed if a later one fails."""

        return {
            "docx": self.generate_docx(
                brief, data, workspace_id=workspace_id, run_id=run_id, path=f"{output_prefix}.docx"
            ),
            "pptx": self.generate_pptx(
                brief, data, workspace_id=workspace_id, run_id=run_id, path=f"{output_prefix}.pptx"
            ),
            "xlsx": self.generate_xlsx(
                data, workspace_id=workspace_id, run_id=run_id, path=f"{output_prefix}.xlsx"
            ),
            "pdf": self.generate_pdf(
                brief, data, workspace_id=workspace_id, run_id=run_id, path=f"{output_prefix}.pdf"
            ),
        }

    def _read(self, artifact_value: ArtifactRef | Mapping[str, Any]) -> tuple[ArtifactRef, bytes]:
        artifact = ArtifactRef.from_value(artifact_value)
        data = self.storage.get_bytes(artifact)
        if not isinstance(data, bytes):
            raise DocumentValidationError("ArtifactStorage.get_bytes must return bytes", code="ARTIFACT_CONTENT_INVALID")
        verify_artifact_bytes(artifact, data)
        actual_media = sniff_media_type(data, self.limits)
        if actual_media != artifact.media_type:
            raise DocumentValidationError("Artifact MIME does not match its bytes", code="DOCUMENT_TYPE_MISMATCH")
        return artifact, data

    def validate_artifact(self, artifact: ArtifactRef | Mapping[str, Any]) -> dict[str, Any]:
        artifact, data = self._read(artifact)
        return validate_document(data, artifact.media_type, self.limits)

    def describe_artifact(self, artifact: ArtifactRef | Mapping[str, Any]) -> dict[str, Any]:
        artifact, data = self._read(artifact)
        return preview_descriptor(artifact, validate_document(data, artifact.media_type, self.limits))

    def generate_pdf_from_office(
        self,
        source_artifact: ArtifactRef | Mapping[str, Any],
        *,
        run_id: str,
        path: str,
    ) -> GeneratedArtifact:
        source, data = self._read(source_artifact)
        if source.media_type not in {DOCX_MIME, PPTX_MIME}:
            raise DocumentValidationError("PDF source must be DOCX or PPTX", code="PDF_SOURCE_UNSUPPORTED")
        pdf = self.libreoffice.convert_to_pdf(data, source.media_type)
        report = validate_document(pdf, PDF_MIME, self.limits)
        report["source_artifact_id"] = source.artifact_id
        report["source_revision"] = source.revision
        return self._store(
            pdf,
            PDF_MIME,
            workspace_id=source.workspace_id,
            run_id=run_id,
            path=path,
            validation=report,
        )

    def recalculate_xlsx(
        self,
        source_artifact: ArtifactRef | Mapping[str, Any],
        *,
        run_id: str,
        path: str,
    ) -> GeneratedArtifact:
        source, data = self._read(source_artifact)
        if source.media_type != XLSX_MIME:
            raise DocumentValidationError("Recalculation source must be XLSX", code="RECALC_SOURCE_UNSUPPORTED")
        validate_document(data, XLSX_MIME, self.limits)
        recalculated = self.libreoffice.recalculate_xlsx(data)
        report = validate_document(recalculated, XLSX_MIME, self.limits)
        cached = self._cached_formula_values(recalculated, report["formulas"])
        missing = [item["cell"] for item in cached if item["value"] is None]
        if missing:
            raise DocumentValidationError(
                f"LibreOffice left formula caches empty: {missing[:10]}", code="XLSX_RECALCULATION_INCOMPLETE"
            )
        report["formula_results"] = "recalculated"
        report["cached_formula_values"] = cached
        report["source_artifact_id"] = source.artifact_id
        report["source_revision"] = source.revision
        return self._store(
            recalculated,
            XLSX_MIME,
            workspace_id=source.workspace_id,
            run_id=run_id,
            path=path,
            validation=report,
        )

    @staticmethod
    def _cached_formula_values(data: bytes, formulas: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise DocumentError("openpyxl is required to inspect formula caches", code="DOCUMENT_DEPENDENCY_MISSING") from exc
        workbook = load_workbook(BytesIO(data), read_only=False, data_only=True, keep_links=False)
        return [
            {"sheet": item["sheet"], "cell": item["cell"], "value": workbook[item["sheet"]][item["cell"]].value}
            for item in formulas
        ]

    def issue_preview_grant(
        self, artifact: ArtifactRef | Mapping[str, Any], *, principal_id: str
    ) -> dict[str, Any]:
        if self.previews is None:
            raise DocumentError("Preview signing is not configured", code="PREVIEW_SIGNING_NOT_CONFIGURED")
        ref = ArtifactRef.from_value(artifact)
        # G0 #5: never trust the caller-declared MIME. Gate on the allowlist first,
        # then sniff the actual immutable bytes before signing a preview grant.
        from .preview import _assert_previewable
        _assert_previewable(ref)
        data = self.storage.get_bytes(ref)
        verify_artifact_bytes(ref, data)
        try:
            actual_media = sniff_media_type(data, self.limits)
        except DocumentError:
            raise DocumentValidationError(
                "Artifact bytes are not a previewable Office/PDF document", code="DOCUMENT_TYPE_MISMATCH") from None
        if actual_media != ref.media_type:
            raise DocumentValidationError("Artifact MIME does not match its bytes", code="DOCUMENT_TYPE_MISMATCH")
        return self.previews.issue(ref, principal_id=principal_id)

    def authorize_preview(
        self,
        token: str,
        artifact: ArtifactRef | Mapping[str, Any],
        *,
        principal_id: str,
    ) -> dict[str, Any]:
        """Authorize metadata only; the host must re-check current workspace ACL before reading bytes."""

        if self.previews is None:
            raise DocumentError("Preview signing is not configured", code="PREVIEW_SIGNING_NOT_CONFIGURED")
        return self.previews.authorize(token, artifact, principal_id=principal_id)

    def libreoffice_status(self) -> dict[str, Any]:
        return self.libreoffice.status()
