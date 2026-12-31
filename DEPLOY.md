# Deploying Closet Manager (UAT)

Container-based, deployed on Railway. All app state lives under
`DATA_DIR` (default `/data` in the image) — mount a **persistent volume** there so
redeploys don't wipe data.

## Required environment variables

| Var | Notes |
|-----|-------|
| `ANTHROPIC_API_KEY` | Claude — detection, tagging, suggestions, ask |
| `GEMINI_API_KEY` | Gemini image model. **Must be on a billing-enabled Google Cloud project** (image gen isn't on the free tier) |
| `SERPER_API_KEY` | Shopping search (serper.dev) |
| `SECRET_KEY` | **Set a fixed value** (`python -c "import secrets;print(secrets.token_hex(32))"`) or sessions reset on every restart |
| `DATA_DIR` | `/data` (the mounted volume). Set in the image already |
| `SECURE_COOKIES` | `1` in production (HTTPS). Set in the image already |
| `ACCESS_CODE` | Shared gate for UAT — testers must enter this to log in. Keeps the URL closed to strangers |
| `FEEDBACK_EMAIL` | Optional — shows a "Feedback" link that mailto:s testers' reports to you |

Optional tuning: `GEMINI_IMAGE_MODEL` (default `gemini-nano-banana-3`), `GEMINI_THINKING_LEVEL` (default `minimal`; `default` lets the model choose), `GUNICORN_THREADS` (default 4), cost caps (`DAILY_USER_CAP`,
`DAILY_GLOBAL_CAP`, `MONTHLY_GLOBAL_CAP`), and any image-pipeline feature flag
(see `config.py`).

> **Concurrency note:** runs as a **single gunicorn worker with threads** on
> purpose — local ChromaDB + SQLite + in-process caches don't tolerate multiple
> worker processes. Scale with `GUNICORN_THREADS`, not workers. Fine for UAT load.

## Railway

1. New project → Deploy from repo (it builds the Dockerfile).
2. Add a **Volume** mounted at `/data` (Service → Settings → Volumes — this is required for persistence; the Dockerfile deliberately has no `VOLUME` instruction because Railway rejects images that declare one).
3. Variables tab → add the env vars above.
4. Railway injects `PORT`; the app already binds to it. Health check path `/healthz`.

## Migrating your local closet to UAT

A fresh deploy starts with an **empty** `/data` volume — your local garments,
images, and search index won't appear until you move them over. Do this once,
right after the first deploy (before you rely on the UAT copy):

```bash
# 1. Locally — package your closet.db, chroma_db/, uploads/, and caches
./scripts/export_data.sh
# -> writes closet-data-YYYYMMDD-HHMMSS.tar.gz (can be a few hundred MB)
```

Then get that file onto the server and extract it into `DATA_DIR`:

**Railway** (no remote shell/SFTP into the container — use the app's own HTTP endpoint instead)
```bash
curl -F "code=$ACCESS_CODE" -F "data=@closet-data-*.tar.gz" \
     https://<your-app>.up.railway.app/admin/import-data
```
This hits `/admin/import-data` (`app.py`), which extracts the tarball straight
into `DATA_DIR` — gated by the same `ACCESS_CODE` used for login, so
`ACCESS_CODE` must be set for this to work at all. Then **restart the service**
from the Railway dashboard so the DB/vector-store connections pick up the
restored files.

Logging in with the **same name** ("Jai Yadav") afterward loads the restored
closet — nothing needs to be re-added through the UI. Do this once; after that,
UAT and local diverge as separate copies (there's no ongoing sync).

## Backups

All state is one directory (`/data`): SQLite DB, ChromaDB, images, caches. Snapshot it.

- **Railway:** use the volume's backup feature, or periodically package `/data`
  and download it.
- The SQLite DB is the critical piece; ChromaDB can be rebuilt by re-embedding, but
  backing up all of `/data` is simplest.

## Local smoke test of the container

```bash
docker build -t closet .
docker run --rm -p 8080:8080 --env-file .env -v $(pwd)/data:/data closet
# open http://localhost:8080/healthz  -> {"status":"ok"}
```

## Before a *public* (non-UAT) launch
`ACCESS_CODE` gates UAT, but the underlying auth is still name-only (anyone who
knows the code can be any name). Add real per-user auth (passwords / magic-link)
before removing the shared gate.
