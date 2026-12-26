# Second Brain - Operations, Backups & Recovery Runbook

Everything runs on **loopback only** (`127.0.0.1`):

| Service | Address | Managed by |
|---|---|---|
| FastAPI backend (Uvicorn) | `http://127.0.0.1:8000` | launchd agent `com.secondbrain.backend` |
| Streamlit frontend | `http://127.0.0.1:8501` | launchd agent `com.secondbrain.frontend` |
| Ollama (local models) | `http://127.0.0.1:11434` | separate Ollama app/launch agent |
| Daily backup | `backup/` | launchd agent `com.secondbrain.backup` (03:30 local) |
| Apple Notes mirror | local `Notes.app` via stdio MCP | backend lifecycle + manual **Refresh Notes** |

## 1. Login startup and day-to-day control (macOS launchd)

Install the three user agents once (renders plists into `~/Library/LaunchAgents/`):

```bash
cd ~/second-brain-app
bash scripts/install_launchd.sh
```

The backend and frontend start automatically at login and restart if they
crash. The backup agent runs `python -m backend.backups create` daily at 03:30
(launchd runs it after wake if the Mac was asleep).

```bash
bash scripts/ops.sh status     # agent load state + loopback health checks
bash scripts/ops.sh start      # load/start backend + frontend and wait for health
bash scripts/ops.sh stop       # unload backend + frontend (data untouched)
bash scripts/ops.sh restart    # stop + start
bash scripts/ops.sh backup     # create a snapshot immediately
bash scripts/ops.sh notes status  # read-only Apple Notes MCP status check
bash scripts/ops.sh notes check   # same read-only status check
bash scripts/ops.sh notes tools   # list Apple Notes MCP tool names
bash scripts/ops.sh notes export  # read-only export counts/errors (no bodies)
bash scripts/ops.sh model         # show the configured chat/embed/vision models
bash scripts/ops.sh model <name>  # change OLLAMA_CHAT_MODEL in config.env
bash scripts/ops.sh vision-model <name>  # change OLLAMA_VISION_MODEL in config.env
bash scripts/uninstall_launchd.sh  # unload + remove plists; data/logs remain
```

Open the app at `http://127.0.0.1:8501` after `status` shows backend and
frontend as `ok`. To stop everything including Ollama, quit Ollama separately.

### Changing the local chat model

**One place:** `config.env` at the repository root.

```dotenv
OLLAMA_CHAT_MODEL=qwen3:8b
OLLAMA_EMBED_MODEL=nomic-embed-text
OLLAMA_VISION_MODEL=qwen3-vl:8b
```

The backend, evals, live smoke test, and `scripts/ops.sh status` all read this
file. The launchd agents need **no reinstall** after editing it - the backend
reads `config.env` at startup, so a restart is enough.

```bash
ollama pull qwen3:14b                  # 1. download the model you want
bash scripts/ops.sh model qwen3:14b    # 2. update config.env (warns if not pulled)
ollama pull qwen3-vl:8b                # vision model for attached images
bash scripts/ops.sh vision-model qwen3-vl:8b
bash scripts/ops.sh restart            # 3. restart backend/frontend
bash scripts/ops.sh status             # 4. confirm configured models
curl -fsS http://127.0.0.1:8000/health # -> {"status":"ok","model":"qwen3:14b","vision_model":"qwen3-vl:8b"}
```

You can also edit `config.env` by hand, or run
`.venv/bin/python -m backend.config set-chat-model <name>`. A real
`OLLAMA_CHAT_MODEL` environment variable overrides `config.env` (used by
isolated tests and temporary experiments).

- **Chat and vision model changes do not require reindexing.**
- Changing `OLLAMA_EMBED_MODEL` does: run **Reindex Search** afterwards.
- The vision model is used only for chat turns that attach images; ordinary
  text chat still uses `OLLAMA_CHAT_MODEL`.
- You can also set it explicitly with
  `.venv/bin/python -m backend.config set-vision-model <name>`.
- Benchmark candidates before switching:
  ```bash
  .venv/bin/python tests/evals/run_evals.py --model qwen3:14b
  .venv/bin/python tests/evals/run_evals.py  # uses config.env model
  ```
- The app may need a one-time model pull; `ops.sh model` warns if the model is
  not present in Ollama yet.

### Images, URL import, and vision chat

- **Local uploads:** Files & Editor accepts PNG, JPEG, WebP, and GIF up to
  10 MB. Images are saved in `projects/<year>/<slug>/attachments/` as
  `<stem>-<hash>.<ext>` with a hidden `.metadata.json` sidecar for captions,
  source URLs, dimensions, and hashes.
- **Public URL import:** the UI warns that saving from a URL contacts the
  external site once. The backend allows only public http/https image URLs,
  rejects credentials, loopback/private/link-local addresses (including DNS
  results and redirect targets), SVG/non-raster responses, unsafe redirects,
  and files over 10 MB.
- **Notes and preview:** gallery actions insert Markdown such as
  `![Caption](attachments/file.png)` into the current note; the Markdown
  preview renders saved local attachment images inline.
- **Vision chat:** attach up to 6 saved images (20 MB total) to a message.
  Images are sent as base64 to local Ollama only. Excluded projects reject
  their attached images and omit prior history for the turn. Earlier attached
  images are reloaded from saved project files when still present.
- **Trash, backups, and deletion:** moving an attachment to recoverable trash
  carries its metadata so restore keeps the caption and source URL. Project
  backups include `attachments/` and `.metadata.json`; project deletion moves
  the whole project folder intact to project trash.
- **Missing vision model:** if the configured vision model is not pulled, Chat
  returns a clear error with the exact `ollama pull <model>` command.

### Apple Notes integration

The Apple Notes mirror is local-only: the backend (`backend/main.py`) talks to
the bundled stdio MCP server (`backend/notes_server.py`) through
`backend/notes_mcp.py`, and the server drives `Notes.app` with AppleScript.
Notes.app remains the source of truth. The mirror lives in
`second-brain-data/second_brain.db` (`notes`, `notes_fts`, `notes_sync_state`)
and the local Qdrant collection `second_brain_notes`, so rolling snapshots
include it. The language model never talks to MCP directly.

- **Sync:** runs in the background on backend start, every 15 minutes, when you
  click **Refresh Notes** on the **Apple Notes** tab, and before Notes-scoped
  chat if the mirror is stale. It is incremental by note content/metadata hash;
  notes removed from Notes.app (or moved to a trash folder) disappear from the
  mirror. The backend stays up and records the error if Notes/MCP is
  unavailable.
- **Accounts and folders:** all accounts and folders are traversed, including
  nested folders and empty folders. Folders named `Recently Deleted` and
  `Second Brain Trash` are excluded from the mirror and never searched. The
  **Apple Notes** tab shows accounts as roots with nested folders using exact
  names and unencoded paths such as `/Notes/Hall` and
  `/X% Mahesh/Job-Center/11th Sept - face to face Jackie`. Counts are direct
  note counts. The full account and folder tree starts expanded so nested
  folders are visible immediately, including folders with zero direct notes;
  accounts and folders can be collapsed and reopened with their chevron
  buttons. Selecting a note or folder expands its account/folder chain without
  collapsing other branches. Clicking a folder shows only notes directly in
  that folder; clicking an account root shows all notes in the account. Folder
  actions stay read-only (no create/rename/move/delete folder automation).
- **Locked notes:** password-protected notes are skipped before reading their
  bodies, counted separately as **Locked (not indexed)**, and never stored. The
  Notes password is never requested or stored. Unlock a note in Notes.app and
  refresh the mirror to index it on the next sync. Automation may still be
  unable to access some locked notes even after unlocking.
- **Attachments:** originals stay in Notes. v1 indexes text, checklists, and
  tables; inline base64 image data is stripped before mirroring. Notes with
  attachments are flagged **has attachments** and stay read-only in live Notes.
  The live preservation test on Dec 26, 2026 created disposable synthetic notes
  in `Second Brain Test` and found that Notes AppleScript either omitted
  attachment markup from `body`, exposed `data:image/png;base64,(null)`, or
  changed attachment identity/content after body replacement. Because
  byte-for-byte preservation could not be verified, attachment editing remains
  disabled (`NOTES_ATTACHMENT_EDITS_ENABLED=false`) and markup without a real
  embedded payload is rejected server-side, keeping attachment notes read-only
  rather than risking loss. The isolated segmented editor and snapshot
  safeguards remain covered by tests for future Notes behavior that exposes a
  verifiable payload. Attachments cannot be added, removed, reordered, or
  moved; title/folder stay fixed; text-only replace/append modes remain blocked
  on attachment notes. OCR and PDF extraction are deferred.
- **Chat scope and citations:** the Local AI Chat selector defaults to
  `Projects` and also offers `Notes` and `Both`. Deterministic phrases such as
  "In my notes..." or "Check Apple Notes..." switch a Projects-default turn to
  Notes. If a Projects query finds no project matches, the app offers to check
  Apple Notes without reading them only when the Notes mirror has indexed
  notes. Note content is treated as untrusted reference data, and citations
  look like
  `[Source: Apple Notes / <account> · <folder path> / <note title>]`.
- **Approval-gated writes:** on the **Apple Notes** tab, pick a folder or note
  from the tree. The note header shows the account separately from the folder
  path, such as `iCloud · /Notes/Hall`. Text-only notes support **Edit current
  body (replace)**, **Append to current body**, **Move Selected Note to
  Trash**, and new notes under **Add a New Apple Note** (defaulting to the
  selected folder and showing full account + path). Attachment notes show
  sequence-preserving text segment editors plus locked attachment labels, and
  create an attachment-safe proposal with text before/after, baseline
  fingerprint, attachment digests, target path, and placeholder preview; raw
  attachment data is never stored in the proposal. Nothing reaches `Notes.app`
  until you approve the preview on **Pending Approvals**. Proposals store a
  SHA-256 payload hash, are single-use, re-check the live note baseline, and
  refuse stale edits, moved notes, changed attachments, locked notes, and
  disabled attachment editing. Before an attachment write, approval verifies
  and writes a private snapshot to
  `second-brain-data/note_snapshots/<approval_id>.json` (`0600`), writes via
  the HTML replacement tool, reads the note back, and verifies text, title,
  folder, attachment metadata, raw markup, and order. On failure it restores
  the snapshot and verifies the restore; if verification or restore cannot be
  completed the proposal is marked `failed`. Delete never permanently deletes:
  it moves to Apple's `Recently Deleted` folder, or creates/uses
  `Second Brain Trash` in the same account as fallback. Notes already in either
  trash folder are refused. After an approved change, use **Refresh Notes** to
  reload the mirror and editor.
- **Configuration:** `config.env` sets `NOTES_ENABLED=true`,
  `NOTES_SYNC_INTERVAL_MINUTES=15`, and
  `NOTES_ATTACHMENT_EDITS_ENABLED=false`, with optional `NOTES_MCP_COMMAND`
  (default uses the running Python interpreter, `python -m backend.notes_server`).
  Test/one-off overrides use `SB_NOTES_ENABLED`, `SB_NOTES_MCP_COMMAND`,
  `SB_NOTES_SYNC_INTERVAL_MINUTES`, `SB_NOTES_MCP_TIMEOUT_SECONDS` (default
  timeout 900 seconds), and `SB_NOTES_ATTACHMENT_EDITS_ENABLED`. Set
  `NOTES_ENABLED=false` and restart to disable Notes indexing/chat. Keep
  `NOTES_ATTACHMENT_EDITS_ENABLED=false`: the Dec 26, 2026 live test found real
  Notes AppleScript does not expose a verifiable embedded attachment payload,
  so attachment notes stay read-only; isolated tests set the flag via
  `SB_NOTES_ATTACHMENT_EDITS_ENABLED=1` only against the fake MCP server.
  Isolated tests set Notes disabled by default and use
  `tests/fake_notes_mcp.py`.
- **Opt-in live read-only audit:** after taking and verifying a backup, run
  `.venv/bin/python tests/e2e/live_notes_audit.py --yes` for a read-only MCP
  status/tools audit, or add `--export` for aggregate export checks (counts,
  errors, locked-note bodies empty, inline base64 stripped). It never calls
  write tools or prints note titles/bodies. Regular pytest runs never touch
  real Apple Notes.
- **macOS permissions:** the first real status/sync triggers an Automation
  prompt asking to let Python/the backend control **Notes**. Allow it in
  System Settings > Privacy & Security > Automation (or Files and Folders for
  the app doing the export). If the backend runs under launchd and the prompt
  does not appear, launch it once from Terminal or check
  `second-brain-data/logs/backend.err.log`; grant access to the Python binary
  used by the launchd agent. A denied permission shows as a connection error
  in the Notes tab; the rest of the app remains healthy. Full Disk Access is
  only needed later if attachment file reading is added (not part of v1).
- **Safe test-folder write procedure (manual, opt-in):** never run write
  checks against personal notes. Make sure a recent verified snapshot exists
  under `backup/`. Create a dedicated folder named `Second Brain Test` in a
  selected account in Notes.app, then use the **Apple Notes** tab to propose a
  new synthetic note there (for example title `Second Brain test note`) and
  approve it on **Pending Approvals**. Confirm the note exists in Notes.app,
  refresh, select the note in **Apple Notes** to confirm its current body
  loads, then propose a replace edit and an append with clearly synthetic text
  and approve both. To verify the trash path, propose moving the test note to
  trash from the selected-note section and approve it, then confirm it appears
  under `Recently Deleted` (or `Second Brain Trash`) and disappears from the
  mirror after **Refresh Notes**. Restore it from `Recently Deleted` manually
  if desired. The live attachment-safe edit test performed on Dec 26, 2026
  (pre-test verified snapshot
  `snapshot-20261226T134814395894Z`) failed preservation checks: Notes omitted
  embedded attachment markup or changed attachment identity/content after body
  replacement. Do not enable `NOTES_ATTACHMENT_EDITS_ENABLED` for real Notes;
  keep attachment notes read-only. If retesting in the future, only after a
  verified backup, use a disposable synthetic note in `Second Brain Test` with
  one image or PDF and text before/after it, confirm the original attachment
  can be extracted and hashed, and verify the same attachment ID, content
  identifier, name, bytes, and order after any write. If any check cannot be
  confirmed, move the synthetic note to Recently Deleted and keep the flag
  false. Do not approve proposals targeting real notes, do not run automated
  write tests against real Apple Notes, and keep live writes limited to
  `Second Brain Test`.

### Logs

All launchd logs live in `second-brain-data/logs/`:

```bash
tail -n 50 second-brain-data/logs/backend.err.log
tail -n 50 second-brain-data/logs/frontend.err.log
tail -n 50 second-brain-data/logs/backup.out.log
tail -n 50 second-brain-data/logs/backup.err.log
```

Useful diagnostics:

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8501/_stcore/health
curl -fsS http://127.0.0.1:11434/api/tags
launchctl print "gui/$(id -u)/com.secondbrain.backend"
```

If you edit the app code or backend Python files, restart the backend/frontend
so the new code loads:

```bash
bash scripts/ops.sh restart
```

## 2. Backups

- Snapshots are stored in `backup/snapshot-<UTC timestamp>/` (folder mode `700`,
  files mode `600`).
- Each snapshot contains `projects/`, `second-brain-data/` and a
  `manifest.json` with every file's size and SHA-256. Project image attachments
  and their hidden `.metadata.json` sidecar are included with `projects/`.
- **Never included:** `auth.json` (credentials stay local and out of backups),
  SQLite `-wal` / `-shm` sidecars, `.lock` files, and `backup/` itself.
- SQLite files (including Qdrant's local storage) are copied through SQLite's
  online backup API, so snapshots are consistent even while services are
  running and WAL changes are included.
- Retention keeps the **newest 7** daily snapshots; older snapshots are pruned
  automatically. `pre-restore-*` safety folders are not counted as rolling
  snapshots.

Manual operations:

```bash
cd ~/second-brain-app
.venv/bin/python -m backend.backups create   # snapshot now (also in UI Backups tab)
.venv/bin/python -m backend.backups list     # newest first
.venv/bin/python -m backend.backups verify <snapshot-name>
```

The UI has a **Backups** tab with a **Create Backup Snapshot** button and the
current snapshot list. The same actions are available via authenticated
loopback API endpoints (`GET/POST /api/backups`,
`POST /api/backups/<snapshot>/verify`).

## 3. Deleting a project safely

- **In the UI:** select the project in the sidebar, open **Delete Project**,
  type its exact display name, press Enter, then click **Delete Project
  Permanently**.
- **CLI:** uses the same deletion function and confirmation check:
  ```bash
  cd ~/second-brain-app
  .venv/bin/python -m backend.projects delete 2026/bench --confirm "Bench"
  ```
- The project folder moves intact to
  `second-brain-data/trash/projects/<trash-id>/` and `metadata.json` records
  the original project details. The registry row, FTS5/Qdrant index entries,
  and pending file proposals for that project are removed. Existing chat
  threads and backup snapshots are left untouched.
- Recovery is manual on disk (there is no in-app project restore yet). Move the
  saved folder back from the project trash folder, or restore a backup snapshot
  from before the deletion. Moving a folder back does not re-register it: create
  the project again in the UI (same year/slug) and copy the recovered files in,
  then click **Reindex Search**.

## 4. Restore runbook

Restoring replaces the live `projects/` and `second-brain-data/` folders.

1. **Stop the app services** so nothing writes during the restore:
   ```bash
   bash scripts/ops.sh stop
   ```
2. **Verify the snapshot first** (non-zero exit means corrupt/tampered):
   ```bash
   .venv/bin/python -m backend.backups verify <snapshot-name>
   ```
3. **Restore over the app directory** (explicit `--force` is required when
   `projects/` or `second-brain-data/` already contain data):
   ```bash
   .venv/bin/python -m backend.backups restore <snapshot-name> \
     --target-root ~/second-brain-app --force
   ```
   - The previous live `projects/` and `second-brain-data/` are moved to
     `backup/pre-restore-<timestamp>/` for rollback (not deleted).
   - Any existing `second-brain-data/auth.json` is preserved in the restored
     data folder so your local login keeps working. If the target has no
     credentials, the app shows First-Time Setup again.
   - The restored snapshot has no `auth.json` by design.
4. **Start the services again:**
   ```bash
   bash scripts/ops.sh start
   ```
5. Open `http://127.0.0.1:8501`, click **Reindex Search** in the sidebar, and
   confirm projects, files, conversations, and Local AI Chat citations.
6. Once satisfied, remove old `backup/pre-restore-*` folders manually if space
   is needed.

Worked example restoring the newest snapshot:

```bash
SNAP="$(.venv/bin/python -m backend.backups list | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["name"])')"
.venv/bin/python -m backend.backups verify "$SNAP"
.venv/bin/python -m backend.backups restore "$SNAP" --target-root ~/second-brain-app --force
```

## 5. Restore drill (safe, no live data touched)

Run a restore drill into a temporary target (omit `--force`):

```bash
DRILL="/tmp/second-brain-restore-drill"
rm -rf "$DRILL"
.venv/bin/python -m backend.backups restore <snapshot-name> --target-root "$DRILL"
ls "$DRILL/projects" "$DRILL/second-brain-data"
sqlite3 "$DRILL/second-brain-data/second_brain.db" "PRAGMA integrity_check; SELECT count(*) FROM messages;"
rm -rf "$DRILL"
```

Checklist for a drill:

- [ ] Snapshot verifies (`verify` returns `"ok": true`).
- [ ] Restored `projects/` matches expected folders/files.
- [ ] Restored `second_brain.db` passes `PRAGMA integrity_check`, rows look right.
- [ ] No `auth.json` is present in the snapshot or restored fresh target.
- [ ] For a real restore: services started, Reindex Search completed, login works.

Run a drill monthly or after any schema/storage change. The automated test
suite (`tests/test_backup_restore.py`) performs this round trip on every run.

## 6. Troubleshooting

| Symptom | Check / fix |
|---|---|
| UI says backend unreachable | `bash scripts/ops.sh status`; `tail second-brain-data/logs/backend.err.log` |
| Port already in use | `lsof -nP -iTCP:8000 -sTCP:LISTEN` / port `8501`; stop old manual processes |
| Login lost after restore | `auth.json` was absent from the old data dir, so run First-Time Setup; or restore `backup/pre-restore-*/second-brain-data/auth.json` from the displaced folder |
| Backup agent didn't run | `launchctl print "gui/$(id -u)/com.secondbrain.backup"`; `tail second-brain-data/logs/backup.err.log` |
| Launchd agent missing | Re-run `bash scripts/install_launchd.sh` |
| Stale search results after restore | Click **Reindex Search** or `curl -X POST -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/reindex` |
| Vision chat reports missing model | Run `ollama pull <vision-model>` (default `qwen3-vl:8b`), then confirm with `.venv/bin/python -m backend.config show` |
| Image URL import is blocked | Only public http/https image URLs are allowed; private/local hosts, credentials, SVG, redirects to private addresses, and files over 10 MB are rejected by design |
| Apple Notes tab shows a connection error | Run `bash scripts/ops.sh notes check`, allow Automation access for Notes.app in System Settings > Privacy & Security, then click **Refresh Notes**. Check `second-brain-data/logs/backend.err.log` for AppleScript errors |
| Apple Notes refresh times out | Large accounts can take a while; the default MCP timeout is 900 seconds (`SB_NOTES_MCP_TIMEOUT_SECONDS`). Confirm `bash scripts/ops.sh notes status` works and that Notes.app is unlocked/available, then retry **Refresh Notes** |
| Locked notes are counted but not searchable | Expected: locked notes are skipped and never read/stored. Unlock them in Notes.app and refresh; automation may still refuse some locked notes |
| Note edit is blocked as having attachments | Expected: text-only replace/append modes refuse notes with images/PDFs. Use the attachment-safe segmented editor when `NOTES_ATTACHMENT_EDITS_ENABLED=true`; when false or when verification is unavailable, the note stays read-only. Structural attachment changes and OCR/PDF extraction are deferred |
| Apple Notes attachment edit is unavailable or failed | Check `NOTES_ATTACHMENT_EDITS_ENABLED` and backend logs. Live Notes attachment editing remains disabled because AppleScript body replacement does not expose or preserve a verifiable attachment payload. A failed verification/rollback marks the proposal `failed` and keeps any snapshot under `second-brain-data/note_snapshots/`; inspect Notes.app and the snapshot before retrying |
| Notes chat says mirror is stale | Leave the backend running for the 15-minute sync, click **Refresh Notes**, or ask a Notes-scoped question (it refreshes stale mirrors before searching). Check the Notes tab error if refresh fails |
| `bash scripts/ops.sh notes status` prompts for permission | Allow the automation prompt for the Python process/terminal; tests use the fake MCP server and never touch real Notes |
