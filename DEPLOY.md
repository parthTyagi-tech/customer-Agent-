# Deployment Guide (Render)

Two always-on Docker services, **1 instance each**:
- **`orderdesk-backend`** (`type: web`) — public HTTPS FastAPI backend + `/staff` dashboard + `/health`.
- **`wa-bridge`** (`type: pserv`) — **private network only** (no public URL), persistent 1 GB disk mounted at `/data` for `SESSION_DIR=/data/wa_session`.

> **Important:** Keep `numInstances: 1` on both services. `wa-bridge` holds a single WhatsApp Web socket and exclusive session auth files on `/data/wa_session`.

---

## 1. Environment Variables to Set in Render Dashboard

Enter secrets strictly in the Render Dashboard (**never** commit secrets to git or `render.yaml`).

### `orderdesk-backend`
| Variable | Value |
|---|---|
| `DATABASE_URL` | Your Neon pooled connection string (`sslmode=require&channel_binding=require`) |
| `GOOGLE_API_KEY` | Primary Gemini API key |
| `GOOGLE_API_FALLBACK_KEYS` | JSON array of extra Gemini keys (or `[]`) |
| `MODEL_MAIN` | Main Gemini model for multimodal `parse_order` |
| `MODEL_FAST` | Fast Gemini model for intent, reply interpretation, and composition |
| `BRIDGE_SHARED_SECRET` | Random secret string (must match `wa-bridge` exactly) |
| `BRIDGE_URL` | `http://wa-bridge:3001` (Render private network hostname) |
| `BACKEND_URL` | `http://orderdesk-backend:8000` |
| `PUBLIC_BASE_URL` | Your Render public HTTPS URL (e.g., `https://orderdesk-backend.onrender.com`) |
| `DASHBOARD_USER` | Staff HTTP Basic auth username |
| `DASHBOARD_PASSWORD` | Strong staff HTTP Basic auth password |
| `BURST_WAIT_SECONDS` | e.g., `5` |
| `ORDER_CUTOFF_TIME` | e.g., `17:00` |
| `TIMEZONE` | e.g., `Asia/Kolkata` |
| `LARGE_ORDER_MULTIPLIER` | e.g., `3.0` |
| `MAX_CLARIFY_ROUNDS` | e.g., `2` |

### `wa-bridge`
| Variable | Value |
|---|---|
| `BRIDGE_HOST` | `0.0.0.0` (already set in `render.yaml` for private network inside container) |
| `BRIDGE_PORT` | `3001` (already set) |
| `SESSION_DIR` | `/data/wa_session` (already set, persisted on `wa-session-disk`) |
| `BRIDGE_SHARED_SECRET` | **Exact same** random secret as `orderdesk-backend` |
| `BACKEND_URL` | `http://orderdesk-backend:8000` (Render private network hostname) |

---

## 2. Deploy via Render Blueprint

1. Push this repo to GitHub (confirm `.env` and `data/wa_session/` are **not** committed).
2. In Render Dashboard → **New +** → **Blueprint** → select your repository.
3. Render reads [render.yaml](render.yaml) and creates `orderdesk-backend` + `wa-bridge` (with persistent disk `wa-session-disk` mounted at `/data`).
4. Fill in all `sync: false` environment variables listed above and click **Apply**.
5. On each deploy of `orderdesk-backend`, `preDeployCommand` runs:
   ```sh
   python -m app.db.migrate && python -m app.db.seed --safe
   ```
   - Migrations are repeatable (`schema_migrations`-tracked).
   - `--safe` uses `ON CONFLICT DO NOTHING` on `products`, `shops`, and `shop_aliases`, and skips `past_orders.json` if any order already exists — **live prices, stock, and balances are never overwritten**.

---

## 3. Scan the WhatsApp QR Code from Host Logs

1. Open **Render Dashboard → `wa-bridge` → Logs**.
2. Wait for:
   ```text
   Scan QR code below to link WhatsApp:
   ```
3. Zoom out slightly (`Ctrl -`) or maximize the log viewer so the ASCII QR block does not wrap lines.
4. On your phone: **WhatsApp → Settings → Linked Devices → Link a Device**, and scan the QR code from the log pane.
5. Wait for:
   ```text
   WhatsApp bridge connected
   ```
6. Auth state is saved to `/data/wa_session` on the persistent disk, so future deploys reconnect automatically without re-scanning.
7. If logs show **`WhatsApp session logged out`**, open `wa-bridge` **Shell**, remove `/data/wa_session`, restart `wa-bridge`, and scan the fresh QR code.

---

## 4. Check `/health` on Both Services

### Backend (public)
```sh
curl https://<your-backend>.onrender.com/health
# Expected: {"status":"ok"}
```

### Bridge (private only — run from `orderdesk-backend` Shell)
```sh
curl http://wa-bridge:3001/health
# Expected: {"status":"ok","connection":"open","connected":true}
```

### Staff Dashboard
Open `https://<your-backend>.onrender.com/staff/needs-attention` on your phone or browser, sign in with `DASHBOARD_USER` / `DASHBOARD_PASSWORD`, and confirm the top banner reads:
> **WhatsApp Bridge: Connected**
