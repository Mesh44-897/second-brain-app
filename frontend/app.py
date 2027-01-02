from datetime import datetime
import base64
import os
import re
from urllib.parse import quote

import httpx2
import streamlit as st

LOOPBACK_IP = ".".join(["127", "0", "0", "1"])
API_BASE = os.getenv("SB_API_BASE", f"http://{LOOPBACK_IP}:8000").rstrip("/")
# Full Apple Notes exports can take several minutes (MCP timeout is 900s by
# default plus embedding time), so Refresh Notes must not use the 60s default.
API_NOTES_REFRESH_TIMEOUT_SECONDS = 1200.0
# Apple Notes write approvals can also wait for AppleScript and the MCP timeout,
# so approve/reject actions must not use the 60s default API timeout.
API_NOTES_DECISION_TIMEOUT_SECONDS = 1200.0
# Local chat waits up to 300s for Ollama on the backend; leave headroom so a
# structured backend error is shown instead of a client-side timeout.
API_CHAT_TIMEOUT_SECONDS = 330.0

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

def api_post(
    path: str,
    payload: dict,
    timeout: float = 60.0,
) -> httpx2.Response:
    return httpx2.post(
        f"{API_BASE}{path}",
        json=payload,
        headers=auth_headers(),
        timeout=timeout,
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

LOCAL_IMAGE_MD_RE = re.compile(r"!\[((?:\\.|[^\]])*)\]\((attachments/[^)\s]+)\)")


def attachment_response(project_rel_path: str, filename: str) -> httpx2.Response | None:
    parts = str(project_rel_path).split("/", 1)
    if len(parts) != 2:
        return None
    year_str, slug_str = parts
    return api_get(
        f"/api/projects/{year_str}/{slug_str}/attachments/{quote(filename, safe='')}"
    )


def render_markdown_preview(
    text: str,
    year_str: str,
    slug_str: str,
    attachments_by_path: dict[str, dict],
) -> None:
    """Render Markdown while previewing saved local attachment images inline."""
    matches = list(LOCAL_IMAGE_MD_RE.finditer(text))
    if not matches:
        st.markdown(text)
        return

    last_end = 0
    for match in matches:
        before = text[last_end:match.start()]
        if before.strip():
            st.markdown(before)
        alt_text = re.sub(r"\\([\[\]\\])", r"\1", match.group(1))
        relative_path = match.group(2)
        attachment = attachments_by_path.get(relative_path)
        if attachment:
            image_resp = api_get(
                f"/api/projects/{year_str}/{slug_str}/attachments/"
                f"{quote(attachment['filename'], safe='')}"
            )
            if image_resp.status_code == 200:
                st.image(
                    image_resp.content,
                    caption=alt_text or attachment.get("caption") or attachment["filename"],
                    alt=alt_text or attachment.get("caption") or attachment["filename"],
                    width=520,
                )
            else:
                st.warning(
                    f"Could not load local image `{relative_path}`: "
                    f"{response_error_detail(image_resp, 'image load failed')}"
                )
        else:
            st.caption(f"Image not yet saved in this project: `{relative_path}`")
        last_end = match.end()

    rest = text[last_end:]
    if rest.strip():
        st.markdown(rest)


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

NOTES_HIDDEN_FOLDERS = {"recently deleted", "second brain trash"}


def notes_account_key(account: dict) -> str:
    return str(account.get("id") or account.get("name") or "")


def notes_folder_visible(folder: dict) -> bool:
    return str(folder.get("name") or "").strip().casefold() not in NOTES_HIDDEN_FOLDERS


def notes_folder_key(acct_key: str, folder_id: str) -> str:
    return f"folder:{acct_key}:{folder_id}"


def notes_account_tree_key(acct_key: str) -> str:
    return f"account:{acct_key}"


def notes_folder_chain_keys(
    acct_key: str,
    folder_id: str,
    folders: list[dict],
) -> set[str]:
    by_id = {
        str(folder.get("id") or folder.get("folder_id") or ""): folder
        for folder in folders
        if notes_folder_visible(folder)
        and notes_account_key(
            {"id": folder.get("account_id"), "name": folder.get("account")}
        )
        == acct_key
    }
    keys = {notes_account_tree_key(acct_key)}
    seen: set[str] = set()
    current = folder_id
    while current and current in by_id and current not in seen:
        seen.add(current)
        keys.add(notes_folder_key(acct_key, current))
        parent_id = str(by_id[current].get("parent_id") or "")
        current = parent_id if parent_id in by_id else ""
    return keys


def notes_all_expanded_keys(
    accounts: list[dict],
    folders: list[dict],
) -> list[str]:
    """Return every account and visible folder key so the full tree shows."""
    keys: set[str] = set()
    for account in accounts:
        acct_key = notes_account_key(account)
        if acct_key:
            keys.add(notes_account_tree_key(acct_key))
    for folder in folders:
        if not notes_folder_visible(folder):
            continue
        acct_key = str(folder.get("account_id") or folder.get("account") or "")
        folder_id = str(folder.get("id") or folder.get("folder_id") or "")
        if acct_key and folder_id:
            keys.add(notes_folder_key(acct_key, folder_id))
    return sorted(keys)


TAB_IDS = ("files", "dump", "chat", "approvals", "notes", "trash", "backups")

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
  let resetUntil = 0;
  // Reset again whenever the Streamlit rerun swaps in the new tab panel DOM;
  // otherwise the browser can clamp the old scroll offset to the new panel's
  // maximum scroll instead of starting at the top.
  new MutationObserver(() => {
    if (performance.now() < resetUntil) requestAnimationFrame(resetScroll);
  }).observe(document.body, {childList: true, subtree: true});
  document.addEventListener("pointerdown", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const tab = target.closest('[role="tab"]');
    if (
      !tab ||
      !tab.closest(".st-key-workspace_tabs") ||
      tab.getAttribute("aria-selected") === "true"
    ) {
      return;
    }
    resetUntil = performance.now() + 1500;
    requestAnimationFrame(resetScroll);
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
        "Apple Notes",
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
    ("last_note_sources", []),
    ("last_notes_warning", None),
    ("notes_notice", None),
    ("approvals_notice", None),
    ("last_research_output", None),
    ("active_tab", "files"),
    ("pending_tab", None),
    ("chat_notice", None),
    ("project_notice", None),
    ("attachment_notice", None),
    ("attachment_upload_nonce", 0),
    ("attachment_url_nonce", 0),
    ("chat_attach_nonce", 0),
    ("chat_pending_attachments", None),
    ("pending_editor_insert", None),
    ("notes_selected_account_id", ""),
    ("notes_selected_account_name", ""),
    ("notes_selected_folder_id", ""),
    ("notes_selected_note_id", ""),
    ("notes_tree_expanded", None),
    ("notes_attachment_view_cache", {}),
    ("notes_create_default_for", ""),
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
        st.session_state.last_note_sources = []
        st.session_state.last_notes_warning = None
        st.session_state.notes_notice = None
        st.session_state.approvals_notice = None
        st.session_state.last_research_output = None
        st.session_state.chat_notice = None
        st.session_state.project_notice = None
        st.session_state.attachment_notice = None
        st.session_state.chat_pending_attachments = None
        st.session_state.pending_editor_insert = None
        st.session_state.chat_attach_nonce = 0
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
        st.session_state.last_note_sources = []
        st.session_state.last_notes_warning = None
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
            st.session_state.last_note_sources = []
            st.session_state.last_notes_warning = None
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
note_proposals_resp = api_get("/api/notes/proposals")
pending_note_proposals = (
    note_proposals_resp.json().get("proposals", [])
    if note_proposals_resp.status_code == 200
    else []
)
total_pending = len(pending_files) + len(pending_research) + len(pending_note_proposals)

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
(
    tab_files,
    tab_dump,
    tab_chat,
    tab_approvals,
    tab_notes,
    tab_trash,
    tab_backups,
) = workspace_tabs

project_attachments: list[dict] = []
with tab_files:
    if not selected_project:
        st.info("Create or select a project in the sidebar to browse and edit files.")
    else:
        rel_proj = selected_project["relative_path"]
        year_str, slug_str = rel_proj.split("/", 1)
        st.subheader(f"{selected_project['display_name']} (`projects/{rel_proj}/`)")

        attachment_notice = st.session_state.pop("attachment_notice", None)
        if attachment_notice:
            st.success(attachment_notice)

        attachments_resp = api_get(f"/api/projects/{year_str}/{slug_str}/attachments")
        if attachments_resp.status_code == 200:
            project_attachments = attachments_resp.json().get("attachments", [])
        else:
            st.warning(
                response_error_detail(
                    attachments_resp, "Could not load project images."
                )
            )

        files_resp = api_get(f"/api/projects/{year_str}/{slug_str}/files")
        file_list = files_resp.json().get("files", []) if files_resp.status_code == 200 else []
        chosen_file = None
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
                editor_key = f"ed_{rel_proj}_{chosen_file}_{current_sha[:8]}"

                pending_insert = st.session_state.pop("pending_editor_insert", None)
                if (
                    pending_insert
                    and pending_insert.get("project") == rel_proj
                    and pending_insert.get("file") == chosen_file
                ):
                    existing_draft = st.session_state.get(editor_key)
                    if not isinstance(existing_draft, str):
                        existing_draft = file_data["content"]
                    addition = str(pending_insert.get("markdown") or "").strip()
                    if addition:
                        st.session_state[editor_key] = (
                            existing_draft.rstrip() + "\n\n" + addition + "\n"
                            if existing_draft.strip()
                            else addition + "\n"
                        )

                col_edit, col_preview = st.columns(2)
                with col_edit:
                    st.markdown("**Edit Source**")
                    edited_text = st.text_area(
                        "File content",
                        value=file_data["content"],
                        height=300,
                        key=editor_key,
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
                    attachments_by_path = {
                        item["relative_path"]: item for item in project_attachments
                    }
                    render_markdown_preview(
                        edited_text,
                        year_str,
                        slug_str,
                        attachments_by_path,
                    )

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
            else:
                st.error(
                    response_error_detail(read_resp, "Could not load the selected file.")
                )

        st.divider()
        st.markdown("### Project Images & Attachments")
        st.caption(
            "Saved inside this project's `attachments/` folder, so images travel "
            "with backups, project deletion, and trash. Formats: PNG, JPEG, WebP, "
            "GIF; maximum 10 MB per image."
        )

        upload_nonce = st.session_state.get("attachment_upload_nonce", 0)
        with st.expander("Upload Image from This Mac", expanded=False):
            with st.form(
                f"upload_attachment_form_{rel_proj}_{upload_nonce}",
                clear_on_submit=True,
            ):
                uploaded_file = st.file_uploader(
                    "Choose an image file",
                    type=["png", "jpg", "jpeg", "webp", "gif"],
                    key=f"upload_attachment_file_{rel_proj}_{upload_nonce}",
                )
                upload_caption = st.text_input(
                    "Upload caption (optional)",
                    key=f"upload_attachment_caption_{rel_proj}_{upload_nonce}",
                )
                upload_submitted = st.form_submit_button("Save Uploaded Image")
            if upload_submitted:
                if uploaded_file is None:
                    st.error("Choose an image file before saving.")
                else:
                    upload_resp = api_post(
                        f"/api/projects/{year_str}/{slug_str}/attachments",
                        {
                            "filename": uploaded_file.name,
                            "content_base64": base64.b64encode(
                                uploaded_file.getvalue()
                            ).decode("ascii"),
                            "caption": upload_caption,
                        },
                    )
                    if upload_resp.status_code == 200:
                        saved = upload_resp.json()["attachment"]
                        st.session_state.attachment_notice = (
                            f"Saved image `{saved['filename']}`."
                        )
                        st.session_state.attachment_upload_nonce = upload_nonce + 1
                        st.rerun()
                    else:
                        st.error(
                            response_error_detail(
                                upload_resp, "Could not save uploaded image."
                            )
                        )

        url_nonce = st.session_state.get("attachment_url_nonce", 0)
        with st.expander("Save Image from a Public URL", expanded=False):
            st.caption(
                "Saving from a URL contacts that external site once. Only public "
                "http/https image links are allowed; local/private network "
                "addresses and unsafe redirects are blocked."
            )
            with st.form(
                f"import_attachment_url_form_{rel_proj}_{url_nonce}",
                clear_on_submit=True,
            ):
                image_url = st.text_input(
                    "Public Image URL (http/https)",
                    placeholder="https://example.com/gate-design.jpg",
                    key=f"import_attachment_url_{rel_proj}_{url_nonce}",
                )
                url_caption = st.text_input(
                    "URL caption (optional)",
                    key=f"import_attachment_caption_{rel_proj}_{url_nonce}",
                )
                url_submitted = st.form_submit_button("Download & Save Image")
            if url_submitted:
                if not image_url.strip():
                    st.error("Enter a public image URL first.")
                else:
                    with st.spinner("Downloading image..."):
                        url_resp = api_post(
                            f"/api/projects/{year_str}/{slug_str}/attachments/import-url",
                            {"url": image_url.strip(), "caption": url_caption},
                        )
                    if url_resp.status_code == 200:
                        saved = url_resp.json()["attachment"]
                        st.session_state.attachment_notice = (
                            f"Saved image `{saved['filename']}` from URL."
                        )
                        st.session_state.attachment_url_nonce = url_nonce + 1
                        st.rerun()
                    else:
                        st.error(
                            response_error_detail(
                                url_resp, "Could not save image from URL."
                            )
                        )

        if not project_attachments:
            st.info("No saved images in this project yet.")
        else:
            for attachment in project_attachments:
                filename = attachment["filename"]
                full_path = f"{rel_proj}/attachments/{filename}"
                with st.container(border=True):
                    image_col, info_col = st.columns([1, 2])
                    with image_col:
                        image_resp = api_get(
                            f"/api/projects/{year_str}/{slug_str}/attachments/"
                            f"{quote(filename, safe='')}"
                        )
                        if image_resp.status_code == 200:
                            st.image(
                                image_resp.content,
                                caption=attachment.get("caption") or filename,
                                alt=attachment.get("caption") or filename,
                                width=320,
                            )
                        else:
                            st.warning(
                                response_error_detail(
                                    image_resp, "Could not load this image."
                                )
                            )
                    with info_col:
                        st.markdown(
                            f"**{attachment.get('caption') or filename}**"
                        )
                        st.caption(
                            f"`{attachment['relative_path']}` · "
                            f"{attachment.get('width', 0)}×{attachment.get('height', 0)} · "
                            f"{attachment.get('size_bytes', 0):,} bytes"
                        )
                        if attachment.get("source_url"):
                            st.caption(f"Source URL: {attachment['source_url']}")
                        st.code(attachment["markdown"], language="markdown")

                        action_cols = st.columns(2)
                        if chosen_file:
                            if action_cols[0].button(
                                f"Insert Markdown in Current Note ({filename})",
                                key=f"insert_attachment_{filename}",
                            ):
                                st.session_state.pending_editor_insert = {
                                    "project": rel_proj,
                                    "file": chosen_file,
                                    "markdown": attachment["markdown"],
                                }
                                st.rerun()
                        else:
                            action_cols[0].caption(
                                "Open a note above to insert this image."
                            )
                        if action_cols[1].button(
                            f"Ask in Chat About Image ({filename})",
                            key=f"ask_attachment_{filename}",
                        ):
                            st.session_state.chat_pending_attachments = [full_path]
                            select_workspace_tab("chat")
                            st.rerun()

                        with st.expander(f"Move {filename} to Recoverable Trash"):
                            st.warning(
                                f"Type `{filename}` and confirm to move this image "
                                "to recoverable trash."
                            )
                            with st.form(f"trash_attachment_form_{filename}"):
                                confirm_attachment = st.text_input(
                                    "Confirm image filename",
                                    key=f"confirm_trash_attachment_{filename}",
                                )
                                if st.form_submit_button("Move Attachment to Trash"):
                                    trash_resp = api_post(
                                        f"/api/projects/{year_str}/{slug_str}/attachments/"
                                        f"{quote(filename, safe='')}/trash",
                                        {"confirm_filename": confirm_attachment},
                                    )
                                    if trash_resp.status_code == 200:
                                        meta = trash_resp.json()["trashed"]
                                        st.session_state.recent_trash.append(meta)
                                        st.session_state.attachment_notice = (
                                            f"Moved image `{filename}` to recoverable "
                                            f"trash (ID: {meta['trash_id']})."
                                        )
                                        st.rerun()
                                    else:
                                        st.error(
                                            response_error_detail(
                                                trash_resp,
                                                "Could not move image to trash.",
                                            )
                                        )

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
    active_year = active_slug = None
    if active_rel:
        active_year, active_slug = active_rel.split("/", 1)
    st.caption(
        f"Hybrid RAG (FTS5 + Qdrant) | Active project: `{active_rel or 'None'}`"
    )
    st.caption(
        "Attach saved project images below to ask the local Ollama vision model "
        "about them. Results stay local."
    )
    scope_choice = st.radio(
        "Search scope",
        ["Projects", "Notes", "Both"],
        horizontal=True,
        key="chat_scope",
        help=(
            "Projects searches only your Markdown projects. Notes searches the "
            "local Apple Notes mirror. Both searches both. Phrases like "
            "'In my notes...' switch a Projects turn to Notes."
        ),
    )
    chat_scope_value = str(scope_choice).lower()
    chat_notice = st.session_state.pop("chat_notice", None)
    if chat_notice:
        st.success(chat_notice)
    notes_warning = st.session_state.pop("last_notes_warning", None)
    if notes_warning:
        st.warning(f"Apple Notes warning: {notes_warning}")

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
            "earlier conversation history for this turn. Attached images from "
            "excluded projects are rejected and not sent."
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
            message_attachments = msg.get("attachments") or []
            if message_attachments:
                thumb_cols = st.columns(min(3, len(message_attachments)))
                for idx, attachment in enumerate(message_attachments):
                    att_proj = str(attachment.get("project_rel_path") or "")
                    att_name = str(attachment.get("filename") or "")
                    with thumb_cols[idx % len(thumb_cols)]:
                        att_resp = (
                            attachment_response(att_proj, att_name)
                            if att_proj and att_name
                            else None
                        )
                        if att_resp is not None and att_resp.status_code == 200:
                            st.image(
                                att_resp.content,
                                caption=attachment.get("caption") or att_name,
                                alt=attachment.get("caption") or att_name,
                                width=220,
                            )
                        else:
                            st.caption(f"Image no longer available: `{att_name}`")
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
    if st.session_state.last_note_sources:
        with st.expander("Apple Notes sources retrieved for latest answer", expanded=True):
            for src in st.session_state.last_note_sources:
                modes = "+".join(src["matched_by"])
                attachment_note = " - has attachments" if src.get("has_attachments") else ""
                src_folder_path = src.get("folder_path") or f"/{src.get('folder', '')}"
                st.write(
                    f"- Apple Notes / {src['account']} · {src_folder_path} / "
                    f"{src['title']} (matched by **{modes}**, RRF `{src['rrf_score']}`"
                    f"{attachment_note})"
                )

    attachment_options = {
        item["filename"]: item for item in project_attachments
    }
    attach_widget_key = (
        f"chat_attach_{st.session_state.chat_attach_nonce}_{active_rel or 'none'}"
    )
    pending_attachments = st.session_state.pop("chat_pending_attachments", None)
    if pending_attachments is not None and active_rel:
        prefix = f"{active_rel}/attachments/"
        pending_names: list[str] = []
        for pending_path in pending_attachments or []:
            text_path = str(pending_path)
            if text_path.startswith(prefix):
                name = text_path[len(prefix):]
                if name in attachment_options:
                    pending_names.append(name)
        st.session_state[attach_widget_key] = pending_names

    selected_attachment_names: list[str] = []
    if attachment_options:
        attach_expanded = bool(st.session_state.get(attach_widget_key))
        with st.expander(
            "Attach saved project images to your next message",
            expanded=attach_expanded,
        ):
            selected_attachment_names = st.multiselect(
                "Choose image(s) to send with the next message",
                options=list(attachment_options.keys()),
                format_func=lambda name: (
                    f"{attachment_options[name].get('caption') or name} — {name}"
                ),
                key=attach_widget_key,
            )
            if selected_attachment_names:
                thumb_cols = st.columns(min(3, len(selected_attachment_names)))
                for idx, name in enumerate(selected_attachment_names):
                    attachment = attachment_options[name]
                    att_resp = api_get(
                        f"/api/projects/{active_year}/{active_slug}/attachments/"
                        f"{quote(name, safe='')}"
                    )
                    with thumb_cols[idx % len(thumb_cols)]:
                        if att_resp.status_code == 200:
                            st.image(
                                att_resp.content,
                                caption=attachment.get("caption") or name,
                                alt=attachment.get("caption") or name,
                                width=180,
                            )
                        else:
                            st.warning(
                                f"Could not load `{name}`: "
                                f"{response_error_detail(att_resp, 'image load failed')}"
                            )
                st.caption(
                    "These images will be sent to your local Ollama vision model "
                    "with the next message."
                )
            else:
                st.caption("Pick one or more saved images from this project.")
    else:
        st.caption(
            "Save an image in Files & Editor to attach it here for vision chat."
        )

    prompt = st.chat_input("Ask across your projects or request a public search...")
    if prompt:
        selected_attachments = [
            attachment_options[name]
            for name in selected_attachment_names
            if name in attachment_options
        ]
        attachment_paths = [
            f"{active_rel}/attachments/{attachment['filename']}"
            for attachment in selected_attachments
            if active_rel
        ]
        with st.chat_message("user"):
            st.write(prompt)
            if selected_attachments:
                st.caption(
                    "Attached images: "
                    + ", ".join(item["filename"] for item in selected_attachments)
                )
        try:
            res = api_post(
                "/chat",
                {
                    "message": prompt,
                    "conversation_id": st.session_state.active_conversation_id,
                    "project_rel_path": active_rel,
                    "excluded_project_ids": excluded_ids,
                    "attachment_paths": attachment_paths,
                    "scope": chat_scope_value,
                },
                timeout=API_CHAT_TIMEOUT_SECONDS,
            )
        except httpx2.ReadTimeout:
            st.error(
                "Local AI chat timed out waiting for the response. "
                "Apple Notes may still be refreshing in the background; "
                "try again in a moment."
            )
        except httpx2.RequestError:
            st.error(
                "Could not reach the local Second Brain backend. "
                "Check that the services are running, then try again."
            )
        else:
            if res.status_code == 200:
                data = res.json()
                st.session_state.active_conversation_id = data["conversation_id"]
                st.session_state.last_sources = data.get("sources", [])
                st.session_state.last_note_sources = data.get("note_sources", [])
                st.session_state.last_notes_warning = data.get("notes_warning")
                st.session_state.chat_attach_nonce += 1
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

    st.divider()
    st.subheader("Apple Notes Write Proposals")
    approvals_notice = st.session_state.pop("approvals_notice", None)
    if approvals_notice:
        st.success(approvals_notice)
    if not pending_note_proposals:
        st.caption("No pending Apple Notes write proposals.")
    for item in pending_note_proposals:
        action = item.get("action")
        action_label = {
            "create": "Create Apple Note",
            "update": "Edit Apple Note",
            "delete": "Move Apple Note to Trash",
        }.get(action, "Apple Notes Write")
        if action == "update" and item.get("mode") == "append":
            action_label = "Append to Apple Note"
        if action == "update" and item.get("mode") == "attachment_text":
            action_label = "Edit Apple Note Text (Attachments Fixed)"
        with st.container(border=True):
            st.markdown(f"**Action:** {action_label}")
            st.markdown(f"**Target:** `{item['target_display']}`")
            if action == "create":
                st.caption(f"Title: {item.get('title') or ''}")
                st.code(item.get("content", ""), language="text")
            if action == "update":
                st.caption(
                    f"Title: {item.get('title') or item.get('original_title') or ''}"
                )
                if item.get("mode") == "attachment_text":
                    attachment_labels = ", ".join(
                        str(att.get("label") or "[Attachment]")
                        for att in (item.get("attachments") or [])
                    )
                    st.caption(
                        "Attachment-safe edit: only text segments change. Existing "
                        "attachments stay in their original positions."
                    )
                    st.markdown(
                        f"**Attachments unchanged and fixed in position "
                        f"({int(item.get('attachment_count') or 0)}):** "
                        f"{attachment_labels or 'none'}"
                    )
                    st.markdown("**Text before:**")
                    st.code(item.get("text_before") or "", language="text")
                    st.markdown("**Text after:**")
                    st.code(item.get("final_content") or "", language="text")
                    st.caption(
                        "Approval re-checks the live note, refuses newer edits or "
                        "attachment changes, saves a verified local snapshot, writes "
                        "only the edited text, then verifies every attachment and text "
                        "segment. If verification fails, it attempts restore from the "
                        "snapshot and blocks replay."
                    )
                elif item.get("mode") == "append":
                    st.caption(
                        "Append mode: keeps the current note body and adds the "
                        "following text after it."
                    )
                    st.markdown("**Text to append:**")
                    st.code(item.get("added_content", ""), language="text")
                    st.markdown("**Final note body:**")
                    st.code(item.get("final_content", ""), language="text")
                    st.caption(
                        "Approval verifies the live note still matches the prepared "
                        "baseline and has no attachments before appending."
                    )
                else:
                    st.caption(
                        "Replace mode: replaces the full note body with the final "
                        "content below."
                    )
                    st.code(item.get("final_content", ""), language="text")
                    st.caption(
                        "Approval verifies the live note still matches the prepared "
                        "baseline and has no attachments before replacing its body."
                    )
            if action == "delete":
                st.warning(
                    "Delete approval moves the note to Apple's Recently Deleted "
                    "or Second Brain Trash. It never permanently deletes the note."
                )
                st.caption(
                    f"Destination: {item.get('destination_preview') or 'Recently Deleted'}"
                )
            col_a, col_r = st.columns(2)
            if col_a.button(
                "Approve Apple Notes Change",
                key=f"note_app_{item['id']}",
                type="primary",
            ):
                try:
                    with st.spinner(
                        "Applying Apple Notes change. This can take a minute..."
                    ):
                        dec = api_post(
                            f"/api/notes/proposals/{item['id']}/decide",
                            {"approve": True},
                            timeout=API_NOTES_DECISION_TIMEOUT_SECONDS,
                        )
                except httpx2.ReadTimeout:
                    st.error(
                        "Apple Notes approval is still running on the backend and "
                        "the client timed out waiting. Do not approve it again. "
                        "Wait a moment, then refresh the page, click Refresh Notes, "
                        "and check Pending Approvals before retrying."
                    )
                except httpx2.RequestError:
                    st.error(
                        "Could not reach the backend while applying the Apple Notes "
                        "change. Check that the backend is running, then click "
                        "Refresh Notes to verify whether it completed."
                    )
                else:
                    if dec.status_code == 200:
                        outcome = dec.json()
                        notice = (
                            f"Approved and executed Apple Notes change "
                            f"({outcome.get('action_type')})."
                        )
                        st.session_state.notes_notice = notice
                        st.session_state.approvals_notice = notice
                        st.rerun()
                    else:
                        st.error(
                            response_error_detail(dec, "Apple Notes approval failed.")
                        )
            if col_r.button("Reject", key=f"note_rej_{item['id']}"):
                try:
                    rej = api_post(
                        f"/api/notes/proposals/{item['id']}/decide",
                        {"approve": False},
                        timeout=API_NOTES_DECISION_TIMEOUT_SECONDS,
                    )
                except httpx2.RequestError:
                    st.error(
                        "Could not reach the backend while rejecting the Apple Notes "
                        "proposal."
                    )
                else:
                    if rej.status_code == 200:
                        st.session_state.approvals_notice = (
                            "Apple Notes proposal rejected."
                        )
                        st.rerun()
                    else:
                        st.error(
                            response_error_detail(rej, "Could not reject note proposal.")
                        )

with tab_notes:
    st.subheader("Apple Notes")
    notes_notice = st.session_state.pop("notes_notice", None)
    if notes_notice:
        st.success(notes_notice)

    status_resp = api_get("/api/notes/status")
    if status_resp.status_code != 200:
        st.error(
            response_error_detail(status_resp, "Could not load Apple Notes status.")
        )
        notes_status = {}
    else:
        notes_status = status_resp.json()

    if notes_status and not notes_status.get("enabled"):
        st.info(
            "Apple Notes integration is disabled in config.env "
            "(set NOTES_ENABLED=true to enable it)."
        )
    elif notes_status:
        counts = notes_status.get("counts", {})
        if notes_status.get("last_error"):
            st.error(f"Apple Notes connection error: {notes_status['last_error']}")
        elif notes_status.get("last_sync_at"):
            st.success("Apple Notes connection healthy. Notes.app remains the source of truth.")
        else:
            st.info("Apple Notes has not synced yet. Click Refresh Notes to index local notes.")

        metric_cols = st.columns(5)
        metric_cols[0].metric("Total Notes", counts.get("total_notes", 0))
        metric_cols[1].metric("Indexed", counts.get("indexed_notes", 0))
        metric_cols[2].metric("Locked (not indexed)", counts.get("locked_notes", 0))
        metric_cols[3].metric("Notes with Attachments", counts.get("attachment_notes", 0))
        metric_cols[4].metric("Accounts", counts.get("accounts", 0))
        last_sync = notes_status.get("last_sync_at") or "never"
        st.caption(
            f"Last sync: {last_sync} | Auto-sync every "
            f"{notes_status.get('sync_interval_minutes', 15)} minute(s) | "
            f"Folders: {counts.get('folders', 0)} | "
            f"Locked notes are skipped and never stored."
        )
        if notes_status.get("last_sync_at") and notes_status.get("stale"):
            st.caption(
                "Mirror is stale; it refreshes in the background during "
                "Notes-scoped chat or on Refresh Notes."
            )

        if st.button("Refresh Notes", key="refresh_notes", type="primary"):
            with st.spinner("Syncing Apple Notes into local mirror..."):
                refresh_resp = api_post(
                    "/api/notes/refresh",
                    {},
                    timeout=API_NOTES_REFRESH_TIMEOUT_SECONDS,
                )
            if refresh_resp.status_code == 200:
                refresh_data = refresh_resp.json()
                if refresh_data.get("status") == "disabled":
                    st.warning("Apple Notes integration is disabled.")
                else:
                    stats = refresh_data.get("stats", {})
                    refreshed_counts = refresh_data.get("counts", counts)
                    st.session_state.notes_notice = (
                        f"Refreshed Apple Notes: "
                        f"{refreshed_counts.get('indexed_notes', 0)} mirrored, "
                        f"{stats.get('indexed_notes', 0)} updated, "
                        f"{stats.get('removed_notes', 0)} removed, "
                        f"{stats.get('locked_count', 0)} locked skipped."
                    )
                    st.rerun()
            else:
                st.error(response_error_detail(refresh_resp, "Apple Notes refresh failed."))

        accounts = notes_status.get("accounts", [])
        folders = notes_status.get("folders", [])
        visible_folders = [folder for folder in folders if notes_folder_visible(folder)]

        accounts_by_key: dict[str, dict] = {}
        for acct in accounts:
            acct_key = notes_account_key(acct)
            if acct_key:
                accounts_by_key[acct_key] = acct
        folders_by_account: dict[str, list[dict]] = {}
        for folder in visible_folders:
            acct_key = str(folder.get("account_id") or folder.get("account") or "")
            if not acct_key:
                continue
            folders_by_account.setdefault(acct_key, []).append(folder)
            if acct_key not in accounts_by_key:
                accounts_by_key[acct_key] = {
                    "id": str(folder.get("account_id") or ""),
                    "name": str(folder.get("account") or ""),
                }

        folder_options = {
            f"{folder.get('account', '')} · {folder.get('path') or '/' + str(folder.get('name') or '')}": folder
            for folder in visible_folders
        }

        errors = notes_status.get("errors") or []
        if errors:
            with st.expander(f"Sync errors ({len(errors)})", expanded=False):
                for err in errors:
                    st.write(f"- {err.get('error', str(err))}")

        if not accounts_by_key:
            st.caption("Refresh Apple Notes to load accounts and folders.")
        else:
            account_keys = list(accounts_by_key.keys())
            selected_acct_key = str(
                st.session_state.get("notes_selected_account_id") or ""
            )
            if selected_acct_key not in accounts_by_key:
                selected_acct_key = account_keys[0]
                st.session_state.notes_selected_account_id = selected_acct_key
                st.session_state.notes_selected_account_name = str(
                    accounts_by_key[selected_acct_key].get("name") or ""
                )
                st.session_state.notes_selected_folder_id = ""
                st.session_state.notes_selected_note_id = ""

            selected_folder_id = str(
                st.session_state.get("notes_selected_folder_id") or ""
            )
            selected_folder = next(
                (
                    folder
                    for folder in folders_by_account.get(selected_acct_key, [])
                    if str(folder.get("id") or folder.get("folder_id") or "")
                    == selected_folder_id
                ),
                None,
            )
            if selected_folder_id and selected_folder is None:
                selected_folder_id = ""
                st.session_state.notes_selected_folder_id = ""

            if st.session_state.get("notes_tree_expanded") is None:
                st.session_state.notes_tree_expanded = notes_all_expanded_keys(
                    accounts, visible_folders
                )
            expanded = set(st.session_state.get("notes_tree_expanded") or [])

            children_by_parent: dict[str, dict[str, list[dict]]] = {}
            for acct_key, acct_folders in folders_by_account.items():
                ids = {
                    str(folder.get("id") or folder.get("folder_id") or "")
                    for folder in acct_folders
                }
                mapping: dict[str, list[dict]] = {}
                for folder in acct_folders:
                    fid = str(folder.get("id") or folder.get("folder_id") or "")
                    parent_id = str(folder.get("parent_id") or "")
                    parent_key = parent_id if parent_id in ids and parent_id != fid else ""
                    mapping.setdefault(parent_key, []).append(folder)
                children_by_parent[acct_key] = mapping

            tree_col, notes_col = st.columns([0.34, 0.66])
            with tree_col:
                st.markdown("#### Accounts and folders")
                for acct_key, acct in accounts_by_key.items():
                    acct_name = str(acct.get("name") or "")
                    acct_node_key = notes_account_tree_key(acct_key)
                    acct_is_selected = (
                        acct_key == selected_acct_key and not selected_folder_id
                    )
                    acct_total = sum(
                        int(folder.get("note_count") or 0)
                        for folder in folders_by_account.get(acct_key, [])
                    )
                    acct_row = st.columns([0.09, 0.91])
                    acct_children = children_by_parent.get(acct_key, {}).get("", [])
                    with acct_row[0]:
                        if acct_children:
                            if st.button(
                                "",
                                icon=(
                                    ":material/keyboard_arrow_down:"
                                    if acct_node_key in expanded
                                    else ":material/keyboard_arrow_right:"
                                ),
                                key=f"note_account_toggle_{acct_key}",
                                help="Expand or collapse account folders",
                            ):
                                new_expanded = set(expanded)
                                if acct_node_key in new_expanded:
                                    new_expanded.discard(acct_node_key)
                                else:
                                    new_expanded.add(acct_node_key)
                                st.session_state.notes_tree_expanded = sorted(
                                    new_expanded
                                )
                                st.rerun()
                        else:
                            st.caption("•")
                    with acct_row[1]:
                        acct_label = f"{acct_name} ({acct_total})"
                        if st.button(
                            acct_label,
                            key=f"note_account_select_{acct_key}",
                            type="primary" if acct_is_selected else "secondary",
                            use_container_width=True,
                        ):
                            st.session_state.notes_selected_account_id = acct_key
                            st.session_state.notes_selected_account_name = acct_name
                            st.session_state.notes_selected_folder_id = ""
                            st.session_state.notes_selected_note_id = ""
                            st.session_state.notes_tree_expanded = sorted(
                                expanded | {acct_node_key}
                            )
                            st.rerun()

                    def render_folder_rows(
                        parent_id: str,
                        depth: int,
                        *,
                        acct_key: str = acct_key,
                        expanded_now: set[str] = expanded,
                        selected_folder_now: str = selected_folder_id,
                    ) -> None:
                        for folder in children_by_parent.get(acct_key, {}).get(
                            parent_id, []
                        ):
                            fid = str(folder.get("id") or folder.get("folder_id") or "")
                            fkey = notes_folder_key(acct_key, fid)
                            label_name = str(folder.get("name") or "")
                            note_count = int(folder.get("note_count") or 0)
                            children = children_by_parent.get(acct_key, {}).get(
                                fid, []
                            )
                            spacer = min(0.06 * (depth + 1), 0.32)
                            row = st.columns(
                                [0.09, max(spacer, 0.001), max(0.9 - spacer, 0.2)]
                            )
                            with row[0]:
                                if children:
                                    if st.button(
                                        "",
                                        icon=(
                                            ":material/keyboard_arrow_down:"
                                            if fkey in expanded_now
                                            else ":material/keyboard_arrow_right:"
                                        ),
                                        key=f"note_folder_toggle_{acct_key}_{fid}",
                                        help="Expand or collapse folder",
                                    ):
                                        new_expanded = set(expanded_now)
                                        if fkey in new_expanded:
                                            new_expanded.discard(fkey)
                                        else:
                                            new_expanded.add(fkey)
                                        st.session_state.notes_tree_expanded = sorted(
                                            new_expanded
                                        )
                                        st.rerun()
                                else:
                                    st.caption("•")
                            with row[2]:
                                is_selected = (
                                    acct_key == selected_acct_key
                                    and fid == selected_folder_now
                                )
                                if st.button(
                                    f"{label_name} ({note_count})",
                                    key=f"note_folder_select_{acct_key}_{fid}",
                                    type="primary" if is_selected else "secondary",
                                    use_container_width=True,
                                ):
                                    st.session_state.notes_selected_account_id = acct_key
                                    st.session_state.notes_selected_account_name = str(
                                        folder.get("account") or acct_name
                                    )
                                    st.session_state.notes_selected_folder_id = fid
                                    st.session_state.notes_selected_note_id = ""
                                    st.session_state.notes_tree_expanded = sorted(
                                        set(expanded_now)
                                        | notes_folder_chain_keys(
                                            acct_key, fid, visible_folders
                                        )
                                    )
                                    st.rerun()
                            if fkey in expanded_now:
                                render_folder_rows(fid, depth + 1)

                    if acct_node_key in expanded:
                        render_folder_rows("", 0)
                    if acct_key != list(accounts_by_key.keys())[-1]:
                        st.caption("")

            with notes_col:
                selected_acct = accounts_by_key.get(selected_acct_key, {})
                acct_name = str(selected_acct.get("name") or "")
                if selected_folder is not None:
                    selected_folder_path = str(
                        selected_folder.get("path")
                        or f"/{selected_folder.get('name') or ''}"
                    )
                    st.markdown(f"#### {selected_folder_path}")
                    st.caption(
                        f"{acct_name} · "
                        f"{int(selected_folder.get('note_count') or 0)} note(s) "
                        "directly in this folder"
                    )
                else:
                    selected_folder_path = ""
                    st.markdown(f"#### {acct_name}")
                    st.caption("All notes in this account")

                folder_notes_resp = api_get(
                    "/api/notes/folder-notes",
                    params={
                        "account_id": str(selected_acct.get("id") or ""),
                        "account": acct_name,
                        "folder_id": selected_folder_id,
                        "limit": 300,
                    },
                )
                folder_notes: list[dict] = []
                total_in_view = 0
                if folder_notes_resp.status_code != 200:
                    st.error(
                        response_error_detail(
                            folder_notes_resp,
                            "Could not load Apple Notes for this folder.",
                        )
                    )
                else:
                    folder_data = folder_notes_resp.json()
                    folder_notes = folder_data.get("notes") or []
                    total_in_view = int(folder_data.get("total_count") or 0)
                    if not folder_notes:
                        st.caption(
                            "No indexed Apple Notes in this folder. Use Refresh Notes "
                            "after syncing."
                        )
                    else:
                        filter_query = st.text_input(
                            "Filter notes in this view",
                            key=(
                                f"notes_filter_{selected_acct_key}_"
                                f"{selected_folder_id or 'root'}"
                            ),
                            placeholder="Filter by note title or snippet",
                        ).strip().casefold()
                        if filter_query:
                            visible_notes = [
                                note
                                for note in folder_notes
                                if filter_query in str(note.get("title") or "").casefold()
                                or filter_query in str(note.get("excerpt") or "").casefold()
                            ]
                        else:
                            visible_notes = folder_notes
                        if total_in_view > len(folder_notes):
                            st.caption(
                                f"Showing the {len(folder_notes)} most recent of "
                                f"{total_in_view} notes. Filter or select a folder to narrow."
                            )
                        selected_note_now = str(
                            st.session_state.get("notes_selected_note_id") or ""
                        )
                        for note in visible_notes:
                            note_id = str(note.get("id") or "")
                            note_label = str(note.get("title") or "(untitled)")
                            att_count = int(note.get("attachment_count") or 0)
                            if note.get("has_attachments"):
                                note_label += f" · {att_count} attachment(s)"
                            note_folder_path = str(note.get("folder_path") or "")
                            if note_folder_path:
                                note_label += f" · {note_folder_path}"
                            modified = str(note.get("modified_at") or "")
                            if modified:
                                note_label += f" · {modified}"
                            if st.button(
                                note_label,
                                key=f"note_pick_{note_id}",
                                type=(
                                    "primary"
                                    if note_id == selected_note_now
                                    else "secondary"
                                ),
                                use_container_width=True,
                            ):
                                st.session_state.notes_selected_note_id = note_id
                                note_acct_key = str(
                                    note.get("account_id")
                                    or notes_account_key(
                                        {
                                            "id": note.get("account_id"),
                                            "name": note.get("account"),
                                        }
                                    )
                                )
                                note_folder_id = str(note.get("folder_id") or "")
                                st.session_state.notes_selected_account_id = (
                                    note_acct_key
                                )
                                st.session_state.notes_selected_account_name = str(
                                    note.get("account") or ""
                                )
                                st.session_state.notes_selected_folder_id = (
                                    note_folder_id
                                )
                                st.session_state.notes_tree_expanded = sorted(
                                    set(
                                        st.session_state.get("notes_tree_expanded")
                                        or []
                                    )
                                    | notes_folder_chain_keys(
                                        note_acct_key,
                                        note_folder_id,
                                        visible_folders,
                                    )
                                )
                                st.rerun()
                        if not visible_notes:
                            st.caption("No notes match the filter.")

                st.divider()
                st.markdown("### Amend an Apple Note (requires approval)")
                st.caption(
                    "Select a folder or account in the tree, pick a note, then "
                    "prepare an edit, append, or trash move. Changes only run after "
                    "approval in Pending Approvals."
                )
                picked_note_id = str(
                    st.session_state.get("notes_selected_note_id") or ""
                )
                if not picked_note_id:
                    st.caption("Pick an Apple Note above to view or amend it.")
                else:
                    detail_resp = api_get(
                        "/api/notes/detail", params={"note_id": picked_note_id}
                    )
                    if detail_resp.status_code != 200:
                        st.warning(
                            response_error_detail(
                                detail_resp,
                                "Could not load the selected Apple Note. Refresh Notes "
                                "and pick it again.",
                            )
                        )
                    else:
                        detail = detail_resp.json()["note"]
                        detail_folder_path = str(
                            detail.get("folder_path")
                            or f"/{detail.get('folder') or ''}"
                        )
                        st.markdown(
                            f"**{detail.get('title') or '(untitled)'}**"
                        )
                        st.caption(
                            f"{detail.get('account', '')} · {detail_folder_path} | "
                            f"modified {detail.get('modified_at') or 'unknown'}"
                        )
                        detail_revision = (
                            f"{picked_note_id}:{detail.get('modified_at') or ''}"
                        )
                        current_body = detail.get("body") or ""
                        attachment_edits_enabled = bool(
                            notes_status.get("attachment_edits_enabled")
                        )
                        if detail.get("has_attachments"):
                            attachment_count = int(
                                detail.get("attachment_count") or 0
                            )
                            if not attachment_edits_enabled:
                                st.warning(
                                    f"This note has {attachment_count} attachment(s). "
                                    "Attachment text editing is disabled until the "
                                    "live preservation test passes, so this note is "
                                    "read-only. You can still propose moving it to trash."
                                )
                                st.text_area(
                                    "Current note body (read-only)",
                                    value=current_body,
                                    height=180,
                                    disabled=True,
                                    key=f"note_readonly_{detail_revision}",
                                )
                            else:
                                cache_key = (
                                    f"{picked_note_id}:"
                                    f"{detail.get('modified_at') or ''}"
                                )
                                view_cache = st.session_state.get(
                                    "notes_attachment_view_cache"
                                )
                                if not isinstance(view_cache, dict):
                                    view_cache = {}
                                cached_view = view_cache.get(cache_key)
                                if cached_view is None:
                                    view_resp = api_get(
                                        "/api/notes/attachment-view",
                                        params={"note_id": picked_note_id},
                                    )
                                    if view_resp.status_code == 200:
                                        cached_view = {
                                            "ok": True,
                                            "view": view_resp.json()["view"],
                                        }
                                    else:
                                        cached_view = {
                                            "ok": False,
                                            "error": response_error_detail(
                                                view_resp,
                                                "Could not load attachment-safe editor.",
                                            ),
                                        }
                                    view_cache[cache_key] = cached_view
                                    if len(view_cache) > 20:
                                        view_cache = dict(
                                            list(view_cache.items())[-20:]
                                        )
                                    st.session_state.notes_attachment_view_cache = (
                                        view_cache
                                    )
                                if not cached_view.get("ok"):
                                    st.warning(
                                        "Attachment editing is unavailable for this "
                                        "note, so it remains read-only: "
                                        f"{cached_view.get('error') or 'unknown error'}"
                                    )
                                    st.text_area(
                                        "Current note body (read-only)",
                                        value=current_body,
                                        height=180,
                                        disabled=True,
                                        key=f"note_readonly_{detail_revision}",
                                    )
                                else:
                                    attachment_view_data = cached_view["view"]
                                    st.info(
                                        "Attachments are locked in place. Edit only "
                                        "the text segments; images and PDFs stay "
                                        "untouched."
                                    )
                                    attachments_view = (
                                        attachment_view_data.get("attachments") or []
                                    )
                                    if attachments_view:
                                        st.caption(
                                            "Locked attachments: "
                                            + ", ".join(
                                                str(att.get("label") or "[Attachment]")
                                                for att in attachments_view
                                            )
                                        )
                                    segment_values: list[dict] = []
                                    segments_view = (
                                        attachment_view_data.get("segments") or []
                                    )
                                    for seg_index, segment in enumerate(segments_view):
                                        seg_id = int(segment.get("id", seg_index))
                                        seg_value = st.text_area(
                                            f"Text segment {seg_index + 1}",
                                            value=str(segment.get("text") or ""),
                                            height=140,
                                            key=(
                                                f"note_att_seg_{picked_note_id}_"
                                                f"{detail_revision}_{seg_id}"
                                            ),
                                        )
                                        segment_values.append(
                                            {"id": seg_id, "text": seg_value}
                                        )
                                        if seg_index < len(attachments_view):
                                            attachment = attachments_view[seg_index]
                                            st.caption(
                                                "Locked position: "
                                                f"{attachment.get('label') or '[Attachment]'}"
                                            )
                                    if st.button(
                                        "Propose Attachment-Safe Edit",
                                        key=(
                                            f"note_attachment_update_"
                                            f"{picked_note_id}"
                                        ),
                                    ):
                                        prop_resp = api_post(
                                            f"/api/notes/{quote(picked_note_id, safe='')}/update-proposal",
                                            {
                                                "mode": "attachment_text",
                                                "segments": segment_values,
                                                "base_sha256": attachment_view_data.get(
                                                    "base_sha256"
                                                ),
                                            },
                                        )
                                        if prop_resp.status_code == 200:
                                            st.session_state.notes_notice = (
                                                "Prepared Apple Notes attachment-safe "
                                                "edit proposal. Review it in Pending "
                                                "Approvals."
                                            )
                                            st.rerun()
                                        else:
                                            st.error(
                                                response_error_detail(
                                                    prop_resp,
                                                    "Could not prepare attachment-safe "
                                                    "edit proposal.",
                                                )
                                            )
                                    st.caption(
                                        "Approval re-checks the live note, refuses "
                                        "newer edits or attachment changes, snapshots "
                                        "the original body, then verifies every "
                                        "attachment and text segment after writing."
                                    )
                        else:
                            mode_label = st.radio(
                                "Amendment type",
                                ["Edit current body (replace)", "Append to current body"],
                                horizontal=True,
                                key=f"note_amend_mode_{picked_note_id}",
                            )
                            amend_title = st.text_input(
                                "Amended note title",
                                value=detail.get("title") or "",
                                key=f"note_amend_title_{detail_revision}",
                            )
                            if mode_label == "Append to current body":
                                st.caption("Current note body (kept as-is):")
                                st.code(current_body or "(empty note body)", language=None)
                                amend_content = st.text_area(
                                    "Text to append",
                                    height=160,
                                    placeholder="Add more content to this note...",
                                    key=f"note_append_{detail_revision}",
                                )
                                st.caption(
                                    "Append mode: approval keeps the current body, adds "
                                    "this text after it, re-checks the live note, "
                                    "blocks notes with attachments, and refuses newer "
                                    "edits."
                                )
                                update_label = "Propose Append to Note"
                                update_mode = "append"
                            else:
                                st.caption(
                                    "The current note body is loaded below. Editing it "
                                    "will replace the full body after approval."
                                )
                                amend_content = st.text_area(
                                    "Edit current body",
                                    value=current_body,
                                    height=260,
                                    key=f"note_replace_{detail_revision}",
                                )
                                st.caption(
                                    "Replace mode: approval replaces the full note body, "
                                    "re-checks the live note, blocks notes with "
                                    "attachments, and refuses newer edits."
                                )
                                update_label = "Propose Note Edit"
                                update_mode = "replace"

                            if st.button(
                                update_label,
                                key=f"note_update_submit_{picked_note_id}_{update_mode}",
                            ):
                                prop_resp = api_post(
                                    f"/api/notes/{quote(picked_note_id, safe='')}/update-proposal",
                                    {
                                        "title": amend_title,
                                        "content": amend_content,
                                        "mode": update_mode,
                                    },
                                )
                                if prop_resp.status_code == 200:
                                    st.session_state.notes_notice = (
                                        "Prepared Apple Notes append proposal. Review it in "
                                        "Pending Approvals."
                                        if update_mode == "append"
                                        else "Prepared Apple Notes edit proposal. Review it "
                                        "in Pending Approvals."
                                    )
                                    st.rerun()
                                else:
                                    st.error(
                                        response_error_detail(
                                            prop_resp,
                                            "Could not prepare note append proposal."
                                            if update_mode == "append"
                                            else "Could not prepare note edit proposal.",
                                        )
                                    )

                        with st.expander("Move Selected Note to Trash", expanded=False):
                            st.caption(
                                "Approval moves this note to Recently Deleted or Second "
                                "Brain Trash. It never permanently deletes the note."
                            )
                            if st.button(
                                "Propose Note Delete",
                                key=f"note_delete_submit_{detail_revision}",
                            ):
                                prop_resp = api_post(
                                    f"/api/notes/{quote(picked_note_id, safe='')}/delete-proposal",
                                    {},
                                )
                                if prop_resp.status_code == 200:
                                    st.session_state.notes_notice = (
                                        "Prepared Apple Notes delete proposal. Review "
                                        "destination in Pending Approvals."
                                    )
                                    st.rerun()
                                else:
                                    st.error(
                                        response_error_detail(
                                            prop_resp,
                                            "Could not prepare note delete proposal.",
                                        )
                                    )

        st.divider()
        st.markdown("### Add a New Apple Note (requires approval)")
        with st.expander("Propose New Apple Note", expanded=False):
            if not folder_options:
                st.caption("Refresh Apple Notes to load account folders first.")
            else:
                default_folder_label = next(
                    (
                        label
                        for label, folder in folder_options.items()
                        if str(folder.get("id") or folder.get("folder_id") or "")
                        == str(st.session_state.get("notes_selected_folder_id") or "")
                        and notes_account_key(
                            {
                                "id": folder.get("account_id"),
                                "name": folder.get("account"),
                            }
                        )
                        == str(st.session_state.get("notes_selected_account_id") or "")
                    ),
                    "",
                )
                default_context = (
                    f"{st.session_state.get('notes_selected_account_id') or ''}|"
                    f"{st.session_state.get('notes_selected_folder_id') or ''}"
                )
                if (
                    default_folder_label
                    and st.session_state.get("notes_create_default_for")
                    != default_context
                ):
                    st.session_state.note_create_folder = default_folder_label
                    st.session_state.notes_create_default_for = default_context
                with st.form("note_create_proposal_form"):
                    create_folder_label = st.selectbox(
                        "Account / Folder",
                        list(folder_options.keys()),
                        key="note_create_folder",
                    )
                    create_title = st.text_input("New note title", key="note_create_title")
                    create_content = st.text_area(
                        "New note content",
                        height=160,
                        key="note_create_content",
                    )
                    create_submitted = st.form_submit_button("Propose New Note")
                if create_submitted:
                    picked_folder = folder_options[create_folder_label]
                    prop_resp = api_post(
                        "/api/notes/create-proposal",
                        {
                            "account": picked_folder.get("account", ""),
                            "folder": picked_folder.get("name", ""),
                            "folder_id": picked_folder.get("id", ""),
                            "title": create_title,
                            "content": create_content,
                        },
                    )
                    if prop_resp.status_code == 200:
                        st.session_state.notes_notice = (
                            "Prepared Apple Notes create proposal. Review it in "
                            "Pending Approvals."
                        )
                        st.rerun()
                    else:
                        st.error(
                            response_error_detail(
                                prop_resp, "Could not prepare note create proposal."
                            )
                        )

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
        "--target-root . --force`. Keep a verified backup before restoring."
    )
