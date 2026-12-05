# Conductor viewer

A read-only Next.js page over the same Postgres log the Python runtime writes. It lists runs and shows one run's events in order. It does not insert, update, or delete. The session is `default_transaction_read_only`.

There is no separate TypeScript API. These pages query Postgres themselves. The orchestrator stays the Python package. See ADR 0002.

Postgres is the Compose service. The viewer does not read the repo `.env`. Set `DATABASE_URL` in the shell. The URL below is the local Compose database from `.env.example`.

```zsh
docker compose up -d --wait
cd viewer
npm install
export DATABASE_URL=postgresql://conductor:conductor@127.0.0.1:5432/conductor
npm run dev
```

Open http://127.0.0.1:3000

Typecheck and production build:

```zsh
npm run typecheck
npm run build
```
