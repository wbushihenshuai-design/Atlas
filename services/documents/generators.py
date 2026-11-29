"""In-memory DOCX/PPTX/XLSX/PDF generators.

No function in this module accepts or opens a host filesystem path.
"""

from __future__ import annotations

import math
from io import BytesIO
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape

from .errors import DocumentSecurityError, DocumentValidationError, MissingDependencyError
from .security import validate_generation_formula


def _text(value: Any, *, limit: int = 10000) -> str:
    text = str(value if value is not None else "")
    if "\x00" in text:
        raise DocumentValidationError("NUL is not valid document text", code="DOCUMENT_TEXT_INVALID")
    return text[:limit]


def _brief_parts(brief: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(brief, Mapping):
        raise DocumentValidationError("Brief must be an object", code="BRIEF_INVALID")
    title = _text(brief.get("title") or "Untitled brief", limit=300).strip()
    summary = _text(brief.get("summary") or "", limit=20000).strip()
    if not title or not summary:
        raise DocumentValidationError("Brief title and summary are required", code="BRIEF_INVALID")
    sections = []
    for item in brief.get("sections") or []:
        if not isinstance(item, Mapping):
            raise DocumentValidationError("Brief sections must be objects", code="BRIEF_INVALID")
        sections.append(
            {
                "title": _text(item.get("title") or "Section", limit=300),
                "paragraphs": [_text(value) for value in item.get("paragraphs") or []],
                "bullets": [_text(value, limit=1000) for value in item.get("bullets") or []],
            }
        )
    return {
        "title": title,
        "summary": summary,
        "sections": sections,
        "bullets": [_text(value, limit=1000) for value in brief.get("bullets") or []],
        "next_steps": [_text(value, limit=1000) for value in brief.get("next_steps") or []],
        "table": brief.get("table"),
    }


def _table_parts(brief: Mapping[str, Any], data: Mapping[str, Any]) -> tuple[list[str], list[list[Any]]]:
    table = brief.get("table") or data.get("table")
    if table:
        if not isinstance(table, Mapping):
            raise DocumentValidationError("Table must be an object", code="TABLE_INVALID")
        headers = [_text(value, limit=200) for value in table.get("headers") or []]
        rows = [list(row) for row in table.get("rows") or []]
    else:
        chart = _chart_parts(data)
        headers = ["Category", *[series["name"] for series in chart["series"]]]
        rows = []
        for index, category in enumerate(chart["categories"]):
            rows.append([category, *[series["values"][index] for series in chart["series"]]])
    if not headers or any(len(row) != len(headers) for row in rows):
        raise DocumentValidationError("Table rows must match headers", code="TABLE_INVALID")
    if len(headers) > 20 or len(rows) > 200:
        raise DocumentValidationError("Table is too large", code="TABLE_INVALID")
    return headers, rows


def _chart_parts(data: Mapping[str, Any]) -> dict[str, Any]:
    chart = data.get("chart") or {}
    if not isinstance(chart, Mapping):
        raise DocumentValidationError("Chart must be an object", code="CHART_INVALID")
    categories = [_text(value, limit=100) for value in chart.get("categories") or ["Current", "Target"]]
    raw_series = chart.get("series") or [{"name": "Value", "values": [0, 0]}]
    if not categories or len(categories) > 50 or not raw_series:
        raise DocumentValidationError("Chart categories/series are invalid", code="CHART_INVALID")
    series = []
    for item in raw_series:
        values = list(item.get("values") or [])
        if len(values) != len(categories):
            raise DocumentValidationError("Chart values must match categories", code="CHART_INVALID")
        clean = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise DocumentValidationError("Chart values must be finite numbers", code="CHART_INVALID")
            clean.append(value)
        series.append({"name": _text(item.get("name") or "Series", limit=100), "values": clean})
    return {
        "title": _text(chart.get("title") or "Data overview", limit=300),
        "categories": categories,
        "series": series,
    }


def generate_docx(brief: Mapping[str, Any], data: Mapping[str, Any]) -> bytes:
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.shared import Pt
    except ImportError as exc:
        raise MissingDependencyError("DOCX generation requires python-docx") from exc

    parts = _brief_parts(brief)
    headers, rows = _table_parts(parts, data)
    document = Document()
    document.core_properties.title = parts["title"]
    document.core_properties.subject = "Structured brief"
    document.add_heading(parts["title"], level=0)
    document.add_paragraph(parts["summary"])
    for section in parts["sections"]:
        document.add_heading(section["title"], level=1)
        for paragraph in section["paragraphs"]:
            document.add_paragraph(paragraph)
        for bullet in section["bullets"]:
            document.add_paragraph(bullet, style="List Bullet")
    if parts["bullets"]:
        document.add_heading("Key points", level=1)
        for bullet in parts["bullets"]:
            document.add_paragraph(bullet, style="List Bullet")
    document.add_heading("Data table", level=1)
    table = document.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for cell, value in zip(table.rows[0].cells, headers, strict=True):
        cell.text = value
    for row in rows:
        cells = table.add_row().cells
        for cell, value in zip(cells, row, strict=True):
            cell.text = _text(value)
    if parts["next_steps"]:
        document.add_heading("Next steps", level=1)
        for step in parts["next_steps"]:
            document.add_paragraph(step, style="List Number")
    for style_name in ("Normal", "Title", "Heading 1"):
        style = document.styles[style_name]
        style.font.name = "Arial"
        style.font.size = Pt({"Normal": 11, "Title": 26, "Heading 1": 16}[style_name])
        style.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def _ppt_text(slide: Any, text: str, left: float, top: float, width: float, height: float, size: int = 22) -> Any:
    from pptx.util import Inches, Pt

    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    frame = box.text_frame
    frame.word_wrap = True
    paragraph = frame.paragraphs[0]
    paragraph.text = text
    for run in paragraph.runs:
        run.font.size = Pt(size)
    return box


def _ppt_bullets(slide: Any, title: str, bullets: Sequence[str]) -> None:
    from pptx.util import Inches, Pt

    _ppt_text(slide, title, 0.6, 0.35, 12.1, 0.65, 28)
    body = slide.shapes.add_textbox(Inches(0.85), Inches(1.35), Inches(11.6), Inches(5.4))
    frame = body.text_frame
    frame.word_wrap = True
    for index, bullet in enumerate(bullets or ["No additional points supplied."]):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = f"• {bullet}"
        paragraph.space_after = Pt(12)
        for run in paragraph.runs:
            run.font.size = Pt(21)


def generate_pptx(brief: Mapping[str, Any], data: Mapping[str, Any]) -> bytes:
    try:
        from pptx import Presentation
        from pptx.chart.data import CategoryChartData
        from pptx.enum.chart import XL_CHART_TYPE
        from pptx.util import Inches, Pt
    except ImportError as exc:
        raise MissingDependencyError("PPTX generation requires python-pptx") from exc

    parts = _brief_parts(brief)
    chart = _chart_parts(data)
    headers, rows = _table_parts(parts, data)
    presentation = Presentation()
    presentation.slide_width = Inches(13.333)
    presentation.slide_height = Inches(7.5)
    blank = presentation.slide_layouts[6]

    slide = presentation.slides.add_slide(blank)
    _ppt_text(slide, parts["title"], 0.75, 1.1, 11.8, 1.3, 36)
    _ppt_text(slide, parts["summary"], 0.85, 2.75, 11.5, 2.5, 21)
    _ppt_bullets(presentation.slides.add_slide(blank), "Executive summary", [parts["summary"]])
    _ppt_bullets(presentation.slides.add_slide(blank), "Key points", parts["bullets"])
    for section in parts["sections"]:
        bullets = [*section["paragraphs"], *section["bullets"]]
        _ppt_bullets(presentation.slides.add_slide(blank), section["title"], bullets)

    slide = presentation.slides.add_slide(blank)
    _ppt_text(slide, chart["title"], 0.6, 0.35, 12.1, 0.65, 28)
    chart_data = CategoryChartData()
    chart_data.categories = chart["categories"]
    for series in chart["series"]:
        chart_data.add_series(series["name"], series["values"])
    slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(0.8), Inches(1.25), Inches(11.7), Inches(5.5), chart_data
    )

    slide = presentation.slides.add_slide(blank)
    _ppt_text(slide, "Data table", 0.6, 0.35, 12.1, 0.65, 28)
    visible_rows = rows[:8]
    shape = slide.shapes.add_table(
        len(visible_rows) + 1, len(headers), Inches(0.6), Inches(1.25), Inches(12.1), Inches(5.4)
    )
    table = shape.table
    for column, header in enumerate(headers):
        table.cell(0, column).text = header
    for row_index, row in enumerate(visible_rows, start=1):
        for column, value in enumerate(row):
            table.cell(row_index, column).text = _text(value, limit=500)
    for row in table.rows:
        for cell in row.cells:
            for paragraph in cell.text_frame.paragraphs:
                for run in paragraph.runs:
                    run.font.size = Pt(14)

    _ppt_bullets(presentation.slides.add_slide(blank), "Next steps", parts["next_steps"])
    while len(presentation.slides) < 6:
        _ppt_bullets(
            presentation.slides.add_slide(blank),
            f"Appendix {len(presentation.slides) + 1}",
            [parts["summary"]],
        )
    output = BytesIO()
    presentation.save(output)
    return output.getvalue()


def _cell_value(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = _text(value, limit=32767)
    if text.startswith(("=", "+", "-", "@")):
        raise DocumentSecurityError(
            "Active-looking cell text is rejected; use the explicit formulas mapping",
            code="FORMULA_INJECTION_REJECTED",
        )
    return text


def generate_xlsx(data: Mapping[str, Any]) -> bytes:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise MissingDependencyError("XLSX generation requires openpyxl") from exc

    raw_sheets = data.get("sheets") or []
    if not isinstance(raw_sheets, Sequence) or isinstance(raw_sheets, (str, bytes)):
        raise DocumentValidationError("Workbook sheets must be a list", code="WORKBOOK_INVALID")
    workbook = Workbook()
    workbook.remove(workbook.active)
    sheet_totals: list[tuple[str, str | None]] = []
    used_names: set[str] = set()
    for sheet_index, spec in enumerate(raw_sheets):
        if not isinstance(spec, Mapping):
            raise DocumentValidationError("Workbook sheet must be an object", code="WORKBOOK_INVALID")
        name = _text(spec.get("name") or f"Data{sheet_index + 1}", limit=31).strip() or f"Data{sheet_index + 1}"
        if name in used_names or name in ("Summary",) or any(char in name for char in "[]:*?/\\"):
            raise DocumentValidationError(f"Invalid or duplicate sheet name: {name}", code="WORKBOOK_INVALID")
        used_names.add(name)
        sheet = workbook.create_sheet(name)
        headers = spec.get("headers") or spec.get("columns") or []
        headers = [item.get("name") if isinstance(item, Mapping) else item for item in headers]
        headers = [_text(value, limit=200) for value in headers]
        if not headers:
            raise DocumentValidationError("Workbook sheet headers are required", code="WORKBOOK_INVALID")
        sheet.append(headers)
        rows = spec.get("rows") or []
        numeric_columns: set[int] = set()
        for row_index, row in enumerate(rows):
            if isinstance(row, Mapping):
                values = [row.get(header) for header in headers]
            else:
                values = list(row)
            if len(values) != len(headers):
                raise DocumentValidationError("Workbook rows must match headers", code="WORKBOOK_INVALID")
            for column_index, value in enumerate(values, start=1):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    numeric_columns.add(column_index)
            sheet.append([_cell_value(value) for value in values])
        total_row = sheet.max_row + 1
        sheet.cell(total_row, 1, "Total")
        first_total_cell = None
        for column in sorted(numeric_columns):
            letter = get_column_letter(column)
            formula = f"=SUM({letter}2:{letter}{total_row - 1})"
            validate_generation_formula(formula)
            sheet.cell(total_row, column, formula)
            sheet.cell(total_row, column).number_format = "#,##0.00"
            first_total_cell = first_total_cell or f"{letter}{total_row}"
        for cell_ref, formula in (spec.get("formulas") or {}).items():
            if not isinstance(formula, str):
                raise DocumentValidationError("Formula must be text", code="WORKBOOK_INVALID")
            validate_generation_formula(formula)
            sheet[cell_ref] = formula
        for cell_ref, number_format in (spec.get("formats") or {}).items():
            selected = sheet[cell_ref]
            if not isinstance(selected, tuple):
                selected = ((selected,),)
            elif selected and not isinstance(selected[0], tuple):
                selected = (selected,)
            for selected_row in selected:
                for cell in selected_row:
                    cell.number_format = _text(number_format, limit=100)
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
            cell.alignment = Alignment(horizontal="center")
        for cell in sheet[total_row]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, total_row - 1)}"
        for index, header in enumerate(headers, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = min(45, max(12, len(header) + 4))
        sheet_totals.append((name, first_total_cell))

    if not raw_sheets:
        sheet = workbook.create_sheet("Data")
        sheet.append(["Metric", "Value"])
        sheet.append(["Items", 0])
        sheet["B3"] = "=SUM(B2:B2)"
        sheet_totals.append(("Data", "B3"))
    summary = workbook.create_sheet("Summary")
    summary.append(["Sheet", "Total / populated rows"])
    for name, total_cell in sheet_totals:
        escaped_name = name.replace("'", "''")
        formula = f"='{escaped_name}'!{total_cell}" if total_cell else f"=COUNTA('{escaped_name}'!A:A)-1"
        validate_generation_formula(formula)
        summary.append([name, formula])
    summary["D1"] = "Workbook sheets"
    summary["E1"] = f"=COUNTA(A2:A{len(sheet_totals) + 1})"
    for cell in summary[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
    summary.column_dimensions["A"].width = 30
    summary.column_dimensions["B"].width = 24
    workbook.calculation.calcMode = "auto"
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def generate_pdf(brief: Mapping[str, Any], data: Mapping[str, Any]) -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as exc:
        raise MissingDependencyError("PDF generation requires reportlab") from exc

    parts = _brief_parts(brief)
    headers, rows = _table_parts(parts, data)
    try:
        pdfmetrics.getFont("STSong-Light")
    except KeyError:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("BriefTitle", parent=styles["Title"], fontName="STSong-Light", alignment=TA_CENTER)
    heading_style = ParagraphStyle("BriefHeading", parent=styles["Heading1"], fontName="STSong-Light")
    body_style = ParagraphStyle(
        "BriefBody", parent=styles["BodyText"], fontName="STSong-Light", fontSize=10.5, leading=16
    )
    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        title=parts["title"],
        author="atlas documents",
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
    )

    def para(value: Any, style: Any = body_style) -> Any:
        return Paragraph(escape(_text(value)).replace("\n", "<br/>"), style)

    story = [para(parts["title"], title_style), Spacer(1, 8 * mm), para(parts["summary"])]
    for bullet in parts["bullets"]:
        story.append(para(f"• {bullet}"))
    for section in parts["sections"]:
        story.extend([Spacer(1, 4 * mm), para(section["title"], heading_style)])
        for paragraph in section["paragraphs"]:
            story.append(para(paragraph))
        for bullet in section["bullets"]:
            story.append(para(f"• {bullet}"))
    story.extend([Spacer(1, 4 * mm), para("Data table", heading_style)])
    table_data = [[para(value) for value in headers], *[[para(value) for value in row] for row in rows[:30]]]
    table = Table(table_data, repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E78")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#EDF3F8")]),
            ]
        )
    )
    story.append(table)
    if parts["next_steps"]:
        story.extend([Spacer(1, 4 * mm), para("Next steps", heading_style)])
        for index, step in enumerate(parts["next_steps"], start=1):
            story.append(para(f"{index}. {step}"))
    if len(story) < 8:
        story.extend([PageBreak(), para("Appendix", heading_style), para(parts["summary"])])
    document.build(story)
    return output.getvalue()
