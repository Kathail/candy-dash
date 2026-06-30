"""Regression tests for payment deletion balance restoration.

delete_payment must reverse ONLY the deleted payment's effect on the customer
balance, leaving any later activity intact. The old implementation restored the
absolute `previous_balance` snapshot, which silently erased every balance change
that happened after the deleted payment.
"""

from decimal import Decimal

import pytest


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def admin(app, db):
    from app.models import User
    u = User(username="boss", role="owner", is_active=True)
    u.set_password("pw")
    db.session.add(u)
    db.session.commit()
    return u


@pytest.fixture
def customer(app, db):
    from app.models import Customer
    c = Customer(name="Acme Sweets", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.commit()
    return c


def login(client):
    return client.post("/login", data={"username": "boss", "password": "pw"})


def record(client, cid, sold="0", paid="0"):
    return client.post(
        f"/customers/{cid}/payment",
        data={"amount_sold": sold, "amount_paid": paid, "payment_type": "cash"},
    )


def get_balance(db, cid):
    from app.models import Customer
    return db.session.get(Customer, cid).balance


def test_deleting_older_payment_preserves_later_activity(client, db, admin, customer):
    """The core bug: delete a fully-paid wash recorded before a later sale.

    Timeline:
      start balance .................. $0
      Payment A: sold $50, paid $50 .. balance $0   (net-zero wash)
      Payment B: sold $300, paid $0 .. balance $300 (customer owes $300)
      delete Payment A ............... balance MUST stay $300
    The snapshot restore would wrongly reset balance to A.previous_balance ($0).
    """
    from app.models import Payment

    login(client)
    cid = customer.id

    assert record(client, cid, sold="50", paid="50").status_code in (200, 302)
    assert record(client, cid, sold="300", paid="0").status_code in (200, 302)
    assert get_balance(db, cid) == Decimal("300.00")

    payment_a = (
        Payment.query.filter_by(customer_id=cid)
        .order_by(Payment.payment_date.asc())
        .first()
    )
    assert payment_a.amount_sold == Decimal("50.00")

    resp = client.post(f"/customers/{cid}/delete-payment/{payment_a.id}")
    assert resp.status_code in (200, 302)

    # A was a net-zero wash; removing it must leave the $300 owed intact.
    assert get_balance(db, cid) == Decimal("300.00")


def test_deleting_latest_payment_still_correct(client, db, admin, customer):
    """The simple case must keep working: delete the most recent payment."""
    from app.models import Payment

    login(client)
    cid = customer.id

    record(client, cid, sold="100", paid="0")   # balance 100
    record(client, cid, sold="0", paid="40")     # balance 60
    assert get_balance(db, cid) == Decimal("60.00")

    latest = (
        Payment.query.filter_by(customer_id=cid)
        .order_by(Payment.payment_date.desc())
        .first()
    )
    client.post(f"/customers/{cid}/delete-payment/{latest.id}")

    # Undo the $40 collection -> back to owing $100.
    assert get_balance(db, cid) == Decimal("100.00")
