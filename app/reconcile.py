"""One-time reconciliation: make stored balances reproducible by recompute.

For any customer whose stored balance differs from the recomputed balance,
insert one backdated balancing row dated before their earliest transaction
(outside every report window): an Invoice for a positive gap, a Payment for a
negative gap. No schema change.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app import db
from app.models import Customer, Invoice, Payment
from app.recompute import recompute_customer


def _earliest_date(customer_id):
    inv_dates = [i.invoice_date for i in
                 Invoice.query.filter_by(customer_id=customer_id).all()]
    pay_dates = [p.payment_date.date() if hasattr(p.payment_date, "date") else p.payment_date
                 for p in Payment.query.filter_by(customer_id=customer_id).all()]
    all_dates = [d for d in inv_dates + pay_dates if d is not None]
    return (min(all_dates) - timedelta(days=1)) if all_dates else date(2000, 1, 1)


def reconcile_balances(apply=False):
    rows = []
    for c in Customer.query.all():
        stored = c.balance or Decimal("0")
        # Recompute mutates objects; do it on a copy of intent only when applying.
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
            backdate = _earliest_date(c.id)
            if gap > 0:
                db.session.add(Invoice(
                    customer_id=c.id, amount=gap, invoice_date=backdate,
                    status="unpaid", description="Opening balance (reconciliation)",
                ))
            else:
                db.session.add(Payment(
                    customer_id=c.id, amount=-gap, amount_sold=Decimal("0"),
                    payment_type="other",
                    payment_date=datetime(backdate.year, backdate.month, backdate.day, tzinfo=timezone.utc),
                    receipt_number=f"RECON-{c.id}", previous_balance=recomputed,
                    notes="Balance reconciliation",
                ))
            db.session.flush()
            recompute_customer(c.id)
    if apply:
        db.session.commit()
    else:
        db.session.rollback()  # discard recompute mutations from the dry run
    return rows
