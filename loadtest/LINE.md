# LINE load test (docs-and-plan#337)

Tests the webhook and chat, LIFF routes, and cron jobs, with a fake LINE and a fake LLM.

| File | What it is |
|---|---|
| `line_stub.py` | fake LINE Messaging API, ID-token check and OpenAI-style LLM; records every call |
| `seed_line.py` | linked farmers, open tasks, due reminder schedules; `--cleanup` removes them |
| `line_load.py` | scenarios `chat`, `slow`, `liff`, `cron`, `burst`; prints a Markdown table and logs each run in `runs-line/` (commit them) |

**Never run this against a database with real farmers**: the reminder job messages every
linked account, and `LINE_API_BASE_URL` is the only thing keeping it off real LINE.

## Run it locally

A database with the schema (the `database` repo's migrations, or `tests/resources/schema.sql`
plus a `farmer` role holding the permissions in `tests/integration/auth_helpers.py`).

```bash
# 1. the stub (delays in seconds; also settable while running, POST /_config)
STUB_LINE_DELAY=0.1 STUB_LLM_DELAY=1 uvicorn line_stub:app --app-dir loadtest --port 8900

# 2. backend-hub, pointed at the stub. Run it where there is no .env, or the .env wins nothing
#    you set here but supplies everything you didn't.
export DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/loadtest
export JWT_KEY=loadtest-only-key-of-at-least-32-bytes CRON_SECRET=loadtest
export CHATBOT_SERVICE_KEY=loadtest LINE_CHANNEL_SECRET=loadtest LINE_CHANNEL_ACCESS_TOKEN=loadtest
export LINE_API_BASE_URL=http://127.0.0.1:8900 LIFF_ID=1234567890-loadtest
export LLM_MODEL=openai/stub LLM_API_KEY=stub OPENAI_API_BASE=http://127.0.0.1:8900/v1
uvicorn src.main:app --port 8766

# 3. seed, run, clean up (same shell variables)
python loadtest/seed_line.py --db postgresql://postgres:postgres@127.0.0.1:5433/loadtest --users 50
python loadtest/line_load.py chat --users 20
python loadtest/seed_line.py --db <same DSN> --cleanup
```

Scenarios: `chat`, `buttons` (edit, cancel, multi-choice), `slow`, `liff`, `cron`, `burst`.
`--query-stats <DSN>` lists the statements that took the most time. `seed_line.py --tasks N`
sets the number of open tasks and reminder schedules. A server that was running before a seed
caches the handler list: restart or redeploy it.

## Against a Vercel preview

Deploy the stub somewhere the preview can reach, create a Neon branch **with no real LINE
accounts** (delete `auth.line_identity` rows on the branch first), set the variables above on
the preview only, and seed with `--not-production`. A preview behind Vercel Authentication
also needs `VERCEL_BYPASS` set to its Protection Bypass for Automation secret.
Statement counts (`cron --reset-db`) need `pg_stat_statements` (on Neon it can be created;
locally, start Postgres with `-c shared_preload_libraries=pg_stat_statements`).

Results: [REPORT-LINE-2026-12-05.md](REPORT-LINE-2026-12-05.md).
