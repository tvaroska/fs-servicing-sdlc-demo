# FS Servicing Web UI

Next.js 16 + React 19 + Tailwind CSS v4 frontend for the FS Servicing showcase (`GM3` Light design tokens defined in [`../.stitch/DESIGN.md`](../.stitch/DESIGN.md)).

## Local Development

```bash
cp .env.local.example .env.local
npm install
npm run dev
```

Open `http://localhost:3000` and sign in with a sample customer account (`jsmith` / `password123` or `mjones` / `password123`).

## Channels

- **Chat (`/`)** — Conversational servicing routed through the Channel Service (`:8300`) and the Orchestrator (`:8100`), with inline editable approval cards for high-risk workflows (`open_new_account`, `close_account`).
- **Services (`/services`)** — Dynamic service directory generated directly from live A2A Agent Cards in the Agent Registry (`:8000`), submitting structured payloads to execution agents without an LLM turn.
