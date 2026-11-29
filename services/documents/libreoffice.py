"""Optional LibreOffice headless rendering and formula-recalculation adapter."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from .errors import DocumentError, DocumentValidationError, MissingDependencyError
from .security import DOCX_MIME, PPTX_MIME, XLSX_MIME, SecurityLimits, inspect_ooxml

Runner = Callable[..., Any]


class LibreOfficeAdapter:
    """Run soffice without shell and confine all scratch files to a temp directory.

    The adapter never installs LibreOffice. Output persistence is deliberately not
    implemented here; callers receive bytes and must use ``ArtifactStorage``.
    """

    def __init__(
        self,
        executable: str | None = None,
        *,
        timeout_seconds: int = 120,
        limits: SecurityLimits | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.executable = executable or shutil.which("soffice") or shutil.which("libreoffice")
        self.timeout_seconds = timeout_seconds
        self.limits = limits or SecurityLimits()
        self._runner = runner

    @property
    def available(self) -> bool:
        if not self.executable:
            return False
        if self._runner is not None:
            return True
        return bool(shutil.which(self.executable) or Path(self.executable).is_file())

    def status(self) -> dict[str, Any]:
        available = self.available
        return {
            "available": available,
            "executable": self.executable if available else None,
            "capabilities": {"office_to_pdf": available, "xlsx_recalculate": available},
            "missing_dependency": None if available else "LibreOffice (soffice/libreoffice executable)",
            "debian_install_command": None
            if available
            else "sudo apt-get install libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress",
            "note": "Installation is left to the operator; this module never installs system packages.",
        }

    def _require_available(self) -> str:
        if not self.available or not self.executable:
            raise MissingDependencyError(
                "LibreOffice is unavailable. Install soffice on VM202 with: "
                "sudo apt-get install libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress",
                code="LIBREOFFICE_MISSING",
            )
        return self.executable

    def convert_to_pdf(self, data: bytes, source_media_type: str) -> bytes:
        suffixes = {DOCX_MIME: ".docx", PPTX_MIME: ".pptx"}
        if source_media_type not in suffixes:
            raise DocumentValidationError("Only DOCX/PPTX can be rendered to PDF", code="PDF_SOURCE_UNSUPPORTED")
        if inspect_ooxml(data, self.limits) != source_media_type:
            raise DocumentValidationError("Office source does not match its MIME", code="DOCUMENT_TYPE_MISMATCH")
        result = self._convert(data, suffixes[source_media_type], 'pdf:writer_pdf_Export' if source_media_type == DOCX_MIME else 'pdf:impress_pdf_Export')
        if not result.startswith(b"%PDF-"):
            raise DocumentValidationError("LibreOffice did not produce a PDF", code="LIBREOFFICE_OUTPUT_INVALID")
        return result

    def recalculate_xlsx(self, data: bytes) -> bytes:
        if inspect_ooxml(data, self.limits) != XLSX_MIME:
            raise DocumentValidationError("Expected XLSX for recalculation", code="DOCUMENT_TYPE_MISMATCH")
        result = self._convert(data, ".xlsx", 'xlsx:Calc MS Excel 2007 XML')
        if inspect_ooxml(result, self.limits) != XLSX_MIME:
            raise DocumentValidationError("LibreOffice did not produce XLSX", code="LIBREOFFICE_OUTPUT_INVALID")
        return result

    def _convert(self, data: bytes, source_suffix: str, target_filter: str) -> bytes:
        executable = self._require_available()
        if len(data) > self.limits.max_bytes:
            raise DocumentValidationError("LibreOffice input exceeds byte limit", code="DOCUMENT_TOO_LARGE")
        runner = self._runner or subprocess.run
        with tempfile.TemporaryDirectory(prefix="atlas-documents-lo-") as scratch:
            root = Path(scratch)
            source_dir = root / "source"
            output_dir = root / "output"
            profile_dir = root / "profile"
            source_dir.mkdir()
            output_dir.mkdir()
            profile_dir.mkdir()
            source = source_dir / f"input{source_suffix}"
            source.write_bytes(data)
            target_suffix = ".pdf" if target_filter.startswith("pdf:") else ".xlsx"
            command = [
                executable,
                "--headless",
                "--nologo",
                "--nodefault",
                "--nofirststartwizard",
                "--nolockcheck",
                f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
                "--convert-to",
                target_filter,
                "--outdir",
                str(output_dir),
                str(source),
            ]
            try:
                completed = runner(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise DocumentError("LibreOffice conversion timed out", code="LIBREOFFICE_TIMEOUT") from exc
            except OSError as exc:
                raise MissingDependencyError(f"Cannot start LibreOffice: {exc}", code="LIBREOFFICE_START_FAILED") from exc
            if completed.returncode != 0:
                stderr = str(completed.stderr or "")[-2000:]
                raise DocumentError(f"LibreOffice conversion failed: {stderr}", code="LIBREOFFICE_CONVERSION_FAILED")
            output = output_dir / f"input{target_suffix}"
            if not output.is_file() or output.stat().st_size == 0:
                raise DocumentValidationError(
                    "LibreOffice reported success but produced no output", code="LIBREOFFICE_OUTPUT_INVALID"
                )
            if output.stat().st_size > self.limits.max_bytes:
                raise DocumentValidationError("LibreOffice output exceeds byte limit", code="DOCUMENT_TOO_LARGE")
            return output.read_bytes()
