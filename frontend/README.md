# Frontend

The website of [24h swim](../README.md): React, TypeScript, Vite, Tailwind CSS
and shadcn/ui.

## Commands

| Command | Purpose |
|---|---|
| `npm ci` | Install the exact versions from `package-lock.json` |
| `npm run dev` | Development server on `http://localhost:8080` |
| `npm test` | Unit tests |
| `npm run lint` | ESLint |
| `npm run build` | Production build in `dist/` |

How to run it together with a local API is described in the
[main README](../README.md#run-it-on-your-computer).

## Where things are

| Path | Content |
|---|---|
| `src/pages/` | One file per page |
| `src/components/` | Shared components; `ui/` holds the shadcn/ui ones |
| `src/i18n/translations.ts` | All texts, German and English. Add every text to both |
| `src/lib/api/` | Access to the backend |
| `src/contexts/` | Login state and language |
| `src/config/config.json` | API address and site settings |
| `public/` | Files served unchanged |

`config.json` is compiled into the website, so every visitor can read it. Never
put passwords or keys there.

## Deployment

See [DEPLOY.md](../DEPLOY.md). The `Dockerfile` builds the site and serves it on
port 8080.
