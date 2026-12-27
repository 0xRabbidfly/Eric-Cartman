"""Vault layout guard: notes may only be created or moved to their proper folder."""
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parents[1]


def _load(name, path):
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.pop(0)


obs = _load("obsidian_guard", HERE / "obsidian.py")
REFL = "Research/Reports/Skill Reflections"
CASES = [
    ("Agent Memories/x.md", f"{REFL}/x.md"),
    ("reflection-a-2026-01-01.md", f"{REFL}/reflection-a-2026-01-01.md"),
    ("Research/Library/05 Knowledge/reflection-a.md", f"{REFL}/reflection-a.md"),
    ("Research/Dailies/gmail-daily-briefing-2026-12-27.md",
     "Research/Dailies/2026/12/gmail-daily-briefing-2026-12-27.md"),
    ("Research/Dailies/2026/11/gmail-daily-briefing-2026-12-27.md",
     "Research/Dailies/2026/12/gmail-daily-briefing-2026-12-27.md"),
    ("Research/Library/loose.md", "Research/Library/<NN bucket>/loose.md"),
    (f"{REFL}/reflection-a.md", None),
    (f"{REFL}/obsidian-cli-quirks", None),
    ("Research/Dailies/2026/12/gmail-daily-briefing-2026-12-27.md", None),
    ("Research/Dailies/2026/12/2026-12-27.md", None),
    ("Research/Library/00 MOC/MOC.md", None),
    ("Research/Library/10 Crypto, Tokenomics/a.md", None),
    ("Podcasts/a.md", None),
]


@pytest.mark.parametrize("path,want", CASES)
def test_rules(path, want):
    assert obs.misplaced_note(path) == want


def test_create_and_move_refuse_wrong_folder(tmp_path, monkeypatch):
    ob = obs.Obsidian.__new__(obs.Obsidian)
    ob._vault_path = tmp_path
    monkeypatch.setattr(ob, "run", lambda *a, **k: pytest.fail("CLI must not run"), raising=False)
    r = ob.create(path="Agent Memories/x.md", content="x")
    assert r.returncode == 1 and REFL in r.stderr
    assert ob.move(path="a.md", to="Agent Memories/a.md").returncode == 1
    assert not any(tmp_path.iterdir())
    assert ob.create(path=f"{REFL}/x.md", content="x").returncode == 0
    assert (tmp_path / REFL / "x.md").read_text() == "x"


def test_lint_uses_the_same_rules():
    saved = sys.modules.pop("obsidian", None)
    try:
        inv = _load("inventory_guard", SKILLS / "obsidian-vault-lint-cowork/scripts/inventory.py")
    finally:
        sys.modules.pop("obsidian", None)
        if saved:
            sys.modules["obsidian"] = saved
    for path, want in CASES:
        assert inv.misplaced_note(path) == want


@pytest.mark.parametrize("skill", ["obsidian-daily-research", "podcast-to-obsidian"])
def test_vendored_copies_match(skill):
    vendored = SKILLS / skill / "scripts/vendor/obsidian/obsidian.py"
    assert vendored.read_bytes() == (HERE / "obsidian.py").read_bytes()
