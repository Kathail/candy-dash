"""Customers blueprint – CRUD, payments, notes, status."""

import io
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, abort, jsonify, send_file,
)
from flask_login import login_required, current_user

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload

from app import db, limiter
from app.models import (
    Customer, Payment, Invoice, InvoiceItem, Note, ActivityLog, RouteStop,
    RecurringStop, VALID_CUSTOMER_STATUSES, VALID_PAYMENT_TYPES,
)
from app.helpers import (
    admin_required, staff_required, generate_receipt_number, generate_receipt_pdf,
    audit, safe_redirect, format_date, local_today, TZ_DISPLAY,
    generate_report_pdf, pdf_money,
)
from app.recompute import (
    recompute_customer, PRE_SYSTEM_DATE, invoice_remaining_amount, payment_running_balances,
)
import logging

bp = Blueprint("customers", __name__, url_prefix="/customers")


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------

@bp.route("/")
@login_required
def index():
    """Paginated, searchable, filterable customer list."""
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    city_filter = request.args.get("city", "").strip()
    sort_param = request.args.get("sort", "city")
    # Support combined sort values like "balance_desc" or separate sort+dir
    direction = request.args.get("dir", "asc")
    if sort_param.endswith("_desc"):
        sort = sort_param.rsplit("_", 1)[0]
        direction = "desc"
    elif sort_param.endswith("_asc"):
        sort = sort_param.rsplit("_", 1)[0]
        direction = "asc"
    else:
        sort = sort_param

    # Only show customers (active/inactive), not leads or deleted — leads have their own page
    query = Customer.query.filter(Customer.status.in_(("active", "inactive")))

    if q:
        like = f"%{q}%"
        query = query.filter(
            db.or_(
                Customer.name.ilike(like),
                Customer.phone.ilike(like),
                Customer.address.ilike(like),
                Customer.customer_code.ilike(like),
            )
        )

    if status_filter:
        query = query.filter(Customer.status == status_filter)

    if city_filter:
        query = query.filter(Customer.city == city_filter)

    # Sorting
    if sort == "city":
        city_order = func.coalesce(Customer.city, "zzz")
        if direction == "desc":
            query = query.order_by(city_order.desc(), Customer.name.asc())
        else:
            query = query.order_by(city_order.asc(), Customer.name.asc())
    else:
        sort_col = {
            "name": Customer.name,
            "balance": Customer.balance,
        }.get(sort, Customer.name)
        if direction == "desc":
            query = query.order_by(sort_col.desc(), Customer.name.asc())
        else:
            query = query.order_by(sort_col.asc(), Customer.name.asc())

    # Distinct cities for filter dropdown
    cities = (
        db.session.query(Customer.city)
        .filter(Customer.city.isnot(None), Customer.city != "")
        .distinct()
        .order_by(Customer.city)
        .all()
    )
    cities = [c[0] for c in cities]

    # Paginate (25 per page)
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 25
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    customers = pagination.items
    customer_ids = [c.id for c in customers]

    # Last completed visit per customer
    last_visits = {}
    if customer_ids:
        rows = (
            db.session.query(
                RouteStop.customer_id,
                func.max(RouteStop.route_date).label("last_date"),
            )
            .filter(
                RouteStop.customer_id.in_(customer_ids),
                RouteStop.completed.is_(True),
            )
            .group_by(RouteStop.customer_id)
            .all()
        )
        last_visits = {r.customer_id: r.last_date for r in rows}

    # Last note per customer (subquery to avoid fetching all rows)
    last_notes = {}
    if customer_ids:
        max_note_id = (
            db.session.query(
                ActivityLog.customer_id,
                func.max(ActivityLog.id).label("max_id"),
            )
            .filter(
                ActivityLog.customer_id.in_(customer_ids),
                ActivityLog.action == "note_added",
            )
            .group_by(ActivityLog.customer_id)
            .subquery()
        )
        rows = (
            db.session.query(ActivityLog.customer_id, ActivityLog.description)
            .join(max_note_id, ActivityLog.id == max_note_id.c.max_id)
            .all()
        )
        last_notes = {r.customer_id: r.description for r in rows}

    # Group by city when sorted by city; preserve strict order when sorted by name/balance
    grouped = OrderedDict()
    if sort == "city":
        for c in customers:
            city = c.city or "No City"
            grouped.setdefault(city, []).append(c)
    elif customers:
        label = (
            "Highest Balance" if (sort == "balance" and direction == "desc")
            else "Lowest Balance" if sort == "balance"
            else "Name Z–A" if direction == "desc"
            else "Name A–Z"
        )
        grouped[label] = customers

    today = local_today()
    tpl_ctx = dict(
        customers=customers,
        grouped=grouped,
        last_visits=last_visits,
        last_notes=last_notes,
        q=q,
        status_filter=status_filter,
        city_filter=city_filter,
        sort=sort,
        direction=direction,
        cities=cities,
        today=today,
        pagination=pagination,
    )

    return render_template("customers.html", **tpl_ctx)


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

@bp.route("/<int:id>")
@login_required
def profile(id):
    """Customer detail with payment history, activity, and route history."""
    customer = db.get_or_404(Customer, id)

    payments_total_count = Payment.query.filter_by(customer_id=customer.id).count()
    payments = (
        Payment.query
        .options(joinedload(Payment.recorder))
        .filter_by(customer_id=customer.id)
        .order_by(Payment.payment_date.desc())
        .limit(200)
        .all()
    )

    activity = (
        ActivityLog.query
        .options(joinedload(ActivityLog.user))
        .filter_by(customer_id=customer.id)
        .order_by(ActivityLog.created_at.desc())
        .limit(50)
        .all()
    )

    route_history = (
        RouteStop.query
        .options(joinedload(RouteStop.creator))
        .filter_by(customer_id=customer.id)
        .order_by(RouteStop.route_date.desc())
        .limit(50)
        .all()
    )

    invoices = (
        Invoice.query
        .options(selectinload(Invoice.items))
        .filter_by(customer_id=customer.id)
        .order_by(Invoice.invoice_date.desc())
        .limit(500)
        .all()
    )

    # Build unified transaction timeline: payments + standalone invoices (not auto-created from payments)
    payment_receipt_numbers = {p.receipt_number for p in payments if p.receipt_number}
    standalone_invoices = [inv for inv in invoices if inv.invoice_number not in payment_receipt_numbers and inv.status != "void"]

    # Compute exact running balance after each payment via the recompute replay
    # (accounts for standalone invoices, adjustments, and overpayment flooring).
    payment_balances = payment_running_balances(customer.id)

    transactions = []
    for p in payments:
        transactions.append({
            'type': 'payment',
            'date': p.payment_date,
            'payment': p,
            'balance_after': payment_balances.get(p.id, customer.balance),
        })
    for inv in standalone_invoices:
        if isinstance(inv.invoice_date, datetime):
            inv_dt = inv.invoice_date if inv.invoice_date.tzinfo else inv.invoice_date.replace(tzinfo=timezone.utc)
        else:
            inv_dt = datetime.combine(inv.invoice_date, datetime.min.time(), tzinfo=timezone.utc)
        transactions.append({
            'type': 'invoice',
            'date': inv_dt,
            'invoice': inv,
        })

    def _sort_key(t):
        d = t['date']
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d

    transactions.sort(key=_sort_key, reverse=True)

    notes = (
        Note.query
        .options(joinedload(Note.user))
        .filter_by(customer_id=customer.id)
        .order_by(Note.created_at.desc())
        .limit(50)
        .all()
    )

    today = local_today()
    return render_template(
        "customer_profile.html",
        customer=customer,
        payments=payments,
        payments_total_count=payments_total_count,
        transactions=transactions,
        activity=activity,
        route_history=route_history,
        invoices=invoices,
        notes=notes,
        today=today,
        stmt_30d=(today - timedelta(days=30)).isoformat(),
        stmt_90d=(today - timedelta(days=90)).isoformat(),
        stmt_ytd=date(today.year, 1, 1).isoformat(),
    )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

@bp.route("/new", methods=["GET", "POST"])
@login_required
@staff_required
def new():
    """Create a new customer."""
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Customer name is required.", "error")
            return render_template("customer_form.html", customer=None)

        status = request.form.get("status", "active")
        if status not in VALID_CUSTOMER_STATUSES:
            flash("Invalid status.", "error")
            return render_template("customer_form.html", customer=None), 400

        try:
            balance = Decimal(request.form.get("balance", "0") or "0")
        except (InvalidOperation, ValueError):
            flash("Invalid balance amount.", "error")
            return render_template("customer_form.html", customer=None), 400

        if balance < 0:
            flash("Initial balance cannot be negative.", "error")
            return render_template("customer_form.html", customer=None), 400

        customer = Customer(
            name=name,
            customer_code=request.form.get("customer_code", "").strip() or None,
            address=request.form.get("address", "").strip(),
            city=request.form.get("city", "").strip(),
            phone=request.form.get("phone", "").strip(),
            notes=request.form.get("notes", "").strip(),
            balance=Decimal("0"),
            status=status,
            tax_exempt=bool(request.form.get("tax_exempt")),
            lead_source=request.form.get("lead_source", "").strip() or None,
        )
        db.session.add(customer)
        db.session.flush()

        if balance > 0:
            db.session.add(Invoice(
                customer_id=customer.id, amount=balance,
                invoice_date=PRE_SYSTEM_DATE, status="unpaid",
                description="Opening balance", created_by=current_user.id,
            ))
            db.session.flush()
            recompute_customer(customer.id)

        desc = f"Customer '{customer.name}' created."
        if balance > 0:
            desc = f"Customer '{customer.name}' created with initial balance ${balance:,.2f}."
        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="customer_created",
            description=desc,
        ))
        audit("customer_created", f"Created customer '{customer.name}' (status: {status})" + (f" Balance: ${balance:,.2f}" if balance > 0 else ""))
        db.session.commit()

        flash(f"Customer '{customer.name}' created.", "success")
        return redirect(url_for("customers.profile", id=customer.id))

    return render_template("customer_form.html", customer=None)


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@staff_required
def edit(id):
    """Edit an existing customer."""
    customer = db.get_or_404(Customer, id)

    if request.method == "POST":
        # Re-fetch with row lock for safe balance update
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        name = request.form.get("name", "").strip()
        if not name:
            flash("Customer name is required.", "error")
            return render_template("customer_form.html", customer=customer)

        status = request.form.get("status", "active")
        if status not in VALID_CUSTOMER_STATUSES:
            flash("Invalid status.", "error")
            return render_template("customer_form.html", customer=customer), 400

        customer.name = name
        customer.customer_code = request.form.get("customer_code", "").strip() or None
        customer.address = request.form.get("address", "").strip()
        customer.city = request.form.get("city", "").strip()
        customer.phone = request.form.get("phone", "").strip()
        customer.notes = request.form.get("notes", "").strip()
        customer.status = status
        customer.tax_exempt = bool(request.form.get("tax_exempt"))
        customer.lead_source = request.form.get("lead_source", "").strip() or None

        desc = f"Customer '{customer.name}' updated."
        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="customer_edited",
            description=desc,
        ))
        audit("customer_edited", f"Edited customer '{customer.name}'")
        db.session.commit()

        flash(f"Customer '{customer.name}' updated.", "success")
        return redirect(url_for("customers.profile", id=customer.id))

    return render_template("customer_form.html", customer=customer)


# ---------------------------------------------------------------------------
# Record payment (ATOMIC)
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/payment", methods=["POST"])
@login_required
@staff_required
@limiter.limit("30/minute")
def record_payment(id):
    """Record a sale and/or payment for a customer – fully atomic.

    Accepts amount_sold (increases balance) and amount_paid (decreases balance).
    Falls back to legacy 'amount' field as amount_paid for backwards compat.
    """
    is_fetch = request.headers.get("X-Requested-With") == "fetch"
    redirect_to = safe_redirect(request.form.get("next")) or url_for("customers.profile", id=id)

    def _error(msg):
        if is_fetch:
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(redirect_to)

    # Parse amounts
    raw_sold = request.form.get("amount_sold", "").strip()
    raw_paid = request.form.get("amount_paid", "").strip() or request.form.get("amount", "").strip()

    try:
        amount_sold = Decimal(raw_sold) if raw_sold else Decimal("0")
    except (InvalidOperation, ValueError):
        return _error("Invalid sold amount.")

    try:
        amount_paid = Decimal(raw_paid) if raw_paid else Decimal("0")
    except (InvalidOperation, ValueError):
        return _error("Invalid paid amount.")

    if amount_sold < 0 or amount_paid < 0:
        return _error("Amounts cannot be negative.")

    if amount_sold == 0 and amount_paid == 0:
        return _error("Enter an amount sold or paid.")

    notes = request.form.get("notes", "").strip() or None
    payment_type = request.form.get("payment_type", "cash").strip() or "cash"
    if payment_type not in VALID_PAYMENT_TYPES:
        payment_type = "other"

    try:
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        previous_balance = customer.balance

        # Idempotency guard: an identical transaction recorded seconds ago by the same
        # user is a double-submission (the client-side guard is the first line of defense;
        # this catches retries and any path that slips past it). Return the original,
        # create nothing. The customer row lock serializes concurrent duplicates.
        dup = (
            Payment.query
            .filter_by(customer_id=customer.id, recorded_by=current_user.id,
                       amount=amount_paid, amount_sold=amount_sold, payment_type=payment_type)
            .filter(Payment.created_at >= datetime.now(timezone.utc) - timedelta(seconds=10))
            .order_by(Payment.created_at.desc())
            .first()
        )
        if dup is not None:
            dup_receipt, dup_balance = dup.receipt_number, customer.balance
            db.session.rollback()
            if is_fetch:
                return jsonify({"ok": True, "receipt_number": dup_receipt,
                                "new_balance": str(dup_balance), "duplicate": True})
            flash(f"Duplicate ignored — this transaction was already recorded (Invoice #{dup_receipt}).", "warning")
            return redirect(redirect_to)

        # Overpayment (forgiven) — for the user-facing notice only.
        preview = previous_balance + amount_sold - amount_paid
        overpayment = -preview if preview < 0 else Decimal("0")

        receipt_number = generate_receipt_number()

        payment = Payment(
            customer_id=customer.id,
            amount=amount_paid,
            amount_sold=amount_sold,
            payment_type=payment_type,
            receipt_number=receipt_number,
            previous_balance=previous_balance,
            notes=notes,
            recorded_by=current_user.id,
        )
        db.session.add(payment)

        # Auto-create the sale invoice (status derived by recompute).
        if amount_sold > 0:
            db.session.add(Invoice(
                customer_id=customer.id,
                invoice_number=receipt_number,
                amount=amount_sold,
                invoice_date=local_today(),
                description=notes,
                payment_type=payment_type,
                status="unpaid",
                created_by=current_user.id,
            ))

        db.session.flush()  # ids for recompute
        assert payment.id is not None, "Payment flush failed to generate ID"

        new_balance = recompute_customer(customer.id)

        # Build description
        parts = []
        if amount_sold > 0:
            parts.append(f"Sold ${amount_sold:,.2f}")
        if amount_paid > 0:
            parts.append(f"Paid ${amount_paid:,.2f}")
        desc = ". ".join(parts) + f". Invoice #{receipt_number}. Balance: ${previous_balance:,.2f} → ${new_balance:,.2f}."

        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="payment_recorded",
            description=desc,
        ))
        audit("payment_recorded", f"{desc} Customer: {customer.name}")

        db.session.commit()
    except Exception:
        logging.exception("Transaction failed")
        db.session.rollback()
        return _error("An error occurred while recording the transaction.")

    if is_fetch:
        return jsonify({"ok": True, "receipt_number": receipt_number, "new_balance": str(new_balance)})

    if amount_sold > 0:
        flash(f"Transaction recorded. Invoice #{receipt_number}. Sale ${amount_sold:,.2f}.", "success")
    else:
        flash(f"Transaction recorded. Invoice #{receipt_number}.", "success")
    if overpayment > 0:
        flash(f"Note: overpayment of ${overpayment:,.2f} — balance was already zero.", "warning")
    return redirect(redirect_to)


# ---------------------------------------------------------------------------
# Delete payment (admin only, ATOMIC)
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/delete-payment/<int:payment_id>", methods=["POST"])
@login_required
@admin_required
def delete_payment(id, payment_id):
    """Admin-only: reverse and delete a payment."""
    payment = db.get_or_404(Payment, payment_id)

    if payment.customer_id != id:
        abort(404)

    try:
        # Lock the customer row to prevent concurrent balance updates
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()

        # Capture payment fields before deletion (needed for ActivityLog/audit after flush)
        receipt_number = payment.receipt_number
        amount = payment.amount
        amount_sold = payment.amount_sold or Decimal("0")
        customer_name = customer.name

        # Detach any invoices FIFO-marked by this payment BEFORE deleting it;
        # PostgreSQL enforces fk_invoices_paid_by_payment_id immediately on flush.
        Invoice.query.filter_by(paid_by_payment_id=payment.id).update(
            {"paid_by_payment_id": None}, synchronize_session="fetch"
        )

        # Delete the auto-created sale invoice that shares this receipt number
        auto_invoice = Invoice.query.filter_by(
            customer_id=customer.id, invoice_number=receipt_number
        ).first()
        if auto_invoice:
            db.session.delete(auto_invoice)

        db.session.delete(payment)
        db.session.flush()

        # Re-derive balance + invoice statuses from the remaining history
        new_balance = recompute_customer(customer.id)

        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="payment_deleted",
            description=(
                f"Payment #{receipt_number} of ${amount:,.2f} deleted"
                f" (sold: ${amount_sold:,.2f}). "
                f"Balance restored to ${new_balance:,.2f}."
            ),
        ))

        audit("payment_deleted", f"Deleted payment #{receipt_number} (${amount:,.2f}) for '{customer_name}'. Balance restored to ${new_balance:,.2f}.")
        db.session.commit()
    except Exception:
        logging.exception("Operation failed")
        db.session.rollback()
        flash("An error occurred while deleting the payment.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash(f"Payment #{receipt_number} deleted and balance restored.", "success")
    return redirect(url_for("customers.profile", id=id))


@bp.route("/<int:id>/edit-payment/<int:payment_id>", methods=["POST"])
@login_required
@admin_required
def edit_payment(id, payment_id):
    """Owner/admin: edit a historic payment, then recompute."""
    payment = db.get_or_404(Payment, payment_id)
    if payment.customer_id != id:
        abort(404)

    raw_sold = request.form.get("amount_sold", "").strip()
    raw_paid = request.form.get("amount_paid", "").strip()
    try:
        new_sold = Decimal(raw_sold) if raw_sold else Decimal("0")
        new_paid = Decimal(raw_paid) if raw_paid else Decimal("0")
    except (InvalidOperation, ValueError):
        flash("Invalid amount.", "error")
        return redirect(url_for("customers.profile", id=id))
    if new_sold < 0 or new_paid < 0:
        flash("Amounts cannot be negative.", "error")
        return redirect(url_for("customers.profile", id=id))
    if new_sold == 0 and new_paid == 0:
        flash("Enter an amount sold or paid.", "error")
        return redirect(url_for("customers.profile", id=id))

    payment_type = request.form.get("payment_type", payment.payment_type or "cash").strip()
    if payment_type not in VALID_PAYMENT_TYPES:
        payment_type = "other"

    date_str = request.form.get("payment_date", "").strip()
    new_date = payment.payment_date
    if payment.payment_date:
        new_invoice_date = (
            payment.payment_date.replace(tzinfo=timezone.utc).astimezone(TZ_DISPLAY).date()
            if payment.payment_date.tzinfo is None
            else payment.payment_date.astimezone(TZ_DISPLAY).date()
        )
    else:
        new_invoice_date = local_today()
    if date_str:
        try:
            parsed_d = date.fromisoformat(date_str)
            # Store local noon in TZ_DISPLAY converted to UTC so format_date()
            # always renders the exact calendar day chosen (never the previous day).
            new_date = datetime(
                parsed_d.year, parsed_d.month, parsed_d.day, 12, 0, tzinfo=TZ_DISPLAY
            ).astimezone(timezone.utc)
            new_invoice_date = parsed_d
        except ValueError:
            flash("Invalid date.", "error")
            return redirect(url_for("customers.profile", id=id))

    old_desc = f"sold ${(payment.amount_sold or Decimal('0')):,.2f}/paid ${payment.amount:,.2f}"
    try:
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        payment.amount = new_paid
        payment.amount_sold = new_sold
        payment.payment_type = payment_type
        payment.payment_date = new_date
        payment.notes = request.form.get("notes", payment.notes or "").strip() or None

        # Keep the linked auto-invoice (sale) in sync with the edited sold amount.
        auto_invoice = Invoice.query.filter_by(
            customer_id=customer.id, invoice_number=payment.receipt_number
        ).first()
        if new_sold > 0:
            if auto_invoice:
                auto_invoice.amount = new_sold
                auto_invoice.invoice_date = new_invoice_date
            else:
                db.session.add(Invoice(
                    customer_id=customer.id, invoice_number=payment.receipt_number,
                    amount=new_sold, invoice_date=new_invoice_date,
                    description=payment.notes, payment_type=payment_type,
                    status="unpaid", created_by=current_user.id,
                ))
        elif auto_invoice:
            db.session.delete(auto_invoice)

        db.session.flush()
        new_balance = recompute_customer(customer.id)

        db.session.add(ActivityLog(
            customer_id=customer.id, user_id=current_user.id, action="payment_edited",
            description=(f"Payment #{payment.receipt_number} edited ({old_desc} → "
                         f"sold ${new_sold:,.2f}/paid ${new_paid:,.2f}). "
                         f"Balance: ${new_balance:,.2f}."),
        ))
        audit("payment_edited", f"Edited payment #{payment.receipt_number} for '{customer.name}'")
        db.session.commit()
    except Exception:
        logging.exception("Payment edit failed")
        db.session.rollback()
        flash("An error occurred while editing the payment.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash(f"Payment #{payment.receipt_number} updated.", "success")
    return redirect(url_for("customers.profile", id=id))


@bp.route("/<int:id>/invoices/<int:invoice_id>/edit", methods=["POST"])
@login_required
@admin_required
def edit_invoice(id, invoice_id):
    """Owner/admin: edit a historic invoice's amount/date/description, then recompute."""
    invoice = db.get_or_404(Invoice, invoice_id)
    if invoice.customer_id != id:
        abort(404)
    if invoice.status == "void":
        flash("Void invoices cannot be edited.", "warning")
        return redirect(url_for("customers.profile", id=id))

    try:
        new_amount = Decimal(request.form.get("amount", "0") or "0")
    except (InvalidOperation, ValueError):
        flash("Invalid amount.", "error")
        return redirect(url_for("customers.profile", id=id))
    if new_amount <= 0:
        flash("Amount must be greater than zero.", "error")
        return redirect(url_for("customers.profile", id=id))

    date_str = request.form.get("invoice_date", "").strip()
    new_date = invoice.invoice_date
    if date_str:
        try:
            new_date = date.fromisoformat(date_str)
        except ValueError:
            flash("Invalid date.", "error")
            return redirect(url_for("customers.profile", id=id))

    old_amount = invoice.amount
    try:
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        invoice.amount = new_amount
        invoice.invoice_date = new_date
        invoice.description = request.form.get("description", invoice.description or "").strip() or None
        db.session.flush()
        new_balance = recompute_customer(customer.id)
        db.session.add(ActivityLog(
            customer_id=customer.id, user_id=current_user.id, action="invoice_edited",
            description=(f"Invoice #{invoice.invoice_number or invoice.id} edited "
                         f"(${old_amount:,.2f} → ${new_amount:,.2f}). Balance: ${new_balance:,.2f}."),
        ))
        audit("invoice_edited", f"Edited invoice #{invoice.invoice_number or invoice.id} for '{customer.name}'")
        db.session.commit()
    except Exception:
        logging.exception("Invoice edit failed")
        db.session.rollback()
        flash("An error occurred while editing the invoice.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash("Invoice updated.", "success")
    return redirect(url_for("customers.profile", id=id))


# ---------------------------------------------------------------------------
# Toggle status
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/toggle-status", methods=["POST"])
@login_required
@staff_required
def toggle_status(id):
    """Toggle customer between active and inactive."""
    customer = db.get_or_404(Customer, id)
    if customer.status not in ("active", "inactive"):
        flash("Only active or inactive customers can be toggled.", "warning")
        return redirect(url_for("customers.profile", id=customer.id))
    old_status = customer.status
    customer.status = "inactive" if old_status == "active" else "active"

    db.session.add(ActivityLog(
        customer_id=customer.id,
        user_id=current_user.id,
        action="status_changed",
        description=f"Status changed from {old_status} to {customer.status}.",
    ))
    audit("status_changed", f"'{customer.name}' status: {old_status} → {customer.status}")
    db.session.commit()

    flash(f"Customer status changed to {customer.status}.", "success")
    return redirect(url_for("customers.profile", id=customer.id))


@bp.route("/<int:id>/delete", methods=["POST"])
@login_required
@admin_required
def delete_customer(id):
    """Soft-delete a customer by setting status to 'deleted'."""
    customer = db.get_or_404(Customer, id)
    old_status = customer.status

    customer.status = "deleted"
    # Deactivate any recurring route schedules so a deleted customer is never re-added to routes
    RecurringStop.query.filter_by(customer_id=customer.id, is_active=True).update(
        {"is_active": False}, synchronize_session="fetch"
    )

    db.session.add(ActivityLog(
        customer_id=customer.id,
        user_id=current_user.id,
        action="status_changed",
        description=f"Customer deleted (was {old_status}).",
    ))
    audit("customer_deleted", f"Deleted customer '{customer.name}' (was {old_status})")
    db.session.commit()

    flash(f"Customer '{customer.name}' deleted.", "success")
    return redirect(url_for("customers.index"))


# ---------------------------------------------------------------------------
# Toggle tax exempt
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/toggle-tax-exempt", methods=["POST"])
@login_required
@staff_required
def toggle_tax_exempt(id):
    """Toggle customer tax exempt status."""
    customer = db.get_or_404(Customer, id)
    customer.tax_exempt = not customer.tax_exempt

    db.session.add(ActivityLog(
        customer_id=customer.id,
        user_id=current_user.id,
        action="tax_exempt_changed",
        description=f"Tax exempt {'enabled' if customer.tax_exempt else 'disabled'}.",
    ))
    audit("tax_exempt_changed", f"'{customer.name}' tax exempt: {customer.tax_exempt}")
    db.session.commit()

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": True, "tax_exempt": customer.tax_exempt})

    flash(f"Tax exempt {'enabled' if customer.tax_exempt else 'disabled'} for {customer.name}.", "success")
    return redirect(url_for("customers.profile", id=customer.id))


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/invoices/add", methods=["POST"])
@login_required
@staff_required
def add_invoice(id):
    """Add an invoice to a customer."""
    customer = db.get_or_404(Customer, id)

    try:
        amount = Decimal(request.form.get("amount", "0") or "0")
    except (InvalidOperation, ValueError):
        flash("Invalid amount.", "error")
        return redirect(url_for("customers.profile", id=id))

    if amount <= 0:
        flash("Amount must be greater than zero.", "error")
        return redirect(url_for("customers.profile", id=id))

    invoice_date_str = request.form.get("invoice_date", "")
    try:
        invoice_date = date.fromisoformat(invoice_date_str) if invoice_date_str else local_today()
    except ValueError:
        invoice_date = local_today()

    invoice = Invoice(
        customer_id=customer.id,
        invoice_number=request.form.get("invoice_number", "").strip() or None,
        amount=amount,
        invoice_date=invoice_date,
        description=request.form.get("description", "").strip() or None,
        payment_type=request.form.get("payment_type", "").strip() if request.form.get("payment_type", "").strip() in VALID_PAYMENT_TYPES else None,
        status="unpaid",
        created_by=current_user.id,
    )

    # Parse line items (bounded to prevent CPU exhaustion)
    try:
        item_count = max(0, min(int(request.form.get("item_count", 0) or 0), 200))
    except (ValueError, TypeError):
        item_count = 0
    items_total = Decimal("0")
    for i in range(item_count):
        try:
            item_qty = Decimal(request.form.get(f"item_qty_{i}", "0") or "0")
            item_price = Decimal(request.form.get(f"item_price_{i}", "0") or "0")
        except (InvalidOperation, ValueError):
            continue
        item_amount = item_qty * item_price
        items_total += item_amount
        if item_amount > 0:
            invoice.items.append(InvoiceItem(
                item_number=request.form.get(f"item_number_{i}", "").strip() or None,
                description=request.form.get(f"item_desc_{i}", "").strip() or None,
                quantity=item_qty,
                weight=request.form.get(f"item_weight_{i}", "").strip() or None,
                unit_price=item_price,
                amount=item_amount,
            ))

    if item_count > 0 and items_total > 0 and items_total != amount:
        flash(f"Warning: line items total ${items_total:,.2f} doesn't match invoice amount ${amount:,.2f}.", "warning")

    try:
        # Lock the customer row FIRST for safe balance update
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        db.session.add(invoice)
        db.session.flush()  # invoice id for recompute
        recompute_customer(customer.id)

        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="invoice_added",
            description=f"Invoice ${amount:,.2f} added. Balance: ${customer.balance:,.2f}.",
        ))
        audit("invoice_added", f"Invoice ${amount:,.2f} for '{customer.name}'")
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("An invoice with that invoice number already exists.", "error")
        return redirect(url_for("customers.profile", id=id))
    except Exception:
        logging.exception("Invoice creation failed")
        db.session.rollback()
        flash("An error occurred while adding the invoice.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash(f"Invoice for ${amount:,.2f} added.", "success")
    return redirect(url_for("customers.profile", id=id))


@bp.route("/<int:id>/invoices/<int:invoice_id>/delete", methods=["POST"])
@login_required
@admin_required
def delete_invoice(id, invoice_id):
    """Delete an invoice and reverse the balance change."""
    invoice = db.get_or_404(Invoice, invoice_id)
    if invoice.customer_id != id:
        abort(404)

    try:
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()

        db.session.delete(invoice)
        db.session.flush()
        recompute_customer(customer.id)

        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="invoice_deleted",
            description=f"Invoice #{invoice.invoice_number or invoice.id} (${invoice.amount:,.2f}, {invoice.status}) deleted. Balance: ${customer.balance:,.2f}.",
        ))

        audit("invoice_deleted", f"Deleted invoice ${invoice.amount:,.2f} ({invoice.status}) for '{customer.name}'")
        db.session.commit()
    except Exception:
        logging.exception("Invoice deletion failed")
        db.session.rollback()
        flash("Failed to delete invoice.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash("Invoice deleted and balance adjusted.", "success")
    return redirect(url_for("customers.profile", id=id))


@bp.route("/<int:id>/invoices/<int:invoice_id>/void", methods=["POST"])
@login_required
@admin_required
def void_invoice(id, invoice_id):
    """Void an invoice. Reverses balance if unpaid, marks as void."""
    invoice = db.get_or_404(Invoice, invoice_id)
    if invoice.customer_id != id:
        abort(404)
    try:
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        db.session.refresh(invoice)
        if invoice.status == "void":
            flash("Invoice is already void.", "warning")
            return redirect(url_for("customers.profile", id=id))
        old_status = invoice.status

        invoice.status = "void"
        db.session.flush()
        recompute_customer(customer.id)

        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="invoice_voided",
            description=f"Invoice #{invoice.invoice_number or invoice.id} (${invoice.amount:,.2f}, was {old_status}) voided. Balance: ${customer.balance:,.2f}.",
        ))
        audit("invoice_voided", f"Voided invoice #{invoice.invoice_number or invoice.id} (${invoice.amount:,.2f}) for '{customer.name}'")
        db.session.commit()
    except Exception:
        logging.exception("Invoice void failed")
        db.session.rollback()
        flash("Failed to void invoice.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash(f"Invoice #{invoice.invoice_number or invoice.id} voided.", "success")
    return redirect(url_for("customers.profile", id=id))


@bp.route("/<int:id>/invoices/<int:invoice_id>/mark-paid", methods=["POST"])
@login_required
@staff_required
def mark_invoice_paid(id, invoice_id):
    """Mark an invoice as paid and reduce customer balance."""
    invoice = db.get_or_404(Invoice, invoice_id)
    if invoice.customer_id != id:
        abort(404)

    try:
        # Lock customer row first, then re-check invoice status inside the lock
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        db.session.refresh(invoice)
        if invoice.status in ("paid", "void"):
            flash("Invoice already paid." if invoice.status == "paid" else "Void invoice cannot be paid.", "warning")
            return redirect(url_for("customers.profile", id=id))
        previous_balance = customer.balance
        pay_type = request.form.get("payment_type", "cash")
        if pay_type not in VALID_PAYMENT_TYPES:
            pay_type = "other"

        # Derive the exact unpaid remainder on this invoice via FIFO replay so
        # partial payments and FIFO-shifted auto-invoices charge the exact amount due.
        payment_amount = invoice_remaining_amount(customer.id, invoice.id)

        # Record as a payment (only for the remaining amount)
        if payment_amount > 0:
            receipt_number = generate_receipt_number()
            new_payment = Payment(
                customer_id=customer.id,
                amount=payment_amount,
                amount_sold=Decimal("0"),
                payment_type=pay_type,
                receipt_number=receipt_number,
                previous_balance=previous_balance,
                notes=f"Invoice #{invoice.invoice_number or invoice.id} paid",
                recorded_by=current_user.id,
            )
            db.session.add(new_payment)
            db.session.flush()
            assert new_payment.id is not None, "Payment flush failed to generate ID"
        else:
            receipt_number = invoice.invoice_number or str(invoice.id)

        new_balance = recompute_customer(customer.id)

        db.session.add(ActivityLog(
            customer_id=customer.id,
            user_id=current_user.id,
            action="invoice_paid",
            description=f"Invoice #{invoice.invoice_number or invoice.id} paid. ${payment_amount:,.2f}. Balance: ${previous_balance:,.2f} → ${new_balance:,.2f}.",
        ))
        audit("invoice_paid", f"Invoice #{invoice.invoice_number or invoice.id} (${payment_amount:,.2f}) for '{customer.name}'")
        db.session.commit()
    except Exception:
        logging.exception("Invoice payment failed")
        db.session.rollback()
        flash("Failed to process payment.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash(f"Invoice paid. Invoice #{receipt_number}.", "success")
    return redirect(url_for("customers.profile", id=id))


# ---------------------------------------------------------------------------
# Notes (individual entries)
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/notes/add", methods=["POST"])
@login_required
@staff_required
def add_note_entry(id):
    """Add a note entry to a customer."""
    customer = db.get_or_404(Customer, id)
    text = request.form.get("text", "").strip()

    if not text:
        flash("Note cannot be empty.", "warning")
        return redirect(url_for("customers.profile", id=id))

    note = Note(
        customer_id=customer.id,
        user_id=current_user.id,
        text=text,
    )
    db.session.add(note)

    db.session.add(ActivityLog(
        customer_id=customer.id,
        user_id=current_user.id,
        action="note_added",
        description=text,
    ))
    db.session.commit()

    flash("Note added.", "success")
    return redirect(url_for("customers.profile", id=id))


@bp.route("/<int:id>/notes/<int:note_id>/delete", methods=["POST"])
@login_required
@staff_required
def delete_note(id, note_id):
    """Delete a note entry."""
    note = db.get_or_404(Note, note_id)
    if note.customer_id != id:
        abort(404)
    db.session.delete(note)
    db.session.commit()
    flash("Note deleted.", "success")
    return redirect(url_for("customers.profile", id=id))


# ---------------------------------------------------------------------------
# Balance Adjustment
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/adjust-balance", methods=["POST"])
@login_required
@admin_required
def adjust_balance(id):
    """Owner/admin: explicit balance adjustment via a real transaction (no raw set)."""
    direction = request.form.get("direction", "increase")
    if direction not in ("increase", "decrease"):
        flash("Invalid adjustment direction.", "error")
        return redirect(url_for("customers.profile", id=id))
    reason = request.form.get("reason", "").strip() or "Manual adjustment"
    try:
        amount = Decimal(request.form.get("amount", "0") or "0")
    except (InvalidOperation, ValueError):
        flash("Invalid amount.", "error")
        return redirect(url_for("customers.profile", id=id))
    if amount <= 0:
        flash("Amount must be greater than zero.", "error")
        return redirect(url_for("customers.profile", id=id))

    try:
        customer = db.session.query(Customer).filter_by(id=id).with_for_update().one()
        if direction == "decrease":
            db.session.add(Payment(
                customer_id=customer.id, amount=amount, amount_sold=Decimal("0"),
                payment_type="other", receipt_number=generate_receipt_number(),
                previous_balance=customer.balance, notes=f"Adjustment: {reason}",
                recorded_by=current_user.id,
                payment_date=datetime(PRE_SYSTEM_DATE.year, PRE_SYSTEM_DATE.month, PRE_SYSTEM_DATE.day, tzinfo=timezone.utc),
            ))
        else:
            db.session.add(Invoice(
                customer_id=customer.id, amount=amount, invoice_date=PRE_SYSTEM_DATE,
                status="unpaid", description=f"Adjustment: {reason}",
                created_by=current_user.id,
            ))
        db.session.flush()
        new_balance = recompute_customer(customer.id)
        db.session.add(ActivityLog(
            customer_id=customer.id, user_id=current_user.id, action="balance_adjusted",
            description=f"Balance {direction}d by ${amount:,.2f} ({reason}). Now ${new_balance:,.2f}.",
        ))
        audit("balance_adjusted", f"{direction} ${amount:,.2f} for '{customer.name}': {reason}")
        db.session.commit()
    except Exception:
        logging.exception("Balance adjustment failed")
        db.session.rollback()
        flash("An error occurred while adjusting the balance.", "error")
        return redirect(url_for("customers.profile", id=id))

    flash(f"Balance adjusted by ${amount:,.2f}.", "success")
    return redirect(url_for("customers.profile", id=id))


# Invoice PDF
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/invoices/<int:invoice_id>/pdf")
@login_required
def invoice_pdf(id, invoice_id):
    """Generate a PDF invoice with company logo."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    import os

    from xml.sax.saxutils import escape as xml_escape

    invoice = db.get_or_404(Invoice, invoice_id)
    if invoice.customer_id != id:
        abort(404)
    customer = db.get_or_404(Customer, id)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, topMargin=0.5 * inch, bottomMargin=0.5 * inch)
    styles = getSampleStyleSheet()
    elements = []

    # Logo
    logo_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "static", "img", "logo.png")
    if os.path.exists(logo_path):
        try:
            logo = Image(logo_path, width=1.2 * inch, height=1.2 * inch)
            logo.hAlign = "CENTER"
            elements.append(logo)
            elements.append(Spacer(1, 12))
        except Exception:
            pass

    # Title
    title_style = ParagraphStyle("InvTitle", parent=styles["Title"], fontSize=20, spaceAfter=6)
    elements.append(Paragraph("INVOICE", title_style))
    elements.append(Spacer(1, 12))

    # Invoice details
    detail_style = ParagraphStyle("Detail", parent=styles["Normal"], fontSize=11, spaceAfter=4)
    normal_center = ParagraphStyle("NormalCenter", parent=styles["Normal"], alignment=1)
    if invoice.invoice_number:
        elements.append(Paragraph(f"<b>Invoice #:</b> {xml_escape(invoice.invoice_number)}", detail_style))
    elements.append(Paragraph(f"<b>Date:</b> {format_date(invoice.invoice_date, '%B %d, %Y')}", detail_style))
    elements.append(Paragraph(f"<b>Status:</b> {invoice.status.upper()}", detail_style))
    if invoice.payment_type:
        elements.append(Paragraph(f"<b>Payment Type:</b> {invoice.payment_type.capitalize()}", detail_style))
    elements.append(Spacer(1, 16))

    # Customer info
    elements.append(Paragraph("<b>Bill To:</b>", detail_style))
    elements.append(Paragraph(xml_escape(customer.name), detail_style))
    if customer.address:
        elements.append(Paragraph(xml_escape(customer.address), detail_style))
    if customer.city:
        elements.append(Paragraph(xml_escape(customer.city), detail_style))
    if customer.phone:
        elements.append(Paragraph(xml_escape(customer.phone), detail_style))
    elements.append(Spacer(1, 20))

    # Line items table
    from decimal import Decimal as Dec
    line_items = invoice.items or []

    if line_items:
        data = [["Item #", "Description", "Qty", "Weight", "Unit Price", "Amount"]]
        subtotal = Dec("0")
        for item in line_items:
            data.append([
                item.item_number or "",
                item.description or "",
                f"{item.quantity:g}" if item.quantity else "",
                item.weight or "",
                f"${item.unit_price:,.2f}" if item.unit_price else "",
                f"${item.amount:,.2f}",
            ])
            subtotal += item.amount or Dec("0")

        total = invoice.amount

        data.append(["", "", "", "", "Total:", f"${total:,.2f}"])

        t = Table(data, colWidths=[0.8 * inch, 1.8 * inch, 0.6 * inch, 0.8 * inch, 1 * inch, 1 * inch], repeatRows=1)
        t.setStyle(TableStyle([
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 10),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#374151")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("ALIGN", (-2, 0), (-1, -1), "RIGHT"),
            ("ALIGN", (2, 0), (2, -1), "CENTER"),
            ("LINEBELOW", (0, 0), (-1, 0), 1, colors.HexColor("#4b5563")),
            ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#4b5563")),
            ("FONTNAME", (-2, -1), (-1, -1), "Helvetica-Bold"),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
    else:
        # Fallback: single-line invoice (e.g. from quick sale)
        total = invoice.amount

        data = [
            ["Description", "Amount"],
            [invoice.description or "Goods/Services", f"${invoice.amount:,.2f}"],
            ["", ""],
            ["Total", f"${total:,.2f}"],
        ]
        t = Table(data, colWidths=[4 * inch, 2 * inch])
        t.setStyle(TableStyle([
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 11),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#374151")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
            ("LINEBELOW", (0, 0), (-1, 0), 1, colors.HexColor("#4b5563")),
            ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#4b5563")),
            ("TOPPADDING", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ]))

    elements.append(t)
    elements.append(Spacer(1, 0.5 * inch))

    if invoice.status == "void":
        elements.append(Paragraph("THIS INVOICE HAS BEEN VOIDED", ParagraphStyle(
            "Void", parent=normal_center, fontSize=14, textColor=colors.red,
            fontName="Helvetica-Bold",
        )))
    elif invoice.status == "unpaid":
        elements.append(Paragraph(
            f"Balance owing: ${total:,.2f}. Please remit payment at your earliest convenience.",
            normal_center,
        ))
    else:
        elements.append(Paragraph("Thank you for your payment!", normal_center))

    doc.build(elements)
    buf.seek(0)

    import re
    safe_name = re.sub(r'[^\w-]', '_', customer.name)
    filename = f"invoice_{invoice.invoice_number or invoice.id}_{safe_name}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=False, download_name=filename)


# ---------------------------------------------------------------------------
# Payment receipt PDF
# ---------------------------------------------------------------------------

@bp.route("/<int:id>/payments/<int:payment_id>/pdf")
@login_required
def payment_receipt_pdf(id, payment_id):
    """Generate a PDF receipt for a single payment."""
    payment = db.get_or_404(Payment, payment_id)
    if payment.customer_id != id:
        abort(404)
    customer = db.get_or_404(Customer, id)

    pdf_bytes = generate_receipt_pdf(payment, customer)
    buf = io.BytesIO(pdf_bytes)

    import re
    safe_name = re.sub(r'[^\w-]', '_', customer.name)
    filename = f"{payment.receipt_number}_{safe_name}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=False, download_name=filename)


# ---------------------------------------------------------------------------
# Account Statement PDF + Email Statement / Receipt
# ---------------------------------------------------------------------------

_EMAIL_RE = None


def _is_valid_email(addr: str) -> bool:
    import re
    global _EMAIL_RE
    if _EMAIL_RE is None:
        _EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
    return bool(addr and len(addr) <= 254 and _EMAIL_RE.match(addr))


def _build_statement_pdf_response(customer, start_str="", end_str=""):
    """Build (Response, filename, period_label) for a customer's Account Statement PDF."""
    import re
    from app.recompute import _as_utc, _sort_key

    start_d = end_d = None
    try:
        start_d = date.fromisoformat(start_str) if start_str else None
    except ValueError:
        start_d = None
    try:
        end_d = date.fromisoformat(end_str) if end_str else None
    except ValueError:
        end_d = None
    if start_d and end_d and start_d > end_d:
        start_d, end_d = end_d, start_d

    invoices = Invoice.query.filter_by(customer_id=customer.id).all()
    payments = Payment.query.filter_by(customer_id=customer.id).all()

    events = [(_as_utc(inv.invoice_date), 0, inv.id, inv) for inv in invoices if inv.status != "void"]
    events += [(_as_utc(p.payment_date), 1, p.id, p) for p in payments]
    events.sort(key=_sort_key)

    running = Decimal("0.00")
    opening_balance = Decimal("0.00")
    total_billed = Decimal("0.00")
    total_paid = Decimal("0.00")
    rows = []

    for _dt, kind, _eid, obj in events:
        if kind == 0:
            ev_date = obj.invoice_date
            charge = obj.amount or Decimal("0.00")
            running += charge
            in_range = (start_d is None or ev_date >= start_d) and (end_d is None or ev_date <= end_d)
            if start_d and ev_date < start_d:
                opening_balance = running
            elif in_range:
                total_billed += charge
                ref = f"#{obj.invoice_number}" if obj.invoice_number else f"Inv #{obj.id}"
                desc = f"{ref} — {obj.description}" if obj.description else ref
                date_label = "Opening" if ev_date == PRE_SYSTEM_DATE else ev_date.strftime("%b %d, %Y")
                rows.append([date_label, desc, pdf_money(charge), "", pdf_money(running)])
        else:
            credit = obj.amount or Decimal("0.00")
            if credit <= 0:
                continue
            p_dt = obj.payment_date
            if p_dt.tzinfo is None:
                p_dt = p_dt.replace(tzinfo=timezone.utc)
            ev_date = PRE_SYSTEM_DATE if p_dt.date() == PRE_SYSTEM_DATE else p_dt.astimezone(TZ_DISPLAY).date()
            running = max(running - credit, Decimal("0.00"))
            in_range = (start_d is None or ev_date >= start_d) and (end_d is None or ev_date <= end_d)
            if start_d and ev_date < start_d:
                opening_balance = running
            elif in_range:
                total_paid += credit
                ptype = (obj.payment_type or "cash").capitalize()
                desc = f"Payment ({ptype}) — #{obj.receipt_number}"
                if obj.notes:
                    desc += f" · {obj.notes}"
                date_label = "Adjustment" if ev_date == PRE_SYSTEM_DATE else ev_date.strftime("%b %d, %Y")
                rows.append([date_label, desc, "", pdf_money(credit), pdf_money(running)])

    if start_d and opening_balance > 0:
        rows.insert(0, [start_d.strftime("%b %d, %Y"), "Balance Forward", "", "", pdf_money(opening_balance)])

    today = local_today()
    if start_d and end_d:
        period_label = f"{start_d.strftime('%B %d, %Y')} – {end_d.strftime('%B %d, %Y')}"
    elif start_d:
        period_label = f"From {start_d.strftime('%B %d, %Y')} to {today.strftime('%B %d, %Y')}"
    elif end_d:
        period_label = f"Through {end_d.strftime('%B %d, %Y')}"
    else:
        period_label = f"Full Account History (as of {today.strftime('%B %d, %Y')})"

    bill_to_parts = [customer.name]
    if customer.address:
        bill_to_parts.append(customer.address)
    if customer.city:
        bill_to_parts.append(customer.city)
    if customer.phone:
        bill_to_parts.append(customer.phone)
    heading = "Account Activity — " + " · ".join(bill_to_parts)

    balance_due = customer.balance or Decimal("0.00")
    safe_name = re.sub(r"[^\w-]", "_", customer.name)
    filename = f"statement_{safe_name}_{today.strftime('%Y%m%d')}.pdf"

    resp = generate_report_pdf(
        title=f"Account Statement — {customer.name}",
        period_label=period_label,
        generated_label=today.strftime("%B %d, %Y"),
        summary=[
            {"label": "Total Billed", "value": pdf_money(total_billed), "color": "ink"},
            {"label": "Total Paid", "value": pdf_money(total_paid), "color": "green"},
            {"label": "Balance Due", "value": pdf_money(balance_due), "color": "amber" if balance_due > 0 else "green"},
        ],
        sections=[{
            "heading": heading,
            "header": ["Date", "Description", "Charges", "Payments", "Balance"],
            "widths": [1.0, 3.3, 1.0, 1.0, 1.0],
            "align": ["left", "left", "right", "right", "right"],
            "rows": rows,
            "total": ["Total", "", pdf_money(total_billed), pdf_money(total_paid), pdf_money(balance_due)],
            "hilite": [(4, "amber" if balance_due > 0 else "green")],
            "empty": "No transactions in this period.",
        }],
        footer_note=(
            f"Balance due: {pdf_money(balance_due)}. Please remit payment at your earliest convenience."
            if balance_due > 0 else "Account is paid in full. Thank you for your business!"
        ),
        filename=filename,
    )
    return resp, filename, period_label


@bp.route("/<int:id>/statement.pdf")
@login_required
@staff_required
def statement_pdf(id):
    """Generate a branded Account Statement PDF for a customer."""
    customer = db.get_or_404(Customer, id)
    start_str = request.args.get("start_date", "").strip()
    end_str = request.args.get("end_date", "").strip()
    resp, _filename, _period = _build_statement_pdf_response(customer, start_str, end_str)
    return resp


@bp.route("/<int:id>/email-statement", methods=["POST"])
@login_required
@staff_required
@limiter.limit("15 per hour")
def email_statement(id):
    """Email a customer's Account Statement PDF via Resend."""
    from html import escape as html_escape
    from app.mail import MailError, send_email

    customer = db.get_or_404(Customer, id)
    recipient = request.form.get("email", "").strip()
    if not _is_valid_email(recipient):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("customers.profile", id=customer.id))

    today = local_today()
    range_preset = request.form.get("range", "all").strip()
    start_str = request.form.get("start_date", "").strip()
    end_str = request.form.get("end_date", "").strip()
    if not start_str and range_preset == "30d":
        start_str, end_str = (today - timedelta(days=30)).isoformat(), today.isoformat()
    elif not start_str and range_preset == "90d":
        start_str, end_str = (today - timedelta(days=90)).isoformat(), today.isoformat()
    elif not start_str and range_preset == "ytd":
        start_str, end_str = date(today.year, 1, 1).isoformat(), today.isoformat()

    resp, filename, period_label = _build_statement_pdf_response(customer, start_str, end_str)
    pdf_bytes = resp.get_data()
    balance_due = customer.balance or Decimal("0.00")

    subject = f"Account Statement — {customer.name} (Northern Sweet Supply)"
    safe_cust = html_escape(customer.name)
    safe_period = html_escape(period_label)
    html_body = (
        f"<p>Hello,</p>"
        f"<p>Please find attached the account statement for <strong>{safe_cust}</strong> "
        f"({safe_period}).</p>"
        f"<p><strong>Current Balance Due:</strong> {pdf_money(balance_due)}</p>"
        f"<p>Thank you for your business!<br>Northern Sweet Supply</p>"
    )
    text_body = (
        f"Hello,\n\n"
        f"Please find attached the account statement for {customer.name} ({period_label}).\n"
        f"Current Balance Due: {pdf_money(balance_due)}\n\n"
        f"Thank you for your business!\nNorthern Sweet Supply"
    )

    try:
        send_email(
            to=recipient,
            subject=subject,
            html=html_body,
            text=text_body,
            attachments=[(filename, pdf_bytes)],
        )
    except MailError as exc:
        logging.warning("Failed to email statement for customer #%s: %s", customer.id, exc)
        flash(f"Could not send email: {exc}", "error")
        return redirect(url_for("customers.profile", id=customer.id))

    db.session.add(ActivityLog(
        customer_id=customer.id,
        user_id=current_user.id,
        action="statement_emailed",
        description=f"Emailed Account Statement ({period_label}) to {recipient}",
    ))
    audit("statement_emailed", f"Emailed statement for '{customer.name}' to {recipient}")
    db.session.commit()
    flash(f"Statement emailed to {recipient}.", "success")
    return redirect(url_for("customers.profile", id=customer.id))


@bp.route("/<int:id>/payments/<int:payment_id>/email-receipt", methods=["POST"])
@login_required
@staff_required
@limiter.limit("20 per hour")
def email_receipt(id, payment_id):
    """Email a single payment receipt PDF via Resend."""
    import re
    from html import escape as html_escape
    from app.mail import MailError, send_email

    payment = db.get_or_404(Payment, payment_id)
    if payment.customer_id != id:
        abort(404)
    customer = db.get_or_404(Customer, id)

    recipient = request.form.get("email", "").strip()
    if not _is_valid_email(recipient):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("customers.profile", id=customer.id))

    pdf_bytes = generate_receipt_pdf(payment, customer)
    safe_name = re.sub(r"[^\w-]", "_", customer.name)
    filename = f"{payment.receipt_number}_{safe_name}.pdf"

    subject = f"Receipt #{payment.receipt_number} — Northern Sweet Supply"
    safe_cust = html_escape(customer.name)
    safe_rec = html_escape(payment.receipt_number or "")
    html_body = (
        f"<p>Hello,</p>"
        f"<p>Please find attached receipt <strong>#{safe_rec}</strong> for <strong>{safe_cust}</strong>.</p>"
        f"<p>Thank you for your business!<br>Northern Sweet Supply</p>"
    )
    text_body = (
        f"Hello,\n\n"
        f"Please find attached receipt #{payment.receipt_number} for {customer.name}.\n\n"
        f"Thank you for your business!\nNorthern Sweet Supply"
    )

    try:
        send_email(
            to=recipient,
            subject=subject,
            html=html_body,
            text=text_body,
            attachments=[(filename, pdf_bytes)],
        )
    except MailError as exc:
        logging.warning("Failed to email receipt #%s: %s", payment.id, exc)
        flash(f"Could not send email: {exc}", "error")
        return redirect(url_for("customers.profile", id=customer.id))

    db.session.add(ActivityLog(
        customer_id=customer.id,
        user_id=current_user.id,
        action="receipt_emailed",
        description=f"Emailed Receipt #{payment.receipt_number} to {recipient}",
    ))
    audit("receipt_emailed", f"Emailed receipt #{payment.receipt_number} for '{customer.name}' to {recipient}")
    db.session.commit()
    flash(f"Receipt #{payment.receipt_number} emailed to {recipient}.", "success")
    return redirect(url_for("customers.profile", id=customer.id))
