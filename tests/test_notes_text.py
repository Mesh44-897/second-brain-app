from __future__ import annotations

from backend.notes_text import excerpt, html_to_text, note_body_text


def test_html_to_text_preserves_headings_lists_checklists_and_tables() -> None:
    html_body = (
        "<style>.hidden {display:none}</style>"
        "<script>evil()</script>"
        "<h1>Garden Studio</h1>"
        "<p>South wall needs&nbsp;insulation &amp; cladding.</p>"
        "<h2>Materials</h2>"
        "<ul>"
        "<li>Sheep wool</li>"
        '<li class="checked">Order sheathing</li>'
        "<li><input type=\"checkbox\" checked>Buy screws</li>"
        "<li><input type=\"checkbox\">Paint trim</li>"
        "</ul>"
        "<table><tr><th>Item</th><th>Qty</th></tr>"
        "<tr><td>2x4</td><td>12</td></tr></table>"
        '<img src="data:image/png;base64,AAAA" alt="photo">'
        "<p>Final note</p>"
    )

    text = html_to_text(html_body)

    assert "# Garden Studio" in text
    assert "## Materials" in text
    assert "- Sheep wool" in text
    assert "[x] Order sheathing" in text
    assert "[x] Buy screws" in text
    assert "[ ] Paint trim" in text
    assert "Item | Qty |" in text
    assert "2x4 | 12 |" in text
    assert "South wall needs insulation & cladding." in text
    assert "Final note" in text
    assert "hidden" not in text
    assert "evil" not in text
    assert "base64" not in text
    assert "AAAA" not in text


def test_html_to_text_handles_paragraph_breaks_br_and_empty_input() -> None:
    assert html_to_text("") == ""
    assert html_to_text("   ") == ""
    text = html_to_text("<div>Line one<br>Line two</div><div>Line three</div>")
    assert text.splitlines() == ["Line one", "Line two", "Line three"]
    assert html_to_text("<p>Unicode \u2611 done \u2610 todo \u2705 finished</p>") == (
        "Unicode [x] done [ ] todo [x] finished"
    )


def test_excerpt_collapses_whitespace_and_truncates() -> None:
    assert excerpt("  hello\n\nworld  ") == "hello world"
    long = "word " * 80
    result = excerpt(long, max_chars=40)
    assert len(result) <= 40
    assert result.endswith("...")


def test_note_body_text_strips_only_matching_leading_title() -> None:
    assert (
        note_body_text("Garden Plans", "# Garden Plans\nUse wool.\n[x] Order")
        == "Use wool.\n[x] Order"
    )
    assert note_body_text("Garden Plans", "Garden Plans\nUse wool.") == "Use wool."
    assert (
        note_body_text("Garden Plans", "## Materials\nUse wool.")
        == "## Materials\nUse wool."
    )
    assert (
        note_body_text("Other Title", "# Garden Plans\nUse wool.")
        == "# Garden Plans\nUse wool."
    )


def test_html_to_text_normalizes_apple_notes_nested_table_cells() -> None:
    html_body = (
        '<p>Before</p>'
        '<table><tbody>'
        '<tr>'
        '<td><div><b>Company</b></div></td>'
        '<td><div>Reference</div></td>'
        '<td><div>Notes</div></td>'
        '<td><br></td>'
        '</tr>'
        '<tr>'
        '<td><div>(Aegon)</div><div>40095877</div></td>'
        '<td><div><font>Line one</font><br></div><div>Line two</div></td>'
        '<td><br></td>'
        '<td><div>Checked</div></td>'
        '</tr>'
        '</tbody></table>'
        '<p>After</p>'
    )

    text = html_to_text(html_body)

    assert text.splitlines() == [
        "Before",
        "Company | Reference | Notes | |",
        "(Aegon) 40095877 | Line one Line two | | Checked |",
        "After",
    ]
    assert "\n |" not in text


def test_html_to_text_keeps_each_apple_notes_table_row_on_one_line() -> None:
    html_body = (
        "<div>Intro</div>"
        "<table>"
        "<tr><th>Step</th><th>Status</th></tr>"
        "<tr><td><div>Cut timber<br>to length</div></td>"
        "<td><div>Checked</div></td></tr>"
        "<tr><td></td><td></td></tr>"
        "</table>"
        "<div>Outro</div>"
    )

    text = html_to_text(html_body)

    assert text.splitlines() == [
        "Intro",
        "Step | Status |",
        "Cut timber to length | Checked |",
        "Outro",
    ]
    assert "to length |" in text
