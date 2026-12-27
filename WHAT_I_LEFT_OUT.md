# What I Left Out and Why

1. **Official WhatsApp Business Cloud API (used Baileys bridge instead)**
   Connecting directly via Meta's official Cloud API requires business verification, approved message templates, and billing setup. Using `@whiskeysockets/baileys` let me ship a working live WhatsApp order desk quickly with text, voice notes, photos, and QR linking. For production scale, migrating to the official Cloud API would remove unofficial-session disconnection risk.

2. **Payments, GST E-Invoicing, and ERP/Accounting Sync**
   Confirmed orders are priced deterministically from Postgres (with tax rates, subtotals, and grand totals) and exported via CSV from `/staff/orders`. Real payment collection, credit reconciliation, GST e-invoicing, and Tally/ERP integrations depend on each distributor's existing stack, so they were kept out of scope.

3. **Full Back-Office Admin UI & Multi-User Roles (RBAC)**
   The staff dashboard focuses on daily operations (Needs Attention, Case Review, Today's Orders, Dispatch, and WhatsApp QR) behind HTTP Basic Auth. Adding individual staff logins, role permissions, and UI editors for products, prices, shop credit limits, and aliases was deferred while master data stays manageable in Postgres and seed files.

4. **Dedicated Media Storage, HA Scaling & Monitoring**
   Both services run as single instances (1 FastAPI backend + 1 private `wa-bridge` with a persistent session volume), and inbound photos/voice notes are stored in Postgres (`case_media`). That keeps deployment small and reliable for testing. Higher order volumes would call for S3/R2 object storage, uptime/error alerting, and per-sender error-reply throttling (to stop external auto-responder loops).

5. **Scheduled Nudges & Continuous Live-LLM Evaluation**
   Unanswered drafts remain visible in the dashboard so staff choose when to follow up rather than spamming shops automatically (silence never confirms an order). Automated tests use mocked LLMs for determinism; real-world accuracy on faint handwriting or rare regional accents needs ongoing monitoring against real distributor traffic.
