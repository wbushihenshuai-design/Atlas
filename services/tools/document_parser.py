"""Fixed parser program executed by ProcessSandbox; no Office generation here."""

PARSER_PROGRAM = r'''
import base64
import io
import json
import sys

payload = json.loads(sys.stdin.buffer.read())
data = base64.b64decode(payload["data"])
suffix = payload["suffix"]
limit = payload["max_chars"]
metadata = {}
try:
    if suffix in (".txt", ".md", ".json", ".csv", ".yaml", ".yml", ".log", ".ini", ".sh", ".py", ".js", ".html"):
        text = data.decode("utf-8", errors="replace")
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise RuntimeError("missing:pypdf")
        reader = PdfReader(io.BytesIO(data))
        metadata["pages"] = len(reader.pages)
        text = "[pdf %d 页]\n" % len(reader.pages) + "\n".join((page.extract_text() or "") for page in reader.pages)
    elif suffix == ".docx":
        try:
            import docx
        except ImportError:
            raise RuntimeError("missing:python-docx")
        document = docx.Document(io.BytesIO(data))
        chunks = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
        for table in document.tables:
            for row in table.rows:
                chunks.append("| " + " | ".join(cell.text.strip() for cell in row.cells))
        text = "\n".join(chunks)
    elif suffix == ".xlsx":
        try:
            import openpyxl
        except ImportError:
            raise RuntimeError("missing:openpyxl")
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        chunks = []
        metadata["sheets"] = []
        for sheet in workbook.worksheets[:3]:
            chunks.append("## sheet %s (%sx%s)" % (sheet.title, sheet.max_row, sheet.max_column))
            metadata["sheets"].append({"title": sheet.title, "max_row": sheet.max_row, "max_column": sheet.max_column})
            for index, row in enumerate(sheet.iter_rows(values_only=True)):
                if index >= 40:
                    break
                chunks.append(" | ".join("" if value is None else str(value) for value in row))
        text = "\n".join(chunks)
    else:
        raise RuntimeError("unsupported")
    result = {"content": text[:limit], "original_chars": len(text), "truncated": len(text) > limit,
              "metadata": metadata}
except RuntimeError as exc:
    result = {"parser_error": str(exc)}
except Exception as exc:
    result = {"parser_error": "invalid:" + type(exc).__name__}
sys.stdout.write(json.dumps(result, ensure_ascii=False))
'''
