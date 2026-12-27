"""All notes here are invented."""
import datetime as dt
import json
import os
import re
import time

import pytest

import app
import collect
import condense
import render
import todo

DAY = dt.date(2030, 3, 4)
D = DAY.isoformat()


def at(h, m=0, day=4):
    return dt.datetime(2030, 3, day, h, m)


def state(day=None, week=None, force=""):
    return {"dismissed": {k: v for k, v in (("day", day), ("week", week)) if v}, "force": force}


# -- when things happen -----------------------------------------------------

def test_sheet_changes_at_six():
    assert app.sheet_day(at(5, 59)) == dt.date(2030, 3, 3)
    assert app.sheet_day(at(6)) == DAY


@pytest.mark.parametrize("now,email,st,want", [
    (at(5, 45), True, state(), [DAY]),            # briefing in early: get ready
    (at(5, 45), False, state(), []),
    (at(7, 59), False, state(), []),              # still waiting for it
    (at(8), False, state(), [DAY]),               # give up waiting
    (at(9), True, state(day=D), []),              # torn off: leave it alone
    (at(9), True, state(day="2030-03-03"), [DAY]),
    (at(7), False, state(force=D), [DAY]),        # asked for from the tray
    (at(2, day=5), False, state(force=D), [DAY]),
    (at(9, day=5), True, state(force=D), [dt.date(2030, 3, 5)]),
])
def test_when_to_prepare(now, email, st, want):
    assert app.days_to_prepare(now, email, st) == want


def test_first_use_after_six():
    assert not app.may_show(at(9), at(1), False)       # nobody here since 1 am
    assert not app.may_show(at(6, 30), at(5, 50), False)
    assert app.may_show(at(9), at(8, 59), False)
    assert not app.may_show(at(9), at(8, 59), True)    # a game is on
    assert app.may_show(at(1, day=5), at(23), False)   # late the same evening


def test_what_is_on_screen():
    both = {("day", D), ("week", D)}
    assert app.on_screen(at(9), both, state(), None) == (DAY, ["day", "week"])
    assert app.on_screen(at(9), both, state(week=D), DAY) == (DAY, ["day"])
    assert app.on_screen(at(9), both, state(day=D), None) == (DAY, ["week"])
    assert app.on_screen(at(9), both, state(day=D, week=D), DAY) == (DAY, [])


def test_yesterdays_sheet_stays_until_todays_is_ready():
    nxt = dt.date(2030, 3, 5)
    old = {("day", D)}
    assert app.on_screen(at(7, day=5), old, state(), DAY) == (DAY, ["day"])
    assert app.on_screen(at(7, day=5), old, state(), None) == (nxt, [])
    assert app.on_screen(at(7, day=5), old | {("day", str(nxt))}, state(), DAY) == (nxt, ["day"])
    assert app.on_screen(at(7, day=5), old, state(day=D), DAY) == (DAY, [])
    # torn off this morning's: yesterday's must not come back
    assert app.on_screen(at(9, day=5), old | {("day", str(nxt))}, state(day=str(nxt)), nxt) == (nxt, [])


# -- an invented vault ------------------------------------------------------

EMAIL = """# Briefing

## Action Items
- **Library card renewal** (Gmail: x): The card for Quillfeather Library expires on March 9.
- **Boiler visit**: Someone must be home at 10:30 on Tuesday. (*ongoing since 2030-03-01*)

## Emails Requiring a Response
- **Odalys Brindlecroft**: Asked which day suits you for lunch.
"""
BOARD = """---
kanban-plugin: board
---

## TO DOs

- [ ] Paint the shed
\t- buy a brush
- [ ] Post the <b>parcel</b>

## In Progress

- [ ] Sort photos

## Done

**Complete**
- [x] Old thing

%% kanban:settings
"""


@pytest.fixture
def vault(tmp_path, monkeypatch):
    v = tmp_path / "Test Vault"
    (v / "Research/Dailies/2030/03").mkdir(parents=True)
    (v / "Research/Library").mkdir()
    (v / "Research/Reports").mkdir()
    (v / "board.md").write_bytes(BOARD.encode())
    monkeypatch.setattr(app, "HOME", tmp_path / "home")
    monkeypatch.setattr(app, "SHEETS", tmp_path / "home/sheets")
    monkeypatch.setattr(collect, "MANIFEST", tmp_path / "none.json")
    monkeypatch.setattr(collect, "resolve_vault", lambda: v)
    (tmp_path / "home").mkdir()
    (tmp_path / "home/config.json").write_text(json.dumps({"name": "Pim", "todo_note": "board.md"}))
    return v


def write_email(vault, text=EMAIL, day=DAY):
    p = collect.daily_path(vault, day, collect.EMAIL)
    p.write_text(text, encoding="utf-8")
    os.utime(p, (time.time() - 120,) * 2)
    return p


def broken(_):
    raise RuntimeError("offline")


def test_missing_reports_are_said_out_loud(vault):
    write_email(vault, day=dt.date(2030, 3, 2))
    data = collect.collect_day(vault, DAY, at(8))
    assert data["email"] == {"status": "missing", "latest": "2030-03-02"}
    data["view"] = condense.condense_day(data, broken)
    html = render.Page("Test Vault").day(data)
    assert "No email briefing today. The latest is from Mar 2." in html
    assert "No daily research today." in html


def test_claude_failing_leaves_the_notes_own_words(vault):
    write_email(vault)
    data = collect.collect_day(vault, DAY, at(8))
    view = condense.condense_day(data, broken)
    assert not view["shortened"]
    assert {a["title"] for a in view["actions"]} == {"Library card renewal", "Boiler visit"}
    assert "Quillfeather" in view["lead"]["detail"]


def test_invented_facts_are_refused():
    src = "The card for Quillfeather Library expires on March 9."
    assert condense.problem("Renew the Quillfeather card by March 9", src, 75) is None
    assert "numbers" in condense.problem("Renew the card by March 12", src, 75)
    assert "name" in condense.problem("Renew with Barnaby soon", src, 75)
    assert condense.problem("See https://bad.example", src, 75)


def test_prepare_retry_and_late_email(vault):
    calls = []

    def ask(p):
        calls.append(p)
        return {"items": []}
    prep = app.Preparer(vault, ask)
    prep.run(at(7))
    assert not app.ready_sheets()
    prep.run(at(8))
    assert app.ready_sheets() == {("day", D)}
    assert app.load_sheet("day", D)["data"]["email"]["status"] == "missing"
    write_email(vault)
    prep.run(at(8, 30))
    assert app.load_sheet("day", D)["data"]["email"]["status"] == "ok"
    n = len(calls)
    prep.run(at(8, 31))
    assert len(calls) == n  # nothing changed, so Claude isn't asked again


def test_shortening_is_retried_a_few_times_only(vault):
    write_email(vault)
    n = []

    def ask(_):
        n.append(1)
        raise RuntimeError("offline")
    prep = app.Preparer(vault, ask)
    for minute in range(0, 59, 2):
        prep.run(at(7, minute))
    assert len(n) == 3


def test_todo_list_never_goes_to_claude(vault):
    write_email(vault)
    seen = []
    app.Preparer(vault, lambda p: seen.append(p) or {"items": []}).run(at(8))
    assert seen and "Paint the shed" not in "".join(seen)
    assert "Paint the shed" not in app.sheet_path("day", D).read_text(encoding="utf-8")


# -- the window's buttons ---------------------------------------------------

@pytest.fixture
def view(vault):
    write_email(vault)
    app.Preparer(vault, broken).run(at(8))
    v = app.View(now=lambda: at(9))
    v.html = v.build()
    return v


def test_tick_and_undo(vault, view):
    api = app.Api(view)
    assert "Good morning, Pim." in view.html and "&lt;b&gt;parcel" in view.html
    item = todo.list_open(vault / "board.md")[0]
    assert api.tick_todo(item["id"]) is None
    text = (vault / "board.md").read_text(encoding="utf-8")
    assert re.search(r"\*\*Complete\*\*\n- \[x\] Paint the shed ✅ [\d-]+\n\t- buy a brush\n- \[x\] Old", text)
    assert 'class="task done" data-todo' in view.build()
    assert api.undo_todo(item["id"]) is None
    assert (vault / "board.md").read_bytes() == BOARD.encode()


def test_tick_refuses_when_the_item_changed(vault, view):
    item = todo.list_open(vault / "board.md")[0]
    p = vault / "board.md"
    p.write_bytes(BOARD.replace("Paint", "Repaint").encode())
    before = p.read_bytes()
    assert "changed" in app.Api(view).tick_todo(item["id"])["error"]
    assert p.read_bytes() == before


def test_hide_and_tear_off(view):
    api = app.Api(view)
    key = re.search(r'data-hide="(\w+)"', view.html)[1]
    api.hide(key, True)
    assert key not in view.build()
    api.hide(key, False)
    assert key in view.build()
    api.dismiss("day", D)
    assert view.build() == ""
    assert app.View(now=lambda: at(20)).build() == ""  # still gone after a restart


WEEKLY = """# Weekly

## Zeitgeist 🌊

**Kettles are the new clocks.**

Shops sell time now [[2030-03-02 - On Kettles & Clocks]], says *Pim* [[2030-03-01]].

Would you <b>wait</b>?
"""


def test_week_tabs_show_the_whole_essay_and_every_prediction(vault):
    collect.weekly_path(vault, DAY).write_text(WEEKLY, encoding="utf-8")
    base = {"who": "Odalys (blog)", "source_note": "2030-02-01", "corroborations": 2}
    preds = [dict(base, prediction=f"Claim {n}", status=s, due=due, resolved_date="2030-03-01", resolution_note=note)
             for n, (s, due, note) in enumerate([
                 ("resolved-true", "2030-03-01", "It [[kettle-note]] happened"), ("resolved-false", None, None),
                 ("open", "2030-03-01", None), ("open", "2030-03-20", None), ("open", None, None),
                 ("untestable", None, None), ("brand-new-status", "someday", None)])]
    (vault / "Research/predictions.json").write_text(json.dumps(preds), encoding="utf-8")
    seen = []
    app.Preparer(vault, lambda p: seen.append(p) or {"items": []})._save(
        "week", DAY, collect.collect_weekly(vault, DAY), "x", at(9))
    v = app.View(now=lambda: at(9))
    html = v.build()
    assert "<h1>Kettles are the new clocks.</h1>" in html and "Would you &lt;b&gt;wait&lt;/b&gt;?" in html
    assert "file=2030-03-02%20-%20On%20Kettles%20%26%20Clocks" in html and "[[" not in html and "<i>Pim</i>" in html
    assert all(f"Claim {n}" in html for n in range(7))
    assert "1 of 2 judged calls were right (50%)" in html and "1 of 2 judged calls right" in html
    assert re.search(r"<b>Overdue</b><small>Due Mar 1</small>.*?Claim 2", html)
    assert re.search(r"<b>Due soon</b><small>Due Mar 20</small>.*?Claim 3", html)
    assert "Claim 0" not in "".join(seen)

    preds[2]["status"] = "resolved-true"       # judged while the sheet is up
    (vault / "Research/predictions.json").write_text(json.dumps(preds), encoding="utf-8")
    assert "2 of 3 judged calls were right" in v.build()


def test_note_links_find_the_real_file(vault):
    for rel in ("Pods/2030-03-01 - Bulls  Pim.md", "Pods/transcripts/2030-03-01 - Bulls  Pim.md", "Pods/Long title, and more.md"):
        (vault / rel).parent.mkdir(parents=True, exist_ok=True)
        (vault / rel).write_text("x", encoding="utf-8")
    find = collect.week_tabs(vault, DAY)["find"]
    assert find("2030-03-01 - Bulls Pim") == "Pods/2030-03-01 - Bulls  Pim"
    assert find("Long title, an...") == "Pods/Long title, and more"
    assert find("not there") == "not there"


def test_week_tabs_are_there_even_with_nothing_to_show(vault):
    collect.weekly_path(vault, DAY).write_text("# Weekly\n", encoding="utf-8")
    app.Preparer(vault, broken)._save("week", DAY, collect.collect_weekly(vault, DAY), "x", at(9))
    html = app.View(now=lambda: at(9)).build()
    assert html.count('role="tab"') == 3
    assert "has no Zeitgeist essay" in html and "predictions file couldn’t be read" in html


def test_only_safe_links():
    ok = "obsidian://open?vault=Test%20Vault&file=a"
    assert render.safe_url(ok, "Test Vault") == ok
    for bad in ("file:///c:/x.exe", "javascript:alert(1)", "obsidian://open?vault=Other&file=a",
                "obsidian://new?vault=Test%20Vault&file=a", "https://a b", None):
        assert render.safe_url(bad, "Test Vault") is None


def test_a_maximised_window_is_not_full_screen(monkeypatch):
    """Obsidian has no title bar, so when maximised it covers a screen without a taskbar."""
    import types
    rect = types.SimpleNamespace(left=0, top=0, right=100, bottom=100)
    style = [0x1000000]
    monkeypatch.setattr(app.ctypes, "windll", types.SimpleNamespace(
        shell32=types.SimpleNamespace(SHQueryUserNotificationState=lambda p: 1)))
    monkeypatch.setattr(app, "u32", types.SimpleNamespace(
        GetForegroundWindow=lambda: 1, GetClassNameW=lambda *a: 0,
        GetWindowLongW=lambda *a: style[0], MonitorFromWindow=lambda *a: 1))
    monkeypatch.setattr(app, "window_rect", lambda h: rect)
    monkeypatch.setattr(app, "monitor", lambda m: types.SimpleNamespace(rcMonitor=rect))
    assert not app.fullscreen()
    style[0] = 0
    assert app.fullscreen()
