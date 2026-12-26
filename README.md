# 24h swim

Web app for counting laps at long swimming events, such as 24-hour swims. It
replaces paper lists: referees tap a button for every lap, and everybody can
follow the standings live.

Live site: [24swim.de](https://24swim.de) (German and English). It is a free,
social project, provided as is and without warranty.

## What it does

- **Organizers** create competitions, teams, swimmers and referees, start, pause
  and finish the event, and export the results as PDF or CSV. After the event
  they can anonymize the personal data.
- **Referees** check swimmers in and out of the water and count laps on a phone
  or tablet. A timeout per competition prevents double counting.
- **Spectators** open a shared link and see the live ranking. No login needed.

The competition rules behind the logic are in [RULES.md](RULES.md).

## How it is built

| Folder | Content |
|---|---|
| [`frontend/`](frontend/README.md) | Website: React, TypeScript, Vite, Tailwind CSS, shadcn/ui |
| [`backend/`](backend/README.md) | REST API: Python, Flask, SQLite, served by gunicorn |
| [`docs/`](docs/API_DOCUMENTATION.md) | Shape of the API requests and answers |
| `deploy/` | Security headers for nginx |
| `.github/workflows/` | Tests and automatic deployment |

The website runs entirely in the browser and talks to the API over HTTPS. Access
rules are enforced by the API.

## Run it on your computer

You need Python 3.12 and Node.js 22.

1. Start the API on `http://localhost:5001`:

   ```bash
   cd backend
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   python app.py
   ```

2. In `frontend/src/config/config.json`, set `storage.baseUrl` to
   `http://localhost:5001`. The committed value is the production API, which
   refuses requests from localhost. Don't commit this change.

3. In a second terminal, start the website on `http://localhost:8080`:

   ```bash
   cd frontend
   npm ci
   npm run dev
   ```

Register an organizer account on the site to get started. Emails are only sent
if Mailgun is configured, so "Forgot password" does nothing locally.

## Tests

```bash
# backend/
python test_e2e.py
pip install pytest && python -m pytest test_security.py

# frontend/
npm test
```

## Deployment

A push to `main` runs the tests and, if they pass, **deploys to production**.
Setup, secrets, backups and server settings are described in
[DEPLOY.md](DEPLOY.md).

## Found a security problem?

Please report it through the contact form on [24swim.de/faq](https://24swim.de/faq)
instead of opening a public issue. Never commit passwords, `.env` files or
databases: this repository is public.
