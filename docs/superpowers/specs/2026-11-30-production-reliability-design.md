# Production reliability workstreams — design spec

**Date:** 2026-11-30  
**Status:** Approved by owner for implementation planning; not yet deployed  
**Scope:** Payouts/manual settlement, checkout sessions, listing inventory, notification preferences, owner-only Paystack webhook registration

## 1. Summary

This spec covers five related workstreams on the live Harbour Hub marketplace. The work must not reset data. It introduces a manual-first payout path, strengthens checkout session semantics, adds listing MoQ/stock enforcement, makes `NotificationPreference` the single source of truth for notification email, and adds an owner-only webhook registration endpoint.

Implementation order:

1. Payouts and manual settlement
2. Checkout sessions and order routing
3. Listing MoQ and stock
4. Notification preferences and unsubscribe
5. Owner-only webhook registration

All migrations are additive/reconciling. Every deploy requires explicit owner approval.

## 2. Decisions recorded

| Area | Decision |
| --- | --- |
| Payout dispatch | `PAYOUT_DISPATCH_MODE=manual|paystack`, default `manual`. No automatic Paystack Transfers unless explicitly enabled. |
| Unfreeze | Respects the configured payout mode. Manual mode re-notifies finance without dispatch. |
| Finance recipients | Existing `_admin_recipients()` only: active staff, admin, and super-admin users. No separate env list. |
| Mark as Paid | Requires mandatory `settlement_reference` and proof URL; records `paid_by` and `paid_at`. |
| Checkout siblings | Atomic session. Cancelling any unpaid sibling cancels the whole session and all unpaid orders. |
| Session expiry | 30 minutes from creation. Expired sessions cannot be retried; pending orders are cancelled. |
| Preference migration | Full migration from legacy `UserPreference` email flags into `NotificationPreference`. |
| Direct emails | Product emails honor preferences; OTP, password reset, and account-security emails are exempt. Signed one-click unsubscribe sets `marketing.email=False`. |
| Inventory | `min_order_quantity` and `available_quantity`; decrement only on paid buy orders with row locking; restore on cancellation/refund. |
| Error format | Top-level JSON with `error`, `code`, and relevant quantity fields. |
| Escrow direction | Globus Bank escrow account first; Paystack Transfers retired by default. |
| Webhook registration | Owner-only API endpoint; all other dashboard staff receive `403`. |

## 3. Payouts, manual mode, and escrow

### 3.1 Current behavior

`PayoutListCreateView.perform_create()` validates the bank destination and balance before wallet movement, locks the wallet row, allocates earnings, debits the wallet, writes a `WalletTransaction`, notifies admins, and dispatches `process_payout_task.delay()`. `PayoutUnfreezeView` restores `requested` and requeues the Paystack task. `AdminMarkPayoutPaidView` currently accepts no proof and rejects only `paid`.

### 3.2 Design

- Add `PAYOUT_DISPATCH_MODE` to `hb/settings.py`, default `manual`.
- Add `payout_dispatch_enabled()` to `apps/financials/services.py`. It returns `True` only when the mode is `paystack`.
- Modify `PayoutListCreateView.perform_create()`:
  - Keep all existing locked wallet checks, allocation, debit, and `WalletTransaction` behavior.
  - Always call `notify_admin_payout_requested()` after the atomic block.
  - Call `process_payout_task.delay()` only when `payout_dispatch_enabled()` is true.
  - In manual mode the payout remains `requested`; no Paystack recipient or transfer is created.
- Modify `PayoutUnfreezeView`:
  - Restore status to `requested`.
  - Re-notify admins.
  - Dispatch `process_payout_task.delay()` only when `payout_dispatch_enabled()` is true.
- Extend `apps/financials/models.py::Payout` with:
  - `settlement_reference` — `CharField`, blank allowed.
  - `paid_by` — nullable FK to the user model.
  - `paid_at` — nullable `DateTimeField`.
  - Reuse existing `receipt_url` for proof URL.
- Replace the `request=None` schema on `AdminMarkPayoutPaidView` with a request serializer requiring:
  - `settlement_reference`
  - `receipt_url`
- Allowed statuses for Mark as Paid: `requested`, `processing`, `frozen`.
  - `paid` returns `400 {"error": "Payout already marked as paid."}`.
  - `failed` returns `400 {"error": "Failed payouts must be re-requested."}`.
  - Missing allocations retain the current `400`.
- Update `settle_payout()` to record `paid_by`, `paid_at`, status `paid`, and `processed_at`.
- Update `AdminActionLog` description to include the settlement reference and proof URL.
- Keep vendor `payout_processed` notification unchanged.

### 3.3 Escrow boundary

This phase implements the manual settlement primitives and disables automatic Paystack Transfers by default. It does not implement a Globus API client because account/API details are not yet available. That integration is a separate follow-up. Paystack remains the revenue collection gateway until the escrow account is approved and configured by the owner.

### 3.4 Error handling

- Missing bank/default account or insufficient balance remains `400` before any wallet row is touched.
- Missing proof/reference on Mark as Paid returns `400 {"error": "..."}`.
- Paystack transfer failures continue to call `fail_payout()` with reversal logging and notifications; no automatic retry is added.

### 3.5 Tests

- Manual mode: no task dispatch, status remains `requested`, admin notification is sent.
- Automatic mode: task dispatch occurs exactly as today.
- Unfreeze in both modes.
- Mark as Paid validation, idempotency, allocation requirement, vendor notification, and admin action log.
- Late success after `failed` still re-debits before settlement.

## 4. Checkout, retry, verification, and order routing

### 4.1 Current behavior

`CheckoutSession` has only `buyer`, `total_amount`, `currency`, and `created_at`. Checkout creates one session, one `Payment`, and one order per selected cart item. Retry mutates that single payment, blocks only `SUCCESS`, and omits `checkout_session_id` from most verification responses. Order detail/action routes use `<int:pk>`, while tracking routes use `<str:pk_or_num>`.

### 4.2 Data model

Extend `apps/commerce/models.py::CheckoutSession`:

- `status`: choices `pending`, `paid`, `cancelled`, `expired`; default `pending`.
- `expires_at`: nullable `DateTimeField`, indexed.
- `paid_at`: nullable `DateTimeField`.
- `cancelled_at`: nullable `DateTimeField`.

Data migration:

- Backfill `expires_at = created_at + 30 minutes`.
- Mark pending sessions whose computed expiry is in the past as `expired`.
- Do not auto-cancel existing orders in the migration; leave them for manual reconciliation.

### 4.3 Session behavior

- New sessions expire 30 minutes after creation.
- Add `expire_checkout_sessions_task` to Celery beat. It marks sessions `expired` and cancels all their `pending_payment` orders.
- Atomic session rule:
  - Cancelling any unpaid sibling cancels the whole session and all `pending_payment` orders in it.
  - A `paid` or `cancelled` session cannot be retried.
- `RetryPaymentView`:
  - Uses `session.total_amount` unchanged.
  - Rejects `paid`, `cancelled`, and `expired` sessions with `400 {"error": "..."}`.
  - Sets `payment.status = pending` before reinitialization so webhook settlement can promote it.
  - Keeps the existing structured gateway-limit payload.
- Paid/cancelled retry errors use `{"error": "..."}` rather than `{"message": "..."}`.

### 4.4 `checkout_session_id` exposure

Every response listed below includes `checkout_session_id` as an integer or `null`:

- `CheckoutResponse` inline schema in `apps/commerce/views.py`.
- `OrderSerializer`.
- `OrderListTrackingSummarySerializer`.
- Buyer `my-orders` and seller `store-orders` via those shared serializers.
- `PaymentVerifyView` success, failed/refunded, pending, gateway success awaiting webhook, gateway-unavailable `503`, and unknown-reference `404`.

`PaymentVerifyView` replaces `get_object_or_404` with an explicit lookup so its `404` body can include `checkout_session_id: null`.

### 4.5 Routing

Change these routes in `apps/commerce/urls.py` from `<int:pk>` to `<str:pk_or_num>`:

- order detail
- invoice PDF
- cancel
- extend rental
- item extend rental
- activity
- ship
- confirm receipt

Tracking routes already use `<str:pk_or_num>`. Add a resolver that accepts a numeric id or an `order_number`; invalid non-numeric values return `404`. Keep literal routes such as `my-orders`, `store-orders`, and `recent-sales` registered before dynamic routes.

### 4.6 Tracking summary serializer

`OrderListTrackingSummarySerializer` gains:

- read-only `id` alias
- read-only `purchase_type`, taken from the order’s first `OrderItem`

Mixed-purchase orders are not supported by the current order grain; this is documented rather than silently generalized.

### 4.7 Tests

- Multi-order checkout and retry scope.
- Sibling cancellation and atomic session cancellation.
- Expiry task and expired-session retry error.
- Response-field matrix for all verify branches, including `503` and `404`.
- Route resolution by id and `order_number`.
- Gateway-limit payload remains exact.

## 5. Listing MoQ and stock

### 5.1 Data model

Add to `apps/listings/models.py::Listing`:

- `min_order_quantity` — `PositiveIntegerField`, default `1`, `MinValueValidator(1)`.
- `available_quantity` — nullable `PositiveIntegerField`, `MinValueValidator(0)`.
  - `null` means unlimited.
  - `0` means out of stock.
- `CheckConstraint` for `min_order_quantity >= 1` and `available_quantity >= 0` where not null.

Add to `apps/commerce/models.py::OrderItem`:

- `stock_decremented` — boolean, default `False`, so restoration cannot double-credit stock.

### 5.2 Serializers and filters

- Add both listing fields to list/detail/create/update serializers and store mini serializers.
- Add filters in `apps/listings/filters.py`:
  - `in_stock=true` — `available_quantity IS NULL OR available_quantity > 0`
  - `available_quantity_min`
  - `min_order_quantity_max`

### 5.3 Inventory helper

Create `apps/listings/inventory.py` with:

- `validate_quantity(listing, quantity, purchase_type)`
- `decrement_stock(listing, quantity)`
- `restore_stock(listing, quantity)`

Validation and mutation boundaries:

- Enforce MoQ/stock at quote create, quote patch, chat quote, move-to-cart, cart add/update, checkout, and `finalize_payment()` for paid buy orders.
- Quote patch recomputes `standard_price` as quantized money using the same currency rules as quote creation.
- Decrement only on paid `buy` orders, using `select_for_update()` on the listing row.
- Rent and lease never decrement.
- Restore on cancellation/refund only when `OrderItem.stock_decremented=True`, then clear the flag.
- If stock is exhausted between checkout and payment, `finalize_payment()` does not mark the order paid. It marks the payment failed, cancels the order, triggers the existing refund path, and creates an admin alert.

### 5.4 Error format

```json
{
  "error": "Requested quantity exceeds available stock.",
  "code": "insufficient_stock",
  "min_order_quantity": 2,
  "available_quantity": 5
}
```

For MoQ failures, `code` is `below_min_order_quantity`.

### 5.5 Tests

- Boundary tests for `null`, `0`, MoQ, rent/lease, race at payment time, cancellation/refund restoration, and filters.

## 6. Notifications, preferences, and unsubscribe

### 6.1 Data migration

Add a migration in `apps/notifications`:

- `email_newsletter` and `email_promotions` map to `marketing.email`.
- `email_unsubscribe_all` maps to `marketing.email=False` and `messages.email=False`.
- `email_order_updates` maps to `transactional.email`; transactional email remains forced true by design.

Keep legacy `UserPreference` columns for compatibility. `UserPreferenceSerializer` must stop treating them as the source of truth and derive representation values from `NotificationPreference`.

### 6.2 Central email helper

Create `apps/notifications/email.py`:

- Checks `NotificationPreference` for the event category.
- Appends the unsubscribe footer to non-security emails.
- Exempts OTP, password reset, and account-security emails from preference gating and footer injection.

Refactor product email senders in:

- `apps/accounts/emails.py`
- `apps/accounts/tasks.py`
- `apps/admin_panel/tasks.py`
- `apps/inquiries/tasks.py`
- `apps/support/views.py`

`apps/notifications/services.py` remains the dispatcher and preference gatekeeper. `apps/notifications/channels.py` remains the only provider-facing module.

### 6.3 Unsubscribe

- Use Django `signing.dumps` with a token containing user id, category `marketing`, and timestamp.
- Add public `GET /notifications/unsubscribe/?token=...`.
- A valid token sets `marketing.email=False` and returns a simple HTML confirmation.
- Invalid or expired tokens return `400` without changing preferences.

### 6.4 Tests

- Preference enforcement per category/channel.
- Forced transactional in-app and email.
- Unsubscribe token validity, replay safety, and preference update.
- Adapter `sent`/`skipped` behavior with and without credentials.
- Docs state that production delivery is unverified until the owner confirms email, push, SMS, and staff webhook.

## 7. Owner-only webhook registration

### 7.1 Design

- Add `AdminWebhookRegistrationView` in `apps/admin_panel/views.py`.
- Permission: authenticated dashboard staff **and** `get_dashboard_staff_role(user) == StaffRole.SUPER_ADMIN`. All other users receive `403`.
- Route: `POST /admin-panel/webhooks/paystack/register/`, matching the existing `admin-panel/` URL prefix in `hb/api_urls_v1.py`.
- Request body: webhook `url`, optional event list.
- Add a Paystack client helper in `apps/commerce/paystack.py`, using only server-side secret-key configuration.
- Keep canonical `/commerce/webhooks/paystack/` and legacy `/commerce/payment/webhook/` unchanged.
- Docs state that webhook registration and rotation are owner-only operations.

### 7.2 Tests

- Owner success.
- Non-owner `403`.
- Unauthenticated `401`.
- Mocked gateway failure.
- Payload validation.

## 8. Cross-cutting gates

Migrations are required in:

- `financials`
- `commerce`
- `listings`
- `notifications`

No data resets are permitted. Regenerate API reference with:

```bash
python manage.py spectacular --file schema.yml --validate
python scripts/generate_api_reference.py
```

Full verification gate before deploy:

- `pytest`
- `python manage.py check`
- `python manage.py makemigrations --check --dry-run`
- flake8 F gate
- schema validation

Deploy requires explicit owner approval for each production change.

## 9. Non-goals

- No Globus API client or escrow-provider SDK is implemented in this phase.
- No Paystack Transfers are sent in manual mode.
- No automatic splitting of over-limit payments is added.
- No legacy email columns are physically removed; they are deprecated only.
- No existing orders are auto-cancelled by the checkout-session data migration.
- No production deploy occurs as part of spec approval.

## 10. Approval record

- Owner approved the consolidated design on 2026-11-30.
- The next step is the implementation plan, not code.
