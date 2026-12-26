# Deployment (Full Stack)

## Prerequisites

- Docker + Docker Compose v2
- External Docker network `nginx-network` already created

```bash
docker network ls | grep nginx-network || docker network create --subnet=10.200.0.0/24 nginx-network
```

## Configure Frontend API Endpoint

Frontend API base URL is bundled at build time from:

`frontend/src/config/config.json`

Set `storage.baseUrl` to your public API URL (for example `https://api.24swim.de`) before building.

## Manual Deploy

From repository root:

```bash
docker compose -f docker-compose.yml up -d --build
```

Use only the repository-root `docker-compose.yml` for server deployments. Do not run `backend/docker-compose.yml` or `frontend/docker-compose.yml` on the same host.

## Services

- Frontend: `10.200.0.8`
- Backend API: `10.200.0.9:5000`

Both are attached to external `nginx-network` network for reverse proxy routing.

## Update

```bash
git pull --ff-only
docker compose -f docker-compose.yml up -d --build
```

## Stop

```bash
docker compose -f docker-compose.yml down
```

## CI/CD (GitHub Actions)

Two workflows are included:

- `CI` in `.github/workflows/ci.yml`
  - Backend syntax + smoke test, end-to-end tests, security tests
  - Frontend tests + build
  - Docker image build check for frontend and backend
- `Deploy` in `.github/workflows/deploy.yml`
  - Triggered after successful CI on `main`/`master`
  - Can also be triggered manually (`workflow_dispatch`)
  - Deploys on server via SSH and runs `docker compose up -d --build`

### Required GitHub Secrets

Configure these in repository Settings -> Secrets and variables -> Actions:

- `DEPLOY_HOST`: SSH host/IP of your deployment server
- `DEPLOY_USER`: SSH user
- `DEPLOY_SSH_KEY`: private key (PEM/OpenSSH) for `DEPLOY_USER`
- `DEPLOY_PATH`: absolute path to the checked-out repository on the server
- `DEPLOY_HOST_FINGERPRINT` (strongly recommended): SHA256 fingerprint of the
  server's SSH host key. While it is unset the deploy job accepts any server
  that answers at `DEPLOY_HOST` and would hand it the Mailgun key. Get it **on
  the server** (not over an unverified connection):

  ```bash
  ssh-keygen -l -f /etc/ssh/ssh_host_ecdsa_key.pub | cut -d ' ' -f2
  ```

  The value looks like `SHA256:...`. If the next deploy stops with a
  fingerprint mismatch, the connection picked another key type: use
  `ssh_host_ed25519_key.pub` instead.

### Before deploying a version that changes the database

Migrations run automatically when the backend starts. Back up first. Copying
only `swimtrack.db` is not enough, recent writes live in the `-wal` file:

```bash
sudo python3 -c "import sqlite3; sqlite3.connect('/data/swimtrack.db').execute(\"VACUUM INTO '/root/swimtrack-backup.db'\")"
```

### Backend settings

Optional. Set them as GitHub Secrets like the Mailgun values below; the Deploy
workflow writes them to `.env`. Without a value the default applies.

| Variable | Default | Meaning |
|---|---|---|
| `CORS_ORIGINS` | `https://24swim.de` | Browser origins allowed to call the API, comma-separated. |
| `TRUSTED_PROXY_COUNT` | `1` | Number of reverse proxies in front of the backend. |

Rate limits are per client address, so nginx must pass that address on. In the
`location` that proxies to the backend:

```nginx
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
```

Without this header all visitors share one limit and can lock each other out of
the login page. With a CDN in front of nginx, set `TRUSTED_PROXY_COUNT` to `2`.

## Email Delivery (Mailgun)

Password-reset emails are sent via the Mailgun HTTP API directly from the
backend container. Credentials flow from **GitHub Actions → Secrets** to
the server via the Deploy workflow, which writes a fresh `.env` next to
`docker-compose.yml` on every deploy (the file is owner-only, `chmod 600`).

**Never commit `.env`. It is gitignored.** You do not edit it manually on
the server — the workflow rewrites it each deploy.

### One-time: add the secrets

In **Settings → Secrets and variables → Actions → New repository secret**:

| Name | Required? | Value |
|---|---|---|
| `MAILGUN_API_KEY` | yes | Private API key from Mailgun |
| `MAILGUN_DOMAIN` | yes | e.g. `mg.24swim.de` |
| `MAILGUN_BASE_URL` | no | `https://api.eu.mailgun.net/v3` (EU) or `https://api.mailgun.net/v3` (US). Defaults to EU. |
| `MAILGUN_FROM` | no | e.g. `24swim.de <no-reply@mg.24swim.de>`. Defaults to `no-reply@${MAILGUN_DOMAIN}`. |
| `APP_URL` | no | Public site URL used in email links. Defaults to `https://24swim.de`. |

Empty/missing secrets are skipped, and the corresponding `${VAR:-default}`
in `docker-compose.yml` falls back automatically.

### Getting the credentials

1. Sign up at <https://signup.mailgun.com> (EU region recommended for GDPR).
2. Add and verify your sending domain (e.g. `mg.24swim.de`) by adding the
   DNS records Mailgun shows you to your DNS provider.
3. From "Sending → API Keys", copy the **Private API key** — this is the
   value for `MAILGUN_API_KEY`. Treat it like a password.
4. From "Sending → Domains", the domain you verified is `MAILGUN_DOMAIN`.

### Rotating a key

1. Edit the secret in GitHub.
2. Re-run the Deploy workflow (manually via `workflow_dispatch`, or push
   a commit). The new `.env` overwrites the old one on the server.
3. Revoke the old key in Mailgun. Until then it keeps working.

### How password reset works

"Forgot password" mails a temporary password that is valid for one hour. The
old password keeps working until the temporary one is used, so nobody can lock
an account by requesting resets. After signing in with the temporary password
the user has to choose a new one.

### If Mailgun is unconfigured

If `MAILGUN_API_KEY` or `MAILGUN_DOMAIN` is unset, the backend logs a
warning when a reset is requested and silently no-ops (the user still
sees a generic success message; no password is changed).

### Server bootstrap (one-time)

On the deployment server:

```bash
mkdir -p /opt/24h_swim
cd /opt/24h_swim
git clone <your-repo-url> .
docker network ls | grep nginx-network || docker network create --subnet=10.200.0.0/24 nginx-network
```

Then set `DEPLOY_PATH=/opt/24h_swim` in GitHub Secrets.

## Security Headers (nginx, one-time)

The Flask API sends its own security headers (HSTS, nosniff, deny-frame,
`default-src 'none'` CSP — see `add_security_headers` in `backend/app.py`).
The **frontend** site's headers must come from nginx:

1. Copy [`deploy/nginx-security-headers.conf`](deploy/nginx-security-headers.conf)
   to the server, e.g. `/etc/nginx/snippets/`.
2. In the HTTPS `server` block for `24swim.de` add:

   ```nginx
   include /etc/nginx/snippets/nginx-security-headers.conf;
   ```

3. Make sure port 80 redirects to HTTPS (it currently returns 404):

   ```nginx
   server {
       listen 80;
       server_name 24swim.de www.24swim.de api.24swim.de;
       return 301 https://$host$request_uri;
   }
   ```

4. `nginx -t && systemctl reload nginx`, then verify:

   ```bash
   curl -sI https://24swim.de/ | grep -iE "strict-transport|content-security|x-frame"
   ```

Caveats are documented inside the snippet (add_header inheritance,
`includeSubDomains`, don't double-apply to the api vhost).
