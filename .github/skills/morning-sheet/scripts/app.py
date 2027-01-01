"""The morning sheet on screen.

Two processes. The watcher (this file with no arguments) sits in the tray, waits
for the reports, prepares the sheet and decides when to show it. The window
(`--window`) exists only while a sheet is up, so nothing heavy runs all day.

All timing rules are in the plain functions under "rules", which take the time
as an argument so the tests can run them on a pretend clock.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as dt
import hashlib
import json
import logging
import logging.handlers
import msvcrt
import os
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

import collect
import render
import todo

log = logging.getLogger("morning-sheet")
HOME = collect.STATE_DIR
SHEETS = HOME / "sheets"
MORNING = dt.time(6)      # a sheet belongs to the day that starts now
GIVE_UP = dt.time(8)      # stop waiting for the email briefing
KINDS = ("day", "week")
WIDTH = 1240
RETRY = dt.timedelta(minutes=5)
RESHORTEN = dt.timedelta(minutes=10)


# -- rules ------------------------------------------------------------------

def sheet_day(now: dt.datetime) -> dt.date:
    """At 2 am it is still yesterday's sheet."""
    return (now - dt.timedelta(hours=MORNING.hour)).date()


def days_to_prepare(now: dt.datetime, email_there: bool, state: dict) -> list[dt.date]:
    today = now.date()
    out = []
    if (email_there or now.time() >= GIVE_UP) and state["dismissed"].get("day") != today.isoformat():
        out.append(today)
    if state.get("force") == sheet_day(now).isoformat() and sheet_day(now) not in out:
        out.append(sheet_day(now))
    return out


def waiting(day: dt.date, ready: set[tuple[str, str]], state: dict) -> list[str]:
    """Sheets that are prepared and not torn off, bottom one first."""
    d = day.isoformat()
    return [k for k in KINDS if (k, d) in ready and state["dismissed"].get(k) != d]


def may_show(now: dt.datetime, last_input: dt.datetime, fullscreen: bool) -> bool:
    """Only once someone has used the PC this morning, and never over a game or film."""
    return last_input >= dt.datetime.combine(sheet_day(now), MORNING) and not fullscreen


def on_screen(now: dt.datetime, ready: set[tuple[str, str]], state: dict,
              showing: dt.date | None) -> tuple[dt.date, list[str]]:
    """What an open window should hold. Yesterday's sheet stays until today's is ready."""
    day = sheet_day(now)
    kinds = waiting(day, ready, state)
    if not kinds and showing and showing != day and not any(k == "day" and d == day.isoformat() for k, d in ready):
        return showing, waiting(showing, ready, state)
    return day, kinds


# -- state shared by the two processes ---------------------------------------

def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    for n in range(20):  # the other process may be reading it this instant
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if n == 19:
                raise
            time.sleep(0.05)


def load_state() -> dict:
    s = {"dismissed": {}, "hidden": [], "todo": {"date": "", "done": []}, "pos": None, "force": ""}
    try:
        s.update(json.loads((HOME / "state.json").read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except ValueError:
        log.warning("state.json is damaged, starting fresh")
    return s


@contextlib.contextmanager
def changing_state():
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "state.lock", "a+b") as f:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        try:
            s = load_state()
            yield s
            write_json(HOME / "state.json", s)
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def sheet_path(kind: str, day: dt.date | str) -> Path:
    return SHEETS / f"{kind}-{day}.json"


def ready_sheets() -> set[tuple[str, str]]:
    return {(k, p.stem[len(k) + 1:]) for k in KINDS for p in SHEETS.glob(f"{k}-*.json")}


def load_sheet(kind: str, day) -> dict | None:
    try:
        return json.loads(sheet_path(kind, day).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


# -- Windows ----------------------------------------------------------------

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateMutexW.restype = k32.OpenMutexW.restype = wintypes.HANDLE
k32.CloseHandle.argtypes = [wintypes.HANDLE]
u32.GetForegroundWindow.restype = u32.MonitorFromWindow.restype = u32.MonitorFromPoint.restype = wintypes.HANDLE
u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetDpiForWindow.argtypes = [wintypes.HWND]
u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


u32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]


def monitor(handle) -> MONITORINFO:
    mi = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
    u32.GetMonitorInfoW(handle, ctypes.byref(mi))
    return mi


def window_rect(hwnd) -> wintypes.RECT:
    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    return r


def last_input(now: dt.datetime) -> dt.datetime:
    li = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
    if not u32.GetLastInputInfo(ctypes.byref(li)):
        return now
    return now - dt.timedelta(milliseconds=(k32.GetTickCount() - li.dwTime) & 0xFFFFFFFF)


def fullscreen() -> bool:
    """A game, film or presentation has the screen."""
    st = ctypes.c_int()
    if not ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(st)) and st.value in (3, 4):
        return True
    h = u32.GetForegroundWindow()
    if not h:
        return False
    name = ctypes.create_unicode_buffer(64)
    u32.GetClassNameW(h, name, 64)
    style = u32.GetWindowLongW(h, -16)
    # A maximised app without a title bar (Obsidian) also covers a screen that has no taskbar.
    if name.value in ("Progman", "WorkerW") or style & 0x1000000 or style & 0xC00000 == 0xC00000:
        return False
    r, m = window_rect(h), monitor(u32.MonitorFromWindow(h, 2)).rcMonitor
    return r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom


def mutex_name(role: str) -> str:
    return f"Local\\MorningSheet-{role}-{hashlib.sha1(str(HOME).lower().encode()).hexdigest()[:10]}"


def claim(role: str):
    """True if this is the only process in that role. Held until exit."""
    h = k32.CreateMutexW(None, False, mutex_name(role))
    return bool(h) and ctypes.get_last_error() != 183


def running(role: str) -> bool:
    h = k32.OpenMutexW(0x100000, False, mutex_name(role))
    if h:
        k32.CloseHandle(h)
    return bool(h)


# -- preparing sheets -------------------------------------------------------

def signature(day: dict) -> str:
    parts = [day["email"], day["research"], [p.get("url") for p in day["podcasts"]["new"]]]
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def settled(path: Path, seconds: int) -> bool:
    try:
        return time.time() - path.stat().st_mtime > seconds
    except FileNotFoundError:
        return False


class Preparer:
    """Builds sheet files, one at a time, retrying what fails."""

    def __init__(self, vault: Path, ask=None):
        import condense
        self.vault, self.c = vault, condense
        self.ask = ask or condense.ask_claude
        self.not_before: dict[str, dt.datetime] = {}

    def run(self, now: dt.datetime) -> None:
        state = load_state()
        email = collect.daily_path(self.vault, now.date(), collect.EMAIL)
        for d in days_to_prepare(now, settled(email, 20), state):
            self._try(f"day-{d}", now, lambda d=d: self.day(d, now))
        d = now.date()
        if state["dismissed"].get("week") != d.isoformat() and settled(collect.weekly_path(self.vault, d), 60):
            self._try(f"week-{d}", now, lambda: self.week(d, now))

    def _try(self, name, now, job) -> None:
        if now < self.not_before.get(name, now):
            return
        try:
            job()
        except Exception:  # noqa: BLE001 - keep the watcher alive, try again later
            log.exception("could not prepare %s", name)
            self.not_before[name] = now + RETRY

    def _save(self, kind, d, data, sig, now) -> None:
        old = load_sheet(kind, d)
        tries = 1
        if old and old["sig"] == sig:
            if old["data"]["view"]["shortened"] or old["tries"] >= 3 \
                    or now < dt.datetime.fromisoformat(old["at"]) + RESHORTEN:
                return
            tries = old["tries"] + 1
        shorten = self.c.condense_day if kind == "day" else self.c.condense_week
        data["view"] = shorten(data, self.ask)
        write_json(sheet_path(kind, d), {"sig": sig, "tries": tries, "at": now.isoformat(), "data": data})
        log.info("prepared %s-%s (shortened: %s)", kind, d, data["view"]["shortened"])

    def day(self, d, now) -> None:
        data = collect.collect_day(self.vault, d, now)
        self._save("day", d, data, signature(data), now)

    def week(self, d, now) -> None:
        data = collect.collect_weekly(self.vault, d)
        if data:
            self._save("week", d, data, hashlib.sha1(json.dumps(data, sort_keys=True).encode()).hexdigest(), now)


# -- the watcher ------------------------------------------------------------

def tray(stop: threading.Event):
    import pystray
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (64, 64))
    g = ImageDraw.Draw(im)
    g.rounded_rectangle((6, 8, 58, 60), 8, fill="#fbfbf8")
    g.rounded_rectangle((6, 8, 58, 26), 8, fill="#1d4fa3")
    for y in (36, 46):
        g.line((16, y, 48, y), fill="#1d4fa3", width=4)

    def show(*_):
        with changing_state() as s:
            s["dismissed"] = {}
            s["force"] = sheet_day(dt.datetime.now()).isoformat()

    def leave(icon, _):
        stop.set()
        icon.stop()

    icon = pystray.Icon("morning-sheet", im, "Morning sheet", pystray.Menu(
        pystray.MenuItem("Show today's sheet", show, default=True), pystray.MenuItem("Quit", leave)))
    icon.run_detached()
    return icon


def watch() -> None:
    if not claim("watcher"):
        return
    log.info("watching")
    stop = threading.Event()
    icon = None
    try:
        icon = tray(stop)
    except Exception:  # noqa: BLE001 - the sheet matters more than its tray icon
        log.exception("no tray icon")
    for p in SHEETS.glob("*-*.json"):
        if time.time() - p.stat().st_mtime > 14 * 86400:
            p.unlink()

    def prepare():
        prep = None
        while not stop.is_set():
            try:
                prep = prep or Preparer(collect.resolve_vault())
                prep.run(dt.datetime.now())
            except Exception:  # noqa: BLE001
                log.exception("preparing failed")
            for _ in range(20):
                if stop.wait(1):
                    break
                f = load_state()["force"]
                if f == sheet_day(dt.datetime.now()).isoformat() and ("day", f) not in ready_sheets():
                    break
    threading.Thread(target=prepare, daemon=True).start()

    opened = 0.0
    while not stop.wait(2):
        try:
            now = dt.datetime.now()
            if not waiting(sheet_day(now), ready_sheets(), load_state()) or running("window") \
                    or time.time() - opened < 30 or not may_show(now, last_input(now), fullscreen()):
                continue
            opened = time.time()
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--window"], close_fds=True)
        except Exception:  # noqa: BLE001
            log.exception("watch loop")
    if icon:
        icon.stop()


# -- the window -------------------------------------------------------------

class Api:
    """What the page may ask for. Names without an underscore are callable from it."""

    def __init__(self, view: "View"):
        self._v = view

    def open(self, url):
        if u := render.safe_url(url, self._v.vault.name):
            os.startfile(u)

    def dismiss(self, kind, date):
        if kind not in KINDS:
            return
        self._v.tearing = time.time()
        self._v.at = None
        with changing_state() as s:
            s["dismissed"][kind] = str(dt.date.fromisoformat(date))
        log.info("torn off: %s-%s", kind, date)

    def torn(self):
        self._v.tearing = 0
        self._v.refresh()

    def go(self, kind=None, date=None):
        """Look at an earlier sheet, or at today's again when called with nothing."""
        try:
            self._v.go((kind, str(dt.date.fromisoformat(date))) if kind in KINDS else None)
        except Exception:  # noqa: BLE001
            log.exception("could not show %s-%s", kind, date)
            return {"error": "That sheet couldn't be read."}

    def fit(self, height):
        self._v.fit(float(height))

    def hide(self, key, hidden):
        with self._v.lock:
            with changing_state() as s:
                s["hidden"] = [k for k in s["hidden"] if k != key][-300:] + ([str(key)] if hidden else [])
            self._v.accept()

    def tick_todo(self, item):
        return self._todo(self._tick, item)

    def undo_todo(self, item):
        return self._todo(self._undo, item)

    def _todo(self, action, item):
        with self._v.lock:
            try:
                with changing_state() as s:
                    action(s, item)
                self._v.accept()
                return None
            except todo.ItemChanged as e:
                return {"error": f"{e}."}
            except Exception:  # noqa: BLE001
                log.exception("to-do change failed")
                return {"error": "The to-do list couldn't be changed. Nothing was saved."}

    def _tick(self, s, item):
        path = self._v.todo_path
        t = next((t for t in todo.list_open(path) if t["id"] == item), None)
        if not t:
            raise todo.ItemChanged("That to-do has changed in Obsidian")
        rec = todo.complete(path, t["raw"], HOME / "todo-backups")
        day = self._v.day.isoformat()
        if s["todo"]["date"] != day:
            s["todo"] = {"date": day, "done": []}
        s["todo"]["done"].append({**{k: t[k] for k in ("id", "column", "text", "sub")}, "rec": rec})

    def _undo(self, s, item):
        d = next((d for d in s["todo"]["done"] if d["id"] == item), None)
        if not d:
            raise todo.ItemChanged("That to-do has changed in Obsidian")
        todo.undo(self._v.todo_path, d["rec"])
        s["todo"]["done"].remove(d)


class View:
    def __init__(self, now=dt.datetime.now):
        cfg = collect.load_config(HOME)
        self.now, self.vault = now, collect.resolve_vault()
        self.todo_path = self.vault / cfg["todo_note"] if cfg["todo_note"] else None
        url = collect.note_url(self.vault, cfg["todo_note"]) if cfg["todo_note"] else ""
        self.page = render.Page(self.vault.name, cfg["name"], url)
        self.lock = threading.RLock()
        self.day: dt.date | None = None
        self.html, self.window, self.hwnd = "", None, None
        self.tearing, self.height, self.placed, self.visible = 0.0, 0.0, None, False
        self.at: tuple[str, str] | None = None      # the sheet being looked at, if not simply today's
        self.old: dict[tuple[str, str], dict] = {}  # earlier sheets already read
        self.dates: tuple = (None, {})

    def build(self) -> str:
        """The page for right now, or "" when there is nothing left to show."""
        state, was = load_state(), self.day
        self.day, kinds = on_screen(self.now(), ready_sheets(), state, was)
        if self.day != was:
            self.at = None  # a new morning
        if not kinds:
            return ""
        show = kinds
        if self.at:
            kind, date = self.at
            if date != self.day.isoformat() or kind not in kinds:
                return self.past(kind, date, kinds)
            show = [kind]
        out = []
        for k in show:
            sheet = load_sheet(k, self.day)
            if not sheet:
                continue
            if k == "week":
                out.append(self.page.week(sheet["data"], "day" in kinds, collect.week_tabs(self.vault, self.day),
                                          self.now().date(), nav=self.nav(k, str(self.day), kinds)))
                continue
            try:
                todos = todo.list_open(self.todo_path) if self.todo_path else None
            except (OSError, UnicodeDecodeError):
                todos = None
            done = state["todo"]["done"] if state["todo"]["date"] == self.day.isoformat() else []
            out.append(self.page.day(sheet["data"], set(state["hidden"]), todos, done,
                                     nav=self.nav(k, str(self.day), kinds)))
        return "".join(out)

    def nav(self, kind: str, date: str, kinds: list[str]) -> dict:
        """Where the arrows lead: the nearest sheets of this kind, and the other kind around that date."""
        key = (self.day, tuple(kinds), self.at)
        if self.dates[0] != key:
            today = self.day.isoformat()
            self.dates = (key, {k: sorted({d for d in ds if d <= today} | ({today} if k in kinds else set()))
                                for k, ds in collect.past_dates(self.vault).items()})
        mine, other = self.dates[1][kind], KINDS[kind == "day"]
        return {"prev": max((d for d in mine if d < date), default=None),
                "next": min((d for d in mine if d > date), default=None),
                "other": max((d for d in self.dates[1][other] if d <= date), default=None)}

    def past(self, kind: str, date: str, kinds: list[str]) -> str:
        """An earlier sheet, to read only: as it was shown, or in the notes' own words. Never asks Claude."""
        day, nav = dt.date.fromisoformat(date), self.nav(kind, date, kinds)
        if (kind, date) not in self.old:
            import condense
            if saved := load_sheet(kind, date):
                data = saved["data"]
            elif kind == "day":
                data = collect.collect_day(self.vault, day, dt.datetime.combine(day + dt.timedelta(days=1), MORNING))
                data["view"] = condense.condense_day(data, lambda _: {})
            else:
                data = collect.collect_weekly(self.vault, day)
                if not data:
                    raise FileNotFoundError(f"no weekly report for {date}")
                data["view"] = condense.condense_week(data, lambda _: {})
            self.old[kind, date] = data
        data = self.old[kind, date]
        if kind == "week":
            return self.page.week(data, False, collect.week_tabs(self.vault, day), self.now().date(), nav=nav, past=True)
        return self.page.day(data, nav=nav, past=True)

    def go(self, target: tuple[str, str] | None) -> None:
        with self.lock:
            was, self.at = self.at, target
            try:
                self.build()
            except Exception:
                self.at = was
                raise
        self.refresh()

    def accept(self) -> None:
        """The page already shows this change, so don't redraw it."""
        self.html = self.build()

    def refresh(self) -> None:
        if self.tearing and time.time() - self.tearing < 3:
            return
        with self.lock:
            html = self.build()
            if html == self.html:
                return
            self.html = html
        if html:
            self.window.evaluate_js(f"update({json.dumps(html)})")
        else:
            self.window.destroy()

    # placing ---------------------------------------------------------------

    def fit(self, height: float) -> None:
        self.height = max(self.height, height) if self.at else height  # don't jump about while flipping
        self.place()

    def place(self) -> None:
        self.hwnd = self.hwnd or self.window.native.Handle.ToInt64()
        scale = (u32.GetDpiForWindow(self.hwnd) or 96) / 96
        pos, spot = load_state()["pos"] or (self.placed if self.visible else None), None
        w = round(WIDTH * scale)
        if pos:  # the top bar must still be on a screen that is plugged in
            spot = u32.MonitorFromPoint(wintypes.POINT(int(pos[0]) + w // 2, int(pos[1]) + 12), 0)
        area = monitor(spot or u32.MonitorFromPoint(wintypes.POINT(0, 0), 1)).rcWork
        w = min(w, area.right - area.left)
        h = min(round(self.height * scale), area.bottom - area.top)
        if spot:
            x, y = int(pos[0]), max(area.top, min(int(pos[1]), area.bottom - h))
        else:
            x, y = (area.left + area.right - w) // 2, (area.top + area.bottom - h) // 2
        u32.SetWindowPos(self.hwnd, None, x, y, w, h, 0x0014)  # no activate, keep order
        self.placed = (x, y)
        self.show()

    def show(self) -> None:
        """Appear unless a full-screen app is on. Once visible, only tearing off removes the sheet."""
        if not self.visible and not fullscreen():
            u32.ShowWindow(self.hwnd, 4)  # without activating
            u32.SetWindowPos(self.hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0013)  # on top, same place
            self.visible = True
            self.window.events.shown.set()  # the library refuses to close a window it never saw shown
            log.info("shown")

    def loop(self) -> None:
        started = time.time()
        while True:
            time.sleep(1)
            try:
                if not self.height:
                    if time.time() - started > 30:
                        log.error("the page never loaded")
                        self.window.destroy()
                        return
                    continue
                self.show()
                r = window_rect(self.hwnd)
                if self.visible and (r.left, r.top) != self.placed and not u32.GetAsyncKeyState(1) & 0x8000:
                    self.placed = (r.left, r.top)
                    with changing_state() as s:
                        s["pos"] = list(self.placed)
                self.refresh()
                if not self.html:
                    return
            except Exception:  # noqa: BLE001
                log.exception("window loop")


def show_window() -> None:
    if not claim("window"):
        return
    import webview
    v = View()
    v.html = v.build()
    if not v.html:
        return
    v.window = webview.create_window("Morning sheet", html=render.document(v.html), js_api=Api(v), width=WIDTH,
                                     height=880, frameless=True, easy_drag=False, focus=False,
                                     hidden=True, resizable=False, background_color="#FBFBF8")
    # The library's Show() and on_top=True both take keyboard focus for a moment, even with focus=False.
    # View.show() puts the window on top instead.
    from webview.platforms import winforms

    class QuietForm(winforms.BrowserView.BrowserForm):
        def Show(self):  # noqa: N802
            u32.ShowWindow(self.Handle.ToInt64(), 4)

    winforms.BrowserView.BrowserForm = QuietForm
    webview.start(v.loop, private_mode=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--window", action="store_true", help="show the sheet that is waiting (used by the watcher)")
    args = ap.parse_args()
    HOME.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[
        logging.handlers.RotatingFileHandler(HOME / ("window.log" if args.window else "watcher.log"),
                                             maxBytes=1_000_000, backupCount=1, encoding="utf-8")])
    try:
        show_window() if args.window else watch()
    except Exception:  # noqa: BLE001
        log.exception("stopped")
        raise


if __name__ == "__main__":
    main()
