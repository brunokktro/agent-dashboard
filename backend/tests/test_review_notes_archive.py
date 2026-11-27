"""Review notes split into what still waits on someone and the history of closed items.

The review-notes column used to list every note ever written (98 on 31/10/2026, 96 of
them for items already in done/), so it read as a work queue when it was an audit
trail. Contract, from backlog item `dashboard-review-notes-recolher-fechadas`:

- a note's status comes from the item with the SAME STEM: backlog/ = open,
  backlog/done/ = closed, neither = orphan;
- `visible` = open + orphan + any note with an explicit pending decision;
  `archived` = closed without one;
- it is a read filter: no note is moved, rewritten or has its mtime changed.
"""
from __future__ import annotations

import pytest

ITEM = ("---\nautonomy: review\nagent: meta-agent\npriority: low\ncreated: 2026-10-31\n"
        "---\n\n# {t}\n")
NOTE = ("---\nbacklog_item: {f}\nagent: meta-agent\nstatus: pending-review\n{extra}"
        "---\n\n# Note {f}\n")


@pytest.fixture()
def notes(ecosystem):
    base = ecosystem.agents_dir / "backlog"
    rn = base / "review-notes"
    (base / "done").mkdir(parents=True)
    rn.mkdir()
    (rn / "applied").mkdir()
    (base / "still-open.md").write_text(ITEM.format(t="Still open"), encoding="utf-8")
    (base / "done" / "shipped.md").write_text(ITEM.format(t="Shipped"), encoding="utf-8")
    (base / "done" / "shipped-asking.md").write_text(ITEM.format(t="Shipped, asking"),
                                                     encoding="utf-8")
    (rn / "still-open.md").write_text(NOTE.format(f="still-open.md", extra=""), encoding="utf-8")
    (rn / "shipped.md").write_text(NOTE.format(f="shipped.md", extra=""), encoding="utf-8")
    (rn / "gone.md").write_text(NOTE.format(f="gone.md", extra=""), encoding="utf-8")
    (rn / "shipped-asking.md").write_text(
        NOTE.format(f="shipped-asking.md", extra="decision-pending: bruno\n"), encoding="utf-8")
    # history below the top level is not a review note of the column
    (rn / "applied" / "old-20260101T000000Z.md").write_text(NOTE.format(f="old.md", extra=""),
                                                            encoding="utf-8")
    return rn


def _by_file(items):
    return {i["file"]: i for i in items}


def test_notes_are_classified_by_stem_and_split(client, notes):
    rn = client.get("/api/backlog").json()["review_notes"]
    visible, archived = _by_file(rn["visible"]), _by_file(rn["archived"])

    assert set(visible) == {"still-open.md", "gone.md", "shipped-asking.md"}
    assert set(archived) == {"shipped.md"}
    assert visible["still-open.md"]["status"] == "open"
    assert visible["gone.md"]["status"] == "orphan"
    # a closed item whose note still asks something stays in sight, and keeps its status
    assert visible["shipped-asking.md"]["status"] == "closed"
    assert visible["shipped-asking.md"]["decision_pending"] is True
    assert archived["shipped.md"]["status"] == "closed"
    assert archived["shipped.md"]["decision_pending"] is False
    assert rn["counts"] == {"open": 1, "closed": 2, "orphan": 1, "decision_pending": 1,
                            "visible": 3, "archived": 1, "total": 4}


def test_negative_control_same_closed_note_without_marker_is_archived(client, notes):
    """The marker is what moves shipped-asking: drop it and the note is plain history.
    Without this pairing the split could be keyed on anything else and still pass."""
    (notes / "shipped-asking.md").write_text(NOTE.format(f="shipped-asking.md", extra=""),
                                             encoding="utf-8")
    rn = client.get("/api/backlog").json()["review_notes"]
    assert {i["file"] for i in rn["archived"]} == {"shipped.md", "shipped-asking.md"}
    assert rn["counts"]["decision_pending"] == 0


@pytest.mark.parametrize(("body", "pending"), [
    ("## Decisão pendente\n\nSobe a CI?\n", True),
    ("## Decisao pendente\n\nSobe a CI?\n", True),
    ("## Decisão pendente\n\nSobe a CI?\n\n### Decisão fechado em 31/10\n\nNão.\n", False),
    # a second open decision after a closed one is still open
    ("## Decisão pendente\n\nA?\n\n### fechado\n\n## Decisão pendente\n\nB?\n", True),
    # prose that merely mentions a decision is NOT a marker (17 false hits on 31/10)
    ("## Notes\n\nA decisão do dono foi manter.\n", False),
    # an optional suffix still marks it
    ("## Decisão pendente: sobe a CI?\n\nA?\n", True),
    ("## Decisão pendente (dono)\n\nA?\n", True),
    ("## Decisões pendentes\n\nA?\n", False),
    # a negated close does not close
    ("## Decisão pendente\n\nA?\n\n### Ainda não fechado\n", True),
    ("## Decisão pendente\n\nA?\n\n### Nao fechado\n", True),
    ("## Decisão pendente\n\nA?\n\n### Fechada em 01/11\n", False),
    # headings inside fenced code are examples, not markers
    ("## Notes\n\n```markdown\n## Decisão pendente\n```\n", False),
    ("## Decisão pendente\n\nA?\n\n~~~\n### fechado\n~~~\n", True),
    ("````\n```\n## Decisão pendente\n```\n````\n", False),
    # decomposed accents (NFD) are the same heading
    ("## Decisa\u0303o pendente\n\nA?\n", True),
])
def test_decision_heading_marker(client, notes, body, pending):
    (notes / "shipped.md").write_text(NOTE.format(f="shipped.md", extra="") + "\n" + body,
                                      encoding="utf-8")
    rn = client.get("/api/backlog").json()["review_notes"]
    files = {i["file"] for i in rn["visible"]}
    assert ("shipped.md" in files) is pending


@pytest.mark.parametrize(("value", "pending"), [
    ("bruno", True), ("Owner", True), ("no", False), ("false", False), ("", False),
])
def test_frontmatter_marker_value(client, notes, value, pending):
    (notes / "shipped.md").write_text(
        NOTE.format(f="shipped.md", extra=f"decision-pending: {value}\n"), encoding="utf-8")
    files = {i["file"] for i in client.get("/api/backlog").json()["review_notes"]["visible"]}
    assert ("shipped.md" in files) is pending


def test_running_and_failed_items_keep_their_note_open(client, notes):
    base = notes.parent
    (base / "still-open.md").write_text(
        ITEM.format(t="Still open").replace("autonomy: review", "autonomy: auto\nstate: failed"),
        encoding="utf-8")
    visible = _by_file(client.get("/api/backlog").json()["review_notes"]["visible"])
    assert visible["still-open.md"]["status"] == "open"


def test_reading_the_board_changes_no_note_on_disk(client, notes):
    """Acceptance 4: the UI is a filter. Same bytes, same mtime, same files."""
    files = sorted(p for p in notes.rglob("*.md"))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    for _ in range(2):
        client.get("/api/backlog")
        for f in ("shipped.md", "still-open.md"):
            assert client.get(f"/api/backlog/item?bucket=review_notes&file={f}").status_code == 200
    assert sorted(notes.rglob("*.md")) == files
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before


def test_item_reader_opens_notes_from_both_lists(client, notes):
    rn = client.get("/api/backlog").json()["review_notes"]
    for item in rn["visible"] + rn["archived"]:
        r = client.get(f"/api/backlog/item?bucket=review_notes&file={item['file']}")
        assert r.status_code == 200
        assert f"# Note {item['file']}" in r.json()["content"]


def test_no_review_notes_dir_returns_empty_split(client, ecosystem):
    (ecosystem.agents_dir / "backlog").mkdir()
    rn = client.get("/api/backlog").json()["review_notes"]
    assert rn["visible"] == [] and rn["archived"] == []
    assert rn["counts"]["total"] == 0
