# Historic Transaction Editing + Balance Recompute Engine

**Date:** 2026-06-30
**Status:** Approved — all decisions resolved (best-practice AR defaults)
**Author:** Claude (Opus 4.8) with K. Cahill

## 1. Problem

Office staff and the owner need to **edit historic transactions after the day is over** — fix a wrong amount, fix a wrong date, change payment type/notes, delete a transaction, or add one that was missed (backdated) — and have **everything reconcile**: the customer balance, invoice paid/unpaid status, and all reports.

Today this is unsafe. `customer.balance` is a running number patched imperatively at each write; each `Payment` stores a `previous_balance` snapshot; invoice paid status is marked imperatively via FIFO with `paid_by_payment_id` links. The moment a historic transaction is edited or backdated, those snapshots and FIFO links no longer correspond to reality, and there is no single source of truth to reconcile against. (The same fragility produced the `delete_payment` snapshot bug fixed in commit `50db974`.)

## 2. Goals / Non-goals

**Goals**
- Edit any historic transaction: amount sold, amount paid, date, payment type, notes; delete; add backdated.
- After any such change, balance + invoice status + reports are all consistent, by construction.
- No database schema migration (work entirely on existing `payments` and `invoices` tables).
- Preserve current behavior: overpayments are **forgiven** (not carried as credit); reports keep using `Invoice.amount` / `Payment.amount_sold` for sales and `Payment.amount` for collections.
- Editing/deleting is restricted to owner/admin, matching today's delete authorization.
- Every edit/delete is recorded in `ActivityLog` (and `AdminAuditLog`) as a log-and-overwrite trail (`"sale edited: $50 → $500"`).

**Non-goals**
- No immutable/reversing-entry ledger (we overwrite values and log the change).
- No append-only ledger redesign; keep the denormalized `customer.balance` for report/list/nav performance.
- No new transaction "adjustment" type — direct adjustments and opening balances are modeled with the existing manual-invoice feature (see §6).
- No change to report semantics or the sales-vs-collections rule.

## 3. Current state (reference)

- Balance is mutated imperatively in 7 places: `record_payment`, `add_invoice`, `delete_invoice`, `void_invoice`, `mark_invoice_paid` (`app/routes/customers.py`), `complete_stop` (`app/routes/route.py`), plus direct sets in `edit` customer and CSV import (`app/routes/admin.py`).
- Every sale auto-creates an `Invoice` (`amount = amount_sold`, `invoice_number = receipt_number`).
- `Invoice.status ∈ {unpaid, paid, void}`; void invoices are excluded from all reports.
- `balance` is conceptually `Σ(non-void invoices) − Σ(payments collected)`, floored at 0 — but maintained by hand, so it can drift.

## 4. Core design: the recompute engine

A single function is introduced as the **only** code allowed to set `customer.balance` and invoice paid-status:

```
recompute_customer(customer_id)  # caller already holds the customer row lock
```

### Algorithm (chronological replay)

Gather the customer's `Invoice` rows (all statuses) and `Payment` rows. Build an event list and sort by `(date, kind)` where on a date tie **debits (invoices) sort before credits (payments)**, with row `id` as a final stable tiebreak.

```
running = Decimal("0")
unpaid_queue = []                      # FIFO: oldest unpaid invoices first
for event in sorted_events:
    if event is Invoice and status != "void":
        running += invoice.amount
        unpaid_queue.append(invoice)   # provisionally unpaid
        invoice.status = "unpaid"; invoice.paid_by_payment_id = None
    elif event is Payment:
        credit = payment.amount
        running = max(running - credit, Decimal("0"))   # overpayment FORGIVEN
        # FIFO-mark invoices paid until this payment's credit is exhausted
        while unpaid_queue and credit >= unpaid_queue[0].amount:
            inv = unpaid_queue.pop(0)
            inv.status = "paid"; inv.payment_type = payment.payment_type
            inv.paid_by_payment_id = payment.id
            credit -= inv.amount
        # partial remainder leaves the head invoice unpaid (no partial-paid state, as today)
customer.balance = running
```

Key rules baked in:
- **Sales come from `Invoice` rows, never `Payment.amount_sold`.** Every sale has a backing invoice, so using both would double-count. The engine ignores `Payment.amount_sold` for balance math.
- **Progressive flooring** (`max(running - credit, 0)` per payment) reproduces today's "overpayment forgiven" behavior. A forgiven overpayment is *not* carried forward to offset a later sale.
- **Void invoices** are skipped entirely; their status is never modified by the engine.
- **FIFO is authoritative for paid-status.** `mark_invoice_paid` becomes "record a collection"; which invoices then *show* paid is decided by oldest-first FIFO (consistent with the app's aging model). This is a deliberate simplification — see §9 Edge Cases.
- Idempotent: running it twice yields identical balance and statuses.

### Write-path unification

All 7 transaction write paths stop doing their own balance arithmetic and instead call `recompute_customer(customer.id)` at the end, inside the `with_for_update()` lock they already take. `delete_payment` is refactored to delete the row(s) + recompute, replacing the manual inverse-delta from `50db974`. This collapses the entire class of drift bugs into one tested function.

Direct balance sets (`edit` customer form, CSV import) are addressed in §6.

## 5. Editing historic transactions

New owner/admin-only endpoints in `app/routes/customers.py`:

- `edit_payment(id, payment_id)` — POST. Fields: `amount_sold`, `amount_paid`, `payment_type`, `payment_date`, `notes`. Validates like `record_payment` (non-negative, valid type). If `amount_sold` changes, the linked auto-invoice's `amount` is updated in lockstep (matched by `invoice_number == payment.receipt_number`). `receipt_number` is **immutable** — editing the date does not regenerate it. Then `recompute_customer`.
- `edit_invoice(id, invoice_id)` — POST. Fields: `amount`, `invoice_date`, `description`, line items. Then `recompute_customer`.

Both wrap mutations in `try/commit/except rollback`, lock the customer row first, and write an `ActivityLog` + `audit()` entry describing the before→after change.

**UI:** an edit (pencil) action on each row of the customer-profile timeline (`templates/customer_profile.html`), gated to `current_user.is_admin or role == 'owner'` exactly like the existing delete button. It opens a small inline form/modal reusing the existing payment-modal styling and `theme-input` classes. All destructive/edit actions keep `confirm()` and CSRF tokens; submit buttons disable on click per the project's double-submit rule.

## 6. Direct adjustments & opening balances (no new type)

**Best practice:** a running-balance AR system never lets a balance be typed directly — derived-only balances are the single source of truth and keep every change auditable. So all balance changes flow through real transactions:

- **Opening balance (onboarding).** The new-customer form keeps an easy "opening balance" field, but under the hood it creates a **backdated opening invoice** (`description = "Opening balance"`) dated to a pre-system date. CSV import's `balance` column does the same. The raw `balance` field on the Edit-customer form and the direct CSV balance-set are **removed as balance-setting paths**.
- **Later corrections.** An owner-only **"Adjust balance"** action records an explicit adjustment transaction — a backdated/ today-dated invoice to *increase* what's owed, or a credit `Payment` to *decrease* it — with a required reason captured in `notes` + `ActivityLog`. Never a raw overwrite.

Because every adjustment is an ordinary invoice/payment, the recompute engine handles them with no special cases. Removing raw balance-set is the one user-facing behavior change (decided: replace with the explicit adjustment workflow above).

## 7. One-time reconciliation (no schema change)

Before balances become derived, a one-off CLI command (`flask reconcile-balances`, registered in `app/cli.py`) makes existing balances reproducible by the engine:

1. For each customer, compute the replay balance from existing rows.
2. If it differs from the stored balance, create **one backdated balancing row** dated to the day before the customer's earliest transaction (a pre-system date, outside every report window):
   - stored > replay → a balancing **`Invoice`** for the positive gap (`description = "Opening balance (reconciliation)"`).
   - stored < replay → a balancing **`Payment`** (`amount = gap`) for the negative gap.
3. Re-run recompute; assert the result now equals the original stored balance.

The command runs `--dry-run` by default and prints a full preview (customer, old balance, gap, proposed row) for owner approval before `--apply` writes anything. Result: **every current balance stays identical**, now fully transaction-backed. Because the rows are pre-system dated, they never appear in dated sales/collections reports.

## 8. Data model

**No schema changes.** Existing columns suffice:
- `Payment`: `amount`, `amount_sold`, `payment_type`, `payment_date`, `notes`, `receipt_number`, `previous_balance` (retained for receipts/exports; no longer authoritative for balance), `id`.
- `Invoice`: `amount`, `invoice_date`, `status`, `payment_type`, `paid_by_payment_id`, `invoice_number`, `id`.

No new migration file; the Alembic chain is untouched, so the Railway `flask db upgrade` on deploy is unaffected.

## 9. Edge cases

- **Same-timestamp sale + collection** (one `record_payment`): the auto-invoice (debit) sorts before the payment (credit), reproducing `+sold then −paid` netting without spurious flooring.
- **`mark_invoice_paid` targeting a non-oldest invoice:** under FIFO recompute, the collection marks the *oldest* unpaid invoice(s) instead. Net balance is identical; paid-status may shift to an older invoice. **Decided:** this is correct for a balance-forward AR system — payments apply oldest-first, matching the app's documented aging model. The "mark paid" button stays, but is modeled as "record a collection of the invoice's outstanding amount," with FIFO deciding which invoice(s) show paid.
- **Negative reconciliation gap:** handled by a backdated credit `Payment` (§7).
- **Editing a payment's date** reshuffles FIFO order — handled automatically by replay; `receipt_number` stays fixed.
- **Deleting a sale** removes its auto-invoice (as today) then recomputes.
- **Partial payments:** no partial-paid invoice state exists today; preserved — a payment that doesn't fully cover the head invoice leaves it unpaid and the remainder reduces `balance` only.
- **Void invoices** remain void across recompute; their amount is excluded from owed and from FIFO.

## 10. Testing

- Recompute unit tests: edit-amount, edit-date (FIFO reorder), backdated insert, delete, overpayment-forgiveness (forgiven not carried), void exclusion, idempotency (recompute twice = no-op).
- Equivalence test: for a freshly recorded sequence, recompute reproduces the same balance/statuses the imperative paths produced (guards the write-path refactor).
- Reconciliation test: a customer with a manually-set balance gets a backdated balancing row such that recompute reproduces the original balance exactly.
- Endpoint tests: `edit_payment` / `edit_invoice` happy paths + authorization (non-admin → 403, demo blocked).
- Extends the existing `tests/test_payment_deletion.py` patterns and pytest fixtures.

## 11. Rollout & safety

- Migration-free → deploy is a code-only change; `flask db upgrade` stays a no-op.
- Ship order: (1) recompute engine + write-path refactor + tests; (2) `reconcile-balances` CLI, run `--dry-run` on a prod DB copy, review, then `--apply`; (3) edit endpoints + UI; (4) remove direct balance-set paths.
- Concurrency: recompute runs inside the existing customer row lock.
- Performance: O(transactions per customer) per write; negligible at current scale. Note if any customer exceeds a few thousand rows.
- Live app: never push without owner approval; verify `/health` and a manual edit→balance spot-check after deploy.

## 12. Resolved decisions

Both prior open questions are resolved to standard AR best practice:

1. **Balances are derived-only; no raw balance-set.** Opening balances and corrections flow through real transactions (backdated opening invoice; owner-only "Adjust balance" action). The Edit-customer raw `balance` field and direct CSV balance-set are removed. (§6)
2. **Payments apply oldest-first (FIFO / balance-forward).** "Mark paid" records a collection; FIFO decides which invoice shows paid. (§9)
