# Local Second Brain - Developer & Architecture Learning Guide

A consolidated reference of every technical concept, Python pattern, request flow, and security rule we have built and explored together while developing your Local Second Brain on macOS.

---

## 1. Environment & Networking Foundations

### Q: Why do we use a Python virtual environment (`.venv`) instead of macOS's built-in Python?
**Answer:** macOS includes an older system Python (`3.9.6`) that operating system scripts depend on. Creating an isolated virtual environment (`.venv` with `Python 3.12.16` managed by `uv`) puts its own Python interpreter and libraries inside `~/second-brain-app/.venv/`. That keeps your app's dependencies cleanly separated and leaves macOS untouched.

### Q: What is the Loopback Interface (`127.0.0.1`) and why do we lock all three services to it?
**Answer:** Every computer has a virtual internal network interface called **loopback**, which always uses `127.0.0.1` (`localhost`). By binding **Streamlit** (`127.0.0.1:8501`), **FastAPI/Uvicorn** (`127.0.0.1:8000`), and **Ollama** (`127.0.0.1:11434`) strictly to `127.0.0.1` instead of `0.0.0.0`, macOS guarantees that **only programs running on your Mac** can connect - blocking all incoming traffic from your Wi-Fi, router, or the internet.

### Q: How do we verify which ports and network interfaces are listening on macOS?
**Answer:** Using `lsof` ("list open files") in Terminal:
```bash
lsof -nP -iTCP -sTCP:LISTEN | grep -E "8000|8501|11434"
```
*   `-n`: Skips slow DNS hostname lookups.
*   `-P`: Shows raw port numbers (`8000`, `8501`, `11434`).
*   `-sTCP:LISTEN`: Shows only processes waiting for incoming connections.
*   Seeing `127.0.0.1:<port>` confirms local-only access; seeing `*:<port>` would mean exposed to the network.

---

## 2. How the Three Layers Talk (Streamlit → FastAPI → Ollama)

### Q: How do Streamlit, FastAPI, and Ollama connect if none of them shares memory?
**Answer:** Think of **FastAPI** as a restaurant kitchen, **Streamlit** as the waiter, and **Ollama** as the specialist chef in the back:

```text
[1. Browser / Streamlit]  ──HTTP POST JSON──►  [2. FastAPI / Uvicorn]  ──HTTP POST JSON──►  [3. Ollama]
    frontend/app.py                                 backend/main.py                            qwen3:8b
         ▲                                                │                                        │
         └──────────────HTTP 200 JSON─────────────────────┴──────────────HTTP 200 JSON─────────────┘
```

1.  **Streamlit (`frontend/app.py`) places "Orders" over HTTP:** When you press Enter in `st.chat_input`, Streamlit uses `httpx2.post(...)` to send a JSON payload (`{"message": "..."}`) to FastAPI on port `8000`.
2.  **FastAPI (`backend/main.py`) defines the "Menu" & translates:** Routes like `@app.get("/health")` and `@app.post("/chat")` validate the JSON via Pydantic, wrap your prompt with a system prompt and `"think": False`, and send it to Ollama on port `11434`.
3.  **Ollama runs inference locally & returns metadata:** Ollama generates the reply on your Apple M4 Pro and returns the text plus `prompt_eval_count` (input tokens) and `eval_count` (output tokens), which FastAPI passes back to Streamlit to render.

### Q: Why does Streamlit rerun its Python script from top to bottom on every click?
**Answer:** Streamlit uses a reactive rerun execution model: every button click or chat message re-executes `frontend/app.py` from line 1.
*   Temporary UI variables (like chat history or your login session token) live in `st.session_state` so they survive reruns during a browser session.
*   Durable data (projects, files, SQLite records, and security approvals) must live in **FastAPI + disk/SQLite**, never solely inside Streamlit's browser memory.

### Q: What do HTTP status codes (`200`, `400`, `401`, `403`, `404`, `409`, `502`) tell us?
**Answer:**
*   **`200 OK`:** Request succeeded.
*   **`400 Bad Request`:** The caller sent invalid input (e.g., an empty chat message or mismatched confirmation filename).
*   **`401 Unauthorized`:** Missing or invalid `Authorization: Bearer <token>` login header.
*   **`403 Forbidden`:** Security rule blocked the action (e.g., `..` path traversal or a symlink).
*   **`404 Not Found`:** Requested project or file does not exist.
*   **`409 Conflict`:** Action would collide with existing state (e.g., project folder already exists, or a file changed on disk since you loaded it).
*   **`502 Bad Gateway`:** FastAPI is healthy, but an upstream local service it depends on (Ollama) failed or was unreachable.

---

## 3. Authentication Flow (`auth.json` & Session Tokens)

### Q: When is `auth.json` created, and how does Streamlit know whether it exists?
**Answer:** `second-brain-data/auth.json` is created **once** during your initial account setup (`POST /api/auth/setup`) - never on subsequent logins. Streamlit **never** reads `auth.json` directly from disk; instead, it asks FastAPI over HTTP:

```text
1. Browser opens Streamlit (port 8501)
        │
        ▼
2. Streamlit checks: "Do I already have a session token in st.session_state?"
        ├── YES → Show the main workspace (Projects, Editor, Chat).
        └── NO  → Streamlit sends GET /api/auth/status to FastAPI (port 8000)
                        │
                        ▼
3. FastAPI runs auth_status():
   Checks Path("second-brain-data/auth.json").is_file() on disk
        ├── File missing → FastAPI replies: {"configured": false}
        │                  └─► Streamlit renders: "Create Local Account" form
        │                      (submits to POST /api/auth/setup)
        │
        └── File exists  → FastAPI replies: {"configured": true}
                           └─► Streamlit renders: "Log In" form
                               (submits to POST /api/auth/login)
```

### Q: How are passwords and active sessions secured?
**Answer:**
1.  **One-Time Setup (`POST /api/auth/setup`):** Hashes your chosen password using salted `PBKDF2-HMAC-SHA256` (310,000 iterations) and saves the salt and verifier to `second-brain-data/auth.json` (`chmod 600`).
2.  **Login (`POST /api/auth/login`):** Verifies your password in constant time (`hmac.compare_digest`) and issues a random session token (`secrets.token_urlsafe(32)`).
3.  **Protected Endpoints (`Depends(require_auth)`):** Every protected FastAPI route checks the `Authorization: Bearer <token>` header before executing, rejecting unauthenticated callers with `401 Unauthorized`.

---

## 4. Python Language Concepts We Used

### Q: What do `def func() -> None:` and `-> dict:` mean?
**Answer:**
*   **`()`:** Holds the function's input parameters. Empty parentheses `()` mean the function takes no arguments.
*   **`-> None` / `-> dict`:** Type annotations documenting what the function returns (`None` means it performs an action like an `assert` check without returning a value; `dict` means it returns a dictionary). Python does not crash if a type hint is mismatched at runtime, but VS Code uses it to catch bugs early and FastAPI uses it to validate API data automatically.

### Q: What are triple double-quotes (`""" ... """`) in Python?
**Answer:** Multi-line string literals. Anything between opening `"""` and closing `"""` is treated as one continuous string including all line breaks - ideal for readable SQL schemas (`SCHEMA_SQL = """ ... """`) and function docstrings.

### Q: What is `__init__` inside a Python class?
**Answer:** Python's initializer method ("dunder init"). Python runs `__init__` automatically whenever a new instance of a class is created, setting up its initial attributes (for example, attaching `self.existing_files` onto our custom `ProjectConflictError`).

### Q: What are decorators like `@app.get("/health")` and `@app.on_event("startup")`?
**Answer:** A decorator (`@...`) wraps or registers the function immediately below it with FastAPI:
*   `@app.on_event("startup")` runs once when Uvicorn boots up (we use it to run `init_db()` so SQLite tables exist before the first request).
*   `@app.get("/health")` tells FastAPI to run that function whenever an HTTP `GET` request arrives at `/health`.

### Q: What does `assert` do in Python and `pytest`?
**Answer:** `assert` is a built-in Python keyword (not *insert*) that verifies a condition is `True`.
*   If `assert X == Y` is `True`, Python continues silently.
*   If `False`, Python raises an `AssertionError`, which `pytest` catches and reports as **FAILED** along with any optional message after the comma.

### Q: What does `with pytest.raises(SecurityPathError):` do?
**Answer:** It tests that our security guardrails **actually block bad inputs**. `pytest` runs the indented block and *expects* `SecurityPathError` to be raised. If the security error IS raised, the test **passes**; if the bad input slips through without raising that error, the test **fails**.

---

## 5. Storage, Databases & File Safety Engineering

### Q: Why keep ordinary files in `projects/` alongside a SQLite database in `second-brain-data/`?
**Answer:**
*   **Plain files (`projects/YYYY/project-name/*.md`)** are the single source of truth - human-readable, portable, and editable in VS Code or any text editor.
*   **SQLite (`second-brain-data/second_brain.db`)** stores fast structured metadata: the project registry (`id`, `slug`, `display_name`, `start_year`, `is_private`), saved conversations/messages, and single-use approval records.
*   **`PRAGMA journal_mode=WAL;` & `PRAGMA foreign_keys=ON;`:** WAL mode prevents database lock contention during concurrent reads/writes, while `foreign_keys=ON` prevents orphan records.

### Q: What is a `slug`?



---

## 6. Project Structure, Lifespan & Approval Boundaries

### Q: Why did we replace `@app.on_event("startup")` with `@asynccontextmanager async def lifespan(...)`?
**Answer:** FastAPI deprecated `@app.on_event("startup")` in favor of a **lifespan context manager** (`@asynccontextmanager`). Everything before `yield` runs once when Uvicorn starts up (initializing SQLite tables via `init_db()`), and anything after `yield` runs on shutdown. It works cleanly in both live Uvicorn servers and `pytest` `TestClient` tests with zero warnings.

### Q: What is the role of each starter file (`README.md`, `decisions.md`, `measurements.md`, `next-actions.md`)?
**Answer:**
*   **`README.md`:** Project overview, goals, background notes, or inventory lists.
*   **`decisions.md`:** Confirmed choices you have approved (kept separate from casual chat so the AI does not treat passing ideas as settled facts).
*   **`measurements.md`:** Exact dimensions, material specs, or financial figures for accurate calculations.
*   **`next-actions.md`:** Concrete next steps and to-do items for that project.

### Q: How do I reset my local username/password?
**Answer:** Delete `second-brain-data/auth.json` (`rm ~/second-brain-app/second-brain-data/auth.json`) and log out (or restart Uvicorn). On your next browser visit, `/api/auth/status` returns `{"configured": false}` and Streamlit shows the first-time setup screen again.

### Q: Why did the AI say it cannot directly write to `decisions.md` when asked in chat?
**Answer:** By security design, the AI model never gets direct filesystem write permissions. Instead, we build a **two-step proposal workflow**: the AI outputs a structured proposal (target file + exact content), FastAPI hashes it (`payload_sha256`) and stores it as `'pending'` in SQLite, and FastAPI writes the file atomically *only* after you inspect the preview in Streamlit and click **Approve**.


---

## 7. Hybrid Retrieval (FTS5 + Qdrant), RRF & AI Evals

### Q: What is Chunking and why do both search indexes share `chunk_text()`?
**Answer:** Long documents do not fit neatly into small prompt windows, and searching an entire file as one giant block blurs specific facts. **Chunking** splits text into overlapping ~500-character pieces (with an ~80-character overlap so sentences cut at a boundary are not lost). Because both `keyword_index.py` and `vector_index.py` call the exact same `chunk_text()` function, chunk `0` in SQLite FTS5 matches chunk `0` in Qdrant identically.

### Q: What does FTS5 stand for, and is it only in SQLite?
**Answer:** **FTS5 stands for Full-Text Search version 5.** It is SQLite's built-in search engine module (zero extra packages needed). While the name *FTS5* is specific to SQLite, other databases provide similar inverted-index engines under different names (such as `tsvector` in PostgreSQL or Elasticsearch/OpenSearch).

### Q: What is BM25?
**Answer:** **BM25 ("Best Matching 25")** is the standard mathematical ranking formula used by SQLite FTS5 to score keyword matches:
1.  **Rare words score higher than common words:** Matching `"14"` or `"softwood"` scores much higher than `"the"` or `"have"`.
2.  **Repeated matches help with diminishing returns:** Mentioning a term a few times boosts relevance without letting keyword stuffing cheat the score.
3.  **Concise notes beat giant documents:** Finding a keyword inside a short cut list ranks higher than finding it buried inside a huge document.

### Q: How does Vector Search (`nomic-embed-text` + Qdrant) work, and what are the 768 numbers?
**Answer:** Instead of matching exact words, an embedding model (`nomic-embed-text`) reads an entire sentence or chunk and converts its overall meaning into a list of **768 floating-point numbers** (a vector). Think of those 768 numbers as 768 invisible sliders measuring concepts like *"woodworking"*, *"personal finance"*, or *"physical dimensions"*.
*   **Why it helps:** If your file says *"Workplace Pension"* and you ask *"What is my retirement pot?"*, keyword search shares zero words, whereas vector search sees that both vectors sit close together in 768-dimensional space (measured by **cosine similarity**).
*   **Qdrant Local Mode:** Runs directly inside Python using `QdrantClient(path="second-brain-data/qdrant_storage")` - giving you full cosine similarity search and payload filtering on disk without needing a separate server daemon or web dashboard.

### Q: Is RRF a Python package, and how does Hybrid Retrieval work?
**Answer:** **RRF (Reciprocal Rank Fusion) is not a package** - it is a short mathematical formula we wrote in `backend/hybrid_search.py` to merge **SQLite FTS5** (keyword) and **Qdrant** (semantic) results. Because BM25 scores (e.g., `4.82`) and cosine similarity scores (e.g., `0.81`) use different scales, RRF ignores raw scores and awards points based only on finishing position (`1 / (60 + rank)`):
*   Any chunk found by **both** keyword and semantic search gets points from both lists and rises straight to #1.
*   Notes with exact numbers (`14mm`) or synonyms (`timber` vs `wood`) are both caught reliably.

### Q: What are AI Evals (`tests/evals/run_evals.py`) and why do we run them?
**Answer:** Traditional `pytest` unit tests verify Python plumbing (HTTP codes, SQLite rows, path checks), whereas **AI Evals** grade the language model's actual reasoning on repeatable synthetic tasks - checking missing-info restraint, cross-project math, source citations, prompt-injection resistance, target project selection, and generation speed (`tokens/sec`) on your Mac.

---

## 8. Brain Dump Feature & Automated Browser Testing

### Q: How does the Brain Dump feature store long unstructured notes?
**Answer:** When you save a brain dump with the sidebar's active project selected, FastAPI calls `backend/brain_dumps.py`, which writes a timestamped Markdown file under `projects/YYYY/project-slug/brain-dumps/YYYY-MM-DD-HHMMSS-title-slug.md` using atomic writes. The file starts with simple YAML-like front matter (`type: brain_dump`, `title`, `created_at`) followed by a `# Title` heading and the full note body. Duplicate names in the same second get a short random suffix so notes never overwrite each other.

### Q: Why didn't Brain Dump need a new SQLite table?
**Answer:** Markdown files are the source of truth. Because the existing indexing pipeline scans all supported files recursively inside each project, files in `brain-dumps/` are automatically chunked into SQLite FTS5 and Qdrant during chat/reindex. That means capture, editor editing, manual editing in VS Code, retrieval, citations, and backup all reuse the same file-based architecture with zero schema migration. `list_brain_dumps()` reads the folder from disk newest-first to render the Recent Brain Dumps cards and excerpts.

### Q: Why did we fix the public-search sanitizer fallback?
**Answer:** Earlier, if `generate_public_search_query()` failed (for example local Ollama was temporarily unavailable), `backend/main.py` fell back to `clean_search_query(cleaned)` - the raw user question. That raw text might contain private balances, names, or project details, which would violate the exact-query public approval boundary. Now a sanitizer failure queues **nothing** and tells the user they can manually queue a generic query in **Pending Approvals**. Two tests in `tests/test_research.py` assert that private text is never persisted as a research request and that a successful distillation queues only the sanitized query.

### Q: How can Playwright test Streamlit without disturbing my real notes, credentials, or services?
**Answer:** `tests/e2e/conftest.py` starts an isolated stack per test on dynamic `127.0.0.1` ports with temporary directories for `SB_AUTH_FILE`, `SB_DB_PATH`, `SB_PROJECTS_ROOT`, `SB_TRASH_ROOT`, and `SB_QDRANT_PATH`. A deterministic `fake_ollama.py` supplies `/api/chat` and `/api/embed` (including trigger strings for proposals, research, and errors), and `fake_backend.py` swaps only the DuckDuckGo search call for offline fixed results. The frontend supports `SB_API_BASE`, so no test touches the real ports `8000`/`8501`, the real `11434` Ollama models, or real `projects/` / `second-brain-data/`.

### Q: Why did browser tests need explicit tab re-opening after some buttons?
**Answer:** Streamlit reruns `frontend/app.py` from top to bottom after actions like approving a proposal. When the pending count changes in the tab label (`Pending Approvals (1)` → `(0)`), the tab widget re-renders and resets the visible tab to the first one. Tests therefore wait for the updated tab count, call `open_tab(...)`, and then assert the new panel state. This mirrors real browser behaviour rather than hiding it.

### Q: What is the difference between the deterministic E2E suite and `live_smoke.py`?
**Answer:** `tests/e2e/test_*.py` runs fast and offline on every `pytest` call, so it can safely assert exact responses and error paths. `tests/e2e/live_smoke.py` is intentionally not named `test_*`; run it manually to exercise the real `qwen3:8b`, `nomic-embed-text`, and one explicitly approved DuckDuckGo query on an isolated temporary stack. That gives a live privacy/retrieval check without making routine tests depend on model speed or internet access.

```bash
.venv/bin/python -m pytest tests --ignore=tests/e2e -q   # unit/API tests
.venv/bin/python -m pytest tests/e2e -q                  # offline Playwright E2E
.venv/bin/python tests/e2e/live_smoke.py                 # optional real-model + web smoke
```
