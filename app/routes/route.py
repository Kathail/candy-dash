"""Route blueprint – daily route execution, completion tracking, receipts."""

import io
import json
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, send_file, jsonify,
    make_response,
)
from flask_login import login_required, current_user
from sqlalchemy import func

from sqlalchemy.orm import joinedload

from app import db
from app.models import Customer, Invoice, RouteStop, Payment, ActivityLog, VALID_PAYMENT_TYPES
from app.helpers import (
    generate_receipt_pdf, generate_receipt_number, audit, staff_required,
    local_today, local_day_bounds,
)
from app.recompute import recompute_customer
import logging

bp = Blueprint("route", __name__, url_prefix="/route")


PAYMENT_TYPE_LABELS = {
    "cash": "Cash",
    "cheque": "Cheque",
    "etransfer": "E-Transfer",
    "debit": "Debit",
    "credit": "Credit",
    "scholtens": "Scholtens",
    "other": "Other",
}


def _build_maps_legs(stops):
    """Build Google Maps multi-stop navigation URLs for remaining uncompleted stops.

    Google Maps supports up to 9 intermediate waypoints + 1 destination (10 stops per leg).
    """
    addrs = []
    for s in stops:
        if s.completed or not s.customer or not s.customer.address:
            continue
        addr = s.customer.address.strip()
        if s.customer.city:
            addr = f"{addr}, {s.customer.city.strip()}"
        if addr:
            addrs.append(addr)

    if not addrs:
        return []

    chunk_size = 10
    legs = []
    for i in range(0, len(addrs), chunk_size):
        chunk = addrs[i:i + chunk_size]
        dest = quote(chunk[-1], safe="")
        if len(chunk) == 1:
            url = f"https://www.google.com/maps/dir/?api=1&destination={dest}"
        else:
            waypoints = "|".join(quote(a, safe="") for a in chunk[:-1])
            url = f"https://www.google.com/maps/dir/?api=1&destination={dest}&waypoints={waypoints}"
        start_num = i + 1
        end_num = i + len(chunk)
        label = (
            f"Open Route in Maps ({len(chunk)} stop{'s' if len(chunk) != 1 else ''})"
            if len(addrs) <= chunk_size
            else f"Maps Leg {len(legs) + 1} (Stops {start_num}–{end_num})"
        )
        legs.append({"label": label, "url": url, "count": len(chunk)})
    return legs


@bp.route("/")
@login_required
def index():
    """Show today's route (or a specific date) ordered by city then sequence."""
    today = local_today()
    date_param = request.args.get("date", "")
    if date_param:
        try:
            route_date = date.fromisoformat(date_param)
        except ValueError:
            route_date = today
    else:
        route_date = today

    stops = (
        RouteStop.query
        .options(joinedload(RouteStop.customer))
        .join(Customer)
        .filter(RouteStop.route_date == route_date)
        .order_by(Customer.city, RouteStop.sequence)
        .all()
    )

    # Collection target: total outstanding balance across today's stop customers
    customer_ids = [s.customer_id for s in stops]
    collection_target = Decimal("0")
    if customer_ids:
        collection_target = db.session.query(
            func.coalesce(func.sum(Customer.balance), Decimal("0"))
        ).filter(
            Customer.id.in_(customer_ids),
            Customer.balance > 0,
        ).scalar() or Decimal("0")

    # Today's collections so far (local TZ_DISPLAY day converted to UTC)
    day_start, day_end = local_day_bounds(route_date)
    collected_today = db.session.query(
        func.coalesce(func.sum(Payment.amount), Decimal("0"))
    ).filter(
        Payment.payment_date >= day_start,
        Payment.payment_date <= day_end,
    ).scalar() or Decimal("0")

    # Today's actual sales (goods delivered)
    sales_today = db.session.query(
        func.coalesce(func.sum(Payment.amount_sold), Decimal("0"))
    ).filter(
        Payment.payment_date >= day_start,
        Payment.payment_date <= day_end,
    ).scalar() or Decimal("0")

    # Last visit info per customer (single query instead of N+1)
    last_visits = {}
    if customer_ids:
        unique_ids = list(set(customer_ids))
        visit_rows = (
            db.session.query(
                RouteStop.customer_id,
                func.max(RouteStop.route_date).label("last_date"),
            )
            .filter(
                RouteStop.customer_id.in_(unique_ids),
                RouteStop.completed.is_(True),
                RouteStop.route_date < route_date,
            )
            .group_by(RouteStop.customer_id)
            .all()
        )
        last_visits = {row.customer_id: row.last_date for row in visit_rows}

    # Last payment per customer (single query instead of N+1)
    last_payments = {}
    if customer_ids:
        unique_ids = list(set(customer_ids))
        latest_payment_date = (
            db.session.query(
                Payment.customer_id,
                func.max(Payment.id).label("max_id"),
            )
            .filter(Payment.customer_id.in_(unique_ids))
            .group_by(Payment.customer_id)
            .subquery()
        )
        payment_rows = (
            Payment.query
            .join(latest_payment_date, Payment.id == latest_payment_date.c.max_id)
            .all()
        )
        last_payments = {p.customer_id: p for p in payment_rows}

    prev_date = route_date - timedelta(days=1)
    next_date = route_date + timedelta(days=1)
    is_today = route_date == today
    maps_legs = _build_maps_legs(stops)

    return render_template(
        "route.html",
        stops=stops,
        route_date=route_date,
        collection_target=collection_target,
        collected_today=collected_today,
        sales_today=sales_today,
        last_visits=last_visits,
        last_payments=last_payments,
        prev_date=prev_date,
        next_date=next_date,
        is_today=is_today,
        maps_legs=maps_legs,
    )


# ---------------------------------------------------------------------------
# Complete stop + optional inline payment
# ---------------------------------------------------------------------------

@bp.route("/stop/<int:id>/complete", methods=["POST"])
@login_required
@staff_required
def complete_stop(id):
    """Mark a route stop as completed. Optionally record a payment."""
    stop = db.get_or_404(RouteStop, id)
    route_date = stop.route_date  # Save before any potential rollback

    def _invalid(msg):
        if request.headers.get("HX-Request"):
            resp = make_response(render_template("partials/stop_card.html", stop=stop))
            resp.headers["HX-Trigger"] = json.dumps({"show-toast": {"message": msg, "category": "error"}})
            return resp, 400
        flash(msg, "error")
        return redirect(url_for("route.index", date=route_date.isoformat()))

    # Validate inline payment inputs BEFORE mutating stop state
    amount_str = request.form.get("amount", "").strip()
    amount_sold_str = request.form.get("amount_sold", "").strip()
    payment_type = request.form.get("payment_type", "cash").strip() or "cash"
    if payment_type not in VALID_PAYMENT_TYPES:
        payment_type = "other"
    receipt_number = None
    payment_id = None

    try:
        amount_paid = Decimal(amount_str) if amount_str else Decimal("0")
    except (InvalidOperation, ValueError):
        return _invalid("Invalid paid amount.")

    try:
        amount_sold = Decimal(amount_sold_str) if amount_sold_str else Decimal("0")
    except (InvalidOperation, ValueError):
        return _invalid("Invalid sold amount.")

    if amount_paid < 0 or amount_sold < 0:
        return _invalid("Amounts cannot be negative.")

    stop.completed = True
    stop.completed_at = datetime.now(timezone.utc)

    if amount_paid > 0 or amount_sold > 0:
        try:
            # Lock the customer row for safe balance update and duplicate serialization
            customer = db.session.query(Customer).filter_by(id=stop.customer_id).with_for_update().one()

            # Idempotency guard (matches customers.record_payment): ignore duplicate
            # identical submissions within 10s (flaky mobile retries / double-taps).
            dup = (
                Payment.query
                .filter_by(
                    customer_id=customer.id,
                    recorded_by=current_user.id,
                    amount=amount_paid,
                    amount_sold=amount_sold,
                    payment_type=payment_type,
                )
                .filter(Payment.created_at >= datetime.now(timezone.utc) - timedelta(seconds=10))
                .order_by(Payment.created_at.desc())
                .first()
            )
            if dup is not None:
                receipt_number = dup.receipt_number
                payment_id = dup.id
            else:
                previous_balance = customer.balance
                receipt_number = generate_receipt_number()

                projected_balance = previous_balance + amount_sold - amount_paid
                if projected_balance < 0:
                    flash(f"Note: overpayment of ${-projected_balance:,.2f} — balance was already zero.", "warning")

                payment = Payment(
                    customer_id=customer.id,
                    amount=amount_paid,
                    amount_sold=amount_sold,
                    payment_type=payment_type,
                    payment_date=datetime.now(timezone.utc),
                    receipt_number=receipt_number,
                    previous_balance=previous_balance,
                    notes=request.form.get("payment_notes", "").strip() or None,
                    recorded_by=current_user.id,
                )
                db.session.add(payment)

                if amount_sold > 0:
                    db.session.add(Invoice(
                        customer_id=customer.id,
                        invoice_number=receipt_number,
                        amount=amount_sold,
                        invoice_date=local_today(),
                        description=request.form.get("payment_notes", "").strip() or None,
                        payment_type=payment_type,
                        status="unpaid",
                        created_by=current_user.id,
                    ))

                db.session.flush()
                assert payment.id is not None, "Payment flush failed to generate ID"
                payment_id = payment.id
                recompute_customer(customer.id)

                parts = []
                if amount_sold > 0:
                    parts.append(f"Sold ${amount_sold:,.2f}")
                if amount_paid > 0:
                    parts.append(f"Paid ${amount_paid:,.2f}")
                desc = ". ".join(parts) + f". Receipt: {receipt_number}"

                db.session.add(ActivityLog(
                    customer_id=customer.id,
                    user_id=current_user.id,
                    action="payment_recorded",
                    description=desc,
                ))
                audit("payment_recorded", f"Route payment: {desc} for '{customer.name}'")
        except Exception:
            logging.exception("Inline payment failed for stop #%s", id)
            db.session.rollback()
            flash("Payment failed — stop was not completed. Please try again.", "error")
            return redirect(url_for("route.index", date=route_date.isoformat()))

    audit("stop_completed", f"Completed route stop for customer #{stop.customer_id} on {stop.route_date}")

    try:
        db.session.commit()
    except Exception:
        logging.exception("Failed to commit stop completion for stop #%s", id)
        db.session.rollback()
        flash("Failed to save. Please try again.", "error")
        return redirect(url_for("route.index"))

    # For HTMX, return the updated stop card with trigger to refresh totals
    if request.headers.get("HX-Request"):
        response = make_response(render_template(
            "partials/stop_card.html",
            stop=stop,
            receipt_number=receipt_number,
            payment_id=payment_id,
        ))
        response.headers["HX-Trigger"] = "stopCompleted"
        return response

    flash("Stop completed.", "success")
    return redirect(url_for("route.index", date=stop.route_date.isoformat()))


def _stop_context(stop):
    """Fetch last completed visit date and last payment for a single stop's customer."""
    cid = stop.customer_id
    last_visit = (
        db.session.query(func.max(RouteStop.route_date))
        .filter(
            RouteStop.customer_id == cid,
            RouteStop.completed.is_(True),
            RouteStop.route_date < stop.route_date,
        )
        .scalar()
    )
    last_payment = (
        Payment.query
        .filter(Payment.customer_id == cid)
        .order_by(Payment.payment_date.desc())
        .first()
    )
    return {"last_visit": last_visit, "last_payment": last_payment}


@bp.route("/stop/<int:id>/uncomplete", methods=["POST"])
@login_required
@staff_required
def uncomplete_stop(id):
    """Unmark a route stop."""
    stop = db.get_or_404(RouteStop, id)
    stop.completed = False
    stop.completed_at = None
    audit("stop_uncompleted", f"Uncompleted route stop for customer #{stop.customer_id} on {stop.route_date}")
    db.session.commit()

    if request.headers.get("HX-Request"):
        response = make_response(render_template(
            "partials/stop_card.html",
            stop=stop,
            **_stop_context(stop),
        ))
        response.headers["HX-Trigger"] = "stopCompleted"
        return response

    flash("Stop unmarked. Note: any payment recorded during completion has NOT been reversed.", "warning")
    return redirect(url_for("route.index", date=stop.route_date.isoformat()))


# ---------------------------------------------------------------------------
# Stop notes
# ---------------------------------------------------------------------------

@bp.route("/stop/<int:id>/notes", methods=["POST"])
@login_required
@staff_required
def update_stop_notes(id):
    """Update notes on a route stop."""
    stop = db.get_or_404(RouteStop, id)
    stop.notes = request.form.get("notes", "").strip()
    db.session.commit()

    if request.headers.get("HX-Request"):
        response = make_response(render_template(
            "partials/stop_card.html",
            stop=stop,
            **_stop_context(stop),
        ))
        response.headers["HX-Trigger"] = json.dumps({
            "show-toast": {"message": "Stop note saved.", "category": "success"}
        })
        return response

    if request.headers.get("X-Requested-With") in ("XMLHttpRequest", "fetch"):
        return jsonify({"ok": True, "notes": stop.notes})

    flash("Stop notes updated.", "success")
    return redirect(url_for("route.index", date=stop.route_date.isoformat()))


# ---------------------------------------------------------------------------
# Route summary
# ---------------------------------------------------------------------------

@bp.route("/summary")
@login_required
def summary():
    """Summary stats for today's (or requested date's) route."""
    today = local_today()
    date_param = request.args.get("date", "")
    if date_param:
        try:
            route_date = date.fromisoformat(date_param)
        except ValueError:
            route_date = today
    else:
        route_date = today

    total_stops = RouteStop.query.filter(RouteStop.route_date == route_date).count()
    completed_stops = RouteStop.query.filter(
        RouteStop.route_date == route_date,
        RouteStop.completed.is_(True),
    ).count()

    day_start, day_end = local_day_bounds(route_date)

    payment_stats = db.session.query(
        func.count(Payment.id),
        func.coalesce(func.sum(Payment.amount), Decimal("0")),
        func.coalesce(func.sum(Payment.amount_sold), Decimal("0")),
    ).filter(
        Payment.payment_date >= day_start,
        Payment.payment_date <= day_end,
    ).first()
    payment_count = payment_stats[0]
    payment_sum = payment_stats[1] or Decimal("0")
    sales_sum = payment_stats[2] or Decimal("0")

    breakdown_rows = (
        db.session.query(
            Payment.payment_type,
            func.count(Payment.id).label("cnt"),
            func.coalesce(func.sum(Payment.amount), Decimal("0")).label("total"),
        )
        .filter(
            Payment.payment_date >= day_start,
            Payment.payment_date <= day_end,
            Payment.amount > 0,
        )
        .group_by(Payment.payment_type)
        .order_by(func.sum(Payment.amount).desc())
        .all()
    )
    payment_breakdown = [
        {
            "type": (r.payment_type or "cash"),
            "label": PAYMENT_TYPE_LABELS.get(r.payment_type or "cash", (r.payment_type or "cash").capitalize()),
            "count": r.cnt,
            "amount": r.total or Decimal("0"),
        }
        for r in breakdown_rows
    ]

    stops = (
        RouteStop.query
        .options(joinedload(RouteStop.customer))
        .join(Customer)
        .filter(RouteStop.route_date == route_date)
        .order_by(RouteStop.sequence)
        .all()
    )

    next_date = route_date + timedelta(days=1)
    next_day_stops_list = (
        RouteStop.query
        .options(joinedload(RouteStop.customer))
        .join(Customer)
        .filter(RouteStop.route_date == next_date)
        .order_by(RouteStop.sequence)
        .all()
    )
    next_day_stops = len(next_day_stops_list)

    return render_template(
        "route_summary.html",
        route_date=route_date,
        total_stops=total_stops,
        completed_stops=completed_stops,
        stops=stops,
        payment_count=payment_count,
        payment_sum=payment_sum,
        sales_sum=sales_sum,
        payment_breakdown=payment_breakdown,
        next_date=next_date,
        next_day_stops=next_day_stops,
        next_day_stops_list=next_day_stops_list,
    )


# ---------------------------------------------------------------------------
# Carry over uncompleted stops
# ---------------------------------------------------------------------------

@bp.route("/carry-over", methods=["POST"])
@login_required
@staff_required
def carry_over_stops():
    """Move remaining uncompleted stops from one date to the next (or target) date."""
    from_str = request.form.get("from_date", "").strip()
    to_str = request.form.get("to_date", "").strip()
    try:
        from_date = date.fromisoformat(from_str) if from_str else local_today()
    except ValueError:
        flash("Invalid source date.", "error")
        return redirect(url_for("route.index"))

    try:
        to_date = date.fromisoformat(to_str) if to_str else (from_date + timedelta(days=1))
    except ValueError:
        flash("Invalid target date.", "error")
        return redirect(url_for("route.index", date=from_date.isoformat()))

    if to_date == from_date:
        flash("Target date must be different from the current date.", "warning")
        return redirect(url_for("route.index", date=from_date.isoformat()))

    remaining = (
        RouteStop.query
        .filter(RouteStop.route_date == from_date, RouteStop.completed.is_(False))
        .order_by(RouteStop.sequence)
        .all()
    )
    if not remaining:
        flash("No uncompleted stops left to move.", "info")
        return redirect(url_for("route.index", date=from_date.isoformat()))

    existing_target_cids = {
        row[0]
        for row in db.session.query(RouteStop.customer_id)
        .filter(RouteStop.route_date == to_date)
        .all()
    }
    max_seq = (
        db.session.query(func.max(RouteStop.sequence))
        .filter(RouteStop.route_date == to_date)
        .scalar()
    ) or 0

    moved = 0
    skipped = 0
    for stop in remaining:
        if stop.customer_id in existing_target_cids:
            skipped += 1
            continue
        max_seq += 1
        stop.route_date = to_date
        stop.sequence = max_seq
        existing_target_cids.add(stop.customer_id)
        moved += 1

    if moved:
        audit(
            "route_carry_over",
            f"Moved {moved} uncompleted stop(s) from {from_date.isoformat()} to {to_date.isoformat()}",
        )
        db.session.commit()

    if moved and skipped:
        flash(
            f"Moved {moved} stop{'s' if moved != 1 else ''} to {to_date.strftime('%b %d')} "
            f"({skipped} already scheduled there).",
            "success",
        )
    elif moved:
        flash(f"Moved {moved} stop{'s' if moved != 1 else ''} to {to_date.strftime('%b %d')}.", "success")
    else:
        flash(f"All remaining stops are already scheduled on {to_date.strftime('%b %d')}.", "info")

    return redirect(url_for("route.index", date=to_date.isoformat()))


# ---------------------------------------------------------------------------
# Receipts ZIP
# ---------------------------------------------------------------------------

@bp.route("/receipts/<date_str>")
@login_required
def receipts_zip(date_str):
    """Generate a ZIP of all payment receipt PDFs for the given date."""
    try:
        target_date = date.fromisoformat(date_str)
    except ValueError:
        flash("Invalid date format.", "error")
        return redirect(url_for("route.index"))

    day_start, day_end = local_day_bounds(target_date)

    payments = (
        Payment.query
        .options(joinedload(Payment.customer))
        .filter(Payment.payment_date >= day_start, Payment.payment_date <= day_end)
        .all()
    )

    if not payments:
        flash("No payments found for that date.", "warning")
        return redirect(url_for("route.summary", date=date_str))

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for payment in payments:
            customer = payment.customer
            pdf_bytes = generate_receipt_pdf(payment, customer)
            filename = f"{payment.receipt_number}.pdf"
            zf.writestr(filename, pdf_bytes)

    zip_buffer.seek(0)
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"receipts-{date_str}.zip",
    )
