"""PDF reports (FR-21): hospital header, title, filters, prepared by, time, page x of y."""
from __future__ import annotations

import io
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle
from xml.sax.saxutils import escape

from ..utils import now_local

LOGO = Path(__file__).resolve().parent.parent / "static" / "img" / "logo-banner.png"
MAIN = colors.HexColor("#0D3B45")
CELL = ParagraphStyle("cell", fontName="Helvetica", fontSize=7, leading=8.4)
HEAD = ParagraphStyle("head", parent=CELL, fontName="Helvetica-Bold", textColor=colors.white)
SMALL = ParagraphStyle("small", fontName="Helvetica", fontSize=8, leading=10)
TITLE = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=13, leading=16, textColor=MAIN)
MAX_ROWS = 3000


def _t(s) -> str:
    return escape(str(s)).replace("₹", "Rs.")


def build(title: str, columns: list[str], rows: list[list[str]], *, totals: list[tuple[str, str]], filters: str,
          prepared_by: str, note: str = "") -> bytes:
    page = landscape(A4)
    stamp = now_local().strftime("%d-%m-%Y %H:%M IST")

    story = []
    if LOGO.exists():
        img = Image(str(LOGO), width=150 * mm, height=150 * mm * 100 / 1400)
        img.hAlign = "LEFT"
        story.append(img)
    story += [Spacer(1, 3 * mm), Paragraph(_t(title), TITLE),
              Paragraph(_t(f"Prepared by {prepared_by} on {stamp}" + (f" · {filters}" if filters else "")), SMALL),
              Spacer(1, 2 * mm)]
    if totals:
        story.append(Paragraph(" &nbsp;·&nbsp; ".join(f"<b>{_t(k)}:</b> {_t(v)}" for k, v in totals), SMALL))
        story.append(Spacer(1, 2 * mm))
    shown = rows[:MAX_ROWS]
    data = [[Paragraph(_t(c), HEAD) for c in columns]] + [[Paragraph(_t(v), CELL) for v in r] for r in shown]
    if not shown:
        data.append([Paragraph("No records for these filters.", CELL)] + [""] * (len(columns) - 1))
    avail = page[0] - 24 * mm
    table = LongTable(data, colWidths=[avail / len(columns)] * len(columns), repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), MAIN), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CFDEDD")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F7F7")]),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    story.append(table)
    if len(rows) > MAX_ROWS:
        story.append(Paragraph(f"Only the first {MAX_ROWS} of {len(rows)} rows are in the PDF; use Excel for all rows.", SMALL))
    if note:
        story += [Spacer(1, 2 * mm), Paragraph(_t(note), SMALL)]

    from reportlab.pdfgen import canvas as rl_canvas

    footer = (f"Prepared by {prepared_by} on {stamp}. Supports NABH / JCI / ISO / DPDP record keeping; "
              "not a certification of compliance.")

    class NumberedCanvas(rl_canvas.Canvas):
        """Buffers pages so the footer can say "Page x of y" in a single layout pass."""

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                self.saveState()
                self.setFont("Helvetica", 7)
                self.setFillColor(colors.grey)
                self.drawString(12 * mm, 8 * mm, footer)
                self.drawRightString(page[0] - 12 * mm, 8 * mm, f"Page {self._pageNumber} of {total}")
                self.restoreState()
                super().showPage()
            super().save()

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=page, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=10 * mm,
                            bottomMargin=14 * mm, title=title, author="Choithram Hospital Asset Portal")
    doc.build(story, canvasmaker=NumberedCanvas)
    return out.getvalue()
