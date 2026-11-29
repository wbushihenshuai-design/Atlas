from __future__ import annotations

import json
from io import BytesIO

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation
from pypdf import PdfReader

from services.documents import PDF_MIME, XLSX_MIME, sniff_media_type


def test_bundle_generates_and_read_back_validates_all_formats(service, storage, bundle, expected, brief):
    assert set(bundle) == {"docx", "pptx", "xlsx", "pdf"}
    assert len(storage.writes) == 4

    docx_report = bundle["docx"].validation
    assert docx_report["table_count"] == expected["docx"]["table_count"]
    assert expected["docx"]["contains"] in docx_report["text_excerpt"]

    pptx_report = bundle["pptx"].validation
    assert pptx_report["slide_count"] == expected["pptx"]["slide_count"]
    assert pptx_report["chart_count"] == expected["pptx"]["chart_count"]
    assert pptx_report["chart_series"] == 2

    xlsx_report = bundle["xlsx"].validation
    assert [sheet["name"] for sheet in xlsx_report["sheets"]] == expected["xlsx"]["sheet_names"]
    assert xlsx_report["formula_count"] == expected["xlsx"]["formula_count"]
    assert xlsx_report["formula_results"] == "not_recalculated"
    assert any(formula["sheet"] == "Summary" for formula in xlsx_report["formulas"])

    pdf_report = bundle["pdf"].validation
    assert pdf_report["page_count"] >= expected["pdf"]["minimum_page_count"]
    assert expected["pdf"]["contains"] in pdf_report["text_excerpt"]

    for kind, generated in bundle.items():
        artifact = generated.artifact
        data = storage.get_bytes(artifact)
        assert sniff_media_type(data, service.limits) == artifact.media_type
        assert service.validate_artifact(artifact)["valid"] is True
        descriptor = service.describe_artifact(artifact)
        assert descriptor["sha256"] == artifact.sha256
        assert descriptor["revision"] == artifact.revision
        assert descriptor["media_type"] == artifact.media_type
        serialized = json.dumps(generated.to_dict(), ensure_ascii=False)
        assert generated.path in serialized
        assert "artifact://" in serialized


def test_native_office_structures_are_not_fake_extensions(storage, bundle):
    docx_bytes = storage.get_bytes(bundle["docx"].artifact)
    document = Document(BytesIO(docx_bytes))
    assert document.core_properties.title == "Atlas 季度业务简报"
    assert len(document.tables[0].rows) == 4

    pptx_bytes = storage.get_bytes(bundle["pptx"].artifact)
    presentation = Presentation(BytesIO(pptx_bytes))
    assert len(presentation.slides) >= 6
    charts = [shape.chart for slide in presentation.slides for shape in slide.shapes if shape.has_chart]
    assert len(charts) == 1
    assert list(charts[0].plots[0].categories) == ["Q1", "Q2", "Q3"]

    xlsx_bytes = storage.get_bytes(bundle["xlsx"].artifact)
    workbook = load_workbook(BytesIO(xlsx_bytes), data_only=False)
    assert workbook["Revenue"]["D2"].value == "=B2-C2"
    assert workbook["Revenue"]["B5"].value == "=SUM(B2:B4)"
    assert workbook["Summary"]["B2"].value == "='Revenue'!B5"
    assert workbook["Revenue"]["A1"].font.bold is True
    assert workbook["Revenue"]["B2"].number_format == "0.00"

    pdf_bytes = storage.get_bytes(bundle["pdf"].artifact)
    assert pdf_bytes.startswith(b"%PDF-")
    reader = PdfReader(BytesIO(pdf_bytes))
    assert len(reader.pages) >= 1
    assert "Atlas" in (reader.pages[0].extract_text() or "")


def test_repeated_generation_uses_storage_revisions(service, brief, data):
    first = service.generate_pdf(
        brief,
        data,
        workspace_id="ws_019b0000-0000-7000-8000-000000000002",
        run_id="run_019b0000-0000-7000-8000-000000000003",
    )
    second = service.generate_pdf(
        brief,
        data,
        workspace_id="ws_019b0000-0000-7000-8000-000000000002",
        run_id="run_019b0000-0000-7000-8000-000000000003",
    )
    assert first.artifact.revision == 1
    assert second.artifact.revision == 2
    assert first.artifact.artifact_id != second.artifact.artifact_id
    assert first.artifact.sha256 != "" and second.artifact.sha256 != ""


def test_preview_page_and_sheet_information(bundle):
    assert bundle["pdf"].preview["page_count"] >= 1
    assert bundle["pdf"].preview["media_type"] == PDF_MIME
    assert bundle["pptx"].preview["slide_count"] == 8
    assert len(bundle["xlsx"].preview["sheets"]) == 3
    assert bundle["xlsx"].preview["media_type"] == XLSX_MIME
    assert all("token" not in generated.preview for generated in bundle.values())
