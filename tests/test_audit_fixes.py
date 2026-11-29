"""Regression tests for production audit fixes."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import zipfile

import pytest


def _make_user(db, username, role="owner", password="password123456"):
    from app.models import User
    u = User(username=username, role=role, is_active=True)
    u.set_password(password)
    db.session.add(u)
    db.session.commit()
    return u


def _login(client, username, password="password123456"):
    return client.post("/login", data={"username": username, "password": password})


# ---------------------------------------------------------------------------
# 1. Foreign-key-enforced payment deletion
# ---------------------------------------------------------------------------

def test_delete_payment_detaches_fifo_marked_invoice_under_fk(app, db):
    """Deleting a payment that FIFO-marked an older invoice must not fail FK constraints."""
    from app.models import Customer, Invoice, Payment

    _make_user(db, "boss", "owner")
    c = Customer(name="FK Test Store", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")

    # Add a standalone invoice ($100) then pay it ($100) so inv.paid_by_payment_id = pay.id
    client.post(f"/customers/{c.id}/invoices/add",
                data={"amount": "100", "invoice_date": "2026-03-01", "invoice_number": "MAN-1"})
    client.post(f"/customers/{c.id}/payment",
                data={"amount_sold": "0", "amount_paid": "100", "payment_type": "cash"})

    inv = Invoice.query.filter_by(invoice_number="MAN-1").one()
    pay = Payment.query.filter_by(customer_id=c.id).one()
    assert inv.status == "paid"
    assert inv.paid_by_payment_id == pay.id

    resp = client.post(f"/customers/{c.id}/delete-payment/{pay.id}")
    assert resp.status_code == 302

    assert db.session.get(Payment, pay.id) is None
    inv_after = db.session.get(Invoice, inv.id)
    assert inv_after.status == "unpaid"
    assert inv_after.paid_by_payment_id is None
    assert db.session.get(Customer, c.id).balance == Decimal("100.00")


# ---------------------------------------------------------------------------
# 2. Cumulative partial payments & mark_invoice_paid & reconcile
# ---------------------------------------------------------------------------

def test_cumulative_partial_payments_mark_invoice_paid(app, db):
    from app.models import Customer, Invoice, Payment
    from app.recompute import recompute_customer

    c = Customer(name="Partial Co", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.flush()
    inv = Invoice(customer_id=c.id, amount=Decimal("100"), invoice_date=date(2026, 3, 1),
                  status="unpaid", invoice_number="P-100")
    db.session.add(inv)
    db.session.add(Payment(customer_id=c.id, amount=Decimal("60"), amount_sold=Decimal("0"),
                           payment_date=datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc),
                           receipt_number="PAY-1", previous_balance=Decimal("100")))
    db.session.add(Payment(customer_id=c.id, amount=Decimal("40"), amount_sold=Decimal("0"),
                           payment_date=datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc),
                           receipt_number="PAY-2", previous_balance=Decimal("40")))
    db.session.flush()

    bal = recompute_customer(c.id)
    assert bal == Decimal("0.00")
    assert inv.status == "paid"


def test_mark_invoice_paid_handles_partial_and_fifo_shifted_invoices(app, db):
    from app.models import Customer, Invoice

    _make_user(db, "boss", "owner")
    c = Customer(name="FIFO Co", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")

    # Older unpaid invoice $100
    client.post(f"/customers/{c.id}/invoices/add",
                data={"amount": "100", "invoice_date": "2026-03-01", "invoice_number": "OLD-1"})
    # New sale $50 + paid $50 -> FIFO applies $50 to OLD-1, leaving new auto-invoice unpaid ($50)
    client.post(f"/customers/{c.id}/payment",
                data={"amount_sold": "50", "amount_paid": "50", "payment_type": "cash"})

    assert db.session.get(Customer, c.id).balance == Decimal("100.00")
    old_inv = Invoice.query.filter_by(invoice_number="OLD-1").one()
    new_inv = Invoice.query.filter(Invoice.customer_id == c.id, Invoice.invoice_number != "OLD-1").one()
    assert old_inv.status == "unpaid"
    assert new_inv.status == "unpaid"

    # Clicking Mark Paid on the FIFO-shifted new invoice must collect $50 (not $0!)
    client.post(f"/customers/{c.id}/invoices/{new_inv.id}/mark-paid", data={"payment_type": "cash"})
    assert db.session.get(Customer, c.id).balance == Decimal("50.00")
    # Remaining $50 on OLD-1 was covered by that $50; now pay the remaining $50 on new_inv
    client.post(f"/customers/{c.id}/invoices/{new_inv.id}/mark-paid", data={"payment_type": "cash"})
    assert db.session.get(Customer, c.id).balance == Decimal("0.00")
    assert db.session.get(Invoice, new_inv.id).status == "paid"


def test_reconcile_negative_gap_actually_reduces_balance(app, db):
    from app.models import Customer, Invoice, Payment
    from app.reconcile import reconcile_balances
    from app.recompute import PRE_SYSTEM_DATE, recompute_customer

    c = Customer(name="NegGap Co", status="active", balance=Decimal("60.00"))
    db.session.add(c)
    db.session.flush()
    db.session.add(Invoice(customer_id=c.id, amount=Decimal("100.00"),
                           invoice_date=date(2026, 3, 10), status="unpaid"))
    db.session.commit()

    rows = reconcile_balances(apply=True)
    assert len(rows) == 1
    assert rows[0]["gap"] == Decimal("-40.00")
    assert db.session.get(Customer, c.id).balance == Decimal("60.00")
    assert recompute_customer(c.id) == Decimal("60.00")
    recon_pay = Payment.query.filter_by(customer_id=c.id).one()
    assert recon_pay.payment_date.date() == PRE_SYSTEM_DATE

    # Running again after another manual drift does not collide on receipt_number
    c_obj = db.session.get(Customer, c.id)
    c_obj.balance = Decimal("50.00")
    db.session.commit()
    rows2 = reconcile_balances(apply=True)
    assert len(rows2) == 1
    assert recompute_customer(c.id) == Decimal("50.00")


# ---------------------------------------------------------------------------
# 3. Payment editing timezone & Route complete_stop validation/dedupe
# ---------------------------------------------------------------------------

def test_edit_payment_preserves_calendar_date_in_display_tz(app, db):
    from app.helpers import format_date
    from app.models import Customer, Invoice, Payment

    _make_user(db, "boss", "owner")
    c = Customer(name="TZ Co", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")
    client.post(f"/customers/{c.id}/payment",
                data={"amount_sold": "50", "amount_paid": "50", "payment_type": "cash"})
    pay = Payment.query.filter_by(customer_id=c.id).one()

    client.post(f"/customers/{c.id}/edit-payment/{pay.id}", data={
        "amount_sold": "75", "amount_paid": "75",
        "payment_type": "cash", "payment_date": "2026-04-06",
    })
    pay = db.session.get(Payment, pay.id)
    assert format_date(pay.payment_date, "%Y-%m-%d") == "2026-04-06"
    inv = Invoice.query.filter_by(invoice_number=pay.receipt_number).one()
    assert inv.invoice_date == date(2026, 4, 6)

    # Zero sold & zero paid is rejected
    client.post(f"/customers/{c.id}/edit-payment/{pay.id}", data={
        "amount_sold": "0", "amount_paid": "0", "payment_type": "cash",
    })
    assert db.session.get(Payment, pay.id).amount == Decimal("75.00")


def test_route_complete_stop_validates_and_dedupes(app, db):
    from app.models import Customer, Payment, RouteStop

    _make_user(db, "boss", "owner")
    c = Customer(name="Route Co", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.flush()
    stop = RouteStop(customer_id=c.id, route_date=date(2026, 4, 1), sequence=1)
    db.session.add(stop)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")

    # Malformed amount must NOT complete the stop
    resp = client.post(f"/route/stop/{stop.id}/complete",
                       data={"amount_sold": "45..00", "amount": "0"})
    assert resp.status_code == 302
    assert db.session.get(RouteStop, stop.id).completed is False
    assert Payment.query.count() == 0

    # Negative amount_paid with positive amount_sold must be rejected (both normal and HTMX)
    resp = client.post(f"/route/stop/{stop.id}/complete",
                       data={"amount_sold": "100", "amount": "-20"})
    assert resp.status_code == 302
    assert db.session.get(RouteStop, stop.id).completed is False
    assert Payment.query.count() == 0

    htmx_resp = client.post(
        f"/route/stop/{stop.id}/complete",
        data={"amount_sold": "100", "amount": "-20"},
        headers={"HX-Request": "true"},
    )
    assert htmx_resp.status_code == 400
    assert "\n" not in htmx_resp.headers.get("HX-Trigger", "")
    assert db.session.get(RouteStop, stop.id).completed is False

    # Valid double-submit within 10s records only ONE payment
    client.post(f"/route/stop/{stop.id}/complete",
                data={"amount_sold": "100", "amount": "40", "payment_type": "cash"})
    client.post(f"/route/stop/{stop.id}/complete",
                data={"amount_sold": "100", "amount": "40", "payment_type": "cash"})
    assert db.session.get(RouteStop, stop.id).completed is True
    assert Payment.query.filter_by(customer_id=c.id).count() == 1
    assert db.session.get(Customer, c.id).balance == Decimal("60.00")


# ---------------------------------------------------------------------------
# 4. Security: Demo restrictions, Bookkeeper RBAC, Open redirect, Zip bomb
# ---------------------------------------------------------------------------

def test_demo_user_cannot_change_password_export_or_mutate_planner(app, db):
    from app.models import Customer, Payment, RecurringStop, RouteStop

    demo = _make_user(db, "demo", "demo", "demopassword123")
    c = Customer(name="Demo Store", status="active", balance=Decimal("50"))
    db.session.add(c)
    db.session.flush()
    p = Payment(customer_id=c.id, amount=Decimal("50"), amount_sold=Decimal("50"),
                receipt_number="INV-20260401-0001", previous_balance=Decimal("0"))
    r = RecurringStop(customer_id=c.id, interval_days=1, start_date=date(2026, 1, 1), is_active=True)
    db.session.add_all([p, r])
    db.session.commit()

    client = app.test_client()
    _login(client, "demo", "demopassword123")

    # Cannot change password (POST blocked by readonly_guard, GET blocked by @staff_required)
    resp = client.post("/change-password", data={
        "old_password": "demopassword123",
        "new_password": "hackedpassword123",
        "confirm_password": "hackedpassword123",
    })
    assert resp.status_code in (302, 403)
    assert db.session.get(type(demo), demo.id).check_password("demopassword123")
    assert client.get("/change-password").status_code == 403

    # Cannot export purchases or download receipt PDF
    assert client.get("/purchases/?format=csv").status_code == 302
    assert client.get(f"/customers/{c.id}/payments/{p.id}/pdf").status_code == 302
    assert client.get("/exports/payments").status_code in (302, 403)

    # Viewing /planner/ does NOT mutate DB for demo user
    assert client.get("/planner/").status_code == 200
    assert RouteStop.query.count() == 0


def test_bookkeeper_can_export_and_cannot_hit_admin_actions(app, db):
    from app.models import Customer, Purchase

    _make_user(db, "bk", "bookkeeper")
    c = Customer(name="BK Store", status="active", balance=Decimal("25"))
    pur = Purchase(supplier="Scholtens", amount=Decimal("100"), purchase_date=date(2026, 4, 1))
    db.session.add_all([c, pur])
    db.session.commit()

    client = app.test_client()
    _login(client, "bk")

    # Bookkeeper export links from /books must work
    assert client.get("/books/").status_code == 200
    assert client.get("/books/?city_page=0&act_page=0").status_code == 200
    assert client.get("/exports/payments?format=csv").status_code == 200
    assert client.get("/exports/customers?format=csv").status_code == 200

    # Admin-only endpoints remain 403 and buttons are hidden in HTML
    assert client.post(f"/purchases/{pur.id}/delete").status_code == 403
    assert client.post(f"/customers/{c.id}/delete").status_code == 403
    pur_html = client.get("/purchases/").get_data(as_text=True)
    assert f"/purchases/{pur.id}/delete" not in pur_html
    prof_html = client.get(f"/customers/{c.id}").get_data(as_text=True)
    assert f"/customers/{c.id}/delete" not in prof_html


def test_safe_redirect_blocks_backslash_open_redirect(app):
    from app.helpers import safe_redirect

    with app.test_request_context("/"):
        assert safe_redirect("\\\\evil.com") == "/dashboard"
        assert safe_redirect("https://evil.com/phish") == "/dashboard"
        assert safe_redirect("/customers") == "/customers"


def test_parse_date_range_clamps_future_start_and_end(app):
    from app.helpers import parse_date_range, local_today

    with app.test_request_context("/reports/tax?start_date=2099-01-01&end_date=2099-01-05"):
        start, end = parse_date_range()
        today = local_today()
        assert start.date() <= today
        assert end.date() <= today
        assert start <= end


def test_backup_rejects_zip_bomb_and_persists_session_epoch(app, db):
    from app.backup import (
        BackupError, MAX_UNCOMPRESSED_BYTES, make_backup, resolve_session_secret, restore_backup,
    )

    # Persist rotated session secret across restarts
    db.session.execute(db.text(
        "CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"
    ))
    db.session.execute(db.text("DELETE FROM alembic_version"))
    db.session.execute(db.text("INSERT INTO alembic_version (version_num) VALUES ('head1')"))
    db.session.commit()

    base = app.config["BASE_SECRET_KEY"]
    b = make_backup()
    restore_backup(b)
    assert resolve_session_secret(base) == app.secret_key
    assert app.secret_key != base

    # Zip bomb check (highly compressible zeros > MAX_UNCOMPRESSED_BYTES)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", '{"format_version":1,"alembic_version":"head1","tables":[]}')
        zf.writestr("tables/users.json", b" " * (MAX_UNCOMPRESSED_BYTES + 1024))
    with pytest.raises(BackupError, match="maximum uncompressed size"):
        restore_backup(buf.getvalue())


# ---------------------------------------------------------------------------
# 5. Functional fixes: receipt numbers, API search, analytics, PDF, templates
# ---------------------------------------------------------------------------

def test_generate_receipt_number_ignores_uuid_fallback(app, db):
    from app.helpers import generate_receipt_number
    from app.models import Customer, Payment

    c = Customer(name="Seq Co", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.flush()
    d = datetime(2026, 4, 6, 12, 0, tzinfo=timezone.utc)
    db.session.add_all([
        Payment(customer_id=c.id, amount=Decimal("10"), amount_sold=Decimal("10"),
                receipt_number="INV-20260406-0001", previous_balance=Decimal("0")),
        Payment(customer_id=c.id, amount=Decimal("10"), amount_sold=Decimal("10"),
                receipt_number="INV-20260406-0002", previous_balance=Decimal("0")),
        Payment(customer_id=c.id, amount=Decimal("10"), amount_sold=Decimal("10"),
                receipt_number="INV-20260406-F3A2B1", previous_balance=Decimal("0")),
    ])
    db.session.commit()

    assert generate_receipt_number(d) == "INV-20260406-0003"


def test_api_search_finds_inv_receipts_and_hides_deleted_customers(app, db):
    from app.models import Customer, Payment

    _make_user(db, "boss", "owner")
    active = Customer(name="Visible Candy", status="active", balance=Decimal("0"))
    deleted = Customer(name="Deleted Candy", status="deleted", balance=Decimal("0"))
    db.session.add_all([active, deleted])
    db.session.flush()
    db.session.add(Payment(customer_id=active.id, amount=Decimal("25"), amount_sold=Decimal("25"),
                           receipt_number="INV-20260406-0007", previous_balance=Decimal("0")))
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")

    r_receipt = client.get("/api/customers/search?q=INV-20260406").get_json()
    assert any(item["type"] == "receipt" and item["receipt_number"] == "INV-20260406-0007" for item in r_receipt)

    r_cust = client.get("/api/customers/search?q=Candy").get_json()
    names = [item["name"] for item in r_cust if item["type"] == "customer"]
    assert "Visible Candy" in names
    assert "Deleted Candy" not in names


def test_pdf_table_escapes_title_and_does_not_corrupt_negative_values(app):
    from app.helpers import pdf_table_response

    resp = pdf_table_response(
        rows=[["A & B Store", "-50.00"]],
        headers=["Customer", "Amount"],
        filename="test.pdf",
        title="Sales & Credits <Report>",
    )
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.get_data().startswith(b"%PDF")


def test_catalog_and_purchase_form_escape_apostrophes_and_handle_validation(app, db):
    from app.models import Purchase

    _make_user(db, "boss", "owner")
    pur = Purchase(supplier="Scholtens", amount=Decimal("50"), purchase_date=date(2026, 4, 1))
    db.session.add(pur)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")

    # Both pages must escape "Hiker's Mix" via |tojson so no raw unescaped ' breaks JS
    cat_html = client.get("/catalog/").get_data(as_text=True)
    assert "'hiker&#39;s mix" not in cat_html
    assert "hiker\\u0027s mix" in cat_html

    add_html = client.get("/purchases/add").get_data(as_text=True)
    assert "Hiker&#39;s Mix" not in add_html or "Hiker\\u0027s Mix" in add_html
    assert "incr(\"49925\", \"Hiker\\u0027s Mix 20x140g\")" in add_html

    # Purchase edit validation failure preserves catalog picker and returns 400
    bad_edit = client.post(f"/purchases/{pur.id}/edit", data={"supplier": "Scholtens", "amount": "-5"})
    assert bad_edit.status_code == 400
    assert "Add Products from Catalog" in bad_edit.get_data(as_text=True)


def test_delete_customer_deactivates_recurring_stops(app, db):
    from app.models import Customer, RecurringStop, RouteStop

    _make_user(db, "boss", "owner")
    c = Customer(name="Gone Co", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.flush()
    r = RecurringStop(customer_id=c.id, interval_days=1, start_date=date(2026, 1, 1), is_active=True)
    db.session.add(r)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")
    client.post(f"/customers/{c.id}/delete")

    assert db.session.get(Customer, c.id).status == "deleted"
    assert db.session.get(RecurringStop, r.id).is_active is False

    # Planner auto-populate must not schedule deleted customer
    client.get("/planner/?date=2026-04-10")
    assert RouteStop.query.filter_by(customer_id=c.id).count() == 0


def test_all_major_pages_render_200(app, db):
    """End-to-end template & route smoke test across all blueprints on SQLite."""
    from app.models import Customer, Invoice, Payment, Purchase

    _make_user(db, "boss", "owner")
    c = Customer(name="Smoke & Co", city="Timmins", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.flush()
    db.session.add(Invoice(customer_id=c.id, amount=Decimal("113.00"),
                           invoice_date=date.today(), status="unpaid", invoice_number="SMK-1"))
    db.session.add(Payment(customer_id=c.id, amount=Decimal("50.00"), amount_sold=Decimal("113.00"),
                           receipt_number="INV-20260406-0099", previous_balance=Decimal("0")))
    db.session.add(Purchase(supplier="Scholtens", amount=Decimal("200.00"), purchase_date=date.today()))
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")

    endpoints = [
        "/dashboard",
        "/route/",
        "/route/summary",
        "/planner/",
        "/balances/",
        "/customers/",
        f"/customers/{c.id}",
        "/customers/new",
        f"/customers/{c.id}/edit",
        "/leads/",
        "/catalog/",
        "/purchases/",
        "/purchases/add",
        "/books/",
        "/reports/",
        "/reports/daily-sales",
        "/reports/financial",
        "/reports/tax",
        "/reports/tax-exempt",
        "/analytics/",
        "/admin/",
        "/admin/backups",
        "/profile",
        "/health",
    ]
    for url in endpoints:
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"


def test_second_audit_template_and_analytics_fixes(app, db):
    """Verify analytics Payments KPI, admin reset-password markup, leads RBAC/count, demo profile, and local dates."""
    from app.models import Customer, Payment

    owner = _make_user(db, "boss", "owner")
    _make_user(db, "bk", "bookkeeper")
    _make_user(db, "demo", "demo", "demopassword123")

    c = Customer(name="Coll Co", status="active", balance=Decimal("100"))
    db.session.add(c)
    db.session.flush()
    # Payment-only collection (amount_sold=0) + sale payment -> Payments KPI must count BOTH (2)
    db.session.add_all([
        Payment(customer_id=c.id, amount=Decimal("50"), amount_sold=Decimal("0"),
                receipt_number="INV-20260406-0001", previous_balance=Decimal("100")),
        Payment(customer_id=c.id, amount=Decimal("50"), amount_sold=Decimal("50"),
                receipt_number="INV-20260406-0002", previous_balance=Decimal("50")),
    ])
    # 12 leads (> 10 per page) to confirm pagination.total is rendered instead of leads|length
    for i in range(12):
        db.session.add(Customer(name=f"Lead {i:02d}", status="lead", balance=Decimal("0")))
    db.session.commit()

    # Owner checks: analytics Payments KPI includes collection-only payment, admin reset-pw works, leads shows 12
    client = app.test_client()
    _login(client, "boss")

    analytics_html = client.get("/analytics/").get_data(as_text=True)
    assert ">Payments<" in analytics_html
    assert ">2<" in analytics_html

    admin_html = client.get("/admin/").get_data(as_text=True)
    assert f"onclick=\"document.getElementById('reset-pw-{owner.id}').classList.toggle('hidden')\"" in admin_html
    assert '<div class="p-4" x-data="{ showReset: false }">' in admin_html

    leads_owner_html = client.get("/leads/").get_data(as_text=True)
    assert "12 leads" in leads_owner_html
    assert "/leads/import-csv" in leads_owner_html

    # No UTC toISOString date rollover left in planner/reports templates
    assert "toISOString().split('T')[0]" not in client.get("/planner/").get_data(as_text=True)
    assert "toISOString().split('T')[0]" not in client.get("/reports/").get_data(as_text=True)

    # Bookkeeper does NOT see admin-only Leads CSV import button/modal
    client.post("/logout")
    _login(client, "bk")
    assert "/leads/import-csv" not in client.get("/leads/").get_data(as_text=True)

    # Demo user does NOT see Change Password link on /profile
    client.post("/logout")
    _login(client, "demo", "demopassword123")
    assert "/change-password" not in client.get("/profile").get_data(as_text=True)


def test_demo_account_removed_and_deactivated_safely(app, db):
    """/demo route is gone, login has no Try Demo button, and init_database deactivates legacy demo rows."""
    from app.init_db import init_database
    from app.models import User, VALID_ROLES

    assert "demo" not in VALID_ROLES
    client = app.test_client()
    assert client.get("/demo").status_code == 404
    assert "Try Demo" not in client.get("/login").get_data(as_text=True)

    # A pre-existing demo user row is deactivated (never deleted, preserving FKs)
    legacy_demo = _make_user(db, "demo", "demo", "demopassword123")
    assert legacy_demo.is_active is True
    init_database()
    refreshed = db.session.get(User, legacy_demo.id)
    assert refreshed is not None
    assert refreshed.is_active is False


def test_dashboard_total_to_collect_matches_receivables(app, db):
    """Dashboard Total to Collect reflects true outstanding balances across all non-deleted customers."""
    from app.models import Customer

    _make_user(db, "boss", "owner")
    db.session.add_all([
        Customer(name="Store A", status="active", balance=Decimal("325.50")),
        Customer(name="Store B", status="inactive", balance=Decimal("100.00")),
        Customer(name="Store C", status="deleted", balance=Decimal("999.00")),
        Customer(name="Store D", status="active", balance=Decimal("0.00")),
    ])
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")
    html = client.get("/dashboard").get_data(as_text=True)
    assert "$425.50" in html
    assert "2 accounts owing" in html


def test_customer_profile_actions_and_statement_pdf(app, db):
    """Profile exposes Statement PDF, Add Invoice, and Adjust Balance; statement PDF builds cleanly."""
    from app.models import Customer, Invoice, Payment

    _make_user(db, "boss", "owner")
    _make_user(db, "bk", "bookkeeper")
    c = Customer(name="Maple & Sweets", city="Timmins", status="active", balance=Decimal("0"))
    db.session.add(c)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")
    client.post(f"/customers/{c.id}/invoices/add",
                data={"amount": "200", "invoice_date": "2026-04-01", "invoice_number": "ST-1"})
    client.post(f"/customers/{c.id}/payment",
                data={"amount_sold": "0", "amount_paid": "75", "payment_type": "etransfer"})

    prof_html = client.get(f"/customers/{c.id}").get_data(as_text=True)
    assert f"/customers/{c.id}/statement.pdf" in prof_html
    assert f"/customers/{c.id}/invoices/add" in prof_html
    assert f"/customers/{c.id}/adjust-balance" in prof_html

    # Statement PDF returns valid PDF bytes (full history and date-filtered)
    resp = client.get(f"/customers/{c.id}/statement.pdf")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.get_data().startswith(b"%PDF")

    resp_filtered = client.get(f"/customers/{c.id}/statement.pdf?start_date=2026-04-02&end_date=2026-04-30")
    assert resp_filtered.status_code == 200
    assert resp_filtered.get_data().startswith(b"%PDF")

    # Bookkeeper sees Add Invoice & Statement PDF, but NOT admin-only Adjust Balance
    client.post("/logout")
    _login(client, "bk")
    bk_html = client.get(f"/customers/{c.id}").get_data(as_text=True)
    assert f"/customers/{c.id}/statement.pdf" in bk_html
    assert f"/customers/{c.id}/invoices/add" in bk_html
    assert f"/customers/{c.id}/adjust-balance" not in bk_html


def test_route_pay_full_and_htmx_receipt_pdf_link_and_planner_customer_ids(app, db):
    """Completed route stop returns Receipt PDF link; planner /all-stops returns customer_ids."""
    from app.helpers import local_today
    from app.models import Customer, RouteStop

    today = local_today()
    _make_user(db, "boss", "owner")
    c = Customer(name="North Mart", status="active", balance=Decimal("120.00"))
    db.session.add(c)
    db.session.flush()
    stop = RouteStop(customer_id=c.id, route_date=today, sequence=1)
    db.session.add(stop)
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")

    # Planner /all-stops includes customer_ids for accurate recurring dot deduping
    all_stops = client.get("/planner/all-stops").get_json()
    today_entry = all_stops[today.isoformat()]
    assert today_entry["total"] == 1
    assert c.id in today_entry["customer_ids"]

    # Route page includes Pay full helper
    assert "Pay full" in client.get("/route/").get_data(as_text=True)

    # Completing stop via HTMX with payment returns direct Receipt PDF link
    resp = client.post(
        f"/route/stop/{stop.id}/complete",
        data={"amount_sold": "30", "amount": "150", "payment_type": "cash"},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    card_html = resp.get_data(as_text=True)
    assert "Receipt PDF" in card_html
    assert f"/customers/{c.id}/payments/" in card_html


def test_hst_report_shows_purchases_itc_reference(app, db):
    """HST report surfaces Purchases & Estimated ITC reference when purchases exist in period."""
    from app.models import Customer, Invoice, Purchase

    _make_user(db, "boss", "owner")
    c = Customer(name="Taxable Store", status="active", tax_exempt=False, balance=Decimal("0"))
    db.session.add(c)
    db.session.flush()
    db.session.add(Invoice(customer_id=c.id, amount=Decimal("226.00"),
                           invoice_date=date(2026, 4, 5), status="unpaid"))
    db.session.add(Purchase(supplier="Scholtens", amount=Decimal("113.00"),
                            purchase_date=date(2026, 4, 6)))
    db.session.commit()

    client = app.test_client()
    _login(client, "boss")
    html = client.get("/reports/tax?start_date=2026-04-01&end_date=2026-04-30").get_data(as_text=True)
    assert "Purchases &amp; Estimated ITCs (Reference)" in html
    assert "$113.00" in html
    assert "$13.00" in html  # 13% HST backed out of $113.00 purchase


def test_postgres_url_normalized_to_psycopg2_and_sqlalchemy_capped(monkeypatch):
    """Railway/Render postgresql:// URLs must target psycopg2 explicitly so SQLAlchemy 2.1+ never fails."""
    from pathlib import Path

    req_text = (Path(__file__).resolve().parent.parent / "requirements.txt").read_text()
    assert "SQLAlchemy>=2.0.36,<2.1" in req_text

    # Verify URL rewrite logic directly without opening a real Postgres connection
    src = (Path(__file__).resolve().parent.parent / "app" / "__init__.py").read_text()
    assert 'database_url.replace("postgres://", "postgresql+psycopg2://", 1)' in src
    assert 'database_url.replace("postgresql://", "postgresql+psycopg2://", 1)' in src


def test_ui_audit_fixes_forms_route_balances_customers_reports_planner(app, db):
    """Regression coverage for UI/UX audit fixes across public, dashboard, route, balances, customers, reports, planner."""
    from datetime import timedelta
    from app.models import Customer, Invoice, Payment, RouteStop
    from app.helpers import local_today

    _make_user(db, "boss", "owner")
    today = local_today()

    c1 = Customer(
        name="Alpha Candy", address="123 Main St", city="Sudbury",
        status="active", balance=Decimal("100.00"), tax_exempt=False,
    )
    c2 = Customer(
        name="Exempt Mart", address="456 Pine Rd", city="Timmins",
        status="active", balance=Decimal("50.00"), tax_exempt=True,
    )
    db.session.add_all([c1, c2])
    db.session.flush()

    # Completed stop on dashboard -> View Summary should link to /route/summary
    stop = RouteStop(
        customer_id=c1.id, route_date=today, sequence=1,
        completed=True, completed_at=datetime.now(timezone.utc),
    )
    prev_stop = RouteStop(
        customer_id=c1.id, route_date=today - timedelta(days=7), sequence=1,
        completed=True, completed_at=datetime.now(timezone.utc) - timedelta(days=7),
    )
    db.session.add_all([stop, prev_stop])
    db.session.add(Invoice(
        customer_id=c1.id, amount=Decimal("100.00"),
        invoice_date=today, status="unpaid",
    ))
    db.session.add(Invoice(
        customer_id=c2.id, amount=Decimal("50.00"),
        invoice_date=today, status="unpaid",
    ))
    db.session.add(Payment(
        customer_id=c1.id, amount=Decimal("25.00"), amount_sold=Decimal("100.00"),
        payment_type="cash", payment_date=datetime.now(timezone.utc) - timedelta(days=7),
        receipt_number="REC-TEST-UI-1", previous_balance=Decimal("0.00"),
    ))
    db.session.commit()

    client = app.test_client()

    # 1. Public contact form includes csrf_token
    pub_html = client.get("/").get_data(as_text=True)
    assert 'name="csrf_token"' in pub_html

    _login(client, "boss")

    # 2. Dashboard View Summary links to /route/summary when all stops completed
    dash_html = client.get("/dashboard").get_data(as_text=True)
    assert 'href="/route/summary"' in dash_html
    assert "View Summary" in dash_html

    # 3. Mobile bottom nav includes Route Planner and Analytics
    assert 'href="/planner/"' in dash_html
    assert 'href="/analytics/"' in dash_html

    # 4. Route stop notes HTMX update + undo preserves last visit & city in maps URL
    note_resp = client.post(
        f"/route/stop/{stop.id}/notes",
        data={"notes": "Ask for Dave at back door"},
        headers={"HX-Request": "true"},
    )
    assert note_resp.status_code == 200
    assert "Ask for Dave at back door" in note_resp.get_data(as_text=True)
    assert "show-toast" in note_resp.headers.get("HX-Trigger", "")

    undo_resp = client.post(
        f"/route/stop/{stop.id}/uncomplete",
        headers={"HX-Request": "true"},
    )
    assert undo_resp.status_code == 200
    undo_html = undo_resp.get_data(as_text=True)
    assert "Sudbury" in undo_html  # city included in Google Maps link
    assert "Visited" in undo_html  # last visit preserved after HTMX undo

    # 5. Balances page has Pay full, sibling record-payment button, and bucket toggle-off
    bal_html = client.get("/balances/?bucket=0-30").get_data(as_text=True)
    assert "Pay full" in bal_html
    assert 'aria-pressed="true"' in bal_html

    # 6. Customers page exposes Sort dropdown
    cust_html = client.get("/customers/?sort=balance_desc").get_data(as_text=True)
    assert 'name="sort"' in cust_html
    assert "Highest Balance" in cust_html

    # 7. Customer profile has Statement PDF quick range links
    prof_html = client.get(f"/customers/{c1.id}").get_data(as_text=True)
    assert "Full History" in prof_html
    assert "Last 30 Days" in prof_html
    assert "This Year (YTD)" in prof_html

    # 8. Financial, HST, and Tax-Exempt reports link directly to customer profiles
    start_s = (today - timedelta(days=1)).isoformat()
    end_s = today.isoformat()
    fin_html = client.get(f"/reports/financial?start_date={start_s}&end_date={end_s}").get_data(as_text=True)
    assert f'href="/customers/{c1.id}"' in fin_html
    tax_html = client.get(f"/reports/tax?start_date={start_s}&end_date={end_s}").get_data(as_text=True)
    assert f'href="/customers/{c1.id}"' in tax_html
    assert f'href="/customers/{c2.id}"' in tax_html
    ex_html = client.get(f"/reports/tax-exempt?start_date={start_s}&end_date={end_s}").get_data(as_text=True)
    assert f'href="/customers/{c2.id}"' in ex_html

    # 9. Planner exposes Today button and stop notes
    plan_html = client.get("/planner/").get_data(as_text=True)
    assert "todayISO" in plan_html
    assert "Ask for Dave at back door" in plan_html


def test_route_maps_legs_carry_over_and_summary_breakdown(app, db):
    """Multi-stop Google Maps legs, carry-over of uncompleted stops, and payment-type breakdown on summary."""
    from datetime import timedelta
    from app.models import Customer, Payment, RouteStop
    from app.helpers import local_today
    from app.routes.route import _build_maps_legs

    _make_user(db, "boss", "owner")
    today = local_today()
    tomorrow = today + timedelta(days=1)

    c_done = Customer(name="Done Store", address="10 King St", city="Sudbury", status="active")
    c_open1 = Customer(name="Open One", address="20 Queen St", city="Sudbury", status="active")
    c_open2 = Customer(name="Open Two", address="30 Elm St", city="Espanola", status="active")
    c_dup = Customer(name="Already Tomorrow", address="40 Pine St", city="Sudbury", status="active")
    db.session.add_all([c_done, c_open1, c_open2, c_dup])
    db.session.flush()

    s_done = RouteStop(customer_id=c_done.id, route_date=today, sequence=1, completed=True)
    s_open1 = RouteStop(customer_id=c_open1.id, route_date=today, sequence=2, completed=False, notes="Back door")
    s_open2 = RouteStop(customer_id=c_open2.id, route_date=today, sequence=3, completed=False)
    s_dup_today = RouteStop(customer_id=c_dup.id, route_date=today, sequence=4, completed=False)
    s_dup_tmrw = RouteStop(customer_id=c_dup.id, route_date=tomorrow, sequence=1, completed=False)
    db.session.add_all([s_done, s_open1, s_open2, s_dup_today, s_dup_tmrw])

    now = datetime.now(timezone.utc)
    db.session.add_all([
        Payment(customer_id=c_done.id, amount=Decimal("120.00"), amount_sold=Decimal("150.00"),
                payment_type="cash", payment_date=now, receipt_number="REC-SUM-1", previous_balance=Decimal("0")),
        Payment(customer_id=c_open1.id, amount=Decimal("80.00"), amount_sold=Decimal("0.00"),
                payment_type="cheque", payment_date=now, receipt_number="REC-SUM-2", previous_balance=Decimal("80")),
    ])
    db.session.commit()

    # Unit check: chunking >10 stops into multiple legs
    class _FakeCust:
        def __init__(self, i):
            self.address = f"{i} Main St"
            self.city = "Sudbury"
    class _FakeStop:
        def __init__(self, i):
            self.completed = False
            self.customer = _FakeCust(i)
    legs_12 = _build_maps_legs([_FakeStop(i) for i in range(1, 13)])
    assert len(legs_12) == 2
    assert legs_12[0]["count"] == 10
    assert legs_12[1]["count"] == 2
    assert "waypoints=" in legs_12[0]["url"]

    client = app.test_client()
    _login(client, "boss")

    # Route page shows Multi-Stop Maps link and Move to Tomorrow action
    route_html = client.get("/route/").get_data(as_text=True)
    assert "Open Route in Maps (3 stops)" in route_html
    assert "https://www.google.com/maps/dir/?api=1" in route_html

    # Summary page shows Sold KPI and Deposit & Payment Breakdown by type
    sum_html = client.get("/route/summary").get_data(as_text=True)
    assert "Deposit &amp; Payment Breakdown" in sum_html
    assert "$150.00" in sum_html  # Sold
    assert "$120.00" in sum_html  # Cash
    assert "$80.00" in sum_html   # Cheque
    assert "Cash" in sum_html and "Cheque" in sum_html

    # Carry-over moves c_open1 & c_open2 to tomorrow (preserving notes), skips duplicate c_dup, leaves s_done
    resp = client.post(
        "/route/carry-over",
        data={"from_date": today.isoformat(), "to_date": tomorrow.isoformat()},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert tomorrow.isoformat() in resp.location

    db.session.expire_all()
    assert db.session.get(RouteStop, s_done.id).route_date == today
    moved_open1 = db.session.get(RouteStop, s_open1.id)
    assert moved_open1.route_date == tomorrow
    assert moved_open1.notes == "Back door"
    assert db.session.get(RouteStop, s_open2.id).route_date == tomorrow
    # Duplicate stop safely left untouched (zero deletes)
    assert db.session.get(RouteStop, s_dup_today.id).route_date == today
    assert db.session.get(RouteStop, s_dup_tmrw.id).route_date == tomorrow


def test_email_statement_and_receipt_backup_verify_and_sw(app, db, monkeypatch):
    """Email statement/receipt PDFs via Resend, backup verify integrity check, and /sw.js + offline banner."""
    from pathlib import Path
    from app.models import ActivityLog, Customer, Invoice, Payment
    from app.helpers import local_today
    from app.backup import make_backup, verify_backup

    _make_user(db, "boss", "owner")
    c = Customer(name="Northern Mart", address="100 Elm St", city="Sudbury",
                 status="active", balance=Decimal("50.00"))
    db.session.add(c)
    db.session.flush()
    db.session.add(Invoice(customer_id=c.id, amount=Decimal("100.00"),
                           invoice_date=local_today(), status="unpaid"))
    p = Payment(
        customer_id=c.id, amount=Decimal("50.00"), amount_sold=Decimal("100.00"),
        payment_type="cash", payment_date=datetime.now(timezone.utc),
        receipt_number="REC-MAIL-1", previous_balance=Decimal("0.00"),
    )
    db.session.add(p)
    db.session.commit()

    sent = []

    def fake_send_email(*, to, subject, html, text=None, attachments=None):
        sent.append({"to": to, "subject": subject, "attachments": attachments})
        return "re_test_123"

    monkeypatch.setattr("app.mail.send_email", fake_send_email)

    client = app.test_client()
    _login(client, "boss")

    # Invalid email rejected cleanly
    bad = client.post(f"/customers/{c.id}/email-statement", data={"email": "not-an-email"})
    assert bad.status_code == 302
    assert len(sent) == 0

    # Valid email statement sends real PDF attachment and logs activity
    ok_stmt = client.post(
        f"/customers/{c.id}/email-statement",
        data={"email": "owner@northernmart.ca", "range": "30d"},
    )
    assert ok_stmt.status_code == 302
    assert len(sent) == 1
    assert sent[0]["to"] == "owner@northernmart.ca"
    assert sent[0]["attachments"][0][0].endswith(".pdf")
    assert sent[0]["attachments"][0][1].startswith(b"%PDF")

    # Valid email receipt sends real PDF attachment
    ok_rec = client.post(
        f"/customers/{c.id}/payments/{p.id}/email-receipt",
        data={"email": "owner@northernmart.ca"},
    )
    assert ok_rec.status_code == 302
    assert len(sent) == 2
    assert "REC-MAIL-1" in sent[1]["subject"]
    assert sent[1]["attachments"][0][1].startswith(b"%PDF")

    actions = {a.action for a in ActivityLog.query.filter_by(customer_id=c.id).all()}
    assert "statement_emailed" in actions
    assert "receipt_emailed" in actions

    # Backup verify passes cleanly without touching DB
    zip_bytes = make_backup()
    info = verify_backup(zip_bytes)
    assert info["tables"] >= 5
    assert info["rows"] >= 3

    # Service worker endpoint + offline banner + CI workflow exist
    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert "javascript" in sw.content_type
    assert sw.headers.get("Service-Worker-Allowed") == "/"
    assert "offline-banner" in client.get("/route/").get_data(as_text=True)
    assert (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "test.yml").exists()
