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

from datetime import date, datetime, timezone
from decimal import Decimal

from app import db
from app.models import Customer, Invoice, Payment

# Opening-balance and manual-adjustment transactions are backdated to this
# pre-system date so they fall outside every dated sales/collections report
# window (reports cap ranges at 366 days). An opening balance/adjustment is
# neither a sale nor a collection.
PRE_SYSTEM_DATE = date(2000, 1, 1)

# Sentinel used to sort PRE_SYSTEM_DATE *payments* (decrease adjustments) to
# the end of the event stream so their credit absorbs against invoices
# accumulated from regular operations. PRE_SYSTEM_DATE *invoices* (opening
# balances / increase adjustments) keep their real sort position (beginning).
_PRE_SYSTEM_DATE_UTC = datetime(2000, 1, 1, tzinfo=timezone.utc)
_SORT_END_UTC = datetime(9999, 12, 31, tzinfo=timezone.utc)


def _as_utc(value):
    """Normalize a date or datetime to a tz-aware UTC datetime for sorting."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)


def _sort_key(event):
    """Sort key for replay events.

    On a normal date: invoices (kind=0) before payments (kind=1), then by id.
    Special case: PRE_SYSTEM_DATE payments sort to the very end so that
    decrease-adjustment credits absorb against balances built up from regular
    invoices (otherwise they arrive before any invoice and get floored to 0).
    """
    dt, kind, id_, _obj = event
    if kind == 1 and dt == _PRE_SYSTEM_DATE_UTC:
        return (_SORT_END_UTC, kind, id_)
    return (dt, kind, id_)


def _replay(customer_id, mutate=False):
    """Replay a customer's invoices and payments chronologically.

    Tracks remaining unpaid amounts per invoice so cumulative partial payments
    mark an invoice paid once fully covered, while excess overpayment above all
    open invoices is forgiven (not carried forward to future invoices).

    Returns (running_balance, unpaid_remaining_by_inv_id, balance_after_payment_id).
    """
    invoices = Invoice.query.filter_by(customer_id=customer_id).all()
    payments = Payment.query.filter_by(customer_id=customer_id).all()

    # (sort_dt, kind, id) — on a date tie, debits (0) before credits (1).
    # PRE_SYSTEM_DATE payments sort to the end (see _sort_key).
    events = [(_as_utc(inv.invoice_date), 0, inv.id, inv) for inv in invoices]
    events += [(_as_utc(p.payment_date), 1, p.id, p) for p in payments]
    events.sort(key=_sort_key)

    running = Decimal("0")
    unpaid_queue = []  # FIFO of [invoice, remaining_amount]
    balance_after_payment = {}

    for _dt, kind, _id, obj in events:
        if kind == 0:  # invoice
            if obj.status == "void":
                continue
            running += obj.amount
            if mutate:
                obj.status = "unpaid"
                obj.payment_type = None
                obj.paid_by_payment_id = None
            unpaid_queue.append([obj, obj.amount])
        else:  # payment
            credit = obj.amount or Decimal("0")
            running = max(running - credit, Decimal("0"))
            while unpaid_queue and credit > Decimal("0"):
                inv, remaining = unpaid_queue[0]
                if credit >= remaining:
                    unpaid_queue.pop(0)
                    if mutate:
                        inv.status = "paid"
                        inv.payment_type = obj.payment_type
                        inv.paid_by_payment_id = obj.id
                    credit -= remaining
                else:
                    unpaid_queue[0][1] = remaining - credit
                    credit = Decimal("0")
            balance_after_payment[obj.id] = running

    remaining_by_inv = {inv.id: rem for inv, rem in unpaid_queue}
    return running, remaining_by_inv, balance_after_payment


def recompute_customer(customer_id):
    """Recompute balance + invoice statuses from history. Returns Decimal balance.

    Does not commit. Caller must hold the customer row lock and have flushed
    any newly-added rows.
    """
    customer = db.session.get(Customer, customer_id)
    if customer is None:
        return Decimal("0")

    running, _remaining_by_inv, _balance_after = _replay(customer_id, mutate=True)
    customer.balance = running
    return running


def invoice_remaining_amount(customer_id, invoice_id):
    """Return the exact unpaid Decimal remaining on `invoice_id` without mutating DB state."""
    _running, remaining_by_inv, _balance_after = _replay(customer_id, mutate=False)
    return remaining_by_inv.get(invoice_id, Decimal("0"))


def payment_running_balances(customer_id):
    """Return {payment_id: balance_after} from a read-only chronological replay."""
    _running, _remaining_by_inv, balance_after = _replay(customer_id, mutate=False)
    return balance_after
