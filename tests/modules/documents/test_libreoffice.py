from __future__ import annotations

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from services.documents import (
    DOCX_MIME,
    DocumentService,
    DocumentValidationError,
    LibreOfficeAdapter,
    MissingDependencyError,
    validate_document,
)
from services.documents.generators import generate_pdf
from services.documents.security import PDF_MIME, XLSX_MIME, SecurityLimits


class FakeRunner:
    def __init__(self, brief, data):
        self.brief = brief
        self.data = data
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append((command, kwargs))
        assert kwargs["check"] is False
        assert "shell" not in kwargs
        assert "--headless" in command
        assert "--nologo" in command
        assert any(part.startswith("-env:UserInstallation=file:") for part in command)
        output_dir = Path(command[command.index("--outdir") + 1])
        target_filter = command[command.index("--convert-to") + 1]
        if target_filter.startswith("pdf:"):
            (output_dir / "input.pdf").write_bytes(generate_pdf(self.brief, self.data))
        else:
            (output_dir / "input.xlsx").write_bytes(Path(command[-1]).read_bytes())
        return SimpleNamespace(returncode=0, stderr="")


def test_missing_libreoffice_is_explicit_and_never_installed(storage, bundle):
    adapter = LibreOfficeAdapter(executable="Z:/definitely-not-installed/soffice")
    status = adapter.status()
    assert status["available"] is False
    assert "apt-get install" in status["debian_install_command"]
    with pytest.raises(MissingDependencyError) as caught:
        adapter.convert_to_pdf(storage.get_bytes(bundle["docx"].artifact), DOCX_MIME)
    assert caught.value.code == "LIBREOFFICE_MISSING"


def test_headless_pdf_and_recalculate_adapter_with_fake_runner(storage, bundle, brief, data):
    runner = FakeRunner(brief, data)
    adapter = LibreOfficeAdapter(executable="soffice", runner=runner)
    pdf = adapter.convert_to_pdf(storage.get_bytes(bundle["docx"].artifact), DOCX_MIME)
    report = validate_document(pdf, PDF_MIME, SecurityLimits())
    assert report["page_count"] >= 1

    recalculated = adapter.recalculate_xlsx(storage.get_bytes(bundle["xlsx"].artifact))
    assert validate_document(recalculated, XLSX_MIME, SecurityLimits())["formula_count"] == 9
    assert len(runner.commands) == 2
    for command, _ in runner.commands:
        assert "atlas-documents-lo-" in command[-1]
        assert command[0] == "soffice"


def test_service_wires_office_pdf_through_artifact_storage(storage, bundle, brief, data):
    adapter = LibreOfficeAdapter(executable="soffice", runner=FakeRunner(brief, data))
    service = DocumentService(storage, libreoffice=adapter)
    generated = service.generate_pdf_from_office(
        bundle["docx"].artifact,
        run_id="run_019b0000-0000-7000-8000-000000000003",
        path="documents/from-docx.pdf",
    )
    assert generated.validation["source_artifact_id"] == bundle["docx"].artifact.artifact_id
    assert generated.validation["source_revision"] == bundle["docx"].artifact.revision
    assert generated.artifact.media_type == PDF_MIME
    assert storage.get_bytes(generated.artifact).startswith(b"%PDF-")


def test_recalculation_never_claims_empty_caches_are_fresh(storage, bundle, brief, data):
    adapter = LibreOfficeAdapter(executable="soffice", runner=FakeRunner(brief, data))
    service = DocumentService(storage, libreoffice=adapter)
    with pytest.raises(DocumentValidationError) as caught:
        service.recalculate_xlsx(
            bundle["xlsx"].artifact,
            run_id="run_019b0000-0000-7000-8000-000000000003",
            path="documents/recalculated.xlsx",
        )
    assert caught.value.code == "XLSX_RECALCULATION_INCOMPLETE"


_real_lo = LibreOfficeAdapter()


@pytest.mark.slow
@pytest.mark.skipif(not _real_lo.available, reason="LibreOffice soffice is not installed; adapter unit tests still run")
def test_real_libreoffice_render_and_recalculate(storage, bundle):
    pdf = _real_lo.convert_to_pdf(storage.get_bytes(bundle["docx"].artifact), DOCX_MIME)
    assert validate_document(pdf, PDF_MIME, SecurityLimits())["page_count"] >= 1
    recalculated = _real_lo.recalculate_xlsx(storage.get_bytes(bundle["xlsx"].artifact))
    validate_document(recalculated, XLSX_MIME, SecurityLimits())
    workbook = load_workbook(BytesIO(recalculated), data_only=True)
    assert workbook["Revenue"]["B5"].value == 390
    assert workbook["Revenue"]["D2"].value == -10
