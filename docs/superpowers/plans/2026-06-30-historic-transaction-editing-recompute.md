# Historic Transaction Editing + Balance Recompute — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let owner/admin edit, delete, and backdate historic transactions and have the customer balance, invoice paid-status, and reports always reconcile — by deriving balance from transaction history with a single recompute engine.

**Architecture:** Introduce `recompute_customer(id)` as the only code that sets `Customer.balance` and invoice paid-status. It replays a customer's invoices and payments chronologically (debits before credits on a tie), progressively flooring at 0 (overpayments forgiven), and re-marks invoices paid oldest-first (FIFO). Every existing write path is refactored to call it; new edit endpoints and a one-time reconciliation CLI build on it. No schema migration.

**Tech Stack:** Flask 3.x, SQLAlchemy 2.x, pytest, Decimal money, existing `payments`/`invoices` tables.

**Spec:** `docs/superpowers/specs/2026-06-30-historic-transaction-editing-recompute-design.md`

## Global Constraints

- No database schema change. Do not create Alembic migrations or add/alter columns. (Spec §8)
- Money is always `Decimal`; never mix with float. Compare/accumulate with `Decimal("0")`.
- Overpayments are **forgiven**, not carried as credit. Floor progressively per payment. (Spec §4)
- Sales/owed come from `Invoice` rows; the engine ignores `Payment.amount_sold` for balance. (Spec §4)
- Void invoices are never modified by the engine and are excluded from owed + FIFO. (Spec §4, §9)
- All balance mutations happen inside the existing `with_for_update()` customer row lock; the caller commits. (Spec §4)
- Edit/delete/adjust endpoints are owner/admin only (reuse the `@admin_required` decorator from `app/helpers.py`). (Spec §5)
- Every edit/delete/adjust writes an `ActivityLog` row and calls `audit()` with a before→after description. (Spec §2, §5)
- Run the full suite with `.venv/bin/python -m pytest tests/ -q` and keep it green. Never push; the app is live (CLAUDE.md).

---

## File Structure

- **Create** `app/recompute.py` — the recompute engine. Single responsibility: derive balance + invoice status from history.
- **Create** `app/reconcile.py` — one-time reconciliation logic (compute gaps, create backdated balancing rows).
- **Create** `tests/test_recompute.py`, `tests/test_reconcile.py`, `tests/test_transaction_editing.py`.
- **Modify** `app/routes/customers.py` — refactor `record_payment`, `delete_payment`, `add_invoice`, `delete_invoice`, `void_invoice`, `mark_invoice_paid` to call recompute; add `edit_payment`, `edit_invoice`, `adjust_balance`; change `new`/`edit` for opening-balance-as-invoice and remove raw balance-set.
- **Modify** `app/routes/route.py` — refactor `complete_stop` to call recompute.
- **Modify** `app/routes/admin.py` — CSV import opening balance becomes a backdated invoice; remove raw balance-set.
- **Modify** `app/cli.py` — register `reconcile-balances` command.
- **Modify** `templates/customer_profile.html` — edit (pencil) action + inline edit form per timeline row.
- **Modify** `templates/customer_form.html` — relabel the balance field to "Opening balance" (new only); make it read-only/removed on edit.

---

## Task 1: Recompute engine

**Files:**
- Create: `app/recompute.py`
- Test: `tests/test_recompute.py`

**Interfaces:**
- Produces: `recompute_customer(customer_id) -> Decimal` — recomputes and sets `Customer.balance` and every non-void `Invoice.status` / `payment_type` / `paid_by_payment_id` for that customer from history; returns the new balance; does NOT commit. Caller must hold the customer row lock and have flushed any new rows.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_recompute.py`:

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_recompute.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.recompute'`.

- [ ] **Step 3: Write the engine**

Create `app/recompute.py`:

```python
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
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_recompute.py -q`
Expected: PASS (6 passed).

- [ ] **Step 5: Commit**

```bash
git add app/recompute.py tests/test_recompute.py
git commit -m "feat: balance/invoice recompute engine"
```

---

## Task 2: Refactor `record_payment` to use recompute

**Files:**
- Modify: `app/routes/customers.py` (`record_payment`, ~lines 433–515)
- Test: `tests/test_recompute.py` (add equivalence test)

**Interfaces:**
- Consumes: `recompute_customer` from Task 1.

- [ ] **Step 1: Add the import**

At the top of `app/routes/customers.py`, with the other `from app...` imports, add:

```python
from app.recompute import recompute_customer
```

- [ ] **Step 2: Write the failing equivalence test**

Append to `tests/test_recompute.py`:

```python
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
```

- [ ] **Step 3: Run it to verify current behavior (should already pass)**

Run: `.venv/bin/python -m pytest tests/test_recompute.py::test_record_payment_balance_matches_engine -q`
Expected: PASS (the imperative path currently produces 60.00). This test guards the refactor.

- [ ] **Step 4: Replace the balance math + FIFO block with recompute**

In `record_payment`, replace the block that starts at `new_balance = previous_balance + amount_sold - amount_paid` and runs through the end of the FIFO `if amount_paid > 0:` loop (the section that sets `customer.balance`, creates the invoice with computed `status`, and marks unpaid invoices FIFO) with:

```python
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
                invoice_date=date.today(),
                description=notes,
                payment_type=payment_type,
                status="unpaid",
                created_by=current_user.id,
            ))

        db.session.flush()  # ids for recompute
        assert payment.id is not None, "Payment flush failed to generate ID"

        new_balance = recompute_customer(customer.id)
```

Leave the existing `previous_balance = customer.balance` line, the `ActivityLog`/`audit` block, and `db.session.commit()` that follow. The `desc` line that references `new_balance` continues to work (it's now the recomputed value).

- [ ] **Step 5: Run the full suite**

Run: `.venv/bin/python -m pytest tests/ -q`
Expected: PASS (all green, including `test_payment_deletion.py` and the equivalence test).

- [ ] **Step 6: Commit**

```bash
git add app/routes/customers.py tests/test_recompute.py
git commit -m "refactor: record_payment derives balance via recompute"
```

---

## Task 3: Refactor `delete_payment` to use recompute

**Files:**
- Modify: `app/routes/customers.py` (`delete_payment`, ~lines 543–578)

**Interfaces:**
- Consumes: `recompute_customer`.

- [ ] **Step 1: Replace the manual reversal with recompute**

In `delete_payment`, replace the block from `reversed_balance = customer.balance - ...` through the end of the `for inv in fifo_marked:` loop (the inverse-delta line and the manual FIFO revert) with:

```python
        # Delete the auto-created sale invoice that shares this receipt number.
        auto_invoice = Invoice.query.filter_by(
            customer_id=customer.id, invoice_number=payment.receipt_number
        ).first()
        if auto_invoice:
            db.session.delete(auto_invoice)

        db.session.delete(payment)
        db.session.flush()

        # Re-derive balance + invoice statuses from the remaining history.
        recompute_customer(customer.id)
```

Remove the now-duplicate `auto_invoice` deletion that previously followed (delete only one copy), and keep the `ActivityLog` + `audit` + `db.session.delete(payment)` ordering coherent: `payment` is deleted before flush above, so move the `ActivityLog`/`audit` lines that reference `payment.receipt_number`/`payment.amount` to BEFORE the `db.session.delete(payment)` call. The final `db.session.commit()` stays.

- [ ] **Step 2: Run the deletion regression tests**

Run: `.venv/bin/python -m pytest tests/test_payment_deletion.py -q`
Expected: PASS (2 passed). The net-zero-wash and latest-payment cases still hold via recompute.

- [ ] **Step 3: Run the full suite**

Run: `.venv/bin/python -m pytest tests/ -q`
Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add app/routes/customers.py
git commit -m "refactor: delete_payment derives balance via recompute"
```

---

## Task 4: Refactor `add_invoice`, `delete_invoice`, `void_invoice` to use recompute

**Files:**
- Modify: `app/routes/customers.py` (`add_invoice` ~738, `delete_invoice` ~773, `void_invoice` ~813)

**Interfaces:**
- Consumes: `recompute_customer`.

- [ ] **Step 1: `add_invoice`** — replace the line `customer.balance = customer.balance + amount` with:

```python
        db.session.flush()  # invoice id for recompute
        recompute_customer(customer.id)
```

(The `db.session.add(invoice)` line stays just above; the `ActivityLog` line that prints `customer.balance` now reflects the recomputed value.)

- [ ] **Step 2: `delete_invoice`** — replace the line `customer.balance = max(customer.balance - invoice.amount, Decimal("0"))` with:

```python
        db.session.delete(invoice)
        db.session.flush()
        recompute_customer(customer.id)
```

If the function already calls `db.session.delete(invoice)` elsewhere, keep only one delete call (immediately before the flush above).

- [ ] **Step 3: `void_invoice`** — replace the line `customer.balance = max(customer.balance - invoice.amount, Decimal("0"))` and the adjacent `invoice.paid_by_payment_id = None` reset with:

```python
        invoice.status = "void"
        db.session.flush()
        recompute_customer(customer.id)
```

Keep the existing `old_status` capture and `ActivityLog`/`audit` lines.

- [ ] **Step 4: Write tests**

Append to `tests/test_transaction_editing.py` (create the file with this header if absent):

```python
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
```

- [ ] **Step 5: Run tests**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py tests/ -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add app/routes/customers.py tests/test_transaction_editing.py
git commit -m "refactor: invoice add/delete/void derive balance via recompute"
```

---

## Task 5: Refactor `mark_invoice_paid` to use recompute

**Files:**
- Modify: `app/routes/customers.py` (`mark_invoice_paid`, ~lines 848–912)

**Interfaces:**
- Consumes: `recompute_customer`.

- [ ] **Step 1: Replace the manual balance math with recompute**

Keep the existing `previous_balance`, `existing_payment`, and `remaining`/`payment_amount` computation (it correctly sizes the collection for auto-created vs manual invoices). Replace the two `customer.balance = max(previous_balance - ..., Decimal("0"))` assignments with nothing (delete them), and after the `Payment` is created + flushed (the existing `db.session.flush()` / `assert new_payment.id` block), replace the manual `invoice.status = "paid"` / `invoice.paid_by_payment_id = new_payment.id` lines with:

```python
        db.session.flush()
        recompute_customer(customer.id)
```

So the flow becomes: compute `payment_amount`; if `payment_amount > 0`, create the `Payment(amount=payment_amount, amount_sold=Decimal("0"), ...)`, add, flush, recompute. Recompute re-derives which invoice shows paid (oldest-first FIFO) and the balance. Keep the `ActivityLog`/`audit`/`commit`.

- [ ] **Step 2: Write the test**

Append to `tests/test_transaction_editing.py`:

```python
def test_mark_invoice_paid_reduces_balance(app, db, env):
    from app.models import Invoice
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "80", "invoice_date": "2026-02-01"})
    inv = Invoice.query.filter_by(customer_id=cid).first()
    client.post(f"/customers/{cid}/invoices/{inv.id}/mark-paid",
                data={"payment_type": "cash"})
    assert _bal(db, cid) == Decimal("0.00")
```

- [ ] **Step 3: Run the suite**

Run: `.venv/bin/python -m pytest tests/ -q`
Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add app/routes/customers.py tests/test_transaction_editing.py
git commit -m "refactor: mark_invoice_paid derives balance via recompute"
```

---

## Task 6: Refactor route `complete_stop` to use recompute

**Files:**
- Modify: `app/routes/route.py` (`complete_stop`, ~lines 173–227)

**Interfaces:**
- Consumes: `recompute_customer`.

- [ ] **Step 1: Add the import** at the top of `app/routes/route.py`:

```python
from app.recompute import recompute_customer
```

- [ ] **Step 2: Replace the balance math + FIFO block**

Replace the lines from `new_balance = previous_balance + amount_sold - amount_paid` through the end of the FIFO `if amount_paid > 0:` loop with:

```python
            payment = Payment(
                customer_id=customer.id,
                amount=amount_paid,
                amount_sold=amount_sold,
                payment_type=payment_type,
                payment_date=datetime.now(timezone.utc),
                receipt_number=receipt_number,
                previous_balance=previous_balance,
                notes=request.form.get("payment_notes", "").strip() or None,
                recorded_by=current_user.id,
            )
            db.session.add(payment)

            if amount_sold > 0:
                db.session.add(Invoice(
                    customer_id=customer.id,
                    invoice_number=receipt_number,
                    amount=amount_sold,
                    invoice_date=date.today(),
                    description=request.form.get("payment_notes", "").strip() or None,
                    payment_type=payment_type,
                    status="unpaid",
                    created_by=current_user.id,
                ))

            db.session.flush()
            assert payment.id is not None, "Payment flush failed to generate ID"
            recompute_customer(customer.id)
```

This removes the duplicate `Payment`/`Invoice` creation that previously followed and the manual FIFO loop. Keep the overpayment `flash` (compute it from `previous_balance + amount_sold - amount_paid < 0` before creating the payment), the `ActivityLog`/`audit`, and the outer `commit`. Ensure `date` and `datetime, timezone` are imported in `route.py` (add if missing).

- [ ] **Step 3: Write the test**

Append to `tests/test_transaction_editing.py`:

```python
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
```

(Confirm the route URL prefix: the blueprint is registered under `/route`. Adjust the path if `app/routes/__init__.py` uses a different prefix.)

- [ ] **Step 4: Run the suite**

Run: `.venv/bin/python -m pytest tests/ -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/routes/route.py tests/test_transaction_editing.py
git commit -m "refactor: route complete_stop derives balance via recompute"
```

---

## Task 7: Reconciliation module + CLI command

**Files:**
- Create: `app/reconcile.py`
- Modify: `app/cli.py`
- Test: `tests/test_reconcile.py`

**Interfaces:**
- Consumes: `recompute_customer`.
- Produces: `reconcile_balances(apply=False) -> list[dict]` — returns one row per customer whose stored balance differs from the recomputed balance: `{"customer_id", "name", "stored", "recomputed", "gap", "action"}`. When `apply=True`, inserts one backdated balancing row per gap and commits, leaving stored balance unchanged after a final recompute.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_reconcile.py`:

```python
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
```

- [ ] **Step 2: Run to verify failure**

Run: `.venv/bin/python -m pytest tests/test_reconcile.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.reconcile'`.

- [ ] **Step 3: Write the module**

Create `app/reconcile.py`:

```python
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
```

Note: the dry run calls `recompute_customer`, which mutates in-session objects; the final `db.session.rollback()` discards those so a dry run writes nothing.

- [ ] **Step 4: Register the CLI command**

In `app/cli.py`, inside `register_cli(app)`, add:

```python
    @app.cli.command("reconcile-balances")
    @click.option("--apply", is_flag=True, help="Write balancing rows (default: dry run).")
    def reconcile_balances_cmd(apply):
        """Make stored balances reproducible by the recompute engine."""
        from app.reconcile import reconcile_balances
        rows = reconcile_balances(apply=apply)
        if not rows:
            click.echo("All balances already reconcile. Nothing to do.")
            return
        click.echo(f"{'APPLIED' if apply else 'DRY RUN'} — {len(rows)} customer(s):")
        for r in rows:
            click.echo(f"  #{r['customer_id']} {r['name']}: stored {r['stored']} "
                       f"vs recomputed {r['recomputed']} → {r['action']} {abs(r['gap'])}")
        if not apply:
            click.echo("Re-run with --apply to write these rows.")
```

Ensure `import click` is present at the top of `app/cli.py` (add if missing).

- [ ] **Step 5: Run tests**

Run: `.venv/bin/python -m pytest tests/test_reconcile.py -q`
Expected: PASS (2 passed).

- [ ] **Step 6: Commit**

```bash
git add app/reconcile.py app/cli.py tests/test_reconcile.py
git commit -m "feat: reconcile-balances command makes balances transaction-backed"
```

---

## Task 8: `edit_payment` endpoint

**Files:**
- Modify: `app/routes/customers.py` (new route after `delete_payment`)
- Test: `tests/test_transaction_editing.py`

**Interfaces:**
- Consumes: `recompute_customer`, `@admin_required`, `VALID_PAYMENT_TYPES`.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_transaction_editing.py`:

```python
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
    from app.models import User, Customer, Payment
    u = User(username="demo", role="demo", is_active=True); u.set_password("pw")
    c = Customer(name="Acme", status="active", balance=Decimal("0"))
    db.session.add_all([u, c]); db.session.commit()
    p = Payment(customer_id=c.id, amount=Decimal("0"), amount_sold=Decimal("50"),
                receipt_number="X1", previous_balance=Decimal("0"))
    db.session.add(p); db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "demo", "password": "pw"})
    resp = client.post(f"/customers/{c.id}/edit-payment/{p.id}",
                       data={"amount_sold": "999", "amount_paid": "0"})
    assert resp.status_code == 403
```

- [ ] **Step 2: Run to verify failure**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py::test_edit_payment_amount_recomputes_and_syncs_invoice -q`
Expected: FAIL (404 — route not defined).

- [ ] **Step 3: Add the endpoint**

In `app/routes/customers.py`, after `delete_payment`, add:

```python
@bp.route("/<int:id>/edit-payment/<int:payment_id>", methods=["POST"])
@login_required
@admin_required
def edit_payment(id, payment_id):
    """Owner/admin: edit a historic payment, then recompute."""
    payment = Payment.query.get_or_404(payment_id)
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

    payment_type = request.form.get("payment_type", payment.payment_type or "cash").strip()
    if payment_type not in VALID_PAYMENT_TYPES:
        payment_type = "other"

    date_str = request.form.get("payment_date", "").strip()
    new_date = payment.payment_date
    if date_str:
        try:
            new_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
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
                auto_invoice.invoice_date = new_date.date()
            else:
                db.session.add(Invoice(
                    customer_id=customer.id, invoice_number=payment.receipt_number,
                    amount=new_sold, invoice_date=new_date.date(),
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
```

Confirm `datetime`, `timezone` are imported at the top of `customers.py` (the file already imports `date`; add `from datetime import datetime, timezone, date` consolidation if needed).

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/routes/customers.py tests/test_transaction_editing.py
git commit -m "feat: edit_payment endpoint with recompute + invoice sync"
```

---

## Task 9: `edit_invoice` endpoint

**Files:**
- Modify: `app/routes/customers.py`
- Test: `tests/test_transaction_editing.py`

**Interfaces:**
- Consumes: `recompute_customer`, `@admin_required`.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_transaction_editing.py`:

```python
def test_edit_invoice_amount_recomputes(app, db, env):
    from app.models import Invoice
    client, cid = env
    client.post(f"/customers/{cid}/invoices/add",
                data={"amount": "100", "invoice_date": "2026-02-01"})
    inv = Invoice.query.filter_by(customer_id=cid).first()
    client.post(f"/customers/{cid}/invoices/{inv.id}/edit",
                data={"amount": "175", "invoice_date": "2026-02-01"})
    assert _bal(db, cid) == Decimal("175.00")
    assert Invoice.query.get(inv.id).amount == Decimal("175.00")
```

- [ ] **Step 2: Run to verify failure**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py::test_edit_invoice_amount_recomputes -q`
Expected: FAIL (404).

- [ ] **Step 3: Add the endpoint**

In `app/routes/customers.py`, add:

```python
@bp.route("/<int:id>/invoices/<int:invoice_id>/edit", methods=["POST"])
@login_required
@admin_required
def edit_invoice(id, invoice_id):
    """Owner/admin: edit a historic invoice's amount/date/description, then recompute."""
    invoice = Invoice.query.get_or_404(invoice_id)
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
```

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/routes/customers.py tests/test_transaction_editing.py
git commit -m "feat: edit_invoice endpoint with recompute"
```

---

## Task 10: `adjust_balance` endpoint

**Files:**
- Modify: `app/routes/customers.py`
- Test: `tests/test_transaction_editing.py`

**Interfaces:**
- Consumes: `recompute_customer`, `@admin_required`.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_transaction_editing.py`:

```python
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
```

- [ ] **Step 2: Run to verify failure**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py::test_adjust_balance_increase_creates_invoice -q`
Expected: FAIL (404).

- [ ] **Step 3: Add the endpoint**

```python
@bp.route("/<int:id>/adjust-balance", methods=["POST"])
@login_required
@admin_required
def adjust_balance(id):
    """Owner/admin: explicit balance adjustment via a real transaction (no raw set)."""
    direction = request.form.get("direction", "increase")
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
            ))
        else:
            db.session.add(Invoice(
                customer_id=customer.id, amount=amount, invoice_date=date.today(),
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
```

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/routes/customers.py tests/test_transaction_editing.py
git commit -m "feat: adjust_balance endpoint (explicit transaction, no raw set)"
```

---

## Task 11: Customer-profile timeline edit UI

**Files:**
- Modify: `templates/customer_profile.html`

**Interfaces:**
- Consumes: `edit_payment`, `edit_invoice` routes.

- [ ] **Step 1: Add an edit (pencil) action to the payment row**

In `templates/customer_profile.html`, inside the payment-row action group (the `{% if current_user.is_admin or current_user.role == 'owner' %}` block that holds the delete form, near line 316), add an edit toggle BEFORE the delete form, reusing Alpine.js for an inline form. Wrap the row in `x-data="{ editing: false }"` and add:

```html
            <button type="button" @click="editing = !editing"
                    class="p-2 text-gray-600 hover:text-indigo-400 hover:bg-indigo-500/10 rounded-lg transition-colors btn-press"
                    aria-label="Edit payment" title="Edit">
              <svg class="w-4 h-4" aria-hidden="true" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2"
                      d="M11 5H6a2 2 0 00-2 2v11a2 2 0 002 2h11a2 2 0 002-2v-5m-1.414-9.414a2 2 0 112.828 2.828L11.828 15H9v-2.828l8.586-8.586z"/>
              </svg>
            </button>
```

- [ ] **Step 2: Add the inline edit form**

Directly after the payment row's main `<div>`, add an Alpine-collapsed edit form posting to `edit_payment`, using `theme-input` classes and a CSRF token:

```html
        <div x-show="editing" x-cloak class="px-4 py-3 bg-gray-800/40 border-t border-app">
          <form method="POST" action="{{ url_for('customers.edit_payment', id=customer.id, payment_id=payment.id) }}"
                class="grid grid-cols-2 gap-2" @submit="submitting = true" x-data="{ submitting: false }">
            <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
            <label class="text-2xs text-muted">Sold
              <input type="number" step="0.01" inputmode="decimal" name="amount_sold"
                     value="{{ '%.2f'|format(payment.amount_sold|float) }}" class="theme-input w-full"></label>
            <label class="text-2xs text-muted">Paid
              <input type="number" step="0.01" inputmode="decimal" name="amount_paid"
                     value="{{ '%.2f'|format(payment.amount|float) }}" class="theme-input w-full"></label>
            <label class="text-2xs text-muted">Date
              <input type="date" name="payment_date"
                     value="{{ payment.payment_date|dateformat('%Y-%m-%d') }}" class="theme-input w-full"></label>
            <label class="text-2xs text-muted">Type
              <input type="text" name="payment_type" value="{{ payment.payment_type or 'cash' }}"
                     class="theme-input w-full"></label>
            <div class="col-span-2 flex justify-end gap-2 mt-1">
              <button type="button" @click="editing = false" class="px-3 py-1 text-xs text-muted">Cancel</button>
              <button type="submit" :disabled="submitting"
                      class="px-3 py-1 text-xs rounded bg-indigo-600 text-white disabled:opacity-50">Save</button>
            </div>
          </form>
        </div>
```

(Move `x-data` to the row's outer wrapper so `editing` is in scope for both the button and the form. Mirror the same pattern for the invoice row using `customers.edit_invoice` with `amount`/`invoice_date`/`description` fields.)

- [ ] **Step 3: Manual render check**

Run the app and load a customer profile with payment history:
```bash
FLASK_ENV=development SECRET_KEY=x .venv/bin/flask run --port 5000
```
Open `http://localhost:5000/customers/<id>`, click the pencil on a payment row, confirm the inline form appears and submits. Jinja syntax errors surface only at render time (CLAUDE.md), so this manual check is required.

- [ ] **Step 4: Commit**

```bash
git add templates/customer_profile.html
git commit -m "feat: inline edit forms for payments/invoices on customer profile"
```

---

## Task 12: Remove raw balance-set from customer new/edit; opening-balance-as-invoice

**Files:**
- Modify: `app/routes/customers.py` (`new` ~272, `edit` ~330)
- Modify: `templates/customer_form.html` (~106)
- Test: `tests/test_transaction_editing.py`

**Interfaces:**
- Consumes: `recompute_customer`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_transaction_editing.py`:

```python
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
```

- [ ] **Step 2: Run to verify failure**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py::test_new_customer_opening_balance_creates_invoice tests/test_transaction_editing.py::test_edit_customer_ignores_balance_field -q`
Expected: FAIL (current `new` sets `balance` directly without an invoice; `edit` sets it from the form).

- [ ] **Step 3: `new` — create an opening invoice instead of setting balance**

In `new`, change the `Customer(...)` constructor to use `balance=Decimal("0")` (not the form value), and after `db.session.flush()` (which gives `customer.id`), add:

```python
        if balance > 0:
            db.session.add(Invoice(
                customer_id=customer.id, amount=balance,
                invoice_date=date.today(), status="unpaid",
                description="Opening balance", created_by=current_user.id,
            ))
            db.session.flush()
            recompute_customer(customer.id)
```

Keep the existing `ActivityLog`/`audit`/`commit`.

- [ ] **Step 4: `edit` — stop reading the balance field**

In `edit`, delete the `try/except` block that parses `balance` from the form and the line `old_balance = customer.balance` if it is only used for balance logging. Do NOT set `customer.balance` from the form anywhere. Leave all other field updates (name, code, address, etc.) intact. If `old_balance` is referenced later, remove those references.

- [ ] **Step 5: Update the template**

In `templates/customer_form.html`, change the balance field (line ~106) so it only appears when creating (not editing) and is labeled "Opening balance":

```html
        {% if not customer %}
        <label for="balance" class="block text-sm font-medium text-gray-300 mb-1">Opening balance</label>
        <input type="number" name="balance" id="balance" step="0.01" inputmode="decimal"
               value="0.00" class="theme-input w-full">
        <p class="text-2xs text-muted mt-1">Creates a backdated opening invoice. Adjust later via the customer's Adjust balance action.</p>
        {% endif %}
```

- [ ] **Step 6: Run the suite**

Run: `.venv/bin/python -m pytest tests/ -q`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add app/routes/customers.py templates/customer_form.html tests/test_transaction_editing.py
git commit -m "feat: opening balance becomes an invoice; remove raw balance-set on edit"
```

---

## Task 13: CSV import — opening balance as invoice

**Files:**
- Modify: `app/routes/admin.py` (CSV import, ~lines 310–340)
- Test: `tests/test_transaction_editing.py`

**Interfaces:**
- Consumes: `recompute_customer`.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_transaction_editing.py`:

```python
def test_csv_import_opening_balance_creates_invoice(app, db):
    import io
    from app.models import User, Customer, Invoice
    u = User(username="boss", role="owner", is_active=True); u.set_password("pw")
    db.session.add(u); db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "boss", "password": "pw"})
    csv_data = "name,balance\nImported Co,150\n"
    client.post("/admin/import-csv", data={
        "file": (io.BytesIO(csv_data.encode()), "c.csv"),
        "import_as": "customer", "mode": "create",
    }, content_type="multipart/form-data")
    c = Customer.query.filter_by(name="Imported Co").one()
    assert c.balance == Decimal("150.00")
    assert Invoice.query.filter_by(customer_id=c.id).count() == 1
```

(Confirm the import route path/field names against `app/routes/admin.py` and `templates/admin/import_csv.html`; adjust the URL/keys if they differ.)

- [ ] **Step 2: Run to verify failure**

Run: `.venv/bin/python -m pytest tests/test_transaction_editing.py::test_csv_import_opening_balance_creates_invoice -q`
Expected: FAIL (import currently sets `Customer.balance` directly, creates no invoice).

- [ ] **Step 3: Replace direct balance-set with an opening invoice**

In `app/routes/admin.py`, in the new-customer branch of the import loop, change the `Customer(...)` constructor to `balance=Decimal("0")` and, after the `db.session.flush()` that populates `customer.id`, add:

```python
                if balance > 0:
                    db.session.add(Invoice(
                        customer_id=customer.id, amount=balance,
                        invoice_date=date.today(), status="unpaid",
                        description="Opening balance (import)",
                    ))
                    db.session.flush()
                    recompute_customer(customer.id)
```

For the `update` branch, remove the `if raw_bal: c.balance = balance` line entirely (no raw balance-set on update). Add imports at the top of `admin.py`: `from app.recompute import recompute_customer`, `from app.models import Invoice` (if not already imported), and `from datetime import date` (if not present).

- [ ] **Step 4: Run the suite**

Run: `.venv/bin/python -m pytest tests/ -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/routes/admin.py tests/test_transaction_editing.py
git commit -m "feat: CSV import opening balance becomes an invoice; drop raw balance-set"
```

---

## Final verification (after all tasks)

- [ ] **Full suite green:** `.venv/bin/python -m pytest tests/ -q`
- [ ] **App boots:** `FLASK_ENV=development SECRET_KEY=x .venv/bin/python -c "from app import create_app; create_app()"`
- [ ] **Dry-run reconciliation on a prod DB copy** (never the live DB): `flask reconcile-balances` → review output → `flask reconcile-balances --apply`. (Spec §7, §11)
- [ ] **Manual smoke:** load a customer profile, edit a payment amount and a date, confirm balance + invoice statuses update and reports still tie out.
- [ ] **Do NOT push.** Summarize the diff and ask the owner before any deploy (CLAUDE.md).

## Notes on rollout order (Spec §11)

Tasks 1–6 (engine + write-path refactor) are shippable on their own — they make existing flows derive balance without changing the UI. Task 7 (reconciliation) should run on a prod copy before the engine governs production balances. Tasks 8–11 add the editing surface. Tasks 12–13 remove the legacy raw balance-set paths last, once opening-balance-as-invoice is proven.
