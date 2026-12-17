import re
import tempfile
from datetime import datetime
from pathlib import Path

from flask import current_app, send_file
from werkzeug.wsgi import ClosingIterator

from services.folder_service import find_user_folder, read_folders
from utils.config import EXPORT_MIMETYPES, EXPORTS_FOLDER


def export_dir():
    EXPORTS_FOLDER.mkdir(parents=True, exist_ok=True)
    return EXPORTS_FOLDER


def temporary_export_path(ext):
    with tempfile.NamedTemporaryFile(dir=export_dir(), prefix="note_", suffix=f".{ext}", delete=False) as file:
        return Path(file.name)


def safe_export_filename(title, ext):
    ext = str(ext or "").strip().lower().lstrip(".") or "txt"
    raw_title = str(title or "").strip() or "note"
    safe_title = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", raw_title)
    safe_title = re.sub(r"\s+", "_", safe_title).strip("._ ")
    if not safe_title:
        safe_title = "note"
    safe_title = safe_title[:80]
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{safe_title}_{timestamp}.{ext}"


def export_folder_label(note):
    folder_id = str(note.get("folder_id") or "").strip()
    if not folder_id:
        return "未分类"
    try:
        folder = find_user_folder(read_folders(), folder_id)
    except Exception as exc:
        current_app.logger.warning("Failed to read folder for note export: %s", exc)
        return folder_id
    return folder.get("name") if folder else folder_id


def format_note_for_export(note):
    tags = note.get("tags") or []
    if isinstance(tags, str):
        tags_text = tags
    else:
        tags_text = ", ".join(str(tag) for tag in tags if str(tag).strip())

    source_audio = note.get("audio_filename") or ""

    return {
        "title": str(note.get("title") or "未命名笔记"),
        "tags": tags_text or "无",
        "created_at": str(note.get("created_at") or ""),
        "updated_at": str(note.get("updated_at") or ""),
        "folder": export_folder_label(note),
        "source_audio": str(source_audio or ""),
        "content": str(note.get("content") or ""),
    }


def create_txt_export(note, output_path):
    data = format_note_for_export(note)
    lines = [
        f"标题：{data['title']}",
        f"标签：{data['tags']}",
        f"创建时间：{data['created_at']}",
        f"修改时间：{data['updated_at']}",
        f"所属文件夹：{data['folder']}",
    ]
    if data["source_audio"]:
        lines.append(f"来源音频：{data['source_audio']}")

    lines.extend(["", "正文：", data["content"]])
    Path(output_path).write_text("\n".join(lines), encoding="utf-8")


def find_chinese_font():
    font_candidates = [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.otf",
    ]
    for font_path in font_candidates:
        path = Path(font_path)
        if path.exists():
            return str(path)
    return None


def create_pdf_export(note, output_path):
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import cm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError as exc:
        raise RuntimeError("导出依赖未安装，请检查 requirements.txt") from exc

    data = format_note_for_export(note)
    font_name = "Helvetica"
    chinese_font = find_chinese_font()
    if chinese_font:
        try:
            pdfmetrics.registerFont(TTFont("ExportChineseFont", chinese_font))
            font_name = "ExportChineseFont"
        except Exception as exc:
            current_app.logger.warning("Failed to load Chinese PDF font %s: %s", chinese_font, exc)
    else:
        current_app.logger.warning("No Chinese font found for PDF export; Chinese text may not display correctly.")

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ExportTitle",
        parent=styles["Title"],
        fontName=font_name,
        fontSize=18,
        leading=24,
        alignment=1,
        spaceAfter=16,
        wordWrap="CJK",
    )
    meta_style = ParagraphStyle(
        "ExportMeta",
        parent=styles["Normal"],
        fontName=font_name,
        fontSize=10,
        leading=16,
        wordWrap="CJK",
    )
    body_style = ParagraphStyle(
        "ExportBody",
        parent=styles["BodyText"],
        fontName=font_name,
        fontSize=11,
        leading=18,
        firstLineIndent=0,
        spaceAfter=8,
        wordWrap="CJK",
    )
    heading_style = ParagraphStyle(
        "ExportHeading",
        parent=styles["Heading2"],
        fontName=font_name,
        fontSize=13,
        leading=18,
        spaceBefore=12,
        spaceAfter=8,
        wordWrap="CJK",
    )

    def pdf_text(value):
        return str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br/>")

    story = [Paragraph(pdf_text(data["title"]), title_style)]
    meta_items = [
        ("标签", data["tags"]),
        ("创建时间", data["created_at"]),
        ("修改时间", data["updated_at"]),
        ("所属文件夹", data["folder"]),
    ]
    if data["source_audio"]:
        meta_items.append(("来源音频", data["source_audio"]))
    for label, value in meta_items:
        story.append(Paragraph(f"{label}：{pdf_text(value)}", meta_style))

    story.extend([Spacer(1, 0.35 * cm), Paragraph("正文", heading_style)])
    story.append(Paragraph(pdf_text(data["content"]) or " ", body_style))

    document = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        rightMargin=2 * cm,
        leftMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
    )
    document.build(story)


def create_docx_export(note, output_path):
    try:
        from docx import Document
        from docx.oxml.ns import qn
    except ImportError as exc:
        raise RuntimeError("导出依赖未安装，请检查 requirements.txt") from exc

    data = format_note_for_export(note)
    document = Document()

    def set_run_font(run, font_name="Microsoft YaHei"):
        run.font.name = font_name
        run._element.rPr.rFonts.set(qn("w:eastAsia"), font_name)

    title = document.add_heading(data["title"], level=1)
    for run in title.runs:
        set_run_font(run)

    meta_items = [
        ("标签", data["tags"]),
        ("创建时间", data["created_at"]),
        ("修改时间", data["updated_at"]),
        ("所属文件夹", data["folder"]),
    ]
    if data["source_audio"]:
        meta_items.append(("来源音频", data["source_audio"]))
    for label, value in meta_items:
        paragraph = document.add_paragraph(f"{label}：{value}")
        for run in paragraph.runs:
            set_run_font(run, "SimSun")

    document.add_heading("正文", level=2)
    for block in (data["content"] or "").splitlines() or [""]:
        paragraph = document.add_paragraph(block)
        for run in paragraph.runs:
            set_run_font(run, "SimSun")

    document.save(str(output_path))


def send_export_file(path, download_name):
    suffix = Path(download_name).suffix.lower().lstrip(".")
    mimetype = EXPORT_MIMETYPES.get(suffix, "application/octet-stream")
    response = send_file(
        path,
        as_attachment=True,
        download_name=download_name,
        mimetype=mimetype,
        max_age=0,
    )
    response.response = ClosingIterator(response.response, [lambda: Path(path).unlink(missing_ok=True)])
    return response
