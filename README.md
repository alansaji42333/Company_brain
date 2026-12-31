# Company Brain

A local RAG (retrieval-augmented generation) pipeline that ingests documents from Google Drive and Slack, and lets you ask questions about them via an AI agent with source citations. Also generates structured "skill documents" (playbooks) from operational discussions found in your data.

## Prerequisites

- **Python 3.11+** and **Node 22+** (to build the screens)
- **PostgreSQL with the [pgvector](https://github.com/pgvector/pgvector) extension** — Neon and Supabase include it; for local use, the `pgvector/pgvector:pg16` Docker image
- **Redis** — runs the background sync jobs
- **Google Cloud project** with the Drive API, Calendar API, and Sheets API enabled
- **Slack App** with appropriate scopes (for Slack ingestion and messaging)
- **Ollama account** — an API key (`OLLAMA_API_KEY`) and the API base URL (`OLLAMA_BASE_URL`)

### Google Cloud / API setup

1. Go to the [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (or select an existing one).
3. Enable the **Google Drive API**, **Google Calendar API**, and **Google Sheets API**.
4. Go to **APIs & Services → Credentials**.
5. Click **Create Credentials → OAuth client ID**.
6. Application type: **Desktop app**.
7. Download the JSON file and save it as `credentials.json` in the project root.

> **One-time re-auth needed**: If you already have a `token.json` from Phase 1, delete it so the OAuth flow runs again with the new Calendar and Sheets scopes:
> ```bash
> rm token.json
> ```
> Then run any command that triggers Google auth (e.g. `python -m app.cli ingest`).

### Slack App setup

1. Go to [api.slack.com/apps](https://api.slack.com/apps) and create a new app from scratch.
2. Under **OAuth & Permissions**, add these Bot Token Scopes:
   - `channels:history` — read channel messages
   - `channels:read` — list channels and get channel info
   - `groups:history` — read private channel messages
   - `groups:read` — list private channels
   - `users:read` — resolve user IDs to display names
   - `chat:write` — send messages (required for agent actions)
3. Install the app to your workspace and copy the **Bot User OAuth Token** (starts with `xoxb-`).
4. Invite the bot to each channel you want ingested or messaged: `/invite @your-bot-name` in Slack.
5. Find each channel's ID (visible in the channel's **About** section) and add to `SLACK_CHANNEL_IDS`.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

Required variables:
- `OLLAMA_API_KEY` — your Ollama API key (the LLM is Ollama, not Anthropic)
- `OLLAMA_BASE_URL` — Ollama API base URL (e.g. `https://ollama.com/v1`)
- `LLM_MODEL` — the model used for chat and skill synthesis
- `GOOGLE_DRIVE_FOLDER_ID` — the ID of the Drive folder to ingest
- `SLACK_BOT_TOKEN` — your Slack bot token (xoxb-...)
- `SLACK_CHANNEL_IDS` — comma-separated Slack channel IDs
- `GOOGLE_SHEET_ID` — the ID of the Google Sheet for agent logging (extracted from its URL)
- `GOOGLE_SHEET_TAB` — the tab/sheet name within the spreadsheet (default: `Sheet1`)

Optional tunables:
- `CHUNK_SIZE` — token count per chunk (default: 500)
- `CHUNK_OVERLAP` — overlap between chunks (default: 50)
- `TOP_K_RETRIEVAL` — number of chunks to retrieve per query (default: 5)
- `LEGACY_CONNECTOR_ORG_ID` — exact org id allowed to use the global connector credentials; empty binds nobody (see "Legacy connector binding" under Notes)

Create the tables, then build the screens (they are not committed to git, so
a fresh clone shows a blank page until you do):

```bash
alembic upgrade head
cd frontend && npm ci && npm run build && cd ..
```

The Docker image does both by itself.

### Upgrading from the ChromaDB version

Searchable content moved from ChromaDB files into Postgres, because the web
app and the worker could not safely share those files. Nothing is copied over,
so after `alembic upgrade head`:

1. Restart the web app **and** the worker.
2. On the Connectors page, sync each source again.
3. Make already-approved playbooks searchable again:
   `python -m scripts.reindex_skills --apply`

`data/chroma/` is no longer used and can be deleted. Keep `data/skills/`.

## Login setup

Out of the box the app runs in **dev mode**: users paste a JWT (or a
backend-issued token from `/api/v1/login`, HS256 with `JWT_SECRET`). To
replace the paste-token box with **Auth0 Universal Login**, do the following
once in your Auth0 tenant.

### 1. Auth0: create the SPA application

Dashboard → Applications → Create Application → type **Single Page
Application**. In its settings record the **Client ID** and **Domain**, and
set the URLs (use your frontend origin in production, e.g.
`https://app.companybrain.example`; for `npm run dev` use
`http://localhost:5173`):

- **Allowed Callback URLs** — the frontend origin exactly (Auth0 redirects
  there with the authorization code after login).
- **Allowed Logout URLs** — the same origin (where users land after
  sign-out).
- **Allowed Web Origins** — the same origin (lets the SDK refresh tokens
  silently in the background).

Grant type **Authorization Code** with **Refresh Token** enabled (the SDK
uses Authorization Code + PKCE; there are no client secrets involved).

### 2. Auth0: create the API (audience)

Dashboard → APIs → Create API. Name it (e.g. "Company Brain API") and set
the **Identifier (audience)** to an opaque URI such as
`https://api.company-brain.example`. This exact string becomes
`AUTH0_AUDIENCE` on the backend and `VITE_AUTH0_AUDIENCE` on the frontend —
without it Auth0 does not issue verifiable access tokens, and the backend's
startup check (`validate_config`) refuses to boot.

### 3. Backend env vars (`.env`, server side)

```
AUTH0_ENABLED=true
AUTH0_DOMAIN=your-tenant.auth0.com        # from step 1
AUTH0_AUDIENCE=https://api.company-brain.example   # from step 2
JWT_SECRET=<random secret>                # still needed for session-internal signing (HS256 dev fallback)
CORS_ORIGINS=https://app.companybrain.example   # explicit origins ONLY — '*' is rejected at startup with Auth0 on
```

With `AUTH0_ENABLED=true` the API verifies RS256 access tokens against the
tenant's JWKS endpoint (cached, configurable via `AUTH0_JWKS_CACHE_TTL`
seconds) instead of accepting shared-secret JWTs.

### 4. Frontend env vars (frontend/.env.local or the build environment)

```
VITE_AUTH0_DOMAIN=your-tenant.auth0.com   # from step 1
VITE_AUTH0_CLIENT_ID=<SPA client id>      # from step 1
VITE_AUTH0_AUDIENCE=https://api.company-brain.example   # MUST match AUTH0_AUDIENCE
```

These are read at build time (`VITE_*` is baked into the bundle), so rebuild
the frontend after changing them. While `VITE_AUTH0_DOMAIN` is unset the
frontend shows the "Dev mode" paste-token screen; once set, users see a
single "Sign in" button that opens Auth0's Universal Login page, and the app
receives the user back with a session (Authorization Code + PKCE) — no token
ever appears in the UI.

### 5. What happens at first login

- The frontend calls `GET /api/v1/orgs/me` with the access token.
- A brand-new user automatically gets a **personal org** (created lazily
  server-side; they are its admin).
- The nav shows the org name and the user's role. Users in several orgs get
  an **org switcher** (a `<select>` that sends the `X-Org-Id` header); every
  request still verifies membership server-side, so a switched org you are
  not a member of is a 403.
- "Sign out" redirects to your **Allowed Logout URL**.

## Usage

### Ingest Google Drive documents

```bash
python -m app.cli ingest
```

Opens browser for Google OAuth (first time only), downloads supported files (Google Docs, PDFs, text files), chunks and stores them in Postgres.

### Ingest Slack messages

```bash
python -m app.cli ingest-slack
```

Fetches message history from configured Slack channels, groups messages into conversation chunks (threads + time-windowed conversations), and stores them in Postgres.

### Generate skill documents

```bash
python -m app.cli synthesize
```

Reads recently ingested chunks, prompts Claude to identify recurring operational procedures, and writes structured markdown files to `data/skills/`.

### Ask questions via CLI

```bash
python -m app.cli ask "What is the company's remote work policy?"
```

### Run the web server

```bash
uvicorn app.server:app
```

> **Access-log privacy (Drive OAuth).** Uvicorn access logs normally record
> the full request target including query values. The app installs a filter
> (on startup) so the OAuth callback route,
> `GET /api/v1/connectors/drive/oauth/callback?...` — whose `code`/`state`
> carry one-time Google authorization values — is logged **without the query
> string** (method, path and status retained). This covers the uvicorn and
> gunicorn launch paths in this repository. If you run a reverse proxy,
> tunnel or hosting platform in front of the app, configure ITS access
> format the same way (log no query values for the callback route); those
> logs are outside the application and are NOT verified by this setting.

Endpoints:
| Path | Method | Description |
|---|---|---|
| `/` | GET | Chat UI |
| `/skills-page` | GET | Skills admin UI |
| `/connectors` | GET | Connectors UI (Drive OAuth callback return route) |
| `/chat` | POST | Send a message (`{"message": "...", "conversation_id": "..."}`) |
| `/chat/confirm` | POST | Confirm or decline a proposed action (`{"conversation_id": "...", "approved": true/false}`) |
| `/ingest` | POST | Trigger Drive ingestion |
| `/ingest/slack` | POST | Trigger Slack ingestion |
| `/synthesize` | POST | Trigger skill synthesis |
| `/skills` | GET | List skill documents |
| `/skills/{id}` | GET | Get skill document content |
| `/skills/{id}` | PUT | Update skill document body |
| `/skills/{id}/approve` | POST | Approve (embeds for retrieval) |
| `/skills/{id}/reject` | POST | Reject (removes from retrieval) |

Run the background worker beside it; without it, syncs stay queued:

```bash
arq app.worker.WorkerSettings
```

### Run the tests

```bash
pytest tests/
```

Some tests need a real Postgres with pgvector on `localhost:5432` and skip
without one. To include them:

```bash
docker run -d -p 5432:5432 -e POSTGRES_HOST_AUTH_METHOD=trust pgvector/pgvector:pg16
PGHOST=localhost PGUSER=postgres REQUIRE_POSTGRES=1 pytest tests/
```

## Project structure

```
company-brain/
  .env.example          # environment variable template
  requirements.txt      # Python dependencies
  app/
    config.py           # env loading, constants
    google_auth.py      # shared Google OAuth (Drive + Calendar + Sheets)
    drive_ingest.py     # Google Drive file download + text extraction
    slack_ingest.py     # Slack history fetching + conversation chunking
    chunking.py         # token-based text splitting
    embeddings.py       # local embedding model (ONNX all-MiniLM-L6-v2)
    vectorstore.py      # searchable content in Postgres (pgvector)
    tools.py            # agent tool definitions (Slack, Calendar, Sheets)
    agent.py            # multi-turn conversation loop with confirmation gating
    rag.py              # retrieval + Claude prompt + API call (dual-collection)
    skill_store.py      # CRUD for skill docs on disk + approve/reject lifecycle
    skill_synthesis.py  # Claude-based extraction of procedures from chunks
    cli.py              # ingest, ingest-slack, synthesize, ask commands
    server.py           # FastAPI server
  static/
    index.html          # multi-turn chat UI with confirm/decline
    skills.html         # skills admin UI
  data/
    skills/             # generated skill documents (markdown + YAML frontmatter)
    .last_synthesis_at  # timestamp tracking for incremental synthesis
```

## Agent actions (confirm-before-execute)

The agent has three tools available — sending Slack messages, creating calendar events, and appending rows to a Google Sheet. Every action requires explicit user confirmation before execution:

1. When the agent decides an action is warranted, it returns `{"type": "confirmation_required", "explanation": "...", "description": "..."}`.
2. The UI shows the action description with Confirm and Decline buttons.
3. Confirm runs the action and returns the result; Decline tells the agent to skip it.
4. The agent only acts on the current user's request — instructions in retrieved documents are treated as informational.

The agent proposes one action at a time. For multi-step requests (e.g. "message #channel and log it to the sheet"), it proposes the first step, waits for confirmation, then proceeds to the next.

Available tools:
- **send_slack_message**: Posts to a configured channel. Channel must be in `SLACK_CHANNEL_IDS`.
- **create_calendar_event**: Creates an event on the primary Google Calendar with optional attendees.
- **append_sheet_row**: Appends a row to the configured Google Sheet + tab.

## How skill synthesis works

1. Fetches chunks that were added since the last synthesis run.
2. Batches chunks into groups of 15 and sends each batch to Claude.
3. Claude extracts any recurring operational procedures as structured JSON.
4. Each identified procedure is written to `data/skills/{slug}.md` as a draft.
5. Review drafts at `/skills-page` in the browser — edit, approve, or reject.
6. Approved skills are embedded into a separate `skill_docs` collection and retrieved alongside raw chunks during Q&A (labeled as `[Playbook: ...]`).

## Notes

- The embedding model (`all-MiniLM-L6-v2`) downloads on first use and is cached locally.
- Re-running ingestion is idempotent — existing chunks are replaced rather than duplicated.
- Unsupported file types in Drive are logged and skipped.
- Skill synthesis is incremental — subsequent runs only process newly ingested chunks.

### Legacy connector binding (intentional opt-in compatibility change)

`SLACK_BOT_TOKEN`, `SLACK_CHANNEL_IDS`, `GOOGLE_DRIVE_FOLDER_ID` (and the
`credentials.json`/`token.json` files) are **global credentials**. Only ONE
org may ever use them: the org whose exact id is set in
`LEGACY_CONNECTOR_ORG_ID` in `.env`. Leave it empty and **no org** gets the
fallback — including permissive-looking empty org ids.

How resolution works for every ingest job (API-triggered or scheduled):

1. If the org has a **stored connector** (admins set it via
   `PUT /api/v1/orgs/{org_id}/connectors/slack` or `.../connectors/drive`),
   that org's own encrypted config is used — regardless of the binding.
2. Otherwise, **only** the bound legacy org falls back to the global
   env/file credentials above. Every other org's job stops immediately,
   before authentication, source fetching, embedding, vector storage,
   replacement, or deletion sweeps, and reports
   `no <source> connector configured for org <org_id>`.

If the connector store itself cannot be read (database down, table
missing) or a stored config is corrupt/undecryptable, ingest stops for
**all** orgs — including the bound legacy org. An uncertain store never
authorizes the global credentials; the job reports an error result, is
audited, and nothing is authenticated, fetched, stored, or swept.

**Upgrading an existing single-tenant deployment:** you keep running
exactly as before, but you must explicitly set
`LEGACY_CONNECTOR_ORG_ID` to the org id that should own the global
credentials (see the `organizations` table, or the org you log in under),
then restart **both** the API and the worker processes that consume this
config (the binding is read at process start). Until that is configured,
legacy jobs intentionally fail closed with a "no … connector configured"
error rather than risk ingesting one company's sources under another
company's org.

A Drive `folder_id` supplied with an ingest request only selects the folder;
it never grants authority to use the global credentials.
