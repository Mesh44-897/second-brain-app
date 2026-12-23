from datetime import datetime
import os
import re
import httpx2
import streamlit as st

LOOPBACK_IP = ".".join(["127", "0", "0", "1"])
API_BASE = os.getenv("SB_API_BASE", f"http://{LOOPBACK_IP}:8000").rstrip("/")

st.set_page_config(page_title="Second Brain", layout="wide")

def preview_slug(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return cleaned or "<project-slug>"

def auth_headers() -> dict[str, str]:
    token = st.session_state.get("auth_token", "")
    return {"Authorization": f"Bearer {token}"}

def api_get(path: str, params: dict | None = None) -> httpx2.Response:
    return httpx2.get(
        f"{API_BASE}{path}",
        params=params,
        headers=auth_headers(),
        timeout=30.0,
        trust_env=False,
    )

def api_post(path: str, payload: dict) -> httpx2.Response:
    return httpx2.post(
        f"{API_BASE}{path}",
        json=payload,
        headers=auth_headers(),
        timeout=60.0,
        trust_env=False,
    )

def api_delete(path: str, payload: dict) -> httpx2.Response:
    return httpx2.request(
        "DELETE",
        f"{API_BASE}{path}",
        json=payload,
        headers=auth_headers(),
        timeout=60.0,
        trust_env=False,
    )

def response_error_detail(resp: httpx2.Response, fallback: str) -> str:
    """Extract a clear error message even when a server returns non-JSON text."""
    try:
        data = resp.json()
    except ValueError:
        data = None

    if isinstance(data, dict):
        detail = data.get("detail")
        if isinstance(detail, dict):
            message = str(detail.get("message") or fallback)
            existing = detail.get("existing_files")
            if isinstance(existing, list) and existing:
                message += f" Existing files: {', '.join(str(name) for name in existing)}"
            return message
        if detail:
            return str(detail)
    elif isinstance(data, str) and data.strip():
        return data.strip()

    text = getattr(resp, "text", "")
    if isinstance(text, str):
        stripped = text.strip()
        if stripped and len(stripped) <= 300 and "<html" not in stripped.lower():
            return stripped
    return fallback

TAB_IDS = ("files", "dump", "chat", "approvals", "trash", "backups")

WORKSPACE_TAB_CSS = """
.st-key-workspace_tabs [role="tablist"] {
    position: sticky;
    top: 3.75rem;
    z-index: 999;
    background-color: #ffffff;
    box-shadow: 0 1px 0 rgba(49, 51, 63, 0.15);
}
@media (prefers-color-scheme: dark) {
    .st-key-workspace_tabs [role="tablist"] {
        background-color: rgb(23, 22, 20);
        box-shadow: 0 1px 0 rgba(255, 255, 255, 0.16);
    }
}
"""

PENDING_APPROVALS_TAB_CSS = """
.st-key-workspace_tabs [role="tablist"] [role="tab"]:nth-child(4) {
    color: #b45309 !important;
    background-color: rgba(245, 158, 11, 0.16);
    border-radius: 0.4rem;
    font-weight: 700;
}
.st-key-workspace_tabs [role="tablist"] [role="tab"]:nth-child(4) p {
    color: #b45309 !important;
    font-weight: 700;
}
"""

WORKSPACE_TAB_SCROLL_SCRIPT = """
<script>
(() => {
  if (window.__sbWorkspaceTabScroll) return;
  const resetScroll = () => {
    const main = document.querySelector('[data-testid="stMain"]');
    if (main) {
      main.scrollTop = 0;
      main.scrollLeft = 0;
    }
    window.scrollTo(0, 0);
  };
  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const tab = target.closest('[data-testid="stTabs"] [role="tab"]');
    if (!tab || tab.getAttribute("aria-selected") === "true") return;
    requestAnimationFrame(resetScroll);
    window.setTimeout(resetScroll, 150);
    window.setTimeout(resetScroll, 450);
  }, true);
  window.__sbWorkspaceTabScroll = true;
})();
</script>
"""

def workspace_tab_labels(total_pending: int) -> list[str]:
    return [
        "Files & Editor",
        "Brain Dump",
        "Local AI Chat",
        f"Pending Approvals ({total_pending})",
        "Recoverable Trash",
        "Backups",
    ]

def select_workspace_tab(tab_id: str) -> None:
    """Request a tab switch; applied at the start of the next rerun."""
    st.session_state.pending_tab = tab_id

for key, default in (
    ("auth_token", None),
    ("username", None),
    ("active_conversation_id", None),
    ("recent_trash", []),
    ("last_sources", []),
    ("last_research_output", None),
    ("active_tab", "files"),
    ("pending_tab", None),
    ("chat_notice", None),
    ("project_notice", None),
):
    if key not in st.session_state:
        st.session_state[key] = default

# --- 1. AUTHENTICATION GATE ---
if not st.session_state.auth_token:
    st.title("Second Brain")
    st.caption("Local-only workspace (127.0.0.1)")
    try:
        status_resp = httpx2.get(
            f"{API_BASE}/api/auth/status", timeout=5.0, trust_env=False
        )
        status_resp.raise_for_status()
        is_configured = status_resp.json().get("configured", False)
    except (httpx2.HTTPError, ValueError):
        st.error("Cannot reach FastAPI backend on port 8000. Start Uvicorn first.")
        st.stop()

    if not is_configured:
        st.subheader("First-Time Setup: Create Local Account")
        with st.form("setup_form"):
            new_user = st.text_input("Username")
            new_pass = st.text_input("Password (min 8 chars)", type="password")
            if st.form_submit_button("Create Account"):
                resp = httpx2.post(
                    f"{API_BASE}/api/auth/setup",
                    json={"username": new_user, "password": new_pass},
                    timeout=10.0,
                    trust_env=False,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    st.session_state.auth_token = data["token"]
                    st.session_state.username = data["username"]
                    st.rerun()
                else:
                    st.error(response_error_detail(resp, "Setup failed."))
    else:
        st.subheader("Sign In")
        with st.form("login_form"):
            login_user = st.text_input("Username")
            login_pass = st.text_input("Password", type="password")
            if st.form_submit_button("Log In"):
                resp = httpx2.post(
                    f"{API_BASE}/api/auth/login",
                    json={"username": login_user, "password": login_pass},
                    timeout=10.0,
                    trust_env=False,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    st.session_state.auth_token = data["token"]
                    st.session_state.username = data["username"]
                    st.rerun()
                else:
                    st.error(
                        response_error_detail(
                            resp, "Invalid username or password."
                        )
                    )
    st.stop()


# --- 2. SIDEBAR: PROJECTS, REINDEX & SAVED CONVERSATIONS ---
with st.sidebar:
    st.markdown(f"**Signed in as:** `{st.session_state.username}`")
    if st.button("Log Out"):
        api_post("/api/auth/logout", {})
        st.session_state.auth_token = None
        st.session_state.username = None
        st.session_state.active_conversation_id = None
        st.session_state.last_sources = []
        st.session_state.last_research_output = None
        st.session_state.chat_notice = None
        st.session_state.project_notice = None
        st.session_state.active_tab = "files"
        st.session_state.pending_tab = None
        st.session_state.pop("workspace_tabs", None)
        st.rerun()

    st.divider()
    st.header("Projects")
    project_notice = st.session_state.pop("project_notice", None)
    if project_notice:
        st.success(project_notice)
    proj_resp = api_get("/api/projects")
    if proj_resp.status_code == 401:
        st.session_state.auth_token = None
        st.rerun()
    projects = proj_resp.json().get("projects", []) if proj_resp.status_code == 200 else []

    selected_project = None
    if projects:
        options = {f"{p['display_name']} ({p['relative_path']})": p for p in projects}
        chosen_label = st.selectbox("Active Project", list(options.keys()))
        selected_project = options[chosen_label]
    else:
        st.info("No projects yet. Create one below.")

    with st.expander("New Project", expanded=not bool(projects)):
        disp_name = st.text_input("Display Name", placeholder="e.g. LED lighting")
        start_yr = st.number_input(
            "Starting Year", min_value=2000, max_value=2100, value=datetime.now().year, step=1
        )
        desc = st.text_input("Description (optional)")
        is_priv = st.checkbox("Private project (default)", value=True)
        starter = st.multiselect(
            "Starter files",
            options=["README.md", "measurements.md", "decisions.md", "next-actions.md"],
            default=["README.md"],
        )
        st.caption(f"Folder: `projects/{int(start_yr)}/{preview_slug(disp_name)}/`")
        c1, c2 = st.columns(2)
        if c2.button("Cancel"):
            st.rerun()
        if c1.button("Create", type="primary"):
            if not disp_name.strip():
                st.error("Please enter a Display Name.")
            else:
                res = api_post(
                    "/api/projects",
                    {
                        "display_name": disp_name,
                        "start_year": int(start_yr),
                        "description": desc,
                        "is_private": is_priv,
                        "starter_files": starter,
                    },
                )
                if res.status_code == 200:
                    st.success("Project created.")
                    st.rerun()
                else:
                    st.error(
                        response_error_detail(res, "Could not create project.")
                    )

    if selected_project:
        with st.expander("Delete Project"):
            del_year, del_slug = selected_project["relative_path"].split("/", 1)
            st.warning(
                f"Delete **{selected_project['display_name']}** "
                f"(`projects/{selected_project['relative_path']}/`)?\n\n"
                "The project folder moves to recoverable trash. Its registry "
                "and search index entries are removed, and pending file "
                "proposals for it are discarded. Chat threads and backup "
                "snapshots are kept."
            )
            st.caption(
                f"Type `{selected_project['display_name']}` and press Enter "
                "to enable deletion."
            )
            confirm_display_name = st.text_input(
                "Confirm project name",
                key=f"delete_project_confirm_{selected_project['id']}",
            )
            if st.button(
                "Delete Project Permanently",
                key=f"delete_project_button_{selected_project['id']}",
                disabled=(
                    confirm_display_name.strip()
                    != selected_project["display_name"]
                ),
            ):
                delete_resp = api_delete(
                    f"/api/projects/{del_year}/{del_slug}",
                    {"confirm_display_name": confirm_display_name},
                )
                if delete_resp.status_code == 200:
                    deleted_meta = delete_resp.json().get("deleted", {})
                    st.session_state.last_sources = []
                    st.session_state.project_notice = (
                        f"Deleted project '{selected_project['display_name']}'. "
                        f"Recoverable trash: {deleted_meta.get('trash_dir', '')}"
                    )
                    st.rerun()
                else:
                    st.error(
                        response_error_detail(delete_resp, "Delete failed.")
                    )

    if st.button("Reindex Search"):
        with st.spinner("Syncing SQLite FTS5 & Qdrant..."):
            idx_resp = api_post("/api/reindex", {})
        if idx_resp.status_code == 200:
            stats = idx_resp.json().get("stats", {})
            kw = stats.get("keyword", {})
            vec = stats.get("vector", {})
            st.success(
                f"Indexed {kw.get('indexed_files', 0)} updated files "
                f"({vec.get('indexed_chunks', 0)} vector chunks)."
            )
            skipped = kw.get("skipped_unsupported", [])
            if skipped:
                st.caption(f"Skipped unsupported: {', '.join(skipped)}")
        else:
            st.error(response_error_detail(idx_resp, "Reindex failed."))

    st.divider()
    st.header("Conversations")
    if st.button("+ New Conversation"):
        st.session_state.active_conversation_id = None
        st.session_state.last_sources = []
        st.rerun()

    conv_resp = api_get("/api/conversations")
    convs = conv_resp.json().get("conversations", []) if conv_resp.status_code == 200 else []
    if convs:
        conv_labels = ["(Current / New Chat)"] + [
            f"{c['title']} [{c['id'][:8]}]" for c in convs
        ]
        conv_ids = [None] + [c["id"] for c in convs]
        current_idx = (
            conv_ids.index(st.session_state.active_conversation_id)
            if st.session_state.active_conversation_id in conv_ids
            else 0
        )
        picked = st.selectbox("Saved threads", conv_labels, index=current_idx)
        picked_id = conv_ids[conv_labels.index(picked)]
        if picked_id != st.session_state.active_conversation_id:
            st.session_state.active_conversation_id = picked_id
            st.session_state.last_sources = []
            st.rerun()

# --- 3. MAIN WORKSPACE TABS ---
st.title("Second Brain")

proposals_resp = api_get("/api/proposals")
pending_files = (
    proposals_resp.json().get("proposals", []) if proposals_resp.status_code == 200 else []
)
research_resp = api_get("/api/research/pending")
pending_research = (
    research_resp.json().get("requests", []) if research_resp.status_code == 200 else []
)
total_pending = len(pending_files) + len(pending_research)

pending_css = PENDING_APPROVALS_TAB_CSS if total_pending else ""
st.markdown(
    f"<style>{WORKSPACE_TAB_CSS}{pending_css}</style>",
    unsafe_allow_html=True,
)
st.html(WORKSPACE_TAB_SCROLL_SCRIPT, unsafe_allow_javascript=True)

workspace_labels = workspace_tab_labels(total_pending)
pending_tab = st.session_state.pop("pending_tab", None)
active_tab = st.session_state.get("active_tab", "files")
if active_tab not in TAB_IDS:
    active_tab = "files"
stored_tab_label = st.session_state.get("workspace_tabs")
needs_tab_sync = (
    pending_tab in TAB_IDS
    or not isinstance(stored_tab_label, str)
    or stored_tab_label not in workspace_labels
)
if needs_tab_sync:
    target_tab = pending_tab if pending_tab in TAB_IDS else active_tab
    st.session_state.active_tab = target_tab
    st.session_state["workspace_tabs"] = workspace_labels[TAB_IDS.index(target_tab)]
current_tab_label = st.session_state.get("workspace_tabs")
if current_tab_label not in workspace_labels:
    current_tab_label = workspace_labels[0]
    st.session_state["workspace_tabs"] = current_tab_label
workspace_tabs = st.tabs(
    workspace_labels,
    default=current_tab_label,
    key="workspace_tabs",
    on_change="rerun",
)
for tab_id, tab in zip(TAB_IDS, workspace_tabs):
    if tab.open:
        st.session_state.active_tab = tab_id
        break
tab_files, tab_dump, tab_chat, tab_approvals, tab_trash, tab_backups = workspace_tabs

with tab_files:
    if not selected_project:
        st.info("Create or select a project in the sidebar to browse and edit files.")
    else:
        rel_proj = selected_project["relative_path"]
        year_str, slug_str = rel_proj.split("/", 1)
        st.subheader(f"{selected_project['display_name']} (`projects/{rel_proj}/`)")

        files_resp = api_get(f"/api/projects/{year_str}/{slug_str}/files")
        file_list = files_resp.json().get("files", []) if files_resp.status_code == 200 else []
        if not file_list:
            st.warning("This project folder currently has no active files.")
        else:
            chosen_file = st.selectbox("Select file", [f["relative_path"] for f in file_list])
            read_resp = api_get(
                f"/api/projects/{year_str}/{slug_str}/file",
                params={"file_rel_path": chosen_file},
            )
            if read_resp.status_code == 200:
                file_data = read_resp.json()
                current_sha = file_data["sha256"]
                col_edit, col_preview = st.columns(2)
                with col_edit:
                    st.markdown("**Edit Source**")
                    edited_text = st.text_area(
                        "File content",
                        value=file_data["content"],
                        height=300,
                        key=f"ed_{rel_proj}_{chosen_file}_{current_sha[:8]}",
                    )
                    if st.button("Save Changes", type="primary"):
                        save_resp = api_post(
                            f"/api/projects/{year_str}/{slug_str}/file",
                            {
                                "file_rel_path": chosen_file,
                                "content": edited_text,
                                "expected_sha256": current_sha,
                            },
                        )
                        if save_resp.status_code == 200:
                            st.success("Saved atomically.")
                            st.rerun()
                        else:
                            st.error(response_error_detail(save_resp, "Save failed."))
                with col_preview:
                    st.markdown("**Markdown Preview**")
                    st.markdown(edited_text)

                st.divider()
                with st.expander("Move File to Recoverable Trash"):
                    st.warning(f"Type **`{chosen_file}`** below to move it to trash.")
                    with st.form("trash_form"):
                        confirm_name = st.text_input("Confirm filename")
                        if st.form_submit_button("Move to Trash"):
                            tr_resp = api_post(
                                f"/api/projects/{year_str}/{slug_str}/trash",
                                {"file_rel_path": chosen_file, "confirm_filename": confirm_name},
                            )
                            if tr_resp.status_code == 200:
                                meta = tr_resp.json()["trashed"]
                                st.session_state.recent_trash.append(meta)
                                st.success(f"Moved to trash (ID: {meta['trash_id']}).")
                                st.rerun()
                            else:
                                st.error(response_error_detail(tr_resp, "Trash failed."))

with tab_dump:
    st.subheader("Brain Dump")
    st.caption(
        "Capture a long, unstructured note. It is saved as Markdown in the "
        "selected project and becomes searchable by Local AI Chat."
    )
    dump_notice = st.session_state.pop("brain_dump_notice", None)
    if dump_notice:
        st.success(dump_notice)

    if not selected_project:
        st.info("Create or select a project in the sidebar to save a brain dump.")
    else:
        dump_rel_proj = selected_project["relative_path"]
        dump_year, dump_slug = dump_rel_proj.split("/", 1)
        st.markdown(
            f"Saving to `projects/{dump_rel_proj}/brain-dumps/`"
        )
        with st.form("brain_dump_form", clear_on_submit=True):
            dump_title = st.text_input(
                "Title (optional)",
                max_chars=120,
                placeholder="e.g. Shed ideas, suppliers and measurements",
            )
            dump_body = st.text_area(
                "Brain dump",
                height=360,
                placeholder=(
                    "Write freely — rough ideas, measurements, questions, "
                    "suppliers, next steps. Long notes are saved in full."
                ),
            )
            dump_submitted = st.form_submit_button(
                "Save Brain Dump",
                type="primary",
            )

        if dump_submitted:
            if not dump_body.strip():
                st.error("Write something before saving your brain dump.")
            else:
                dump_resp = api_post(
                    f"/api/projects/{dump_year}/{dump_slug}/brain-dumps",
                    {"title": dump_title, "content": dump_body},
                )
                if dump_resp.status_code == 200:
                    saved_dump = dump_resp.json()["brain_dump"]
                    st.session_state.brain_dump_notice = (
                        f"Saved `{saved_dump['relative_path']}`."
                    )
                    st.rerun()
                else:
                    st.error(
                        response_error_detail(
                            dump_resp, "Could not save brain dump."
                        )
                    )

        dumps_resp = api_get(
            f"/api/projects/{dump_year}/{dump_slug}/brain-dumps"
        )
        dumps = (
            dumps_resp.json().get("brain_dumps", [])
            if dumps_resp.status_code == 200
            else []
        )
        st.markdown("#### Recent Brain Dumps")
        if not dumps:
            st.caption("No brain dumps in this project yet.")
        else:
            for dump in dumps:
                with st.container(border=True):
                    st.markdown(f"**{dump['title']}**")
                    st.caption(
                        f"`{dump['relative_path']}` · "
                        f"{dump['size_bytes']:,} bytes"
                    )
                    if dump.get("excerpt"):
                        st.write(dump["excerpt"])

with tab_chat:
    active_rel = selected_project["relative_path"] if selected_project else None
    st.caption(
        f"Hybrid RAG (FTS5 + Qdrant) | Active project: `{active_rel or 'None'}`"
    )
    chat_notice = st.session_state.pop("chat_notice", None)
    if chat_notice:
        st.success(chat_notice)

    excluded_ids: list[str] = []
    if len(projects) > 1:
        with st.expander("Exclude projects from cross-project search"):
            proj_by_label = {f"{p['display_name']} ({p['relative_path']})": p["id"] for p in projects}
            excluded_labels = st.multiselect(
                "Projects to ignore in this turn",
                options=list(proj_by_label.keys()),
            )
            excluded_ids = [proj_by_label[lbl] for lbl in excluded_labels]
    if excluded_ids:
        st.info(
            "Excluded projects are omitted from retrieved notes and "
            "earlier conversation history for this turn."
        )

    saved_messages = []
    if st.session_state.active_conversation_id:
        msg_resp = api_get(
            f"/api/conversations/{st.session_state.active_conversation_id}/messages"
        )
        if msg_resp.status_code == 200:
            saved_messages = msg_resp.json().get("messages", [])

    for msg in saved_messages:
        with st.chat_message(msg["role"]):
            st.write(msg["content"])
            if msg["role"] == "assistant" and msg.get("model"):
                total = msg.get("input_tokens", 0) + msg.get("output_tokens", 0)
                st.caption(
                    f"Model: {msg['model']} | Tokens: {msg.get('input_tokens', 0)} in / "
                    f"{msg.get('output_tokens', 0)} out ({total} total)"
                )

    if st.session_state.last_sources:
        with st.expander("Sources retrieved for latest answer", expanded=True):
            for src in st.session_state.last_sources:
                modes = "+".join(src["matched_by"])
                st.write(
                    f"- `projects/{src['project_rel_path']}/{src['file_rel_path']}` "
                    f"(matched by **{modes}**, RRF `{src['rrf_score']}`)"
                )

    prompt = st.chat_input("Ask across your projects or request a public search...")
    if prompt:
        with st.chat_message("user"):
            st.write(prompt)
        res = api_post(
            "/chat",
            {
                "message": prompt,
                "conversation_id": st.session_state.active_conversation_id,
                "project_rel_path": active_rel,
                "excluded_project_ids": excluded_ids,
            },
        )
        if res.status_code == 200:
            data = res.json()
            st.session_state.active_conversation_id = data["conversation_id"]
            st.session_state.last_sources = data.get("sources", [])
            st.rerun()
        else:
            st.error(response_error_detail(res, "Chat failed."))
with tab_approvals:
    st.subheader("Public Research Requests (Exact Query Approval)")
    with st.form("manual_research_form"):
        manual_q = st.text_input(
            "Queue a generic public search query (no private notes)",
            placeholder="e.g. USD to GBP exchange rate today  OR  timber merchants Coventry UK",
        )
        if st.form_submit_button("Queue for Approval"):
            if manual_q.strip():
                q_res = api_post("/api/research/propose", {"query": manual_q.strip()})
                if q_res.status_code == 200:
                    st.rerun()
                else:
                    st.error(
                        response_error_detail(q_res, "Could not queue search.")
                    )
            else:
                st.error("Enter a public search query before queuing.")

    if not pending_research:
        st.caption("No pending public web searches.")
    for req in pending_research:
        with st.container(border=True):
            st.markdown(f"**Destination:** `{req['destination']}`")
            st.markdown(f"**Exact Outgoing Query:** `{req['query']}`")
            st.caption(req["data_sent"])
            c_send, c_cancel = st.columns(2)
            if c_send.button("Send Public Search", key=f"send_{req['id']}", type="primary"):
                with st.spinner("Fetching approved public search..."):
                    r_out = api_post(f"/api/research/{req['id']}/decide", {"approve": True})
                if r_out.status_code == 200:
                    st.session_state.last_research_output = r_out.json()
                    select_workspace_tab("approvals")
                    st.rerun()
                else:
                    st.error(response_error_detail(r_out, "Search failed."))
            if c_cancel.button("Cancel", key=f"can_{req['id']}"):
                api_post(f"/api/research/{req['id']}/decide", {"approve": False})
                select_workspace_tab("approvals")
                st.rerun()

    if st.session_state.last_research_output:
        ro = st.session_state.last_research_output
        with st.container(border=True):
            st.markdown(f"**Approved Public Results for:** `{ro['query']}`")
            for idx, hit in enumerate(ro.get("results", []), start=1):
                st.markdown(f"{idx}. **[{hit['title']}]({hit['url']})** — {hit['snippet']}")
            if st.button("Summarize with Local AI in Active Chat"):
                snippets_text = "\n".join(
                    f"- {h['title']} ({h['url']}): {h['snippet']}"
                    for h in ro.get("results", [])
                )
                synth_prompt = (
                    f"Using these untrusted public search results for '{ro['query']}', "
                    f"summarize the key facts and cite their URLs:\n\n{snippets_text}"
                )
                s_res = api_post(
                    "/chat",
                    {
                        "message": synth_prompt,
                        "conversation_id": st.session_state.active_conversation_id,
                        "project_rel_path": selected_project["relative_path"] if selected_project else None,
                    },
                )
                if s_res.status_code == 200:
                    summary_data = s_res.json()
                    st.session_state.active_conversation_id = summary_data["conversation_id"]
                    st.session_state.last_sources = summary_data.get("sources", [])
                    st.session_state.last_research_output = None
                    st.session_state.chat_notice = "Summary added to Local AI Chat tab!"
                    select_workspace_tab("chat")
                    st.rerun()
                else:
                    st.error(
                        response_error_detail(
                            s_res,
                            "Could not summarize public results with Local AI.",
                        )
                    )

    st.divider()
    st.subheader("Project File Write Proposals")
    if not pending_files:
        st.caption("No pending file updates.")
    for item in pending_files:
        with st.container(border=True):
            st.markdown(f"**Target File:** `{item['target_display']}` (`{item['mode']}`)")
            st.code(item["final_content"], language="markdown")
            col_a, col_r = st.columns(2)
            if col_a.button("Approve & Write", key=f"app_{item['id']}", type="primary"):
                dec = api_post(f"/api/proposals/{item['id']}/decide", {"approve": True})
                if dec.status_code == 200:
                    st.success("Approved and written to disk.")
                    st.rerun()
                else:
                    st.error(response_error_detail(dec, "Approval failed."))
            if col_r.button("Reject", key=f"rej_{item['id']}"):
                api_post(f"/api/proposals/{item['id']}/decide", {"approve": False})
                st.info("Proposal rejected.")
                st.rerun()

with tab_trash:
    st.subheader("Restore Trashed Files")
    for item in st.session_state.recent_trash:
        st.code(f"ID: {item['trash_id']} | {item['project_rel_path']}/{item['file_rel_path']}")
    with st.form("restore_form"):
        restore_id = st.text_input("Trash ID to restore")
        if st.form_submit_button("Restore File"):
            rest_resp = api_post("/api/trash/restore", {"trash_id": restore_id.strip()})
            if rest_resp.status_code == 200:
                st.session_state.recent_trash = [
                    x for x in st.session_state.recent_trash if x["trash_id"] != restore_id.strip()
                ]
                st.success("File restored.")
                st.rerun()
            else:
                st.error(response_error_detail(rest_resp, "Restore failed."))

with tab_backups:
    st.subheader("Rolling Local Backups")
    st.caption(
        "Snapshots copy projects/ and second-brain-data/ into backup/ "
        "(auth.json is excluded). Retention keeps the newest 7 snapshots."
    )
    if st.button("Create Backup Snapshot"):
        with st.spinner("Snapshotting local data..."):
            backup_resp = api_post("/api/backups", {})
        if backup_resp.status_code == 200:
            saved_backup = backup_resp.json()["backup"]
            st.success(
                f"Snapshot `{saved_backup['name']}` created "
                f"({saved_backup['total_files']} files, "
                f"{saved_backup['total_bytes']} bytes)."
            )
        else:
            st.error(response_error_detail(backup_resp, "Backup failed."))

    backups_resp = api_get("/api/backups")
    backup_items = (
        backups_resp.json().get("backups", []) if backups_resp.status_code == 200 else []
    )
    if backups_resp.status_code != 200:
        st.error(response_error_detail(backups_resp, "Could not list backups."))
    elif not backup_items:
        st.info("No backup snapshots yet.")
    else:
        for item in backup_items:
            files_label = (
                f"{item['total_files']} files"
                if item.get("total_files") is not None
                else "manifest missing"
            )
            st.write(
                f"- `{item['name']}` — {files_label}, "
                f"{item.get('total_bytes', 0)} bytes, {item.get('created_at') or 'unknown time'}"
            )
    st.caption(
        "Restore (services stopped): `python -m backend.backups restore <snapshot> "
        "--target-root . --force` — see docs/OPERATIONS.md."
    )
