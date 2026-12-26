# WhatsApp Order Desk

WhatsApp order desk for a drinks distributor built with Python 3.12, FastAPI, Pydantic v2, LangGraph 1.x (`AsyncPostgresSaver` + `interrupt()`), Gemini (`langchain-google-genai`), PostgreSQL, `httpx`, Jinja2, `pytest`, and a small Node.js TypeScript bridge using `@whiskeysockets/baileys`.

Every inbound text, voice note, or photo terminates as one of:
1. A confirmed order
2. An answered question
3. A staff queue item

## Layout

```text
app/
├── api/        # HTTP API and bridge webhook routes
├── graph/      # LangGraph state graph and interrupt/resume workflow
├── llm/        # Gemini structured-output calls (no DB access)
├── db/         # PostgreSQL pools, migrations, deterministic queries
├── whatsapp/   # Bridge authentication, media handling, outbound replies
├── staff/      # Staff dashboard routes and Jinja2 templates
├── config.py   # pydantic-settings runtime configuration
└── schemas.py  # Pydantic v2 models, enums, constraints, validators
data/           # Externalized catalog, shop, policy, and message data
tests/          # Unit, guard, and integration tests
```

## Setup

1. Copy `.env.example` to `.env` and fill in your credentials, bridge URLs/secret, model names, and rules.
2. Start PostgreSQL (passing `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_PORT` via environment or `.env`):
   ```powershell
   docker compose up -d postgres
   ```
3. Install Python dependencies (using `uv` or `requirements.txt`):
   ```powershell
   uv sync --group dev --python 3.12
   ```
   or:
   ```powershell
   pip install -r requirements.txt
   ```
4. Run tests:
   ```powershell
   .venv\Scripts\pytest.exe -v
   ```

## Core Rules

See [AGENTS.md](AGENTS.md) for the full project rules.
