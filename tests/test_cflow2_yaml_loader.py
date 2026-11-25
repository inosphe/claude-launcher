"""The cflow2 frontend's YAML loader on libyaml and on pure Python (claunch-krs4a).

``frontend._Loader`` parses on libyaml's parser when PyYAML ships it and on the
pure-Python one otherwise (``frontend._PyLoader``). Both must give the same
document: the same values, the same line attributes the frontend reports
errors with, YAML 1.2 booleans, and the same duplicate-key refusal. A syntax
error names the same ``file:line`` on both; the ``problem`` wording comes from
the parser and differs between the two.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from claude_launcher.cflow2 import frontend

V2_DIR = Path(frontend.__file__).resolve().parent.parent / "workflows" / "v2"
DEFINITIONS = sorted(V2_DIR.glob("*.yaml"))

LOADERS = [frontend._PyLoader]
if frontend._CLoader is not None:
    LOADERS.append(frontend._CLoader)

needs_libyaml = pytest.mark.skipif(frontend._CLoader is None,
                                   reason="PyYAML was built without libyaml")


def _diff(a, b, path="$"):
    """The first difference between two loaded documents, or None."""
    if type(a) is not type(b):
        return f"{path}: {type(a).__name__} != {type(b).__name__}"
    if isinstance(a, dict):
        if list(a) != list(b):
            return f"{path}: keys {list(a)} != {list(b)}"
        if a.line != b.line or a.key_lines != b.key_lines:
            return f"{path}: line {a.line}/{a.key_lines} != {b.line}/{b.key_lines}"
        for key in a:
            found = _diff(a[key], b[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}: {len(a)} items != {len(b)}"
        if a.line != b.line or a.item_lines != b.item_lines:
            return f"{path}: line {a.line}/{a.item_lines} != {b.line}/{b.item_lines}"
        for i, (x, y) in enumerate(zip(a, b)):
            found = _diff(x, y, f"{path}[{i}]")
            if found:
                return found
        return None
    return None if a == b else f"{path}: {a!r} != {b!r}"


def test_the_loader_is_libyaml_when_pyyaml_ships_it():
    expected = frontend._CLoader if yaml.__with_libyaml__ else frontend._PyLoader
    assert frontend._Loader is expected


def test_there_are_definitions_to_compare():
    assert len(DEFINITIONS) > 10


@needs_libyaml
@pytest.mark.parametrize("path", DEFINITIONS, ids=lambda p: p.name)
def test_both_loaders_read_every_definition_the_same(path):
    text = path.read_text(encoding="utf-8")
    py = yaml.load(text, Loader=frontend._PyLoader)  # noqa: S506 - SafeLoader subclass
    c = yaml.load(text, Loader=frontend._CLoader)  # noqa: S506 - CSafeLoader subclass
    assert _diff(py, c) is None


@pytest.mark.parametrize("loader", LOADERS, ids=lambda L: L.__name__)
def test_yaml_1_2_booleans_only(loader):
    doc = yaml.load("on: yes\noff: no\nt: true\nf: False\n", Loader=loader)  # noqa: S506
    assert doc == {"on": "yes", "off": "no", "t": True, "f": False}


@pytest.mark.parametrize("loader", LOADERS, ids=lambda L: L.__name__)
def test_line_attributes(loader):
    doc = yaml.load("a: 1\nb:\n  - x\n  - {c: 2}\n", Loader=loader)  # noqa: S506
    assert doc.line == 1 and doc.key_lines == {"a": 1, "b": 2}
    assert doc["b"].line == 3 and doc["b"].item_lines == [3, 4]
    assert doc["b"][1].line == 4


@pytest.mark.parametrize("loader", LOADERS, ids=lambda L: L.__name__)
def test_duplicate_key_is_refused_with_its_line(monkeypatch, loader):
    monkeypatch.setattr(frontend, "_Loader", loader)
    with pytest.raises(frontend.FrontendError) as err:
        frontend._load_yaml("a: 1\nb: 2\na: 3\n", "dup.yaml")
    assert str(err.value) == "dup.yaml:3: YAML error: duplicate key 'a'"


@pytest.mark.parametrize("loader", LOADERS, ids=lambda L: L.__name__)
def test_syntax_error_names_the_file_and_line(monkeypatch, loader):
    # the problem's wording is the parser's own and differs between the two
    monkeypatch.setattr(frontend, "_Loader", loader)
    with pytest.raises(frontend.FrontendError) as err:
        frontend._load_yaml("a: 1\nb: [1, 2\nc: 3\n", "bad.yaml")
    assert str(err.value).startswith("bad.yaml:3: YAML error: ")


def _compile_with(monkeypatch, loader, path):
    from claude_launcher.cflow2 import layers

    monkeypatch.setattr(frontend, "_Loader", loader)
    return frontend.compile_file(path, resolve_include=layers.resolver(None))


def test_the_pure_python_path_compiles_a_definition(monkeypatch):
    # forced even where libyaml is installed, so the fallback stays exercised
    chart = _compile_with(monkeypatch, frontend._PyLoader, V2_DIR / "improv-leader-v2.yaml")
    assert chart.name == "improv-leader-v2"
    assert len(chart.nodes) > 50


@needs_libyaml
def test_both_loaders_compile_the_same_chart(monkeypatch):
    path = V2_DIR / "improv-leader-v2.yaml"
    py = _compile_with(monkeypatch, frontend._PyLoader, path)
    c = _compile_with(monkeypatch, frontend._CLoader, path)
    assert py.to_json() == c.to_json()
