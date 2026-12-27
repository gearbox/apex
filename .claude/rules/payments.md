---
paths:
  - "src/api/services/billing*.py"
  - "src/api/services/payment*.py"
  - "src/api/services/pricing.py"
  - "src/core/topup_pricing.py"
  - "src/api/routes/billing*.py"
  - "src/api/routes/payment_provider_admin.py"
  - "src/api/services/signup_bonus.py"
  - "src/api/routes/signup_bonus_admin.py"
  - "src/db/repositories/signup_bonus.py"
  - "src/workers/payment_currency_sync.py"
---
Before changing these files, read `src/api/services/payments/CLAUDE.md`: it holds the invariants they must keep.
