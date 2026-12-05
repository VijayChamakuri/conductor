# Conductor viewer

A read-only Next.js viewer over the Postgres event log. It lists runs, shows one run's events, and compares two runs at `/diff?a=RUN_A&b=RUN_B`. These pages query Postgres directly with `default_transaction_read_only`.

Postgres is the Compose service. The viewer does not read the repo `.env`. Set `DATABASE_URL` in the shell. The URL below is the local Compose database from `.env.example`.

```zsh
docker compose up -d --wait
cd viewer
npm install
export DATABASE_URL=postgresql://conductor:conductor@127.0.0.1:5432/conductor
npm run dev
```

Open http://127.0.0.1:3000

Typecheck, build, and run the diff tests.

```zsh
npm run typecheck
npm run build
npm test
```
