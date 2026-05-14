from io import BytesIO
from typing import Any
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable
)
from reportlab.lib.enums import TA_LEFT


def _safe(s: Any) -> str:
    if s is None:
        return ""
    # Escape XML special chars for ReportLab paragraphs
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _styles():
    base = getSampleStyleSheet()
    normal = base["Normal"]
    normal.fontName = "Helvetica"
    normal.fontSize = 10
    normal.leading = 14

    return {
        "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=20, leading=24, spaceAfter=4),
        "meta":  ParagraphStyle("meta",  fontName="Helvetica",      fontSize=9,  leading=13, textColor=colors.HexColor("#555555"), spaceAfter=10),
        "h2":    ParagraphStyle("h2",    fontName="Helvetica-Bold", fontSize=12, leading=16, spaceBefore=14, spaceAfter=4),
        "body":  ParagraphStyle("body",  fontName="Helvetica",      fontSize=10, leading=14, spaceAfter=4),
        "item":  ParagraphStyle("item",  fontName="Helvetica",      fontSize=10, leading=14, leftIndent=12, spaceAfter=2),
        "foot":  ParagraphStyle("foot",  fontName="Helvetica",      fontSize=8,  leading=11, textColor=colors.HexColor("#888888")),
    }


def _section(story, styles, heading, items, is_dict=False):
    """Add a heading + content block to the story."""
    if not items:
        return
    story.append(Paragraph(heading, styles["h2"]))
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.HexColor("#cccccc"), spaceAfter=4))

    if is_dict and isinstance(items, dict):
        table_data = []
        for k, v in items.items():
            if not v:
                continue
            key_cell = Paragraph(f"<b>{_safe(k.replace('_', ' ').title())}</b>", styles["body"])
            if isinstance(v, list):
                val_text = "<br/>".join(f"• {_safe(x)}" for x in v if x)
            else:
                val_text = _safe(v)
            val_cell = Paragraph(val_text or "—", styles["body"])
            table_data.append([key_cell, val_cell])

        if table_data:
            t = Table(table_data, colWidths=[50*mm, None])
            t.setStyle(TableStyle([
                ("VALIGN",    (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 0), (-1, -1), [colors.HexColor("#f9f9f9"), colors.white]),
                ("GRID",      (0, 0), (-1, -1), 0.25, colors.HexColor("#e0e0e0")),
                ("LEFTPADDING",  (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING",   (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING",(0, 0), (-1, -1), 4),
            ]))
            story.append(t)
            story.append(Spacer(1, 6))
    elif isinstance(items, list):
        for item in items:
            if item:
                story.append(Paragraph(f"• {_safe(item)}", styles["item"]))
        story.append(Spacer(1, 4))
    else:
        story.append(Paragraph(_safe(items), styles["body"]))
        story.append(Spacer(1, 4))


def build_brief_pdf(brief: dict) -> bytes:
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18*mm, rightMargin=18*mm,
        topMargin=18*mm, bottomMargin=18*mm,
        title=brief.get("project_title") or "Project Brief",
    )

    styles = _styles()
    story = []

    # ── Header ────────────────────────────────────────────────────────────────
    title = brief.get("project_title") or "Project Brief"
    client = brief.get("client_name") or ""
    confirmed = brief.get("confirmed_at") or ""
    complexity = brief.get("estimated_complexity") or ""
    timeline = brief.get("suggested_timeline") or ""

    story.append(Paragraph(_safe(title), styles["title"]))

    meta_parts = []
    if client:     meta_parts.append(f"<b>Client:</b> {_safe(client)}")
    if confirmed:  meta_parts.append(f"<b>Confirmed:</b> {_safe(confirmed[:10])}")
    if complexity: meta_parts.append(f"<b>Complexity:</b> {_safe(complexity)}")
    if timeline:   meta_parts.append(f"<b>Timeline:</b> {_safe(timeline)}")
    if meta_parts:
        story.append(Paragraph("  |  ".join(meta_parts), styles["meta"]))

    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#111111"), spaceAfter=10))

    # ── Client-facing sections ────────────────────────────────────────────────
    if brief.get("summary"):
        story.append(Paragraph("Summary", styles["h2"]))
        story.append(HRFlowable(width="100%", thickness=0.5, color=colors.HexColor("#cccccc"), spaceAfter=4))
        story.append(Paragraph(_safe(brief["summary"]), styles["body"]))
        story.append(Spacer(1, 6))

    _section(story, styles, "What the Client Said",    brief.get("explicit_facts"))
    _section(story, styles, "Goals",                   brief.get("goals"))
    _section(story, styles, "MVP Scope",               brief.get("mvp_scope"))
    _section(story, styles, "Future Scope",            brief.get("future_scope"))
    _section(story, styles, "Optional Ideas",          brief.get("optional_ideas"))
    _section(story, styles, "Ambiguities",             brief.get("ambiguities"))
    _section(story, styles, "Follow-up Questions",     brief.get("follow_up_questions"))

    # ── Internal sections ─────────────────────────────────────────────────────
    story.append(Spacer(1, 8))
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.HexColor("#cccccc"), spaceAfter=4))
    story.append(Paragraph("Internal Notes", styles["h2"]))

    _section(story, styles, "Inferred Needs",          brief.get("inferred_needs"))
    _section(story, styles, "Technical Details",       brief.get("technical_details"), is_dict=True)
    _section(story, styles, "Business Details",        brief.get("business_details"),  is_dict=True)
    _section(story, styles, "Design & Content Notes",  brief.get("design_content_notes"))
    _section(story, styles, "Risks",                   brief.get("risks"))
    _section(story, styles, "Recommendations",         brief.get("recommendations"))

    # ── Footer ────────────────────────────────────────────────────────────────
    story.append(Spacer(1, 16))
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.HexColor("#cccccc"), spaceAfter=4))
    story.append(Paragraph("Generated by Lumen", styles["foot"]))

    doc.build(story)
    return buf.getvalue()
