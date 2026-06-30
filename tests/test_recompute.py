"""Tests for the balance/invoice recompute engine."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest


@pytest.fixture
def cust(app, db):
    from app.models import Customer
    c = Customer(name="Acme", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.commit()
    return c


def _inv(db, cid, amount, d, status="unpaid", number=None):
    from app.models import Invoice
    inv = Invoice(customer_id=cid, amount=Decimal(amount), invoice_date=d,
                  status=status, invoice_number=number)
    db.session.add(inv)
    db.session.flush()
    return inv


def _pay(db, cid, amount, dt, number, sold="0"):
    from app.models import Payment
    p = Payment(customer_id=cid, amount=Decimal(amount), amount_sold=Decimal(sold),
                payment_date=dt, receipt_number=number, previous_balance=Decimal("0"))
    db.session.add(p)
    db.session.flush()
    return p


def test_balance_is_invoices_minus_payments(app, db, cust):
    from app.recompute import recompute_customer
    _inv(db, cust.id, "100", date(2026, 1, 1), number="A")
    _inv(db, cust.id, "50", date(2026, 1, 2), number="B")
    _pay(db, cust.id, "30", datetime(2026, 1, 3, tzinfo=timezone.utc), "R1")
    bal = recompute_customer(cust.id)
    assert bal == Decimal("120.00")


def test_overpayment_is_forgiven_not_carried(app, db, cust):
    from app.recompute import recompute_customer
    from app.models import Invoice
    # Owe 100, pay 150 (forgive 50), then a NEW 40 invoice later.
    _inv(db, cust.id, "100", date(2026, 1, 1), number="A")
    _pay(db, cust.id, "150", datetime(2026, 1, 2, tzinfo=timezone.utc), "R1")
    _inv(db, cust.id, "40", date(2026, 1, 3), number="B")
    bal = recompute_customer(cust.id)
    # Forgiven, so the 40 stands as owed (not offset by prior overpayment).
    assert bal == Decimal("40.00")
    b = Invoice.query.filter_by(invoice_number="B").one()
    assert b.status == "unpaid"


def test_fifo_marks_oldest_paid(app, db, cust):
    from app.recompute import recompute_customer
    from app.models import Invoice
    _inv(db, cust.id, "100", date(2026, 1, 1), number="OLD")
    _inv(db, cust.id, "100", date(2026, 1, 2), number="NEW")
    _pay(db, cust.id, "100", datetime(2026, 1, 3, tzinfo=timezone.utc), "R1")
    recompute_customer(cust.id)
    assert Invoice.query.filter_by(invoice_number="OLD").one().status == "paid"
    assert Invoice.query.filter_by(invoice_number="NEW").one().status == "unpaid"


def test_void_invoice_excluded(app, db, cust):
    from app.recompute import recompute_customer
    from app.models import Invoice
    _inv(db, cust.id, "100", date(2026, 1, 1), number="A")
    _inv(db, cust.id, "999", date(2026, 1, 2), status="void", number="V")
    bal = recompute_customer(cust.id)
    assert bal == Decimal("100.00")
    assert Invoice.query.filter_by(invoice_number="V").one().status == "void"


def test_recompute_is_idempotent(app, db, cust):
    from app.recompute import recompute_customer
    _inv(db, cust.id, "100", date(2026, 1, 1), number="A")
    _pay(db, cust.id, "40", datetime(2026, 1, 2, tzinfo=timezone.utc), "R1")
    first = recompute_customer(cust.id)
    second = recompute_customer(cust.id)
    assert first == second == Decimal("60.00")


def test_same_instant_sale_and_payment_net(app, db, cust):
    from app.recompute import recompute_customer
    from app.models import Invoice
    # A sale and its full payment share a timestamp: invoice (debit) sorts first.
    t = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
    _inv(db, cust.id, "30", date(2026, 1, 5), number="S1")
    _pay(db, cust.id, "30", t, "S1", sold="30")
    bal = recompute_customer(cust.id)
    assert bal == Decimal("0.00")
    assert Invoice.query.filter_by(invoice_number="S1").one().status == "paid"


def test_record_payment_balance_matches_engine(app, db):
    """After record_payment, customer.balance equals a fresh recompute."""
    from app.models import User, Customer
    from app.recompute import recompute_customer

    u = User(username="boss", role="owner", is_active=True); u.set_password("pw")
    c = Customer(name="Acme", status="active", balance=Decimal("0"))
    db.session.add_all([u, c]); db.session.commit()

    client = app.test_client()
    client.post("/login", data={"username": "boss", "password": "pw"})
    client.post(f"/customers/{c.id}/payment",
                data={"amount_sold": "100", "amount_paid": "40", "payment_type": "cash"})

    from app.models import Customer as C
    stored = db.session.get(C, c.id).balance
    recomputed = recompute_customer(c.id)
    assert stored == recomputed == Decimal("60.00")
