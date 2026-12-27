# Morning sheet: design and build plan

Status: approved and built on 2026-12-27.

**Changed while building**
- The tray icon needs two more packages, `pystray` and `pillow`.
- The watcher and the window are separate processes, so a window problem can't stop the next morning's sheet.
- A 5:30 am start brings the watcher back if it was quit or crashed.
- A shortened line that fails its check is replaced by the note's own words, not dropped.
- A full-screen app only delays a sheet. Once visible, a sheet never hides itself.

## What it is

A tear-off desk calendar that appears on the PC each morning with everything the overnight jobs produced. It stays on screen until dismissed and returns the next morning. On Sundays a red weekly brain sheet sits on top of the blue daily one.

**Why:** the reports are written every night, but they sit in vault folders and go unread.

**It has failed if** it gets in the way, shows stale or invented information, hides a job that didn't run, or damages the to-do list.

**Not included:** a phone version, replying to email, editing notes, history of old sheets.

## How it behaves

| Situation | What happens |
|---|---|
| Normal morning | Appears at the first keyboard or mouse use after 6:00 am, once the email briefing has arrived |
| Email briefing is late | Appears at 8:00 am without it, says it is missing, and fills it in if it arrives |
| Another job didn't run | Its section says so and gives the date of the latest report |
| No podcasts overnight | Says none, and shows the latest two |
| Sunday | Blue sheet first; the red sheet lands on top when the weekly brain finishes (8:06 to 9:25 am in December) |
| Weekly brain finishes after the blue sheet is dismissed | The red sheet appears by itself |
| Torn off | Gone until the next morning, even after a restart |
| Not torn off | The next morning's sheet replaces it |
| PC off or asleep in the morning | Appears at first use that day |
| A full-screen game or video is running when the sheet is due | Waits until it ends |

The window is centred on the main screen, stays on top, can be moved, and remembers its position. It never takes keyboard focus when it appears. A tray icon reopens today's sheet or quits.

## What is on it

| Section | Source |
|---|---|
| Lead item, Needs you, Waiting for your reply | Email briefing for the day |
| To-do list | Open items in the "TO DOs" and "In Progress" columns |
| Podcasts | Podcast manifest entries processed since the previous morning, with each note's TL;DR |
| Worth reading | Daily research note, plus library articles saved since the previous morning |
| Weekly sheet | Newest weekly brain report, if dated that Sunday |

**Short wording.** The notes are longer than the sheet has room for. Claude Code, already used by the weekly brain, shortens the email briefing, daily research, podcast TL;DRs, new library article summaries and weekly report, and picks the lead item. The to-do list is never sent; it is shown word for word.

- Claude runs with no tools, because emails and posts are untrusted text.
- It must return a source line for every item. Items whose source line, links or numbers are not in the note are dropped.
- If it fails or takes over two minutes, the sheet uses the first sentence of each item instead.

**Ticking boxes**

- A to-do moves to the Done column of the Obsidian board, with an Undo on the sheet. The file is re-read first, backed up, and changed only if that exact item is still there. Its sub-lines move with it, and nothing else in the file changes.
- An email item is hidden from the sheet only.

## Approaches considered

1. **Small Python program with its own window (recommended).** Uses `pywebview`, one new package, with the Edge WebView2 component already installed. It can show the approved design as is, stay on top, and write to the to-do list. It needs a small background process.
2. **Browser window opened by a scheduled task.** Nothing to install, but it can't reliably stay on top, remember it was dismissed, or tick to-dos without a local web server.
3. **Electron app.** Does everything, but adds a large second toolchain to a Python project.

## Parts

All in a new skill folder, `.github/skills/morning-sheet/`:

| File | Job |
|---|---|
| `scripts/collect.py` | Read the notes and return plain data, including what is missing |
| `scripts/condense.py` | Shorten with Claude, check the result, fall back if needed |
| `scripts/render.py`, `template.html` | Turn the data into the approved design |
| `scripts/todo.py` | Move a to-do to Done, and undo it |
| `scripts/app.py` | Window, timing, dismissing, tray icon |
| `scripts/install.ps1` | Add or remove the start-at-sign-in task |
| `tests/` | Tests with invented notes only |

Generated sheets, dismissals, logs and to-do backups live in `~/.eric-cartman/morning-sheet/`, outside the public repository.

**Safety:** note text is always escaped, so it cannot run as code. Links open only if they are web links or point to this vault. Tracked files contain no real names or note text.

## Build steps

Each step ends with something that can be checked.

1. **Collect.** Read all sources. *Check:* run over every December date, including Dec 19, whose briefing has two runs in one file, and list anything it could not read.
2. **Render.** Turn the mockup into a template. *Check:* the Dec 27 sheets match the mockup; long, empty and missing sections still fit.
3. **Condense.** Add the shortening and its checks. *Check:* five real days compared with their notes, plus the fallback.
4. **To-dos.** Add tick and undo. *Check:* on a copy of the real board, tick then undo leaves the file byte-for-byte identical.
5. **Window and timing.** Add the popup, dismissing, Sunday stacking and tray icon. *Check:* every row of the behaviour table with a simulated clock, then the real window on the real screens.
6. **Switch on.** Install `pywebview` and add the sign-in task. *Check:* a real weekday morning, then Sunday, January 3.

**To undo everything:** run `install.ps1 -Remove`. The existing jobs are not changed at any point.

## Depends on

The "Email daily briefing" cloud task saving to `Research/Dailies/YYYY/MM`. If it saves anywhere else, the sheet reports the briefing as missing.

## Added after the build: weekly tabs

The weekly sheet always has three tabs: This week, Zeitgeist (the whole essay) and Predictions (every one, grouped by status, with the track record on top). The last two are read from the vault each time the sheet is drawn, so statuses stay current, and are never sent to Claude. If a source is missing, the tab stays and says so. Switching tabs never resizes the window.
