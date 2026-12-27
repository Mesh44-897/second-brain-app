# Second Brain

A local-first, private AI workspace for your project notes and Markdown files.
Everything runs on your Mac and listens only on the loopback interface
(`127.0.0.1`). Local models are served by [Ollama](https://ollama.com), no
cloud AI service is required, and your notes never leave your machine unless
you explicitly approve a public web search query.

![Local AI Chat with source citations](docs/screenshots/04-chat-citations.png)

## What it does

- **Projects & Markdown files** - create projects, browse and edit Markdown
  files with live preview, save atomically with stale-edit protection, and move
  files to a recoverable trash.
- **Project image attachments** - upload PNG, JPEG, WebP, or GIF images up to
  10 MB, or explicitly save an image from a public URL. Images are stored under
  `projects/<year>/<slug>/attachments/` with captions and Markdown links, can be
  inserted directly into notes, preview inline, and move to recoverable trash
  with their metadata. URL import blocks SVG, credentials, local/private
  addresses, unsafe redirects, and files over 10 MB.
- **Local vision chat** - attach up to 6 saved project images (20 MB total) to a
  chat message. When images are attached, the app switches to a local Ollama
  vision model (`qwen3-vl:8b` by default), keeps image processing local,
  respects excluded projects, and restores earlier images from saved history.
- **Safe project deletion** - delete a project from the sidebar or CLI after
  typing its exact display name; the folder moves to recoverable trash, search
  indexes and pending proposals are cleaned up, and chat threads/backups stay
  intact.
- **Always-visible workspace tabs** - the tab bar stays pinned while scrolling
  and follows light/dark mode, highlights **Pending Approvals** when proposals
  are waiting, and returns to the top when you switch tabs.
- **Brain Dump** - capture long, unstructured notes into a project as
  timestamped Markdown that immediately becomes searchable.
- **Apple Notes integration** - a bundled local stdio MCP server mirrors Apple
  Notes through AppleScript into the same local search stack. The **Apple
  Notes** tab mirrors the nested Notes.app account/folder tree, including
  empty folders and exact folder names, with direct-note folder counts. All
  accounts and subfolders start expanded so nested folders are visible, and
  selecting a folder or note expands its chain without collapsing other
  branches. Click a folder for only its direct notes, or an account root for
  all notes in that account. Folder actions stay read-only. New note proposals
  default to the selected folder and show the full account and path. Chat can
  search
  `Projects` (default), `Notes`, or `Both`, with deterministic phrases such as
  "In my notes..." and citations like
  `[Source: Apple Notes / iCloud · /Notes / Title]`. Locked notes are skipped
  and counted, notes with attachments are flagged, and attachment-note body
  text, checklists, and tables are extracted server-side in stripped form and
  cached by modified timestamp without transferring base64 payloads. Notes
  chat answers from the existing mirror when it is stale and starts one
  background refresh instead of blocking. Create/edit/append/delete writes
  require approval. Text-only notes support replace and append edits.
  Attachment notes stay read-only in live Notes because the live preservation
  test on Dec 26, 2026 found Notes AppleScript replaces or hides attachment
  payloads on body writes; the attachment-safe segmented editor remains gated
  behind `NOTES_ATTACHMENT_EDITS_ENABLED=false` and refuses markup without a
  verifiable embedded payload. Delete moves to `Recently Deleted` or
  `Second Brain Trash`, never permanent deletion.
- **Hybrid local RAG chat** - combines SQLite FTS5 keyword search with Qdrant
  semantic vectors (Ollama embeddings), fuses results with Reciprocal Rank
  Fusion, and answers with citations to the exact source files.
- **Human-approved writes** - the model can propose file edits, but nothing is
  written until you approve a preview. Proposals are single-use, SHA-256 bound,
  and refuse to apply if the target file changed since the preview.
- **Controlled public research** - when a question needs live web information,
  the app proposes a short, generic search query for approval. Only that exact
  query is sent to DuckDuckGo, and the response is shown before it is
  summarised locally.
- **Local authentication** - a single local account with PBKDF2-HMAC-SHA256
  password hashing and bearer session tokens.
- **Rolling backups & restore** - daily snapshots of `projects/` and
  `second-brain-data/` into `backup/` with SHA-256 manifests, WAL-safe SQLite
  copies, 7-day retention, verification, and a safe restore workflow.
- **macOS launchd operations** - backend, frontend, and daily backup agents
  bound to loopback only, managed with `scripts/ops.sh`.
- **Single-source model configuration** - change chat or embedding models in
  one place (`config.env`) and restart.

## Screenshots

All screenshots use synthetic test data from an isolated stack.

| First-time setup | Files & Editor |
|---|---|
| ![First-time setup](docs/screenshots/01-setup.png) | ![Files and editor](docs/screenshots/02-files-editor.png) |

| Brain Dump | Pending Approvals |
|---|---|
| ![Brain Dump](docs/screenshots/03-brain-dump.png) | ![Pending approvals](docs/screenshots/05-approvals.png) |

| Local AI Chat | Backups |
|---|---|
| ![Local AI Chat](docs/screenshots/04-chat-citations.png) | ![Backups](docs/screenshots/06-backups.png) |

## Architecture

```text
Browser
  │  HTTP on 127.0.0.1:8501
  ▼
Streamlit frontend (frontend/app.py)
  │  HTTP on 127.0.0.1:8000 (Bearer token)
  ▼
FastAPI backend (backend/main.py)
  ├── SQLite (second-brain-data/second_brain.db): projects, conversations,
  │   messages, approvals, research logs, FTS5 keyword index, Apple Notes mirror
  ├── Qdrant local storage (second-brain-data/qdrant_storage/): embeddings
  ├── Local files (projects/): your Markdown notes, brain dumps, and images
  ├── Apple Notes MCP (stdio): backend/notes_mcp.py client -> local
  │   backend/notes_server.py AppleScript server -> Notes.app (source of truth)
  ├── Backups (backup/): rolling verified snapshots
  ├── Ollama on 127.0.0.1:11434: local chat, embedding, and vision models
  └── DuckDuckGo (only after explicit approval of a sanitized query)
```

Key backend modules:

| Module | Responsibility |
|---|---|
| `backend/main.py` | FastAPI routes, chat flow, retrieval orchestration, backups API |
| `backend/projects.py` | Project registry, safe path resolution, atomic writes, safe deletion + trash + CLI |
| `backend/files.py` | File list/read/write, SHA-256 checks, recoverable trash |
| `backend/attachments.py` | Raster image validation/storage, metadata sidecars, safe public URL import |
| `backend/brain_dumps.py` | Timestamped Markdown brain dumps |
| `backend/keyword_index.py` | Chunking + SQLite FTS5 BM25 keyword search |
| `backend/vector_index.py` | Ollama embeddings + Qdrant local vector search |
| `backend/hybrid_search.py` | Reciprocal Rank Fusion retrieval + index sync |
| `backend/approvals.py` | File write proposals and single-use approval execution |
| `backend/research.py` | Public search proposals, query sanitization gate, DuckDuckGo |
| `backend/auth.py` | Local password hashing and session tokens |
| `backend/backups.py` | Rolling snapshots, manifest verification, safe restore |
| `backend/notes_mcp.py` | Minimal stdio MCP client with timeouts and crash restart |
| `backend/notes_server.py` | Local AppleScript MCP server for Apple Notes |
| `backend/notes_index.py` | Notes mirror, FTS5/Qdrant indexes, hybrid retrieval |
| `backend/notes_service.py` | Notes sync scheduling/status/staleness |
| `backend/notes_approvals.py` | Approval-gated Apple Notes create/edit/append/attachment-text/delete, snapshots, read-back checks |
| `backend/notes_attachment_edit.py` | Attachment-safe HTML parser/renderer, placeholders, and raw/metadata digests |
| `backend/notes_text.py` | Apple Notes HTML to searchable text conversion |
| `backend/config.py` | Single-source model/Ollama/Notes configuration |

## Requirements

- macOS (launchd scripts, Apple Notes integration, and permissions are
  macOS-specific, the Python app itself is standard FastAPI + Streamlit)
- Apple Notes.app for the optional Notes mirror (first sync needs macOS
  Automation permission for the Python/backend process)
- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- [Ollama](https://ollama.com) with local models pulled (defaults:
  `qwen3:8b` for chat, `nomic-embed-text` for embeddings, and `qwen3-vl:8b`
  for vision when images are attached)
- A Chromium browser for the optional Playwright E2E tests

## Quick start

```bash
git clone https://github.com/Mesh44-897/second-brain-app.git
cd second-brain-app

# 1. Create an isolated Python environment and install dependencies
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -r requirements.txt

# 2. Install and start Ollama, locked to loopback only
brew install ollama
launchctl setenv OLLAMA_HOST "127.0.0.1:11434"
brew services start ollama
ollama pull qwen3:8b
ollama pull nomic-embed-text
ollama pull qwen3-vl:8b

# 3. Start the backend (terminal 1)
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000

# 4. Start the frontend (terminal 2, same venv)
python -m streamlit run frontend/app.py \
  --server.address=127.0.0.1 \
  --server.port=8501 \
  --browser.gatherUsageStats=false
```

Open <http://127.0.0.1:8501> and create your local account on first visit.
Private data directories (`projects/`, `second-brain-data/`, `backup/`) are
created on first use and ignored by Git. The backend starts an Apple Notes
mirror sync in the background; the first real sync asks macOS for permission to
control Notes.app (see [docs/OPERATIONS.md](docs/OPERATIONS.md)).

### Run in the background with launchd (optional, macOS)

```bash
bash scripts/install_launchd.sh   # install + load backend, frontend, daily backup
bash scripts/ops.sh status        # agent state + loopback health checks
bash scripts/ops.sh restart       # restart backend and frontend
bash scripts/ops.sh backup        # create a snapshot now
bash scripts/ops.sh notes status  # read-only Apple Notes MCP status check
bash scripts/uninstall_launchd.sh # unload agents, data and logs are kept
```

See [docs/OPERATIONS.md](docs/OPERATIONS.md) for the full operations, backup,
restore, and troubleshooting runbook.

## Configuration

Model and integration settings live in `config.env` at the repository root:

```dotenv
OLLAMA_CHAT_MODEL=qwen3:8b
OLLAMA_EMBED_MODEL=nomic-embed-text
OLLAMA_VISION_MODEL=qwen3-vl:8b
NOTES_ENABLED=true
NOTES_SYNC_INTERVAL_MINUTES=15
NOTES_ATTACHMENT_EDITS_ENABLED=false
```

Apple Notes test overrides use `SB_NOTES_ENABLED`,
`SB_NOTES_MCP_COMMAND`, `SB_NOTES_SYNC_INTERVAL_MINUTES`,
`SB_NOTES_MCP_TIMEOUT_SECONDS`, `SB_CHAT_TIMEOUT_SECONDS`, and
`SB_NOTES_ATTACHMENT_EDITS_ENABLED`.

Resolution order is: real environment variable > `config.env` > built-in
default. The backend, evals, live smoke test, and `scripts/ops.sh` all read the
same file.

```bash
ollama pull qwen3:14b
bash scripts/ops.sh model qwen3:14b   # updates config.env
ollama pull qwen3-vl:8b
bash scripts/ops.sh vision-model qwen3-vl:8b   # updates config.env
bash scripts/ops.sh restart
bash scripts/ops.sh status
```

- Changing the **chat or vision model** needs a restart only - no reindexing.
- Changing the **embedding model** requires clicking **Reindex Search** in the
  app so stored vectors are regenerated.
- If an image is attached and the vision model is missing, Chat shows the exact
  `ollama pull` command to run.
- You can compare candidate models with `python tests/evals/run_evals.py --model <name>`.

## Deleting a project

Select a project in the sidebar, open **Delete Project**, type its exact
display name, press Enter, then click **Delete Project Permanently**. Files are
moved intact to `second-brain-data/trash/projects/<trash-id>/` with a
`metadata.json`. The project row, FTS5/Qdrant index entries, and pending file
proposals for it are removed; existing chat threads and backup snapshots are
kept. Recovery is manual on disk (there is no in-app restore for projects yet).

The same backend deletion function is available from the local CLI:

```bash
python -m backend.projects delete 2026/bench --confirm "Bench"
```

Use `--help` for optional `--projects-root`, `--db-path`, `--trash-root`, and
`--qdrant-path` overrides (useful for isolated testing).

## Tests and evals

All automated tests use temporary directories and fake local services, they
never touch your real projects or database.

```bash
source .venv/bin/activate
uv pip install -r requirements-dev.txt

python -m pytest tests --ignore=tests/e2e -q   # 150 unit/API tests
playwright install chromium
python -m pytest tests/e2e -q                  # 25 browser E2E tests
python tests/evals/run_evals.py                # local-model eval benchmark
```

Optional live smoke test (uses your configured local Ollama model and one
approved DuckDuckGo query):

```bash
python tests/e2e/live_smoke.py
```

Optional opt-in read-only Apple Notes audit (only after a verified backup; see
[docs/OPERATIONS.md](docs/OPERATIONS.md)):

```bash
python tests/e2e/live_notes_audit.py --yes
```

## Privacy and security model

- **Loopback only:** FastAPI, Streamlit, and Ollama bind to `127.0.0.1`. The
  app is not reachable from your LAN or the internet.
- **Local data:** notes, chat history, indexes, and credentials live under
  `projects/` and `second-brain-data/` on your Mac. They are git-ignored.
- **Credentials stay local:** `second-brain-data/auth.json` stores the hashed
  local account. It is excluded from backups and never leaves the machine.
- **No cloud AI:** chat, embeddings, and image understanding are computed by
  local Ollama models. Attached images never leave your Mac.
- **Explicit image URL import:** saving an image from a URL contacts that
  external site once after showing a warning. Only public http/https image links
  are allowed; credentials, loopback/private/link-local addresses, SVG,
  unsafe redirects, and oversized responses are blocked.
- **Project image isolation:** images are stored inside the owning project, are
  included in backups and project deletion/trash workflows, and are rejected
  from vision chat when their project is excluded.
- **Explicit public research gate:** web search is never silent. The exact
  outgoing query is shown for approval and should contain no private details,
  the model is instructed to sanitize queries and failures do not queue raw
  private questions.
- **Human approval for writes:** model-suggested file changes are pending
  proposals with a visible preview until you approve them.
- **Apple Notes stays local:** the MCP server and AppleScript run on this Mac,
  note text is mirrored only under `second-brain-data/` (and included in
  rolling backups), locked notes are skipped and never read, and inline base64
  images are stripped before mirroring. Attachment-note text hydration returns
  only server-extracted stripped text to the backend and never sends base64
  payloads through MCP or into the mirror. The Notes password is never
  requested or stored.
- **Approval-gated Apple Notes writes:** create/edit/append/delete proposals
  are pending until approved, payload SHA-256 bound, single-use, and reject
  stale edits, locked notes, and delete targets already in a trash folder.
  Text-only notes support full-body replace and append. Attachment text editing
  stays disabled in live Notes because the live test found AppleScript does not
  expose a verifiable embedded attachment payload; notes with attachments stay
  read-only under `NOTES_ATTACHMENT_EDITS_ENABLED=false`. The gated path
  requires non-null embedded data, uses a private `0600` snapshot under
  `second-brain-data/note_snapshots/`, verifies read-back text/title/folder,
  attachment metadata/markup/order, restores on failure, and marks failed
  proposals `failed`. Delete only moves to `Recently Deleted` or
  `Second Brain Trash`.
- **Prompt-injection awareness:** retrieved note content and public search
  results are treated as untrusted reference data in system prompts.

Limitations: this is a single-user local app, not a hardened multi-user server.
Anyone with access to your macOS account and files can read the local data.
Review [docs/OPERATIONS.md](docs/OPERATIONS.md) before relying on backups for
important data.

## Repository layout

```text
backend/              FastAPI app and core modules
frontend/             Streamlit UI
scripts/              launchd templates + ops/install helpers
docs/                 Operations runbook, learning guide, setup notes, screenshots
tests/                Unit/API tests, isolated Playwright E2E, synthetic fixtures
tests/evals/          Local model benchmark runner
config.env            Single-source model configuration
requirements.txt      Runtime dependencies
requirements-dev.txt  Test/dev dependencies
```

## Documentation

- [Operations, backups & recovery](docs/OPERATIONS.md)
- [Developer & architecture learning guide](docs/LEARNING_GUIDE.md)
- [Ollama local setup notes](docs/ollama-setup.md)
- [Milestone 2 historical chat note](docs/backend-chat.md)

## Roadmap

- Optional OCR/PDF attachment indexing (deferred for Apple Notes; v1 indexes
  note text, checklists, and tables. Attachment notes remain read-only in live
  Notes until a byte-preserving edit API is available; structural attachment
  changes are not supported).
- Optional observability dashboard (OpenTelemetry + local LGTM stack), agreed
  but deferred.

## License

MIT - see [LICENSE](LICENSE).
