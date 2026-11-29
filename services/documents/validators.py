"""Read-back validation and preview metadata extracted from document bytes."""

from __future__ import annotations

from io import BytesIO
from typing import Any

from .errors import DocumentSecurityError, DocumentValidationError, MissingDependencyError
from .security import (
    DOCX_MIME,
    PDF_MIME,
    PPTX_MIME,
    XLSX_MIME,
    SecurityLimits,
    inspect_ooxml,
    reject_dangerous_formula,
    reject_pdf_active_content,
)


def validate_docx(data: bytes, limits: SecurityLimits) -> dict[str, Any]:
    if inspect_ooxml(data, limits) != DOCX_MIME:
        raise DocumentValidationError("Expected DOCX content", code="DOCUMENT_TYPE_MISMATCH")
    try:
        from docx import Document
    except ImportError as exc:
        raise MissingDependencyError("DOCX validation requires python-docx") from exc
    try:
        document = Document(BytesIO(data))
    except Exception as exc:
        raise DocumentValidationError(f"Cannot parse DOCX: {exc}", code="DOCX_PARSE_FAILED") from exc
    paragraphs = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    if not paragraphs or not document.tables:
        raise DocumentValidationError("DOCX must contain text and at least one table", code="DOCX_STRUCTURE_INVALID")
    title = document.core_properties.title or paragraphs[0]
    text = "\n".join(paragraphs)
    for table in document.tables:
        for row in table.rows:
            text += "\n" + " | ".join(cell.text for cell in row.cells)
    return {
        "kind": "docx",
        "title": title,
        "paragraph_count": len(paragraphs),
        "table_count": len(document.tables),
        "table_rows": [len(table.rows) for table in document.tables],
        "text_characters": len(text),
        "text_excerpt": text[:1000],
    }


def validate_pptx(data: bytes, limits: SecurityLimits) -> dict[str, Any]:
    if inspect_ooxml(data, limits) != PPTX_MIME:
        raise DocumentValidationError("Expected PPTX content", code="DOCUMENT_TYPE_MISMATCH")
    try:
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE
    except ImportError as exc:
        raise MissingDependencyError("PPTX validation requires python-pptx") from exc
    try:
        presentation = Presentation(BytesIO(data))
    except Exception as exc:
        raise DocumentValidationError(f"Cannot parse PPTX: {exc}", code="PPTX_PARSE_FAILED") from exc
    if len(presentation.slides) < 6:
        raise DocumentValidationError("PPTX must have at least six slides", code="PPTX_STRUCTURE_INVALID")
    slides = []
    chart_count = 0
    chart_series = 0
    all_text = []
    for index, slide in enumerate(presentation.slides, start=1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text.strip():
                texts.append(shape.text.strip())
            if shape.shape_type == MSO_SHAPE_TYPE.CHART:
                chart_count += 1
                chart_series += len(shape.chart.series)
            if shape.has_table:
                for row in shape.table.rows:
                    texts.extend(cell.text for cell in row.cells if cell.text.strip())
        if not texts:
            raise DocumentValidationError(f"PPTX slide {index} has no text", code="PPTX_STRUCTURE_INVALID")
        slides.append({"number": index, "title": texts[0], "text_characters": sum(map(len, texts))})
        all_text.extend(texts)
    if chart_count < 1 or chart_series < 1:
        raise DocumentValidationError("PPTX must contain a native chart", code="PPTX_CHART_MISSING")
    return {
        "kind": "pptx",
        "slide_count": len(slides),
        "slides": slides,
        "chart_count": chart_count,
        "chart_series": chart_series,
        "text_excerpt": "\n".join(all_text)[:1000],
    }


def validate_xlsx(data: bytes, limits: SecurityLimits) -> dict[str, Any]:
    if inspect_ooxml(data, limits) != XLSX_MIME:
        raise DocumentValidationError("Expected XLSX content", code="DOCUMENT_TYPE_MISMATCH")
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise MissingDependencyError("XLSX validation requires openpyxl") from exc
    try:
        workbook = load_workbook(BytesIO(data), read_only=False, data_only=False, keep_links=False)
    except Exception as exc:
        raise DocumentValidationError(f"Cannot parse XLSX: {exc}", code="XLSX_PARSE_FAILED") from exc
    if len(workbook.sheetnames) < 2:
        raise DocumentValidationError("XLSX must contain multiple sheets", code="XLSX_STRUCTURE_INVALID")
    sheets = []
    formulas = []
    for sheet in workbook.worksheets:
        sheet_formulas = []
        styled_cells = 0
        for row in sheet.iter_rows():
            for cell in row:
                if cell.has_style:
                    styled_cells += 1
                if cell.data_type == "f":
                    formula = str(cell.value)
                    reject_dangerous_formula(formula)
                    sheet_formulas.append({"cell": cell.coordinate, "formula": formula})
        sheets.append(
            {
                "name": sheet.title,
                "max_row": sheet.max_row,
                "max_column": sheet.max_column,
                "formula_count": len(sheet_formulas),
                "styled_cells": styled_cells,
                "freeze_panes": str(sheet.freeze_panes) if sheet.freeze_panes else None,
            }
        )
        formulas.extend({"sheet": sheet.title, **item} for item in sheet_formulas)
    if not formulas:
        raise DocumentValidationError("XLSX formulas are required", code="XLSX_FORMULAS_MISSING")
    return {
        "kind": "xlsx",
        "sheet_count": len(sheets),
        "sheets": sheets,
        "formula_count": len(formulas),
        "formulas": formulas[:100],
        "formula_results": "not_recalculated",
    }


def validate_pdf(data: bytes, limits: SecurityLimits) -> dict[str, Any]:
    if len(data) > limits.max_bytes:
        raise DocumentSecurityError("PDF exceeds the byte limit", code="DOCUMENT_TOO_LARGE")
    if not data.startswith(b"%PDF-"):
        raise DocumentValidationError("PDF signature is missing", code="PDF_SIGNATURE_INVALID")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise MissingDependencyError("PDF validation requires pypdf") from exc
    try:
        reader = PdfReader(BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise DocumentSecurityError("Encrypted PDF is not supported", code="ENCRYPTED_DOCUMENT_REJECTED")
        reject_pdf_active_content(reader)
        pages = []
        for index, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            pages.append({"number": index, "text_characters": len(text), "text_excerpt": text[:400]})
    except (DocumentSecurityError, DocumentValidationError):
        raise
    except Exception as exc:
        raise DocumentValidationError(f"Cannot parse PDF: {exc}", code="PDF_PARSE_FAILED") from exc
    if not pages or not any(page["text_characters"] for page in pages):
        raise DocumentValidationError("PDF must have pages with parseable text", code="PDF_TEXT_MISSING")
    return {
        "kind": "pdf",
        "page_count": len(pages),
        "pages": pages,
        "text_excerpt": "\n".join(page["text_excerpt"] for page in pages)[:1000],
    }


_VALIDATORS = {
    DOCX_MIME: validate_docx,
    PPTX_MIME: validate_pptx,
    XLSX_MIME: validate_xlsx,
    PDF_MIME: validate_pdf,
}


def validate_document(data: bytes, media_type: str, limits: SecurityLimits) -> dict[str, Any]:
    try:
        validator = _VALIDATORS[media_type]
    except KeyError as exc:
        raise DocumentValidationError(f"Unsupported media type: {media_type}", code="DOCUMENT_TYPE_UNSUPPORTED") from exc
    report = validator(data, limits)
    report["media_type"] = media_type
    report["valid"] = True
    return report
