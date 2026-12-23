from pathlib import Path
import pytest

from backend.approvals import (
    create_file_proposal,
    decide_proposal,
    extract_proposal_from_reply,
    list_pending_proposals,
)
from backend.chat_store import (
    add_message,
    create_conversation,
    get_conversation_messages,
    list_conversations,
)
from backend.projects import create_project

def test_persistent_conversations_and_messages(tmp_path: Path) -> None:
    db_path = tmp_path / "chat.db"

    conv = create_conversation(title="LED Lighting Plan", db_path=db_path)
    assert len(list_conversations(db_path=db_path)) == 1

    add_message(conv["id"], "user", "Use 24V warm white strips.", db_path=db_path)
    add_message(
        conv["id"],
        "assistant",
        "Noted — 24V warm white LED strips.",
        model="test-model",
        input_tokens=40,
        output_tokens=12,
        db_path=db_path,
    )

    msgs = get_conversation_messages(conv["id"], db_path=db_path)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["output_tokens"] == 12

def test_proposal_extraction_and_single_use_approval_lifecycle(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "approvals.db"

    create_project(
        display_name="LED lighting",
        start_year=2026,
        starter_files=["README.md", "decisions.md"],
        projects_root=projects_root,
        db_path=db_path,
    )

    raw_ai_reply = (
        "I have prepared an update for decisions.md. Please review and approve.\n"
        '<<<PROPOSAL {"project_rel_path": "2026/led-lighting", '
        '"file_rel_path": "decisions.md", '
        '"content": "- Decision: Use 24V warm white LED strips.", '
        '"mode": "append"} PROPOSAL>>>'
    )

    clean_text, parsed = extract_proposal_from_reply(raw_ai_reply)
    assert "<<<PROPOSAL" not in clean_text
    assert parsed is not None
    assert parsed["file_rel_path"] == "decisions.md"

    proposal = create_file_proposal(
        project_rel_path=parsed["project_rel_path"],
        file_rel_path=parsed["file_rel_path"],
        content=parsed["content"],
        mode=parsed["mode"],
        projects_root=projects_root,
        db_path=db_path,
    )

    # Before approval, decisions.md on disk must NOT contain the proposed text
    decisions_path = projects_root / "2026" / "led-lighting" / "decisions.md"
    assert "24V warm white" not in decisions_path.read_text(encoding="utf-8")
    assert len(list_pending_proposals(db_path=db_path)) == 1

    # Approve -> writes atomically to disk and marks 'executed'
    outcome = decide_proposal(
        proposal["id"],
        approve=True,
        projects_root=projects_root,
        db_path=db_path,
    )
    assert outcome["status"] == "executed"
    assert "24V warm white" in decisions_path.read_text(encoding="utf-8")
    assert len(list_pending_proposals(db_path=db_path)) == 0

    # Replaying the same approval ID must be blocked
    with pytest.raises(RuntimeError):
        decide_proposal(
            proposal["id"],
            approve=True,
            projects_root=projects_root,
            db_path=db_path,
        )


def test_file_proposal_modes_new_file_and_validation(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "approvals.db"
    create_project(
        display_name="Garden Studio",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )

    # Append mode appends to the existing file only when approved.
    readme = projects_root / "2026" / "garden-studio" / "README.md"
    original_readme = readme.read_text(encoding="utf-8")
    append_proposal = create_file_proposal(
        project_rel_path="2026/garden-studio",
        file_rel_path="README.md",
        content="- Appended line.",
        mode="append",
        projects_root=projects_root,
        db_path=db_path,
    )
    assert "Appended line." in append_proposal["final_content"]
    assert original_readme in append_proposal["final_content"]
    assert readme.read_text(encoding="utf-8") == original_readme

    decide_proposal(
        append_proposal["id"],
        approve=True,
        projects_root=projects_root,
        db_path=db_path,
    )
    assert readme.read_text(encoding="utf-8").endswith("- Appended line.\n")

    # Replace mode replaces the whole file after approval.
    replace_proposal = create_file_proposal(
        project_rel_path="2026/garden-studio",
        file_rel_path="README.md",
        content="# Replaced README\n",
        mode="replace",
        projects_root=projects_root,
        db_path=db_path,
    )
    decide_proposal(
        replace_proposal["id"],
        approve=True,
        projects_root=projects_root,
        db_path=db_path,
    )
    assert readme.read_text(encoding="utf-8") == "# Replaced README\n"

    # Multiple pending proposals on different files are independent.
    new_file_proposal = create_file_proposal(
        project_rel_path="2026/garden-studio",
        file_rel_path="ideas.md",
        content="Brand new idea.",
        mode="append",
        projects_root=projects_root,
        db_path=db_path,
    )
    other_file_proposal = create_file_proposal(
        project_rel_path="2026/garden-studio",
        file_rel_path="next-actions.md",
        content="- Follow up.",
        mode="append",
        projects_root=projects_root,
        db_path=db_path,
    )
    assert len(list_pending_proposals(db_path=db_path)) == 2
    decide_proposal(
        new_file_proposal["id"],
        approve=True,
        projects_root=projects_root,
        db_path=db_path,
    )
    decide_proposal(
        other_file_proposal["id"],
        approve=True,
        projects_root=projects_root,
        db_path=db_path,
    )
    assert (projects_root / "2026" / "garden-studio" / "ideas.md").read_text(
        encoding="utf-8"
    ) == "Brand new idea.\n"
    assert (projects_root / "2026" / "garden-studio" / "next-actions.md").read_text(
        encoding="utf-8"
    ) == "- Follow up.\n"

    # Rejecting is single-use too and never writes anything.
    rejected = create_file_proposal(
        project_rel_path="2026/garden-studio",
        file_rel_path="README.md",
        content="Do not write this.",
        mode="append",
        projects_root=projects_root,
        db_path=db_path,
    )
    outcome = decide_proposal(
        rejected["id"],
        approve=False,
        projects_root=projects_root,
        db_path=db_path,
    )
    assert outcome["status"] == "rejected"
    assert "Do not write this." not in readme.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError):
        decide_proposal(
            rejected["id"],
            approve=True,
            projects_root=projects_root,
            db_path=db_path,
        )

    # Unsupported extensions, traversal and invalid modes are rejected up front.
    with pytest.raises(ValueError):
        create_file_proposal(
            project_rel_path="2026/garden-studio",
            file_rel_path="image.png",
            content="nope",
            projects_root=projects_root,
            db_path=db_path,
        )
    with pytest.raises(ValueError):
        create_file_proposal(
            project_rel_path="2026/garden-studio",
            file_rel_path="../../outside.md",
            content="nope",
            projects_root=projects_root,
            db_path=db_path,
        )
    with pytest.raises(ValueError):
        create_file_proposal(
            project_rel_path="2026/garden-studio",
            file_rel_path="README.md",
            content="nope",
            mode="overwrite",
            projects_root=projects_root,
            db_path=db_path,
        )


def test_approval_refuses_to_overwrite_external_changes(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "approvals.db"
    create_project(
        display_name="Garden Studio",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    readme = projects_root / "2026" / "garden-studio" / "README.md"

    proposal = create_file_proposal(
        project_rel_path="2026/garden-studio",
        file_rel_path="README.md",
        content="- Proposed note.",
        mode="append",
        projects_root=projects_root,
        db_path=db_path,
    )

    external = "# Garden Studio\n\nEdited by another process after proposal.\n"
    readme.write_text(external, encoding="utf-8")

    with pytest.raises(RuntimeError, match="changed on disk"):
        decide_proposal(
            proposal["id"],
            approve=True,
            projects_root=projects_root,
            db_path=db_path,
        )
    assert readme.read_text(encoding="utf-8") == external
    # The request stays pending rather than being marked executed.
    assert len(list_pending_proposals(db_path=db_path)) == 1

    # A proposal for a new file must not overwrite a file created after it.
    new_file_proposal = create_file_proposal(
        project_rel_path="2026/garden-studio",
        file_rel_path="ideas.md",
        content="Proposed new file.",
        projects_root=projects_root,
        db_path=db_path,
    )
    ideas = projects_root / "2026" / "garden-studio" / "ideas.md"
    ideas.write_text("Created externally.\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="created after"):
        decide_proposal(
            new_file_proposal["id"],
            approve=True,
            projects_root=projects_root,
            db_path=db_path,
        )
    assert ideas.read_text(encoding="utf-8") == "Created externally.\n"
