"""Tests for one-time balance reconciliation."""
from datetime import date
from decimal import Decimal
import pytest


@pytest.fixture
def cust_with_typed_balance(app, db):
    # Balance typed directly, not backed by any invoice/payment.
    from app.models import Customer
    c = Customer(name="Legacy", status="active", balance=Decimal("200"))
    db.session.add(c); db.session.commit()
    return c


def test_dry_run_reports_gap_without_writing(app, db, cust_with_typed_balance):
    from app.reconcile import reconcile_balances
    from app.models import Invoice
    rows = reconcile_balances(apply=False)
    assert any(r["customer_id"] == cust_with_typed_balance.id
               and r["gap"] == Decimal("200.00") for r in rows)
    assert Invoice.query.count() == 0  # nothing written


def test_apply_creates_backdated_invoice_and_preserves_balance(app, db, cust_with_typed_balance):
    from app.reconcile import reconcile_balances
    from app.recompute import recompute_customer
    from app.models import Invoice, Customer
    reconcile_balances(apply=True)
    inv = Invoice.query.filter_by(customer_id=cust_with_typed_balance.id).one()
    assert inv.amount == Decimal("200.00")
    assert "Opening balance" in (inv.description or "")
    # Recompute now reproduces the original balance exactly.
    assert recompute_customer(cust_with_typed_balance.id) == Decimal("200.00")
    assert db.session.get(Customer, cust_with_typed_balance.id).balance == Decimal("200.00")
