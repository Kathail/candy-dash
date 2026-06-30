"""Tests for invoice/payment editing and balance reconciliation via recompute."""
from decimal import Decimal
import pytest


@pytest.fixture
def env(app, db):
    from app.models import User, Customer
    u = User(username="boss", role="owner", is_active=True); u.set_password("pw")
    c = Customer(name="Acme", status="active", balance=Decimal("0"))
    db.session.add_all([u, c]); db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "boss", "password": "pw"})
    return client, c.id


def _bal(db, cid):
    from app.models import Customer
    return db.session.get(Customer, cid).balance


def test_add_invoice_increases_balance(app, db, env):
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "250", "invoice_date": "2026-02-01"})
    assert _bal(db, cid) == Decimal("250.00")


def test_void_invoice_removes_from_balance(app, db, env):
    from app.models import Invoice
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "250", "invoice_date": "2026-02-01"})
    inv = Invoice.query.filter_by(customer_id=cid).first()
    client.post(f"/customers/{cid}/invoices/{inv.id}/void")
    assert _bal(db, cid) == Decimal("0.00")
    assert Invoice.query.get(inv.id).status == "void"


def test_mark_invoice_paid_reduces_balance(app, db, env):
    from app.models import Invoice
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "80", "invoice_date": "2026-02-01"})
    inv = Invoice.query.filter_by(customer_id=cid).first()
    client.post(f"/customers/{cid}/invoices/{inv.id}/mark-paid",
                data={"payment_type": "cash"})
    assert _bal(db, cid) == Decimal("0.00")


def test_route_complete_stop_payment_uses_recompute(app, db):
    from datetime import date
    from app.models import User, Customer, RouteStop
    u = User(username="boss", role="owner", is_active=True); u.set_password("pw")
    c = Customer(name="Acme", status="active", balance=Decimal("0"))
    db.session.add_all([u, c]); db.session.commit()
    stop = RouteStop(customer_id=c.id, route_date=date(2026, 2, 1), sequence=0)
    db.session.add(stop); db.session.commit()

    client = app.test_client()
    client.post("/login", data={"username": "boss", "password": "pw"})
    client.post(f"/route/stop/{stop.id}/complete",
                data={"amount_sold": "100", "amount": "30", "payment_type": "cash"})
    from app.models import Customer as C
    assert db.session.get(C, c.id).balance == Decimal("70.00")
