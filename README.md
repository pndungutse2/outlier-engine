# Outlier Intelligence Engine

Baseline-relative anomaly detection on social engagement data. Finds videos performing
5–20x above their channel's own baseline, then tears down *why* they broke out.

**Status: Milestone 0 — skeleton.** API + Postgres, containerized, deployed, CI green.
Every subsequent milestone ships to the live URL.

## Roadmap

| Milestone | Deliverable |
|---|---|
| **0 — Skeleton** ✅ | FastAPI + Postgres, Docker, deployed, CI |
| 1 — Outlier Engine | YouTube ingestion, per-channel baselines, anomaly scoring |
| 2 — Understanding | Whisper transcription + embeddings, outliers only |
| 3 — Teardown Agent | LLM hook/format analysis, RAG over corpus |
| 4 — Strategy + Dashboard | Content briefs, thin UI |
| 5 — Hardening | Monitoring, load, eval suites |

## Local development (Windows)

Prereqs: [Docker Desktop](https://www.docker.com/products/docker-desktop/) with WSL2 backend,
[uv](https://docs.astral.sh/uv/), Git.

```powershell
# One command — API on :8000, Postgres on :5432
docker compose up --build
```

- API: http://localhost:8000
- Interactive docs: http://localhost:8000/docs
- Health (proves DB connectivity): http://localhost:8000/health

Code hot-reloads: edit files in `app/`, the container restarts automatically.

Run tests and lint natively (no Docker needed — DB is mocked in tests):

```powershell
uv sync
uv run pytest -v
uv run ruff check .
```

## Week 0 checklist

### Day 1 — Runs locally
- [ ] Install Docker Desktop (enable WSL2 backend) + uv + Git
- [ ] `git init`, create private GitHub repo `outlier-engine`, push
- [ ] `uv sync` then `uv run pytest` — tests green
- [ ] `docker compose up --build` — visit `/health`, see `database: ok`
- [ ] Stop Postgres (`docker compose stop db`), hit `/health` again, see 503 — you now trust your healthcheck

### Day 2 — Runs on the internet
- [ ] Sign up at [Railway](https://railway.app) (Hobby, ~$5/mo)
- [ ] New Project → Deploy from GitHub repo → select `outlier-engine` (it detects the Dockerfile)
- [ ] In the same project: **+ New → Database → PostgreSQL**
- [ ] On the API service → Variables → Add: `DATABASE_URL` = `${{Postgres.DATABASE_URL}}` (reference the DB service), `APP_ENV` = `production`
- [ ] Settings → Networking → Generate Domain
- [ ] Open `https://<your-app>.up.railway.app/health` — `database: ok` from a live URL. **Milestone 0 demo exists.**

### Day 3 — Guards itself
- [ ] Push a trivial commit — watch GitHub Actions run lint + tests
- [ ] Confirm Railway auto-deployed the commit (push-to-deploy is on by default)
- [ ] Break a test on a branch, open a PR, watch CI fail — now you trust CI
- [ ] Add repo README badge, screenshot `/docs` for the portfolio log

Done early? Start Milestone 1 planning: get a [YouTube Data API key](https://console.cloud.google.com/apis/library/youtube.googleapis.com) (free, 10k units/day) — but don't write ingestion code yet.

## Architecture notes

- **Config**: `app/config.py`, env-driven via pydantic-settings. Railway's `postgres://` URL is auto-rewritten to the `postgresql+asyncpg://` form SQLAlchemy needs.
- **DB**: async SQLAlchemy 2.0. No tables in M0 — schema + Alembic migrations land in M1 alongside the first real models (`channels`, `videos`, `stat_snapshots`).
- **Why Railway first**: fastest path to a live URL with managed Postgres. Milestone 5 revisits hosting (VPS + Compose or Fly.io) when there's something worth hardening.
