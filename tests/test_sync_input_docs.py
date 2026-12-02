"""The input-declaration table is generated; its section heading is not.

``tools/sync_input_docs.py`` rewrites only the block between its two markers in
``docs/cflow-v2.md``. It used to put the section heading at the top of that
block, and the document already carried the same heading by hand above the
markers — so the title appeared twice (claunch-az237.34.1). The generator now
writes the table alone, the hand-written heading is the one copy, and
``--check`` reports a document that states the heading more than once.

These tests build documents under ``tmp_path``. The only contact with the real
document is reading it and the read-only ``--check`` call.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "sync_input_docs.py"
DOC = ROOT / "docs" / "cflow-v2.md"

DEFS = "cflow: 2\nname: one\ninputs:\n  a: {type: int, default: 3}\n"


@pytest.fixture(scope="module")
def sync():
    spec = importlib.util.spec_from_file_location("sync_input_docs", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _defs(tmp_path: Path) -> Path:
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "one-v2.yaml").write_text(DEFS, encoding="utf-8")
    return defs


def _doc(tmp_path: Path, sync, headings: int) -> Path:
    """A document with ``headings`` copies of the section title and an empty
    marked block, so the block is stale until the generator rewrites it."""
    head = (sync.HEADING + "\n\n") * headings
    doc = tmp_path / "doc.md"
    doc.write_text("intro\n\n" + head + sync.BEGIN + "\n\n" + sync.END + "\n\nfooter\n",
                   encoding="utf-8")
    return doc


def test_the_generated_block_carries_no_heading(sync, tmp_path):
    block = sync.render(_defs(tmp_path))
    assert sync.HEADING not in block
    assert block.split("\n")[0] == sync.BEGIN
    assert "| 정의 | 입력 |" in block


def test_regeneration_keeps_the_single_hand_written_heading(sync, tmp_path):
    defs = _defs(tmp_path)
    doc = _doc(tmp_path, sync, headings=1)
    assert sync.main(["--doc", str(doc), "--defs", str(defs)]) == 0
    text = doc.read_text(encoding="utf-8")
    assert sync.heading_lines(text) == 1
    # the generator ran and left both non-block sections alone
    assert text.startswith("intro\n\n" + sync.HEADING + "\n\n")
    assert text.endswith("\n\nfooter\n")


def test_check_rejects_a_document_that_states_the_heading_twice(sync, tmp_path):
    defs = _defs(tmp_path)
    doc = _doc(tmp_path, sync, headings=1)
    assert sync.main(["--doc", str(doc), "--defs", str(defs)]) == 0
    assert sync.main(["--check", "--doc", str(doc), "--defs", str(defs)]) == 0
    # a second copy is exactly what the old generator produced
    text = doc.read_text(encoding="utf-8")
    doc.write_text(text.replace("intro\n\n", "intro\n\n" + sync.HEADING + "\n\n"),
                   encoding="utf-8")
    assert sync.heading_lines(doc.read_text(encoding="utf-8")) == 2
    assert sync.main(["--check", "--doc", str(doc), "--defs", str(defs)]) == 1


def test_write_mode_reports_a_duplicated_heading_and_writes_nothing(sync, tmp_path):
    defs = _defs(tmp_path)
    doc = _doc(tmp_path, sync, headings=2)
    before = doc.read_text(encoding="utf-8")
    assert sync.main(["--doc", str(doc), "--defs", str(defs)]) == 1
    assert doc.read_text(encoding="utf-8") == before


def test_the_heading_words_in_prose_are_not_a_second_title(sync, tmp_path):
    """The count is line-based: a sentence that mentions the title is not a
    heading, so it must not make a correct document look duplicated."""
    defs = _defs(tmp_path)
    doc = _doc(tmp_path, sync, headings=1)
    assert sync.main(["--doc", str(doc), "--defs", str(defs)]) == 0
    text = doc.read_text(encoding="utf-8")
    doc.write_text(text.replace("intro\n\n",
                                "intro\n\nThe title "
                                + sync.HEADING.lstrip("# ")
                                + " is written by hand below.\n\n"),
                   encoding="utf-8")
    assert sync.heading_lines(doc.read_text(encoding="utf-8")) == 1
    assert sync.main(["--check", "--doc", str(doc), "--defs", str(defs)]) == 0


def test_the_repository_document_states_the_heading_once(sync):
    text = DOC.read_text(encoding="utf-8")
    assert sync.heading_lines(text) == 1


def test_the_repository_document_is_current():
    """Read-only: the real document, checked exactly as the merge gate runs it."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
