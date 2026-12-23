# Second Brain — Operations, Backups & Recovery Runbook

Everything runs on **loopback only** (`127.0.0.1`):

| Service | Address | Managed by |
|---|---|---|
| FastAPI backend (Uvicorn) | `http://127.0.0.1:8000` | launchd agent `com.secondbrain.backend` |
| Streamlit frontend | `http://127.0.0.1:8501` | launchd agent `com.secondbrain.frontend` |
| Ollama (local models) | `http://127.0.0.1:11434` | separate Ollama app/launch agent |
| Daily backup | `backup/` | launchd agent `com.secondbrain.backup` (03:30 local) |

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
bash scripts/ops.sh model      # show the configured chat/embed models
bash scripts/ops.sh model <name>  # change OLLAMA_CHAT_MODEL in config.env
bash scripts/uninstall_launchd.sh  # unload + remove plists; data/logs remain
```

Open the app at `http://127.0.0.1:8501` after `status` shows backend and
frontend as `ok`. To stop everything including Ollama, quit Ollama separately.

### Changing the local chat model

**One place:** `config.env` at the repository root.

```dotenv
OLLAMA_CHAT_MODEL=qwen3:8b
OLLAMA_EMBED_MODEL=nomic-embed-text
```

The backend, evals, live smoke test, and `scripts/ops.sh status` all read this
file. The launchd agents need **no reinstall** after editing it — the backend
reads `config.env` at startup, so a restart is enough.

```bash
ollama pull qwen3:14b                  # 1. download the model you want
bash scripts/ops.sh model qwen3:14b    # 2. update config.env (warns if not pulled)
bash scripts/ops.sh restart            # 3. restart backend/frontend
bash scripts/ops.sh status             # 4. confirm configured chat model
curl -fsS http://127.0.0.1:8000/health # -> {"status":"ok","model":"qwen3:14b"}
```

You can also edit `config.env` by hand, or run
`.venv/bin/python -m backend.config set-chat-model <name>`. A real
`OLLAMA_CHAT_MODEL` environment variable overrides `config.env` (used by
isolated tests and temporary experiments).

- **Chat model changes do not require reindexing.**
- Changing `OLLAMA_EMBED_MODEL` does: run **Reindex Search** afterwards.
- Benchmark candidates before switching:
  ```bash
  .venv/bin/python tests/evals/run_evals.py --model qwen3:14b
  .venv/bin/python tests/evals/run_evals.py  # uses config.env model
  ```
- The app may need a one-time model pull; `ops.sh model` warns if the model is
  not present in Ollama yet.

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
  `manifest.json` with every file's size and SHA-256.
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
