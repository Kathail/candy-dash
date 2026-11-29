"""One-time reconciliation: make stored balances reproducible by recompute.

For any customer whose stored balance differs from the recomputed balance,
insert one backdated balancing row dated before their earliest transaction
(outside every report window): an Invoice for a positive gap, a Payment for a
negative gap. No schema change.
"""

from datetime import datetime, timezone
from decimal import Decimal
import uuid

from app import db
from app.models import Customer, Invoice, Payment
from app.recompute import PRE_SYSTEM_DATE, recompute_customer


def _recon_receipt_number(customer_id):
    base = f"RECON-{customer_id}"
    if not Payment.query.filter_by(receipt_number=base).first():
        return base
    return f"RECON-{customer_id}-{uuid.uuid4().hex[:6].upper()}"


def reconcile_balances(apply=False):
    rows = []
    for c in Customer.query.all():
        stored = c.balance or Decimal("0")
        # Recompute mutates objects; discard mutations on dry run via rollback below.
        recomputed = recompute_customer(c.id)
        gap = (stored - recomputed).quantize(Decimal("0.01"))
        if gap == Decimal("0"):
            continue
        action = "opening invoice" if gap > 0 else "credit payment"
        rows.append({
            "customer_id": c.id, "name": c.name,
            "stored": stored.quantize(Decimal("0.01")),
            "recomputed": recomputed.quantize(Decimal("0.01")),
            "gap": gap, "action": action,
        })
        if apply:
            # Always backdate to PRE_SYSTEM_DATE (2000-01-01):
            # - Keeps opening invoices outside every active sales/HST report window.
            # - Triggers recompute._sort_key's sentinel so negative-gap credit
            #   payments sort to the end and actually absorb against open invoices.
            if gap > 0:
                db.session.add(Invoice(
                    customer_id=c.id, amount=gap, invoice_date=PRE_SYSTEM_DATE,
                    status="unpaid", description="Opening balance (reconciliation)",
                ))
            else:
                db.session.add(Payment(
                    customer_id=c.id, amount=-gap, amount_sold=Decimal("0"),
                    payment_type="other",
                    payment_date=datetime(
                        PRE_SYSTEM_DATE.year, PRE_SYSTEM_DATE.month, PRE_SYSTEM_DATE.day,
                        tzinfo=timezone.utc,
                    ),
                    receipt_number=_recon_receipt_number(c.id),
                    previous_balance=recomputed,
                    notes="Balance reconciliation",
                ))
            db.session.flush()
            recompute_customer(c.id)
    if apply:
        db.session.commit()
    else:
        db.session.rollback()  # discard recompute mutations from the dry run
    return rows
