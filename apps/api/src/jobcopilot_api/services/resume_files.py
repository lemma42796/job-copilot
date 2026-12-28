"""Extract the text used by the resume assistant from a local file upload."""
from io import BytesIO
from pathlib import PurePath
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_RESUME_FILE_BYTES = 10 * 1024 * 1024
MAX_RESUME_CHARS = 100_000
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(data: bytes) -> str:
    with ZipFile(BytesIO(data)) as archive:
        member = archive.getinfo("word/document.xml")
        if member.file_size > MAX_RESUME_FILE_BYTES:
            raise HTTPException(413, "Word 简历内容过大")
        document = ElementTree.fromstring(archive.read(member))
    return "\n".join(
        "".join(node.text or "" for node in paragraph.iter(WORD_NS + "t"))
        for paragraph in document.iter(WORD_NS + "p")
    )


def read_resume_file(filename: str, data: bytes) -> tuple[str, str, str]:
    path = PurePath(filename.replace("\\", "/"))
    extension = path.suffix.lower()
    try:
        if extension == ".pdf":
            pdf = PdfReader(BytesIO(data))
            if pdf.is_encrypted and not pdf.decrypt(""):
                raise HTTPException(422, "请先解除 PDF 密码，再上传")
            if len(pdf.pages) > 30:
                raise HTTPException(422, "PDF 简历最多支持 30 页")
            content = "\n\n".join(page.extract_text() or "" for page in pdf.pages)
        elif extension == ".docx":
            content = _docx_text(data)
        elif extension in {".md", ".txt"}:
            content = data.decode("utf-8-sig")
        else:
            raise HTTPException(415, "请选择 PDF、DOCX、TXT 或 Markdown 文件")
    except (PyPdfError, BadZipFile, KeyError, ValueError, ElementTree.ParseError, RuntimeError) as exc:
        raise HTTPException(422, "无法读取这份简历，请检查文件或重新导出") from exc

    content = content.replace("\x00", "").strip()
    if not content:
        raise HTTPException(422, "没有提取到文字，请上传含可选中文字的 PDF 或 Word 文件")
    if len(content) > MAX_RESUME_CHARS:
        raise HTTPException(422, "简历正文超过 10 万字")
    source = "pdf_upload" if extension == ".pdf" else "file_upload"
    return path.stem.replace("\x00", "").strip()[:255] or "简历", content, source
