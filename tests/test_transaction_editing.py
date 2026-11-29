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
    assert db.session.get(Invoice, inv.id).status == "void"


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


def test_edit_payment_amount_recomputes_and_syncs_invoice(app, db, env):
    from app.models import Payment, Invoice
    client, cid = env
    client.post(f"/customers/{cid}/payment",
                data={"amount_sold": "50", "amount_paid": "0", "payment_type": "cash"})
    pay = Payment.query.filter_by(customer_id=cid).first()
    assert _bal(db, cid) == Decimal("50.00")

    client.post(f"/customers/{cid}/edit-payment/{pay.id}",
                data={"amount_sold": "500", "amount_paid": "0", "payment_type": "cash",
                      "payment_date": "2026-02-01"})
    assert _bal(db, cid) == Decimal("500.00")
    # The linked auto-invoice amount is synced.
    inv = Invoice.query.filter_by(invoice_number=pay.receipt_number).one()
    assert inv.amount == Decimal("500.00")


def test_edit_payment_requires_admin(app, db):
    # Use bookkeeper role: not blocked by demo middleware, but not admin/owner,
    # so admin_required returns 403 directly.
    from app.models import User, Customer, Payment
    u = User(username="bkeeper", role="bookkeeper", is_active=True); u.set_password("pw")
    c = Customer(name="Acme", status="active", balance=Decimal("0"))
    db.session.add_all([u, c]); db.session.commit()
    p = Payment(customer_id=c.id, amount=Decimal("0"), amount_sold=Decimal("50"),
                receipt_number="X1", previous_balance=Decimal("0"))
    db.session.add(p); db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "bkeeper", "password": "pw"})
    resp = client.post(f"/customers/{c.id}/edit-payment/{p.id}",
                       data={"amount_sold": "999", "amount_paid": "0"})
    assert resp.status_code == 403


def test_edit_invoice_amount_recomputes(app, db, env):
    from app.models import Invoice
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "100", "invoice_date": "2026-02-01"})
    inv = Invoice.query.filter_by(customer_id=cid).first()
    client.post(f"/customers/{cid}/invoices/{inv.id}/edit",
                data={"amount": "175", "invoice_date": "2026-02-01"})
    assert _bal(db, cid) == Decimal("175.00")
    assert db.session.get(Invoice, inv.id).amount == Decimal("175.00")


def test_adjust_balance_increase_creates_invoice(app, db, env):
    client, cid = env
    client.post(f"/customers/{cid}/adjust-balance",
                data={"direction": "increase", "amount": "30", "reason": "missed charge"})
    assert _bal(db, cid) == Decimal("30.00")


def test_adjust_balance_decrease_creates_credit(app, db, env):
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "100", "invoice_date": "2026-02-01"})
    client.post(f"/customers/{cid}/adjust-balance",
                data={"direction": "decrease", "amount": "40", "reason": "goodwill"})
    assert _bal(db, cid) == Decimal("60.00")


def test_new_customer_opening_balance_creates_invoice(app, db):
    from app.models import User, Customer, Invoice
    u = User(username="boss", role="owner", is_active=True); u.set_password("pw")
    db.session.add(u); db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "boss", "password": "pw"})
    client.post("/customers/new",
                data={"name": "Opener", "status": "active", "balance": "200"})
    c = Customer.query.filter_by(name="Opener").one()
    assert c.balance == Decimal("200.00")
    inv = Invoice.query.filter_by(customer_id=c.id).one()
    assert inv.amount == Decimal("200.00") and "Opening balance" in (inv.description or "")


def test_edit_customer_ignores_balance_field(app, db, env):
    # Editing other fields must not let a raw balance through.
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "100", "invoice_date": "2026-02-01"})
    client.post(f"/customers/{cid}/edit",
                data={"name": "Renamed", "status": "active", "balance": "9999"})
    assert _bal(db, cid) == Decimal("100.00")  # unchanged by the raw field


def test_csv_import_opening_balance_creates_invoice(app, db):
    import io
    from app.models import User, Customer, Invoice
    u = User(username="boss", role="owner", is_active=True); u.set_password("pw")
    db.session.add(u); db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "boss", "password": "pw"})
    csv_data = "name,balance\nImported Co,150\n"
    client.post("/admin/import-csv", data={
        "csv_file": (io.BytesIO(csv_data.encode()), "c.csv"),
        "import_as": "customer", "mode": "create",
    }, content_type="multipart/form-data")
    c = Customer.query.filter_by(name="Imported Co").one()
    assert c.balance == Decimal("150.00")
    assert Invoice.query.filter_by(customer_id=c.id).count() == 1


def test_opening_balance_is_backdated(app, db):
    """Opening-balance invoice must be backdated to PRE_SYSTEM_DATE (outside any report window)."""
    from datetime import date
    from app.models import User, Customer, Invoice
    from app.recompute import PRE_SYSTEM_DATE
    u = User(username="boss", role="owner", is_active=True); u.set_password("pw")
    db.session.add(u); db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "boss", "password": "pw"})
    client.post("/customers/new",
                data={"name": "BackdateTest", "status": "active", "balance": "200"})
    c = Customer.query.filter_by(name="BackdateTest").one()
    inv = Invoice.query.filter_by(customer_id=c.id).one()
    assert inv.invoice_date == PRE_SYSTEM_DATE
    assert (date.today() - inv.invoice_date).days > 366
    assert c.balance == Decimal("200.00")


def test_adjustment_is_backdated(app, db, env):
    """Adjustment invoice (increase) and payment (decrease) must be backdated to PRE_SYSTEM_DATE."""
    from app.models import Invoice, Payment
    from app.recompute import PRE_SYSTEM_DATE
    client, cid = env

    # First create an invoice so decrease doesn't floor out
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "100", "invoice_date": "2026-02-01"})

    # Increase: creates an Invoice
    client.post(f"/customers/{cid}/adjust-balance",
                data={"direction": "increase", "amount": "50", "reason": "test"})
    inv = Invoice.query.filter_by(customer_id=cid, description="Adjustment: test").one()
    assert inv.invoice_date == PRE_SYSTEM_DATE

    # Decrease: creates a Payment
    client.post(f"/customers/{cid}/adjust-balance",
                data={"direction": "decrease", "amount": "20", "reason": "credit"})
    pay = Payment.query.filter_by(customer_id=cid).order_by(Payment.id.desc()).first()
    assert pay.payment_date.date() == PRE_SYSTEM_DATE


def test_adjust_balance_rejects_unknown_direction(app, db, env):
    """An unknown direction value must be rejected without creating any transaction."""
    from app.models import Invoice, Payment
    client, cid = env
    initial_count_inv = Invoice.query.filter_by(customer_id=cid).count()
    initial_count_pay = Payment.query.filter_by(customer_id=cid).count()

    resp = client.post(f"/customers/{cid}/adjust-balance",
                       data={"direction": "sideways", "amount": "99", "reason": "bad"})
    # Should redirect back to profile (302) without creating rows
    assert resp.status_code in (302, 200)
    assert Invoice.query.filter_by(customer_id=cid).count() == initial_count_inv
    assert Payment.query.filter_by(customer_id=cid).count() == initial_count_pay


def test_record_payment_dedupes_double_submit(app, db, env):
    """Two identical rapid submissions record only ONE transaction (double-post guard)."""
    from app.models import Payment, Invoice
    client, cid = env
    data = {"amount_sold": "100", "amount_paid": "0", "payment_type": "cash"}
    client.post(f"/customers/{cid}/payment", data=data)
    client.post(f"/customers/{cid}/payment", data=data)  # duplicate within the 10s window
    assert Payment.query.filter_by(customer_id=cid).count() == 1
    assert Invoice.query.filter_by(customer_id=cid).count() == 1
    assert _bal(db, cid) == Decimal("100.00")


def test_record_payment_allows_distinct_rapid_sales(app, db, env):
    """A DIFFERENT amount right after is NOT deduped (a real second sale)."""
    from app.models import Payment
    client, cid = env
    client.post(f"/customers/{cid}/payment", data={"amount_sold": "100", "amount_paid": "0", "payment_type": "cash"})
    client.post(f"/customers/{cid}/payment", data={"amount_sold": "40", "amount_paid": "0", "payment_type": "cash"})
    assert Payment.query.filter_by(customer_id=cid).count() == 2
    assert _bal(db, cid) == Decimal("140.00")
