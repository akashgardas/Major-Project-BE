from pathlib import Path
import csv
import pymupdf

from docx import Document as WordDocument
from pptx import Presentation
from openpyxl import load_workbook
from langchain_core.documents import Document


TEXT_EXTENSIONS = {
    ".txt", ".md", ".py", ".java",
    ".c", ".cpp", ".js", ".ts", ".sql",
    ".html", ".css", ".json"
}

SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | {
    ".pdf", ".docx", ".pptx", ".csv", ".xlsx"
}


def load_document(file_path: str) -> list[Document]:
    path = Path(file_path)
    extension = path.suffix.lower()

    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"Unsupported file type: {extension}")

    documents = []

    # PDF
    if extension == ".pdf":
        with pymupdf.open(path) as pdf:
            for i, page in enumerate(pdf):
                documents.append(Document(
                    page_content=page.get_text(),
                    metadata={
                        "source": path.name,
                        "page": i + 1
                    }
                ))

    # Word
    elif extension == ".docx":
        doc = WordDocument(path)

        parts = [p.text for p in doc.paragraphs]

        for table in doc.tables:
            for row in table.rows:
                parts.append(" | ".join(
                    cell.text for cell in row.cells
                ))

        documents.append(Document(
            page_content="\n".join(parts),
            metadata={"source": path.name}
        ))

    # PowerPoint
    elif extension == ".pptx":
        presentation = Presentation(path)

        for i, slide in enumerate(presentation.slides):
            text = "\n".join(
                shape.text
                for shape in slide.shapes
                if shape.has_text_frame
            )

            documents.append(Document(
                page_content=text,
                metadata={
                    "source": path.name,
                    "slide": i + 1
                }
            ))

    # Excel
    elif extension == ".xlsx":
        workbook = load_workbook(
            path, data_only=True, read_only=True
        )

        try:
            for sheet in workbook.worksheets:
                rows = []

                for row in sheet.iter_rows(values_only=True):
                    rows.append(" | ".join(
                        str(value) if value is not None else ""
                        for value in row
                    ))

                documents.append(Document(
                    page_content="\n".join(rows),
                    metadata={
                        "source": path.name,
                        "sheet": sheet.title
                    }
                ))
        finally:
            workbook.close()

    # CSV
    elif extension == ".csv":
        with open(path, encoding="utf-8-sig") as file:
            reader = csv.reader(file)

            text = "\n".join(
                " | ".join(row) for row in reader
            )

        documents.append(Document(
            page_content=text,
            metadata={"source": path.name}
        ))

    # Text and programming files
    else:
        text = path.read_text(encoding="utf-8-sig")

        documents.append(Document(
            page_content=text,
            metadata={"source": path.name}
        ))

    documents = [
        doc for doc in documents
        if doc.page_content.strip()
    ]

    if not documents:
        raise ValueError("No extractable text found.")

    return documents