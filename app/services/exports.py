"""Excel and CSV export of a filtered list, with hospital header, who prepared it and
when (FR-07, FR-21 groundwork). Every export is written to the audit trail."""
from __future__ import annotations

import re

import csv
import io
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from ..utils import fmt_date, fmt_datetime, now_local
from .importer import safe_cell


def _plain(v):
    if v is None:
        return ""
    if isinstance(v, datetime):
        return fmt_datetime(v)
    if isinstance(v, date):
        return fmt_date(v)
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return v


def to_xlsx(title: str, headers: list[str], rows: list[list], *, hospital: str, prepared_by: str,
            filters: str = "") -> bytes:
    wb = Workbook(write_only=False)
    ws = wb.active
    ws.title = re.sub(r"[\\/*?:\[\]]", "-", title)[:31]
    ws.append([hospital])
    ws["A1"].font = Font(bold=True, size=14, color="0D3B45")
    ws.append([title])
    ws["A2"].font = Font(bold=True, size=12)
    ws.append([f"Prepared by {prepared_by} on {now_local().strftime('%d-%m-%Y %H:%M')} IST"
               + (f" · Filters: {filters}" if filters else "")])
    ws.append([])
    ws.append(headers)
    for c in ws[5]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0D3B45")
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        out = []
        for v in r:
            if isinstance(v, Decimal):
                out.append(float(v))  # Excel has no decimal type; value is exact to 2 places
            elif isinstance(v, (date, datetime)) or v is None or isinstance(v, bool):
                out.append(_plain(v))
            else:
                out.append(safe_cell(v))
        ws.append(out)
    ws.freeze_panes = "A6"
    for i, h in enumerate(headers, start=1):
        ws.column_dimensions[ws.cell(row=5, column=i).column_letter].width = max(12, min(40, len(h) + 6))
    ws.oddFooter.center.text = "Page &P of &N"
    ws.oddFooter.left.text = "Supports NABH / JCI / ISO / DPDP record keeping - not a certification"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_csv(headers: list[str], rows: list[list]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(headers)
    for r in rows:
        w.writerow([safe_cell(_plain(v)) if not isinstance(v, Decimal) else str(v) for v in r])
    return out.getvalue().encode("utf-8-sig")
