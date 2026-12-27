# Payments

Scope: billing events, top-up pricing, the sign-up bonus, and NowPayments operations in `src/api/services/`.

## Invariants

9. **Billing events are post-commit only** — `BillingService` (`src/api/services/billing.py`) is a stateless, side-effect-free event-builder: every ledger-mutating method (`check_and_reserve`, `credit`, `refund`, `partial_refund`, `admin_adjust`, `settle_session_usage`) returns a `BalanceEvent` (via `BillingResult`/`SettleUsageResult`) instead of publishing it. Callers **must** publish it via `EventBus.publish_balance(event)` strictly *after* `session.commit` succeeds — publishing before commit would let a rolled-back transaction produce a phantom balance update to SSE subscribers. `EventBus.publish_balance` no-ops safely on `None` and never raises.
   - NowPayments IPN underpayments/overpayments auto-credit proportionally via a ledger-delta (never held for manual review) — `PaymentStatus.PARTIALLY_PAID` is informative and non-terminal; only `COMPLETED` blocks IPN reprocessing.
   - Balance-event targets are resolved from the account row (owner / org members), not from the caller. `credit` takes no `user_id` param — like `admin_adjust`, it resolves SSE targets via the shared `BillingService._resolve_event_targets` helper (personal account → `account.user_id`; enterprise account → all org members).

11. **Tiered free-amount top-up** — `POST /v1/billing/topup/{stripe,nowpayments}` take `amount_usd: int` (whole USD, not a `package_id`). Discount tiers (`Settings.billing_pricing_tiers`, e.g. `{10: 0, 50: 0, 100: 5, 250: 10}`) apply the highest threshold at or below the amount to the **price paid**, never the token count — `tokens_granted = amount_usd * Settings.billing_tokens_per_usd` is always the full pre-discount value; `Payment.amount_usd` stores `total_due` (the discounted charge). `src/core/topup_pricing.py` (`build_quote`, `resolve_discount`, `topup_tiers_for`) is the single pure-math source of truth — both `PaymentService` (the actual charge) and `GET /v1/billing/topup/options` (the UI summary) call it, so they can never disagree. NowPayments IPN crediting is proportional and **uncapped** on overpayment (`target = floor(tokens_granted * ratio)`, ratio in `[0.99, 1.01]` snaps to full) — deliberately overpaying a low-tier invoice buys tokens at that tier's worse discount than the correct higher-tier invoice would, so uncapped crediting is arbitrage-free. There is no DB-backed tier table or admin CRUD yet (env-config + restart); `topup_tiers_for(product_id, settings)` is the seam for per-product pricing later.

**Sign-up bonus** (`src/api/services/signup_bonus.py`) — every path that sets `email_verified_at` for the first time calls `SignupBonusService.grant` in the same transaction: the verification link, a password reset, a Google claim, a Google signup. A new such path must do the same.
   - `signup_bonuses` allows one row per user and one per `(product_id, inbox_key)`. `inbox_key` folds case, `+tags` and Gmail dots, so an alias or a closed account earns nothing, until the account is erased: the row goes with the user, and the inbox can earn once more. Accepted: it takes `ACCOUNT_ERASURE_DELAY_DAYS` (14) per bonus. Never check for an earlier bonus in the ledger.
   - Over `daily_limit` in 24 hours, a bonus is recorded as `held` at its amount, never dropped. Only an admin's release pays it.
   - `daily_limit` counts bonuses by the day they were **earned** (`created_at`), never by `granted_at`: releasing a backlog must not hold today's users.
   - The guard trusts that an address belongs to its account for good. `User.email` never changes; `PATCH /v1/users/me` refuses it.
   - The amount lives in `signup_bonus_settings`, never in `Settings`: admins change it at runtime.

## NowPayments dashboard requirements

Per-product dashboard config that has no code-side representation — must be set manually:

- **IPN format: any of them.** `NowPaymentsGateway.verify_webhook` HMAC-verifies against the raw wire bytes first, then against a lexeme-preserving canonical re-serialization (`src/api/services/payments/ipn_canonical.py`) that reproduces NowPayments' signed bytes regardless of whether numbers arrive as JSON literals ("Classic"), quoted strings ("All-Strings"), or mixed. The dashboard toggle is no longer a correctness dependency — historically this implementation required "All-Strings"; that constraint is gone.
- **IPN callback URL is no longer a dashboard responsibility.** Apex sends an explicit per-invoice `ipn_callback_url` (`Settings.nowpayments_ipn_callback_url`, e.g. `https://api.example.com/v1/billing/webhooks/nowpayments`) on every invoice-creation call, which NowPayments prefers over the store-level dashboard URL. This is required config — invoice creation raises (500) if it's unset — because staging and prod share one NowPayments account and a single dashboard field can't route both. Keep the IPN *secret* configured per-product as before (unrelated to the callback URL). The dashboard's "resend IPN" button remains the recovery tool for missed deliveries and is safe against our idempotent handler.
- **Payout currency + payout wallet address** configured per product — settlement conversion from whatever currency the customer paid in happens on the NowPayments side, not in Apex.
- **Enabled-currencies list** — Apex never validates `pay_currency` against a hardcoded list; NowPayments' own 4xx on invoice creation is the validator.

---


## Locks

- Sign-up bonus: `signup_bonus_settings` → `signup_bonuses` → `token_accounts`. The settings row serializes the bonuses of a product, so decide a bonus last in its transaction.
- Keep billing account and ledger changes inside one transaction; publish the resulting balance event only after commit.

## Gotchas

- Discounts change the paid price, never the number of tokens granted.

## Tests that guard this

- `tests/integration/test_signup_bonus.py`
- `tests/unit/payments/test_payment_service.py`
- `tests/unit/payments/test_nowpayments_gateway.py`
