# Deploy AgensFlow MCP to DigitalOcean App Platform

End state: a public HTTPS URL like `https://agensflow-mcp-xxxxx.ondigitalocean.app`
serving `/route` `/record` `/auth/byok` `/policy/me`, backed by managed
Postgres, with BYOK working against real OpenRouter calls.

Cost: ~$20/mo (basic-xxs app $5 + dev Postgres $15).

## Prerequisites

- DigitalOcean account
- This repo pushed to GitHub (App Platform polls a git source)
- The GitHub → DigitalOcean integration authorized for your account
  (https://cloud.digitalocean.com/account/integrations → GitHub)

## 1. Create the app from the dashboard

1. https://cloud.digitalocean.com/apps → **Create App**
2. **Service Provider** → GitHub → pick your `agensflow-mcp` repo, `main` branch
3. **Resources** → DO auto-detects the `Dockerfile` at the source-dir root. Confirm.
4. **Resource type** → keep as Web Service, port `8000` (matches the
   Dockerfile EXPOSE). Health check path: `/health`.
5. **Plan** → Basic, `basic-xxs` ($5/mo). 1 instance.
6. **Add a database** → Dev Database → Postgres 16, cluster name `agensflow-mcp-db`.
   This automatically binds as `${db.DATABASE_URL}` to your service.

## 2. Set environment variables

On the Settings page of the new app, on the `api` component, add these
under Environment Variables:

| Key | Value | Encrypted? |
|---|---|---|
| `AGF_ENV` | `production` | no |
| `AGF_HOST` | `0.0.0.0` | no |
| `AGF_PORT` | `8000` | no |
| `AGF_LOG_LEVEL` | `info` | no |
| `AGF_DATABASE_URL` | `${db.DATABASE_URL}` | no (interpolated by DO) |
| `AGF_JWT_SECRET` | `bootstrap-placeholder-rotate-after-first-boot` | **YES — mark Encrypted** |
| `AGF_CORS_ORIGINS` | `*` | no (tighten when dashboard lands) |

The placeholder is fine just to get past the production-safety guard in
[app.py](src/agensflow_mcp/app.py) (it blocks only the literal default
`"change_this_in_production"`). We rotate it to a real secret in step 4,
generated inside the running container so it never touches your laptop.

Save. App auto-redeploys.

## 3. Watch the first build

App Platform → your app → **Runtime Logs**. Wait for:
```
Application startup complete
```
(5–8 minutes for first build because Postgres provisions in parallel.)

## 4. Generate the real JWT secret from inside the container

Open App Platform → your app → **Console** tab. This drops you into a
bash shell *inside* the running container. Run:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Copy the printed value. Back to **Settings → api → Environment
Variables**, edit `AGF_JWT_SECRET`, paste the new value, **keep
Encrypted checked**, Save. The app redeploys with the real secret.

This way the secret is generated in the container, copied via the
dashboard's TLS-protected env var input, and stored encrypted at rest
by DO — your local shell history never sees it.

> **Important:** if you ever rotate this, every stored BYOK OpenRouter
> key becomes undecryptable (Fernet derives the encryption key from
> this secret). Users would have to re-register their key.

## 5. Verify

Copy the public URL from the app overview (top of the dashboard, e.g.
`https://agensflow-mcp-xxxxx.ondigitalocean.app`).

```bash
export AGF_BASE=https://<your-url>
export OPENROUTER_KEY=sk-or-v1-...

curl -sS "$AGF_BASE/health"                # → {"status":"ok"}
python scripts/smoke_byok.py --base "$AGF_BASE"
```

You should see `quality_source: byok` in the `/record` output and the
call appear in https://openrouter.ai/activity within a minute.

## Updating

- **Code changes**: `git push origin main` → App Platform auto-redeploys.
- **Env vars / scale**: Settings → edit → Save. App redeploys.
- **Manual redeploy**: top-right "Actions" → "Force Rebuild and Deploy".

## Tear down

App page → Settings → Destroy. Removes the app and the Postgres cluster
(check the box).

## Notes for later

- **Custom domain** (e.g. `mcp.agensflow.ai`): Settings → Domains → Add.
  App Platform provisions Let's Encrypt automatically.
- **Scale up**: bump the plan to `basic-xs` ($12/mo) when load warrants.
- **Multi-instance**: in-memory rate-limit buckets are process-local;
  more than one instance needs the Redis-backed bucket swap (the
  interface in [rate_limit.py](src/agensflow_mcp/auth/rate_limit.py)
  makes this mechanical).
- **Migrate off App Platform**: the same Dockerfile runs on any Droplet
  with the existing `docker-compose.yml`; point `AGF_DATABASE_URL` at
  either a co-located Postgres container or the managed cluster.

---

The `.do/app.yaml` spec file is still in the repo — it documents the
exact desired shape of the deploy and is useful as a reference (or for
a scripted CI deploy later). For day-to-day deploys, the dashboard
flow above is the recommended path.
