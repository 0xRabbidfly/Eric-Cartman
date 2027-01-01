---
name: morning-sheet
description: "Good-morning desktop popup: a tear-off calendar sheet with the day's email briefing, to-dos, overnight podcasts and reading, plus the weekly brain on Sundays. Use when asked to install, change, fix or turn off the morning sheet."
user-invocable: true
argument-hint: "install | remove | status"
disable-model-invocation: false
metadata:
  author: 0xrabbidfly
  version: "1.0.0"
---

# Morning sheet

A small Windows program that shows what the overnight jobs wrote to the Obsidian vault. The sheet stays on screen until it is torn off and returns the next morning.

## Use

```powershell
python -m pip install pywebview pystray pillow
powershell -ExecutionPolicy Bypass -File .github/skills/morning-sheet/scripts/install.ps1
```

`install.ps1 -Remove` turns it off. The tray icon reopens today's sheet or quits until the next sign-in or 5:30 am.

Settings live in `~/.eric-cartman/morning-sheet/config.json`, never in this repo:

```json
{"name": "Sam", "todo_note": "Folder/TODO List.md"}
```

## Rules it must keep

- **Only tearing it off, or the next morning's sheet, removes a sheet that is on screen.** Clicking a link never does.
- It appears without taking keyboard focus. A full-screen app delays it.
- The day changes at 6:00 am. It waits for the email briefing until 8:00, then appears and says the briefing is missing.
- A report that didn't arrive is named on the sheet, with the date of the latest one.
- Claude shortens the notes. Any line with a number, name or link that isn't in the note is refused, and the note's own words are used. The to-do list is never sent.
- The weekly sheet always has three tabs: This week, Zeitgeist (the whole essay) and Predictions (every one, with its status). The last two are read from the vault when drawn and never sent to Claude.
- The arrows show earlier days and weeks without tearing anything off. Earlier sheets are read only, use the sheet as it was shown or else the notes' own words, and never call Claude. The next morning's sheet still takes over.
- Ticking a to-do edits the board only if the item is unchanged, after a backup to `todo-backups/`.

## Parts

| File | Job |
|---|---|
| `scripts/collect.py` | Read the notes |
| `scripts/condense.py` | Shorten them with Claude and check the result |
| `scripts/todo.py` | List, complete and undo to-dos |
| `scripts/render.py`, `template.html` | Build the page |
| `scripts/app.py` | Decide when to show it; tray icon; the window (`--window`) |

## Check

```powershell
python -m pytest .github/skills/morning-sheet/tests
```

Set `MORNING_SHEET_HOME` to a scratch folder with its own `config.json` to try the window without touching real state. Don't close a sheet the user has open. Logs: `watcher.log` and `window.log` in the settings folder.
