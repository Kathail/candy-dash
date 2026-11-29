"""Reporting routes with CSV and Excel export support."""

from datetime import datetime, timezone, date
from decimal import Decimal, ROUND_HALF_UP

from flask import Blueprint, render_template, request, flash
from flask_login import login_required
from sqlalchemy import func

from app import db
from app.helpers import (staff_required, export_response, parse_date_range,
                         generate_hst_report_pdf, generate_report_pdf, pdf_money, local_today)
from app.models import Customer, Invoice, Purchase

bp = Blueprint("reports", __name__, url_prefix="/reports")

# Maximum report range to prevent full-table scans
MAX_REPORT_DAYS = 366

# Ontario HST. Sales were entered tax-INCLUSIVE (the total already contains the
# tax), so the tax portion is backed out of each gross amount for reporting.
HST_RATE = Decimal("0.13")
HST_DIVISOR = Decimal("1") + HST_RATE  # 1.13
_CENTS = Decimal("0.01")


def split_hst(gross, exempt):
    """Split a tax-inclusive gross total into (net_sales, hst_collected).

    Tax-exempt customers have no tax component: net == gross, hst == 0.
    For taxable customers the tax is backed out of the gross so that
    net + hst == gross exactly (net rounded to the cent, hst is the remainder).
    """
    gross = Decimal(gross or 0)
    if exempt:
        return gross, Decimal("0.00")
    net = (gross / HST_DIVISOR).quantize(_CENTS, rounding=ROUND_HALF_UP)
    return net, gross - net


@bp.before_request
@login_required
@staff_required
def before_request():
    """Require login and non-demo role for all report routes."""
    pass


def _parse_date_range():
    """Parse date range using shared helper, capped at MAX_REPORT_DAYS."""
    return parse_date_range(max_days=MAX_REPORT_DAYS)


def _pdf_labels(start, end):
    """(period_label, generated_label) for branded report PDFs."""
    return (
        f"{start.strftime('%B %d, %Y')} – {end.strftime('%B %d, %Y')}",
        local_today().strftime("%B %d, %Y"),
    )


def hst_breakdown(start_date, end_date):
    """Gross/net/HST split for a period, summed per-customer so the figures
    match the HST report exactly. Gross is the sales total as entered; net_of_hst
    is gross with the 13% HST removed from taxable sales only.
    """
    rows = (
        db.session.query(
            Customer.tax_exempt,
            func.coalesce(func.sum(Invoice.amount), Decimal("0")).label("gross"),
        )
        .join(Invoice, Invoice.customer_id == Customer.id)
        .filter(Invoice.invoice_date >= start_date, Invoice.invoice_date <= end_date,
                Invoice.status != "void")
        .group_by(Customer.id, Customer.tax_exempt)
        .all()
    )
    gross = net_of_hst = hst = Decimal("0.00")
    for is_exempt, g in rows:
        net, tax = split_hst(g, is_exempt)
        gross += g
        net_of_hst += net
        hst += tax
    return {"gross": gross, "net_of_hst": net_of_hst, "hst": hst}





@bp.route("/")
def index():
    """Reports landing page with date range picker."""
    return render_template("reports.html")


@bp.route("/daily-sales")
def daily_sales():
    """Daily sales breakdown for the selected period."""
    start, end = _parse_date_range()
    fmt = request.args.get("format", "").lower()

    start_date = start.date() if hasattr(start, 'date') else start
    end_date = end.date() if hasattr(end, 'date') else end

    query = (
        db.session.query(
            Invoice.invoice_date,
            func.count(Invoice.id).label("count"),
            func.coalesce(func.sum(Invoice.amount), Decimal("0")).label("total"),
        )
        .filter(Invoice.invoice_date >= start_date, Invoice.invoice_date <= end_date, Invoice.status != "void")
        .group_by(Invoice.invoice_date)
        .order_by(Invoice.invoice_date.desc())
    )

    filename = f"daily_sales_{start.strftime('%Y%m%d')}_{end.strftime('%Y%m%d')}"

    if fmt == "pdf":
        all_rows = query.all()
        gt = sum((r.total for r in all_rows), Decimal("0"))
        gc = sum(r.count for r in all_rows)
        period_label, generated_label = _pdf_labels(start, end)
        return generate_report_pdf(
            title="Daily Sales", period_label=period_label, generated_label=generated_label,
            summary=[{"label": "Total Sales", "value": pdf_money(gt), "color": "green"},
                     {"label": "Invoices", "value": str(gc), "color": "ink"}],
            sections=[{
                "heading": "Day by Day",
                "header": ["Date", "Sales", "Total"],
                "widths": [3.5, 1.6, 2.2],
                "align": ["left", "center", "right"],
                "rows": [[r.invoice_date.strftime("%a, %b %d, %Y"), str(r.count), pdf_money(r.total)]
                         for r in all_rows],
                "total": ["Total", str(gc), pdf_money(gt)],
                "empty": "No sales for this period.",
            }],
            filename=f"{filename}.pdf",
        )

    if fmt in ("csv", "xlsx"):
        rows = query.all()
        headers = ["Date", "Sales Count", "Total"]
        export_rows = [(r.invoice_date.strftime("%Y-%m-%d"), r.count, f"{r.total:.2f}") for r in rows]
        return export_response(export_rows, headers, filename, fmt, title="Daily Sales")

    rows = query.all()
    grand_total, grand_count = db.session.query(
        func.coalesce(func.sum(Invoice.amount), Decimal("0")),
        func.count(Invoice.id),
    ).filter(
        Invoice.invoice_date >= start_date,
        Invoice.invoice_date <= end_date,
        Invoice.status != "void",
    ).one()

    # Chart data (all rows, chronological order, as floats for JSON)
    chart_labels = [r.invoice_date.strftime('%b %d') for r in reversed(rows)]
    chart_data = [float(r.total) for r in reversed(rows)]

    # Paginate for display
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 10
    total_pages = max(1, (len(rows) + per_page - 1) // per_page)
    page = min(page, total_pages)
    page_rows = rows[(page - 1) * per_page : page * per_page]

    return render_template(
        "reports/daily_sales.html",
        rows=page_rows,
        chart_labels=chart_labels,
        chart_data=chart_data,
        grand_total=grand_total,
        grand_count=grand_count,
        breakdown=hst_breakdown(start_date, end_date),
        start=start,
        end=end,
        page=page,
        total_pages=total_pages,
    )


@bp.route("/financial")
def financial():
    """Sales report: total sales by city and customer for date range."""
    start, end = _parse_date_range()
    fmt = request.args.get("format", "").lower()

    start_date = start.date() if hasattr(start, 'date') else start
    end_date = end.date() if hasattr(end, 'date') else end

    # Overall summary (sales from invoices)
    summary = db.session.query(
        func.count(Invoice.id).label("count"),
        func.coalesce(func.sum(Invoice.amount), Decimal("0")).label("total"),
    ).filter(
        Invoice.invoice_date >= start_date,
        Invoice.invoice_date <= end_date,
        Invoice.status != "void",
    ).first()

    # By city
    by_city = (
        db.session.query(
            Customer.city,
            func.count(Invoice.id).label("count"),
            func.coalesce(func.sum(Invoice.amount), Decimal("0")).label("total"),
        )
        .join(Invoice, Invoice.customer_id == Customer.id)
        .filter(Invoice.invoice_date >= start_date, Invoice.invoice_date <= end_date, Invoice.status != "void")
        .group_by(Customer.city)
        .order_by(func.sum(Invoice.amount).desc())
        .all()
    )

    # By customer
    by_customer_query = (
        db.session.query(
            Customer.id.label("customer_id"),
            Customer.name,
            Customer.city,
            func.count(Invoice.id).label("count"),
            func.coalesce(func.sum(Invoice.amount), Decimal("0")).label("total"),
        )
        .join(Invoice, Invoice.customer_id == Customer.id)
        .filter(Invoice.invoice_date >= start_date, Invoice.invoice_date <= end_date, Invoice.status != "void")
        .group_by(Customer.id, Customer.name, Customer.city)
        .order_by(func.sum(Invoice.amount).desc())
    )

    filename = f"sales_report_{start.strftime('%Y%m%d')}_{end.strftime('%Y%m%d')}"

    if fmt == "pdf":
        by_customer_all = by_customer_query.all()
        period_label, generated_label = _pdf_labels(start, end)
        return generate_report_pdf(
            title="Sales Report", period_label=period_label, generated_label=generated_label,
            summary=[{"label": "Total Sales", "value": pdf_money(summary.total), "color": "green"},
                     {"label": "Invoices", "value": str(summary.count), "color": "ink"}],
            sections=[
                {
                    "heading": "By City",
                    "header": ["City", "Sales", "Total"],
                    "widths": [3.8, 1.5, 2.0],
                    "align": ["left", "center", "right"],
                    "rows": [[r.city or "No City", str(r.count), pdf_money(r.total)] for r in by_city],
                    "total": ["Total", str(summary.count), pdf_money(summary.total)],
                    "empty": "No data for this period.",
                },
                {
                    "heading": "By Customer",
                    "header": ["Customer", "City", "Sales", "Total"],
                    "widths": [3.0, 1.8, 0.8, 1.7],
                    "align": ["left", "left", "center", "right"],
                    "rows": [[r.name or "Unknown", r.city or "", str(r.count), pdf_money(r.total)]
                             for r in by_customer_all],
                    "total": ["Total", "", str(summary.count), pdf_money(summary.total)],
                    "empty": "No data for this period.",
                },
            ],
            filename=f"{filename}.pdf",
        )

    if fmt in ("csv", "xlsx"):
        by_customer = by_customer_query.all()
        headers = ["Customer", "City", "Sales Count", "Total"]
        rows = [
            (row.name, row.city or "", row.count, f"{row.total:.2f}")
            for row in by_customer
        ]
        return export_response(rows, headers, filename, fmt, title="Sales Report")

    # Paginate for display (SQL-level)
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 10
    total_count = by_customer_query.count()
    total_pages = max(1, (total_count + per_page - 1) // per_page)
    page = min(page, total_pages)
    by_customer = by_customer_query.offset((page - 1) * per_page).limit(per_page).all()

    return render_template(
        "reports/financial.html",
        summary=summary,
        by_city=by_city,
        by_customer=by_customer,
        breakdown=hst_breakdown(start_date, end_date),
        start=start,
        end=end,
        page=page,
        total_pages=total_pages,
    )


@bp.route("/tax")
def tax():
    """HST report: sales entered tax-inclusive, with the tax backed out.

    Each gross (as-entered) total is split into net sales + HST collected at
    the fixed Ontario 13% rate. Tax-exempt customers show zero HST. The
    HST-collected totals are what the accountant needs for remittance.
    """
    start, end = _parse_date_range()
    fmt = request.args.get("format", "").lower()

    start_date = start.date() if hasattr(start, 'date') else start
    end_date = end.date() if hasattr(end, 'date') else end

    base_query = (
        db.session.query(
            Customer.id.label("customer_id"),
            Customer.name,
            Customer.city,
            Customer.tax_exempt,
            func.count(Invoice.id).label("count"),
            func.coalesce(func.sum(Invoice.amount), Decimal("0")).label("total"),
        )
        .join(Invoice, Invoice.customer_id == Customer.id)
        .filter(Invoice.invoice_date >= start_date, Invoice.invoice_date <= end_date, Invoice.status != "void")
        .group_by(Customer.id, Customer.name, Customer.city, Customer.tax_exempt)
        .order_by(Customer.tax_exempt.desc(), func.sum(Invoice.amount).desc())
    )

    # Build per-customer rows with the HST split, plus running subtotals so the
    # report foots exactly (totals are the sum of the displayed rows).
    taxable_rows, exempt_rows = [], []
    tax_gross = tax_net = tax_hst = Decimal("0.00")
    ex_gross = Decimal("0.00")

    for r in base_query.all():
        net, hst = split_hst(r.total, r.tax_exempt)
        row = {
            "customer_id": r.customer_id,
            "name": r.name,
            "city": r.city,
            "count": r.count,
            "gross": r.total,
            "net": net,
            "hst": hst,
        }
        if r.tax_exempt:
            exempt_rows.append(row)
            ex_gross += r.total
        else:
            taxable_rows.append(row)
            tax_gross += r.total
            tax_net += net
            tax_hst += hst

    filename_base = f"hst_report_{start.strftime('%Y%m%d')}_{end.strftime('%Y%m%d')}"

    if fmt == "pdf":
        totals = {
            "taxable_net": tax_net, "taxable_hst": tax_hst, "taxable_gross": tax_gross,
            "exempt_gross": ex_gross,
            "total_net": tax_net + ex_gross, "total_hst": tax_hst,
            "total_gross": tax_gross + ex_gross,
        }
        period_label, generated_label = _pdf_labels(start, end)
        return generate_hst_report_pdf(
            period_label=period_label,
            generated_label=generated_label,
            taxable_rows=taxable_rows, exempt_rows=exempt_rows,
            totals=totals, hst_rate=HST_RATE,
            filename=f"{filename_base}.pdf",
        )

    if fmt in ("csv", "xlsx"):
        headers = ["Customer", "City", "Tax Exempt", "Sales Count",
                   "Net Sales", "HST Collected", "Gross (as entered)"]
        export_rows = [
            (row["name"], row["city"] or "",
             "Yes" if not is_taxable else "No", row["count"],
             f"{row['net']:.2f}", f"{row['hst']:.2f}", f"{row['gross']:.2f}")
            for is_taxable, rows in ((True, taxable_rows), (False, exempt_rows))
            for row in rows
        ]
        return export_response(export_rows, headers, filename_base, fmt, title="HST Report")

    # Purchases in period (informational ITC estimate for accountant review; does not alter HST Collected)
    purchases_agg = (
        db.session.query(
            func.count(Purchase.id),
            func.coalesce(func.sum(Purchase.amount), Decimal("0.00")),
        )
        .filter(Purchase.purchase_date >= start_date, Purchase.purchase_date <= end_date)
        .one()
    )
    purchases_count = purchases_agg[0] or 0
    purchases_gross = purchases_agg[1] or Decimal("0.00")
    purchases_net, estimated_itc = split_hst(purchases_gross, exempt=False)
    estimated_net_hst = tax_hst - estimated_itc

    return render_template(
        "reports/tax.html",
        taxable_rows=taxable_rows,
        exempt_rows=exempt_rows,
        hst_rate=HST_RATE,
        taxable_net=tax_net,
        taxable_hst=tax_hst,
        taxable_total=tax_gross,
        exempt_total=ex_gross,
        total_net=tax_net + ex_gross,
        total_hst=tax_hst,
        total_gross=tax_gross + ex_gross,
        purchases_count=purchases_count,
        purchases_gross=purchases_gross,
        purchases_net=purchases_net,
        estimated_itc=estimated_itc,
        estimated_net_hst=estimated_net_hst,
        start=start,
        end=end,
    )


@bp.route("/tax-exempt")
def tax_exempt():
    """Tax-exempt sales: individual invoices from tax-exempt customers."""
    start, end = _parse_date_range()
    fmt = request.args.get("format", "").lower()

    start_date = start.date() if hasattr(start, 'date') else start
    end_date = end.date() if hasattr(end, 'date') else end

    base_query = (
        db.session.query(
            Invoice.invoice_date,
            Invoice.invoice_number,
            Invoice.amount,
            Invoice.status,
            Customer.id.label("customer_id"),
            Customer.name.label("customer_name"),
            Customer.city,
        )
        .join(Customer, Invoice.customer_id == Customer.id)
        .filter(
            Customer.tax_exempt.is_(True),
            Invoice.invoice_date >= start_date,
            Invoice.invoice_date <= end_date,
            Invoice.status != "void",
        )
        .order_by(Invoice.invoice_date.desc(), Customer.name)
    )

    filename = f"tax_exempt_sales_{start.strftime('%Y%m%d')}_{end.strftime('%Y%m%d')}"

    if fmt == "pdf":
        rows = base_query.all()
        agg = (
            db.session.query(
                func.count(Invoice.id),
                func.coalesce(func.sum(Invoice.amount), Decimal("0")),
                func.count(func.distinct(Customer.id)),
            )
            .join(Customer, Invoice.customer_id == Customer.id)
            .filter(
                Customer.tax_exempt.is_(True),
                Invoice.invoice_date >= start_date,
                Invoice.invoice_date <= end_date,
                Invoice.status != "void",
            )
            .first()
        )
        ex_count, ex_total, ex_customers = agg[0], agg[1], agg[2]
        period_label, generated_label = _pdf_labels(start, end)
        return generate_report_pdf(
            title="Tax-Exempt Sales", period_label=period_label, generated_label=generated_label,
            summary=[{"label": "Total Exempt Sales", "value": pdf_money(ex_total), "color": "blue"},
                     {"label": "Invoices", "value": str(ex_count), "color": "ink"},
                     {"label": "Customers", "value": str(ex_customers), "color": "ink"}],
            sections=[{
                "heading": "Tax-Exempt Invoices",
                "header": ["Date", "Invoice #", "Customer", "City", "Amount"],
                "widths": [1.1, 1.6, 2.3, 1.3, 1.0],
                "align": ["left", "left", "left", "left", "right"],
                "rows": [[r.invoice_date.strftime("%b %d, %Y"), r.invoice_number or "—",
                          r.customer_name or "Unknown", r.city or "", pdf_money(r.amount)]
                         for r in rows],
                "total": ["Total", "", "", "", pdf_money(ex_total)],
                "empty": "No tax-exempt sales for this period.",
            }],
            filename=f"{filename}.pdf",
        )

    if fmt in ("csv", "xlsx"):
        rows = base_query.all()
        headers = ["Date", "Invoice #", "Customer", "City", "Amount"]
        export_rows = [
            (
                r.invoice_date.strftime("%Y-%m-%d"),
                r.invoice_number or "",
                r.customer_name or "",
                r.city or "",
                f"{r.amount:.2f}",
            )
            for r in rows
        ]
        return export_response(export_rows, headers, filename, fmt, title="Tax Exempt Sales")

    # Summary KPIs (after export early-return to avoid unnecessary queries)
    summary = (
        db.session.query(
            func.count(Invoice.id).label("count"),
            func.coalesce(func.sum(Invoice.amount), Decimal("0")).label("total"),
        )
        .join(Customer, Invoice.customer_id == Customer.id)
        .filter(
            Customer.tax_exempt.is_(True),
            Invoice.invoice_date >= start_date,
            Invoice.invoice_date <= end_date,
            Invoice.status != "void",
        )
        .first()
    )

    customer_count = (
        db.session.query(func.count(func.distinct(Customer.id)))
        .join(Invoice, Invoice.customer_id == Customer.id)
        .filter(
            Customer.tax_exempt.is_(True),
            Invoice.invoice_date >= start_date,
            Invoice.invoice_date <= end_date,
            Invoice.status != "void",
        )
        .scalar()
    )

    # Paginate
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 15
    total_count = base_query.count()
    total_pages = max(1, (total_count + per_page - 1) // per_page)
    page = min(page, total_pages)
    rows = base_query.offset((page - 1) * per_page).limit(per_page).all()

    return render_template(
        "reports/tax_exempt.html",
        rows=rows,
        summary=summary,
        customer_count=customer_count,
        start=start,
        end=end,
        page=page,
        total_pages=total_pages,
    )


