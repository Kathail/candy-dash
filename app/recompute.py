"""Single source of truth for a customer's balance and invoice paid-status.

recompute_customer() replays a customer's invoices and payments in
chronological order to derive the balance (sum of non-void invoices minus
payments collected, progressively floored at 0 so overpayments are forgiven)
and re-marks every invoice paid/unpaid via oldest-first FIFO.

Caller contract:
  - Hold the Customer row lock (with_for_update) before calling.
  - Flush any newly-added Payment/Invoice rows first (they need ids).
  - The caller owns the surrounding transaction and commits.
"""

from datetime import datetime, timezone
from decimal import Decimal

from app import db
from app.models import Customer, Invoice, Payment


def _as_utc(value):
    """Normalize a date or datetime to a tz-aware UTC datetime for sorting."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)


def recompute_customer(customer_id):
    """Recompute balance + invoice statuses from history. Returns Decimal balance.

    Does not commit. Caller must hold the customer row lock and have flushed
    any newly-added rows.
    """
    customer = db.session.get(Customer, customer_id)
    if customer is None:
        return Decimal("0")

    invoices = Invoice.query.filter_by(customer_id=customer_id).all()
    payments = Payment.query.filter_by(customer_id=customer_id).all()

    # (sort_dt, kind, id) — on a date tie, debits (0) before credits (1).
    events = [(_as_utc(inv.invoice_date), 0, inv.id, inv) for inv in invoices]
    events += [(_as_utc(p.payment_date), 1, p.id, p) for p in payments]
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    running = Decimal("0")
    unpaid_queue = []  # FIFO of unpaid, non-void invoices

    for _dt, kind, _id, obj in events:
        if kind == 0:  # invoice
            if obj.status == "void":
                continue
            running += obj.amount
            obj.status = "unpaid"
            obj.payment_type = None
            obj.paid_by_payment_id = None
            unpaid_queue.append(obj)
        else:  # payment
            credit = obj.amount or Decimal("0")
            running = max(running - credit, Decimal("0"))
            while unpaid_queue and credit >= unpaid_queue[0].amount:
                inv = unpaid_queue.pop(0)
                inv.status = "paid"
                inv.payment_type = obj.payment_type
                inv.paid_by_payment_id = obj.id
                credit -= inv.amount

    customer.balance = running
    return running
