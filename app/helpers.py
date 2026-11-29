"""Shared helpers: decorators, PDF generation, template filters."""

import io
import re
from decimal import Decimal
from itertools import islice
from datetime import datetime, timezone, date
from zoneinfo import ZoneInfo

import os
TZ_DISPLAY = ZoneInfo(os.environ.get("TZ_DISPLAY", "America/Toronto"))
from functools import wraps
from urllib.parse import urlparse, urljoin

from flask import abort, redirect, request, url_for
from flask_login import current_user
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors

# Business identity for accountant-facing documents. HST number / address are
# optional and read from the environment so they can be set without a code change.
COMPANY_NAME = "Northern Sweet Supply"
COMPANY_HST_NUMBER = os.environ.get("COMPANY_HST_NUMBER")  # e.g. "12345 6789 RT0001"
COMPANY_ADDRESS = os.environ.get("COMPANY_ADDRESS")        # optional, one line


def local_today():
    """Return today's calendar date in the business display timezone (TZ_DISPLAY)."""
    return datetime.now(TZ_DISPLAY).date()


def local_day_bounds(start_d, end_d=None):
    """Return (start_utc, end_utc) covering [start_d, end_d] in TZ_DISPLAY.

    Payment.payment_date is stored in UTC, so local calendar day queries must
    convert local midnight..23:59:59.999999 into UTC before filtering.
    """
    if end_d is None:
        end_d = start_d
    start_local = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0, 0, tzinfo=TZ_DISPLAY)
    end_local = datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, 999999, tzinfo=TZ_DISPLAY)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def sanitize_csv_value(val):
    """Prevent CSV formula injection by prefixing dangerous characters."""
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def admin_required(f):
    """Decorator that requires the current user to be an admin or owner."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(403)
        if current_user.role not in ("admin", "owner"):
            abort(403)
        return f(*args, **kwargs)
    return decorated_function


def staff_required(f):
    """Decorator that allows staff roles (owner, admin, bookkeeper) and blocks demo users."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.is_demo:
            abort(403)
        return f(*args, **kwargs)
    return decorated_function


def audit(action, details="", user_id=None):
    """Record an entry in the audit log. Can be called from any blueprint."""
    from app import db
    from app.models import AdminAuditLog

    if user_id is None:
        user_id = current_user.id if current_user.is_authenticated else None

    if user_id is not None:
        db.session.add(AdminAuditLog(
            user_id=user_id,
            action=action,
            details=details,
        ))


def safe_redirect(target):
    """Validate redirect URL to prevent open redirect attacks."""
    default = url_for("dashboard.index")
    if not target or not isinstance(target, str):
        return default
    # Reject backslashes and control characters (browsers normalize '\\evil.com' to '//evil.com')
    if "\\" in target or any(ord(ch) < 32 for ch in target):
        return default
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    if test_url.scheme in ("http", "https") and ref_url.netloc == test_url.netloc:
        return target
    return default


def get_needs_attention(limit=5, min_days=30, stale_first=False):
    """Return customers not visited in `min_days`+ days (or never).

    Shared by dashboard and analytics; callers pass the threshold they want.
    `stale_first` orders customers with a real (but overdue) last visit ahead of
    never-visited ones, so the most-overdue serviced customers surface first
    instead of being crowded out by never-visited entries.
    """
    from datetime import timedelta
    from sqlalchemy import func as sa_func
    from app import db
    from app.models import Customer, RouteStop

    today = local_today()
    subq = (
        db.session.query(
            RouteStop.customer_id,
            sa_func.max(RouteStop.route_date).label("last_visit"),
        )
        .filter(RouteStop.completed.is_(True))
        .group_by(RouteStop.customer_id)
        .subquery()
    )
    rows = (
        db.session.query(
            Customer.id, Customer.name, Customer.city,
            Customer.balance, subq.c.last_visit,
        )
        .outerjoin(subq, Customer.id == subq.c.customer_id)
        .filter(Customer.status == "active")
        .filter(db.or_(
            subq.c.last_visit.is_(None),
            subq.c.last_visit < today - timedelta(days=min_days),
        ))
        .order_by(subq.c.last_visit.asc().nullslast() if stale_first
                  else subq.c.last_visit.asc().nullsfirst())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": r.id, "name": r.name, "city": r.city or "—",
            "balance": float(r.balance or 0), "last_visit": r.last_visit,
            "days_since": (today - r.last_visit).days if r.last_visit else None,
        }
        for r in rows
    ]


def format_currency(value):
    """Template filter: format a number as currency."""
    if value is None:
        return "$0.00"
    return f"${Decimal(str(value)):,.2f}"


def format_date(value, fmt="%b %d, %Y"):
    """Template filter: format a datetime or date in America/Toronto timezone."""
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except (ValueError, TypeError):
            return value
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.strftime(fmt)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(TZ_DISPLAY)
    return value.strftime(fmt)


class _CSVEcho:
    """Writer that just returns the formatted line instead of buffering."""
    def write(self, value):
        return value


def csv_response(rows, headers, filename):
    """Stream a CSV download response row-by-row to keep memory flat."""
    import csv
    from flask import Response, stream_with_context

    writer = csv.writer(_CSVEcho())
    safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")

    def generate():
        yield writer.writerow(headers)
        for row in rows:
            yield writer.writerow([sanitize_csv_value(cell) for cell in row])

    return Response(
        stream_with_context(generate()),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


def parse_date_range(max_days=366):
    """Parse start_date and end_date from query params with validation.

    Enforces start <= end, caps range at max_days, and prevents future dates.
    Returns (start, end) as TZ_DISPLAY-aware datetimes so .date() and .strftime()
    match the user's calendar dates; convert via .astimezone(timezone.utc) when
    comparing against UTC DateTime columns.
    """
    from datetime import timedelta

    start_str = request.args.get("start_date", "")
    end_str = request.args.get("end_date", "")
    now = datetime.now(TZ_DISPLAY)
    today = now.date()

    try:
        start = datetime.strptime(start_str, "%Y-%m-%d").replace(tzinfo=TZ_DISPLAY)
    except (ValueError, TypeError):
        start = datetime(today.year, today.month, 1, tzinfo=TZ_DISPLAY)

    try:
        end = datetime.strptime(end_str, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999999, tzinfo=TZ_DISPLAY
        )
    except (ValueError, TypeError):
        end = now

    if start > now:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if end > now:
        end = now

    if start > end:
        start, end = end.replace(hour=0, minute=0, second=0, microsecond=0), \
                     start.replace(hour=23, minute=59, second=59, microsecond=999999)
        if end > now:
            end = now

    max_start = end - timedelta(days=max_days)
    if start < max_start:
        start = max_start.replace(hour=0, minute=0, second=0, microsecond=0)

    return start, end


def parse_date_range_optional():
    """Parse optional start_date and end_date from query params.

    Returns (start, end) in TZ_DISPLAY where either may be None if not provided.
    """
    start_str = request.args.get("start_date", "")
    end_str = request.args.get("end_date", "")

    try:
        start = datetime.strptime(start_str, "%Y-%m-%d").replace(tzinfo=TZ_DISPLAY)
    except (ValueError, TypeError):
        start = None

    try:
        end = datetime.strptime(end_str, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999999, tzinfo=TZ_DISPLAY
        )
    except (ValueError, TypeError):
        end = None

    if start and end and start > end:
        start, end = end.replace(hour=0, minute=0, second=0, microsecond=0), \
                     start.replace(hour=23, minute=59, second=59, microsecond=999999)

    return start, end


# --- Excel export formatting -------------------------------------------------
# These workbooks go to the bookkeeper and the accountant, so columns are typed
# and formatted from the header name. Every conversion is validated against the
# actual value, so a misclassified header degrades to plain text rather than
# corrupting data.

XLSX_MONEY_FORMAT = "#,##0.00"
XLSX_INT_FORMAT = "0"
XLSX_DATE_FORMAT = "yyyy-mm-dd"
XLSX_DATETIME_FORMAT = "yyyy-mm-dd hh:mm AM/PM"

# Rows buffered to measure column widths before the sheet header is written.
# openpyxl's write-only mode streams the <cols> block ahead of the rows, so
# widths cannot be set after appending; sampling a bounded prefix keeps the
# export streaming for large result sets.
XLSX_WIDTH_SAMPLE_ROWS = 500
XLSX_MIN_WIDTH = 9
XLSX_MAX_WIDTH = 45

_XLSX_MONEY_TOKENS = (
    "amount", "balance", "total", "sales", "hst", "gross", "net", "price",
    "cost", "paid", "subtotal", "revenue", "credit", "debit", "tax collected",
)
_XLSX_INT_TOKENS = ("count", "sequence", "qty", "quantity")


def _xlsx_column_kind(header):
    """Classify a column as int / money / date / text from its header name."""
    h = str(header or "").strip().lower()
    # Counts and identifiers first: "Sales Count" contains "sales" but is not money.
    if h == "id" or h.endswith(" id") or any(t in h for t in _XLSX_INT_TOKENS):
        return "int"
    if any(t in h for t in _XLSX_MONEY_TOKENS):
        return "money"
    # Only a trailing "date"/"at" — "Completed" is a Yes/No flag, "Completed At" is not.
    if h == "date" or h.endswith("date") or h.endswith(" at"):
        return "date"
    return "text"


def _xlsx_parse_datetime(val):
    """Parse an exported date string. Returns (value, number_format) or (None, None)."""
    if isinstance(val, datetime):
        return val, XLSX_DATETIME_FORMAT
    if isinstance(val, date):
        return val, XLSX_DATE_FORMAT
    if not isinstance(val, str) or not val.strip():
        return None, None
    text = val.strip()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date(), XLSX_DATE_FORMAT
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt), XLSX_DATETIME_FORMAT
        except ValueError:
            continue
    return None, None


def _xlsx_typed_value(val, kind):
    """Return (value, number_format) for a cell, falling back to sanitized text."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None, None

    if kind == "money":
        try:
            return float(val), XLSX_MONEY_FORMAT
        except (ValueError, TypeError, ArithmeticError):
            pass
    elif kind == "int":
        try:
            if isinstance(val, str):
                return int(val.strip()), XLSX_INT_FORMAT
            if isinstance(val, bool):
                raise ValueError
            if isinstance(val, int):
                return val, XLSX_INT_FORMAT
            if float(val).is_integer():
                return int(val), XLSX_INT_FORMAT
        except (ValueError, TypeError, ArithmeticError):
            pass
    elif kind == "date":
        parsed, fmt = _xlsx_parse_datetime(val)
        if parsed is not None:
            return parsed, fmt

    return sanitize_csv_value(val), None


def _xlsx_display_width(val):
    """Approximate the rendered width of a cell value in characters."""
    if val is None:
        return 0
    if isinstance(val, float):
        # Money renders with thousands separators: 20764.54 -> "20,764.54"
        return len(f"{val:,.2f}")
    if isinstance(val, datetime):
        return len("2026-07-13 04:10 PM")
    if isinstance(val, date):
        return len("2026-07-13")
    return len(str(val))


def _xlsx_sheet_title(title):
    """Excel sheet names: max 31 chars, no []:*?/\\ characters."""
    if not title:
        return "Export"
    clean = re.sub(r"[\[\]:*?/\\]", " ", str(title)).strip()
    return clean[:31] or "Export"


def xlsx_response(rows, headers, filename, title=None):
    """Build a formatted Excel download using openpyxl in write-only mode."""
    try:
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        from flask import Response
        return Response("openpyxl is not installed.", status=500)

    kinds = [_xlsx_column_kind(h) for h in headers]
    ncols = len(headers)

    def typed(row):
        """Pad or trim a row to the header width and type each cell."""
        cells = list(row)[:ncols]
        cells += [None] * (ncols - len(cells))
        return [_xlsx_typed_value(v, kinds[i]) for i, v in enumerate(cells)]

    # Buffer a bounded prefix so column widths can be measured before writing.
    row_iter = iter(rows)
    sample = [typed(r) for r in islice(row_iter, XLSX_WIDTH_SAMPLE_ROWS)]

    widths = [len(str(h)) for h in headers]
    for typed_row in sample:
        for i, (val, _) in enumerate(typed_row):
            w = _xlsx_display_width(val)
            if w > widths[i]:
                widths[i] = w

    # write_only mode streams cells to disk instead of holding the workbook in memory
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(_xlsx_sheet_title(title))

    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(i + 1)].width = min(
            max(w + 2, XLSX_MIN_WIDTH), XLSX_MAX_WIDTH
        )
    ws.freeze_panes = "A2"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F3864")
    header_align = Alignment(horizontal="center", vertical="center")
    header_cells = []
    for h in headers:
        c = WriteOnlyCell(ws, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = header_align
        header_cells.append(c)
    ws.append(header_cells)

    def emit(typed_row):
        out = []
        for val, fmt in typed_row:
            if fmt is None:
                out.append(val)
                continue
            c = WriteOnlyCell(ws, value=val)
            c.number_format = fmt
            out.append(c)
        ws.append(out)

    written = 0
    for typed_row in sample:
        emit(typed_row)
        written += 1
    for row in row_iter:
        emit(typed(row))
        written += 1

    if written:
        ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{written + 1}"

    buf = io.BytesIO()
    wb.save(buf)
    payload = buf.getvalue()
    safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")
    from flask import Response
    return Response(
        payload,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


def pdf_table_response(rows, headers, filename, title=None):
    """Build a PDF table download using reportlab."""
    from reportlab.lib.pagesizes import landscape

    buf = io.BytesIO()
    ncols = len(headers)

    # Use landscape for wide tables (7+ columns)
    use_landscape = ncols > 6
    page = landscape(letter) if use_landscape else letter
    doc = SimpleDocTemplate(buf, pagesize=page, topMargin=0.5 * inch,
                            leftMargin=0.4 * inch, rightMargin=0.4 * inch)
    styles = getSampleStyleSheet()
    elements = []

    from xml.sax.saxutils import escape as _xml_escape
    if title:
        title_style = ParagraphStyle("TableTitle", parent=styles["Heading1"], fontSize=16, alignment=1)
        elements.append(Paragraph(_xml_escape(str(title)), title_style))
        elements.append(Spacer(1, 0.3 * inch))

    # Cell style for word-wrapping
    cell_style = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=7, leading=9)
    header_style = ParagraphStyle("HeaderCell", parent=styles["Normal"], fontSize=7,
                                  leading=9, fontName="Helvetica-Bold", textColor=colors.white)

    # Build table data with Paragraph-wrapped cells for word-wrapping.
    # Track raw string lengths as we go so we can size columns without
    # re-iterating `rows` (which may be a generator that's now exhausted).
    table_data = [[Paragraph(_xml_escape(str(h)), header_style) for h in headers]]
    col_max_len = [len(str(h)) for h in headers]
    sample_cap = 50  # only sample first 50 rows for width calc
    for idx, row in enumerate(rows):
        cells = []
        for col_idx, cell in enumerate(row):
            text = "" if cell is None else str(cell)
            cells.append(Paragraph(_xml_escape(text), cell_style))
            if idx < sample_cap and col_idx < ncols:
                col_max_len[col_idx] = max(col_max_len[col_idx], len(text))
        table_data.append(cells)

    # Calculate proportional column widths based on max content length
    usable_width = page[0] - 0.8 * inch  # page width minus margins
    col_max_len = [max(cl, 3) for cl in col_max_len]  # minimum 3 chars wide

    total_len = sum(col_max_len)
    col_widths = [max(usable_width * (cl / total_len), 0.4 * inch) for cl in col_max_len]
    # Scale to fit exactly
    scale = usable_width / sum(col_widths)
    col_widths = [w * scale for w in col_widths]

    table = Table(table_data, colWidths=col_widths, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#374151")),
        ("LINEBELOW", (0, 0), (-1, 0), 1, colors.HexColor("#4b5563")),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f4f6")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    elements.append(table)

    doc.build(elements)
    buf.seek(0)
    safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")
    from flask import Response
    return Response(
        buf.getvalue(),
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


def export_response(rows, headers, filename_base, fmt="csv", title=None):
    """Return rows in the requested format (csv, xlsx, or pdf)."""
    if fmt == "xlsx":
        return xlsx_response(rows, headers, f"{filename_base}.xlsx", title=title)
    elif fmt == "pdf":
        return pdf_table_response(rows, headers, f"{filename_base}.pdf", title=title)
    return csv_response(rows, headers, f"{filename_base}.csv")


def generate_receipt_number(payment_date=None):
    """Generate a unique invoice number in format INV-YYYYMMDD-XXXX.

    Scans existing receipts with today's prefix (ignoring non-numeric UUID
    fallback suffixes so they never poison sequence numbering) and checks
    unflushed session objects. Falls back to UUID suffix on collision.
    """
    import uuid
    from app.models import Payment
    from app import db

    if payment_date is None:
        payment_date = datetime.now(TZ_DISPLAY)

    date_str = payment_date.strftime("%Y%m%d")
    prefix = f"INV-{date_str}-"

    existing_numbers = (
        db.session.query(Payment.receipt_number)
        .filter(Payment.receipt_number.like(f"{prefix}%"))
        .all()
    )

    max_seq = 0
    existing_set = set()
    for (num,) in existing_numbers:
        if not num:
            continue
        existing_set.add(num)
        suffix = num[len(prefix):]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))

    # Also check unflushed session objects for higher sequences
    for obj in db.session.new:
        if isinstance(obj, Payment) and getattr(obj, "receipt_number", None):
            num = obj.receipt_number
            if num.startswith(prefix):
                existing_set.add(num)
                suffix = num[len(prefix):]
                if suffix.isdigit():
                    max_seq = max(max_seq, int(suffix))

    seq = max_seq + 1
    candidate = f"{prefix}{seq:04d}"

    if candidate in existing_set or Payment.query.filter_by(receipt_number=candidate).first():
        fallback = uuid.uuid4().hex[:6].upper()
        candidate = f"{prefix}{fallback}"

    return candidate


def generate_receipt_pdf(payment, customer):
    """Generate a PDF receipt for a payment. Returns bytes."""
    import os
    from reportlab.platypus import Image

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, topMargin=0.5 * inch)
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "ReceiptTitle", parent=styles["Heading1"], fontSize=18, alignment=1
    )
    normal_center = ParagraphStyle(
        "NormalCenter", parent=styles["Normal"], alignment=1
    )

    elements = []

    # Logo
    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "img", "logo.png")
    if os.path.exists(logo_path):
        try:
            logo = Image(logo_path, width=1.2 * inch, height=1.2 * inch)
            logo.hAlign = "CENTER"
            elements.append(logo)
            elements.append(Spacer(1, 12))
        except Exception:
            pass

    elements.append(Paragraph("Northern Sweet Supply", title_style))
    elements.append(Paragraph("Payment Receipt", normal_center))
    elements.append(Spacer(1, 0.3 * inch))

    amount_sold = getattr(payment, "amount_sold", None) or Decimal("0")
    previous_balance = payment.previous_balance if payment.previous_balance is not None else Decimal("0")
    new_balance = max(previous_balance + amount_sold - payment.amount, Decimal("0"))

    data = [
        ["Invoice #:", payment.receipt_number],
        ["Date:", format_date(payment.payment_date, "%B %d, %Y")],
        ["Customer:", customer.name],
        ["Payment Type:", (payment.payment_type or "cash").capitalize()],
        ["", ""],
        ["Previous Balance:", format_currency(previous_balance)],
    ]
    if amount_sold > 0:
        data.append(["Sale Amount:", format_currency(amount_sold)])
    if payment.amount > 0:
        data.append(["Payment Amount:", format_currency(payment.amount)])
    data.append(["New Balance:", format_currency(new_balance)])

    if payment.notes:
        from xml.sax.saxutils import escape as xml_escape
        note_style = ParagraphStyle("NoteWrap", parent=styles["Normal"], fontSize=11)
        data.append(["Notes:", Paragraph(xml_escape(payment.notes), note_style)])

    # Find the separator row (the empty row) dynamically
    separator_row = next(i for i, row in enumerate(data) if row == ["", ""])
    table = Table(data, colWidths=[2.5 * inch, 4 * inch])
    table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (1, 0), (1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 11),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("LINEBELOW", (0, separator_row), (-1, separator_row), 1, colors.grey),
        ("LINEBELOW", (0, -1), (-1, -1), 1, colors.grey),
        ("LINEABOVE", (0, 0), (-1, 0), 1, colors.grey),
    ]))

    elements.append(table)
    elements.append(Spacer(1, 0.5 * inch))

    if new_balance > 0:
        elements.append(Paragraph(f"Balance owing: {format_currency(new_balance)}. Please remit payment at your earliest convenience.", normal_center))
    else:
        elements.append(Paragraph("Thank you for your payment!", normal_center))

    doc.build(elements)
    buffer.seek(0)
    return buffer.getvalue()


# Named colours available to report PDFs (callers reference by name).
_PDF_PALETTE = {
    "ink": "#111827", "muted": "#6b7280", "green": "#047857",
    "indigo": "#4338ca", "amber": "#b45309", "blue": "#1d4ed8",
}


def _pdf_color(name):
    if isinstance(name, str) and name.startswith("#"):
        return colors.HexColor(name)
    return colors.HexColor(_PDF_PALETTE.get(name, "#111827"))


def pdf_money(v):
    """Format a value as $#,##0.00 for report PDFs."""
    return f"${(v or Decimal('0')):,.2f}"


def generate_report_pdf(*, title, period_label, generated_label, sections,
                        summary=None, footer_note=None, filename):
    """Branded report PDF — the shared house style for every report export.

    Logo + company header, optional summary panel, then one or more styled
    detail tables (dark header, zebra rows, optional bold Total row). This is
    the same look as the HST report PDF, generalized so all reports match.

    summary: optional list of {"label", "value" (str), "color" (name)} → the
        boxed KPI panel (2-4 items).
    sections: list of dicts, each:
        heading (str), header (list of column labels), widths (list of inches),
        align (per-column 'left'|'center'|'right'; default left then right),
        rows (list of cell lists — 'left' string cells are wrapped+escaped),
        total (cell list or None), hilite (list of (col_idx, color) on total),
        empty (message shown when rows is empty).
    """
    import os
    from reportlab.platypus import Image
    from xml.sax.saxutils import escape as xml_escape

    ink = _pdf_color("ink")
    muted = _pdf_color("muted")
    hair = colors.HexColor("#d1d5db")
    head_bg = colors.HexColor("#374151")
    panel = colors.HexColor("#f3f4f6")
    zebra = colors.HexColor("#f9fafb")

    styles = getSampleStyleSheet()
    company_style = ParagraphStyle("Co", parent=styles["Heading1"], fontSize=18,
                                   alignment=1, textColor=ink, spaceAfter=1)
    title_style = ParagraphStyle("T", parent=styles["Heading2"], fontSize=12,
                                 alignment=1, textColor=muted, spaceAfter=3)
    meta_style = ParagraphStyle("M", parent=styles["Normal"], fontSize=9,
                                alignment=1, textColor=muted, leading=13)
    section_style = ParagraphStyle("S", parent=styles["Heading3"], fontSize=11,
                                   textColor=ink, spaceBefore=4, spaceAfter=5)
    name_style = ParagraphStyle("N", parent=styles["Normal"], fontSize=8.5,
                                textColor=ink, leading=11)
    empty_style = ParagraphStyle("E", parent=styles["Normal"], fontSize=9,
                                 textColor=muted, alignment=1)
    footer_style = ParagraphStyle("F", parent=styles["Normal"], fontSize=8,
                                  textColor=muted, alignment=1, leading=11)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, topMargin=0.5 * inch,
                            leftMargin=0.5 * inch, rightMargin=0.5 * inch,
                            bottomMargin=0.6 * inch)
    elements = []

    # Branded header
    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                             "static", "img", "logo.png")
    if os.path.exists(logo_path):
        try:
            logo = Image(logo_path, width=0.9 * inch, height=0.9 * inch)
            logo.hAlign = "CENTER"
            elements.append(logo)
            elements.append(Spacer(1, 6))
        except Exception:
            pass
    elements.append(Paragraph(xml_escape(COMPANY_NAME), company_style))
    elements.append(Paragraph(xml_escape(title), title_style))
    meta = f"Reporting period: {xml_escape(period_label)}<br/>Generated {xml_escape(generated_label)}"
    if COMPANY_ADDRESS:
        meta = f"{xml_escape(COMPANY_ADDRESS)}<br/>" + meta
    if COMPANY_HST_NUMBER:
        meta += f"<br/>HST Registration No. {xml_escape(COMPANY_HST_NUMBER)}"
    elements.append(Paragraph(meta, meta_style))
    elements.append(Spacer(1, 0.28 * inch))

    # Summary panel
    if summary:
        n = len(summary)
        col_w = (7.3 / n) * inch
        st = Table(
            [[s["label"] for s in summary], [s["value"] for s in summary]],
            colWidths=[col_w] * n,
        )
        sstyle = [
            ("BACKGROUND", (0, 0), (-1, -1), panel),
            ("BOX", (0, 0), (-1, -1), 0.75, hair),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 8), ("TEXTCOLOR", (0, 0), (-1, 0), muted),
            ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"), ("FONTSIZE", (0, 1), (-1, 1), 15),
            ("TOPPADDING", (0, 0), (-1, 0), 9), ("TOPPADDING", (0, 1), (-1, 1), 2),
            ("BOTTOMPADDING", (0, 1), (-1, 1), 11),
        ]
        for i, s in enumerate(summary):
            sstyle.append(("TEXTCOLOR", (i, 1), (i, 1), _pdf_color(s.get("color", "ink"))))
        st.setStyle(TableStyle(sstyle))
        elements.append(st)
        elements.append(Spacer(1, 0.3 * inch))

    # Detail sections
    for si, sec in enumerate(sections):
        if si > 0:
            elements.append(Spacer(1, 0.25 * inch))
        elements.append(Paragraph(xml_escape(sec["heading"]), section_style))
        rows = sec.get("rows") or []
        if not rows:
            elements.append(Paragraph(xml_escape(sec.get("empty", "No data for this period.")), empty_style))
            continue
        header = sec["header"]
        align = sec.get("align") or (["left"] + ["right"] * (len(header) - 1))
        data = [header]
        for r in rows:
            data.append([
                Paragraph(xml_escape(cell), name_style)
                if align[ci] == "left" and isinstance(cell, str) else cell
                for ci, cell in enumerate(r)
            ])
        total = sec.get("total")
        if total:
            data.append(total)
        t = Table(data, colWidths=[w * inch for w in sec["widths"]], repeatRows=1)
        tstyle = [
            ("BACKGROUND", (0, 0), (-1, 0), head_bg),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.HexColor("#4b5563")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2 if total else -1), [colors.white, zebra]),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]
        for ci, a in enumerate(align):
            tstyle.append(("ALIGN", (ci, 0), (ci, -1), a.upper()))
        if total:
            tstyle += [
                ("LINEABOVE", (0, -1), (-1, -1), 0.75, muted),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                ("BACKGROUND", (0, -1), (-1, -1), panel),
            ]
            for col, colr in sec.get("hilite", ()):
                tstyle.append(("TEXTCOLOR", (col, -1), (col, -1), _pdf_color(colr)))
        t.setStyle(TableStyle(tstyle))
        elements.append(t)

    if footer_note:
        elements.append(Spacer(1, 0.3 * inch))
        elements.append(Paragraph(xml_escape(footer_note), footer_style))

    doc.build(elements)
    buf.seek(0)
    safe = filename.replace('"', "").replace("\r", "").replace("\n", "")
    from flask import Response
    return Response(buf.getvalue(), mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{safe}"'})


def generate_hst_report_pdf(*, period_label, generated_label, taxable_rows,
                            exempt_rows, totals, hst_rate, filename):
    """Accountant-ready HST summary PDF — thin wrapper over generate_report_pdf."""
    rate = int(hst_rate * 100)
    summary = [
        {"label": "Net Sales", "value": pdf_money(totals["total_net"]), "color": "green"},
        {"label": "HST Collected (%d%%)" % rate, "value": pdf_money(totals["total_hst"]), "color": "indigo"},
        {"label": "Gross (as entered)", "value": pdf_money(totals["total_gross"]), "color": "ink"},
    ]
    sections = [{
        "heading": "Taxable Sales",
        "header": ["Customer", "City", "Sales", "Net Sales", "HST", "Gross"],
        "widths": [2.3, 1.4, 0.55, 1.05, 0.95, 1.05],
        "align": ["left", "left", "center", "right", "right", "right"],
        "rows": [[r["name"] or "Unknown", r["city"] or "", str(r["count"]),
                  pdf_money(r["net"]), pdf_money(r["hst"]), pdf_money(r["gross"])]
                 for r in taxable_rows],
        "total": ["Total", "", "", pdf_money(totals["taxable_net"]),
                  pdf_money(totals["taxable_hst"]), pdf_money(totals["taxable_gross"])],
        "hilite": [(3, "green"), (4, "indigo")],
        "empty": "No taxable sales.",
    }]
    if exempt_rows:
        sections.append({
            "heading": "Tax-Exempt Sales (no HST)",
            "header": ["Customer", "City", "Sales", "Gross"],
            "widths": [2.9, 2.0, 0.7, 1.2],
            "align": ["left", "left", "center", "right"],
            "rows": [[r["name"] or "Unknown", r["city"] or "", str(r["count"]),
                      pdf_money(r["gross"])] for r in exempt_rows],
            "total": ["Total", "", "", pdf_money(totals["exempt_gross"])],
        })
    return generate_report_pdf(
        title="HST Report", period_label=period_label, generated_label=generated_label,
        summary=summary, sections=sections,
        footer_note="HST at %d%% (Ontario). Net + HST = Gross." % rate,
        filename=filename,
    )
