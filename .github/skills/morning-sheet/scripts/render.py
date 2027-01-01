"""Turn a morning's data into the tear-off sheet. All note text is escaped."""
from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from html import escape
from pathlib import Path
from urllib.parse import quote, urlsplit

from collect import plain

TEMPLATE = Path(__file__).with_name("template.html")
SHOWN = 5
# Status in predictions.json: heading, the label on each row, what the group means.
GROUPS = [
    ("resolved-true", "Right", "Right", ""),
    ("resolved-false", "Wrong", "Wrong", ""),
    ("open", "Open", "Open", "Not judged yet, soonest due first."),
    ("expired", "Expired", "Expired", "Long past due with no sign either way."),
    ("unverifiable", "Couldn’t be checked", "Unclear", "The due date came, but your notes don’t settle it."),
    ("untestable", "Too vague to judge", "Too vague", "No checkable outcome or date."),
]
NB_HYPHEN = "\u2011"  # keeps "sign-ins" on one line in the headline


def e(s) -> str:
    return escape(str(s or ""), quote=True)


def safe_url(url: str | None, vault_name: str) -> str | None:
    """Only web links and links into this vault may be opened."""
    if not url or any(ord(c) < 33 for c in url):
        return None
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    if p.scheme in ("http", "https") and p.hostname:
        return url
    if url.startswith(f"obsidian://open?vault={quote(vault_name, safe='')}&file="):
        return url
    return None


def clock(iso: str) -> str:
    t = dt.datetime.fromisoformat(iso)
    return f"{t.hour % 12 or 12}:{t:%M} {'am' if t.hour < 12 else 'pm'}"


def short_date(iso: str) -> str:
    d = dt.date.fromisoformat(iso[:10])
    return f"{d:%b} {d.day}"


class Page:
    def __init__(self, vault_name: str, name: str = "", todo_url: str = ""):
        self.vault, self.name, self.todo_url = vault_name, name, todo_url

    def link(self, url, text, cls="") -> str:
        url = safe_url(url, self.vault)
        c = f' class="{cls}"' if cls else ""
        return f'<a{c} href="{e(url)}">{e(text)}</a>' if url else f"<span{c}>{e(text)}</span>"

    find = staticmethod(lambda name: name)      # week() swaps in a lookup of real note paths

    def note_link(self, name, label=None) -> str:
        name = name.split("#")[0].strip()
        m = re.match(r"(\d{4}-\d\d-\d\d)(?: - (.+))?$", name)
        try:
            label = label or (m and (m[2] or short_date(m[1]))) or name
        except ValueError:
            label = name
        return self.link(f"obsidian://open?vault={quote(self.vault, safe='')}&file={quote(self.find(name), safe='')}", label, "cite")

    def rich(self, text) -> str:
        """Note text as HTML: escaped, with its links, bold and italics kept."""
        links: list[str] = []

        def keep(m) -> str:
            links.append(self.note_link(m[1], m[2]) if m[1] else self.link(m[4], m[3]))
            return f"\0{len(links) - 1}\0"
        s = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]|\[([^\]]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)", keep,
                   str(text or "").replace("\0", ""))
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", e(s), flags=re.S)
        s = re.sub(r"(?<![\w*])([*_])(?=\S)(.+?)(?<=\S)\1(?![\w*])", r"<i>\2</i>", s, flags=re.S)
        return re.sub("\0(\\d+)\0", lambda m: links[int(m[1])], s.replace("`", ""))

    def sec(self, title, body, url=None, label="", tab="") -> str:
        a = (f'<button class="goto" data-tab="{tab}">{e(label)}</button>' if tab
             else self.link(url, label, "open") if url else "")
        return f"<section><header><h2>{e(title)}</h2>{a}</header>{body}</section>"

    def items(self, rows) -> str:
        return "<ul class='list'>" + "".join(
            f"<li>{self.link(r.get('url'), r['title'])}<small>{e(r['detail'])}</small></li>" for r in rows) + "</ul>"

    @staticmethod
    def note(text) -> str:
        return f"<p class='empty'>{e(text)}</p>"

    @staticmethod
    def flip(kind, nav) -> str:
        """Arrows to the sheets before and after, and a way over to the other kind."""
        if not nav:
            return ""

        def arrow(way, date) -> str:
            if not date:
                return "<span></span>"
            text = f"‹ {short_date(date)}" if way == "prev" else f"{short_date(date)} ›"
            name = f"{'Earlier' if way == 'prev' else 'Later'} {kind}, {short_date(date)}"
            return f'<button data-go="{kind}" data-to="{e(date)}" data-way="{way}" aria-label="{e(name)}">{e(text)}</button>'
        other = "week" if kind == "day" else "day"
        cross = (f'<button class="cross" data-go="{other}" data-to="{e(nav["other"])}" data-way="other">'
                 f'{"Weekly" if other == "week" else "Daily"} sheets</button>' if nav["other"] else "")
        return f'<nav class="flip" aria-label="Other sheets">{arrow("prev", nav["prev"])}{arrow("next", nav["next"])}{cross}</nav>'

    @staticmethod
    def missing(what, latest) -> str:
        last = f" The latest is from {short_date(latest)}." if latest else ""
        return f"<p class='gone'>{e(what)}{e(last)}</p>"

    @staticmethod
    def sheet(cls, date, num, top, bottom, ran, lead, main, side, btn, note, tabs=(), nav=None, past=False) -> str:
        if past:
            foot = '<button class="home">Back to today</button><p>An earlier sheet, to read only.</p>'
        else:
            foot = f'<button class="tear">{e(btn)}</button><p>{e(note)}</p>'
        r = "".join(f'<li class="{c}"><span>{e(a)}</span><span>{e(b)}</span></li>' for a, b, c in ran)
        page = f'<div class="lead">{lead}</div><div class="main">{main}</div><div class="side">{side}</div>'
        if tabs:
            tabs = [("week", "The week" if past else "This week", page), *tabs]
            buttons = "".join(f'<button role="tab" id="t-{i}" data-tab="{i}" aria-controls="p-{i}" aria-selected="{str(not n).lower()}"'
                          f'{" tabindex=-1" if n else ""}>{e(name)}</button>' for n, (i, name, _) in enumerate(tabs))
            page = (f'<div class="pages"><div class="tabs" role="tablist" aria-label="Weekly brain">{buttons}</div><div class="stage">'
                    + "".join(f'<div class="page {i}" role="tabpanel" id="p-{i}" aria-labelledby="t-{i}" tabindex="0"'
                              f'{" inert" if n else ""}>{body}</div>' for n, (i, _, body) in enumerate(tabs)) + "</div></div>")
        return (f'<article class="sheet {cls}" data-kind="{cls}" data-date="{e(date)}" aria-label="{e(top)} {e(bottom)}">'
                f'<div class="bind pywebview-drag-region"></div><div class="body">'
                f'<aside><div class="pywebview-drag-region"><p class="dow">{e(top)}</p><p class="num">{e(num)}</p>'
                f'<p class="mon">{e(bottom)}</p></div>{Page.flip(cls, nav)}<ul class="ran">{r}</ul>'
                f'<div class="foot">{foot}</div></aside>'
                f'{page}</div></article>')

    # -- daily --------------------------------------------------------------

    def _tasks(self, rows, hidden, past=False) -> str:
        rows = [r for r in rows if r["key"] not in hidden]
        if not rows:
            return self.note("Nothing that day." if past else "Nothing left here.")
        out = []
        for n, r in enumerate(rows):
            since = f" Open since {short_date(r['ongoing'])}." if r.get("ongoing") else ""
            if past:
                out.append(f'<li class="was{" more" if n >= SHOWN else ""}"><b>{e(r["title"])}</b>'
                           f'<small>{e(r["detail"] + since)}</small></li>')
                continue
            out.append(f'<li class="task{" more" if n >= SHOWN else ""}" data-hide="{e(r["key"])}"><label><input type="checkbox">'
                       f'<span><b>{e(r["title"])}</b><small>{e(r["detail"] + since)}</small></span></label>'
                       f'<button class="undo">Undo</button></li>')
        n = len(rows) - SHOWN
        more = f"<button class='showmore' data-n='{n}'>Show {n} more</button>" if n > 0 else ""
        return f"<ul class='tasks{' read' if past else ''}'>{''.join(out)}</ul>{more}"

    def _todos(self, todos, done) -> str:
        def row(t, ticked):
            sub = f"<small>{e('; '.join(plain(s.lstrip('-* ')) for s in t['sub']))}</small>" if t["sub"] else ""
            tag = "In progress: " if t["column"] == "In Progress" else ""
            return (f'<li class="task{" done" if ticked else ""}" data-todo="{e(t["id"])}"><label>'
                    f'<input type="checkbox"{" checked disabled" if ticked else ""}><span>{e(tag + plain(t["text"]))}{sub}</span></label>'
                    f'<button class="undo">Undo</button></li>')
        if todos is None:
            return self.missing("The to-do list couldn't be read.", None)
        rows = [row(t, False) for t in todos] + [row(t, True) for t in done]
        return f"<ul class='tasks tight'>{''.join(rows)}</ul>" if rows else self.note("Nothing open.")

    def day(self, data: dict, hidden=(), todos=None, done=(), nav=None, past=False) -> str:
        v, email, res, pods = data["view"], data["email"], data["research"], data["podcasts"]
        d = dt.date.fromisoformat(data["date"])
        ok = lambda s: s["status"] == "ok"  # noqa: E731
        # An old note may have been moved or edited since, so its time only counts if it is from that day.
        clock = lambda t: globals()["clock"](t) if not past or t[:10] == data["date"] else "in"  # noqa: E731
        ran = [("Research", clock(res["written"]) if ok(res) else "missing", "" if ok(res) else "bad"),
               ("Podcasts", f"{len(pods['new'])} new" if pods["new"] else "none new" if ok(pods) else "missing",
                "" if pods["new"] else "none" if ok(pods) else "bad"),
               ("Email", clock(email["written"]) if ok(email) else "missing", "" if ok(email) else "bad")]

        hello = "" if past else f"Good morning, {self.name}. " if self.name else "Good morning. "
        if v["lead"]:
            title = v["lead"]["title"]
            title = title if title[-1:] in ".!?…" else title + "."
            lead = (f"<h1>{e(hello + title.replace("-", NB_HYPHEN))}</h1><p>{e(v['lead']['detail'])} "
                    f"{self.link(email.get('url'), 'Read the email briefing')}</p>")
        elif ok(email) and email.get("unread"):
            lead = (f"<h1>{e(hello)}The email briefing has items this sheet couldn’t read.</h1>"
                    f"<p>{self.link(email['url'], 'Read the email briefing')}</p>")
        elif ok(email):
            lead = f"<h1>{e(hello)}Nothing in your email {'needed' if past else 'needs'} you.</h1><p>{self.link(email['url'], 'Read the email briefing')}</p>"
        elif past:
            lead = "<h1>No email briefing for this day.</h1>"
        else:
            lead = (f"<h1>{e(hello)}The email briefing hasn’t arrived.</h1>"
                    f"<p>It will be added here if it comes in today.</p>")

        if ok(email):
            tasks = self.note("Open the briefing to see them.") if email.get("unread") else self._tasks(v["actions"], hidden, past)
            main = self.sec("Needed you" if past else "Needs you", tasks, email["url"], "Email briefing")
            if v["replies"]:
                rows = "".join(f"<li><b>{e(r['title'])}</b><span>{e(r['detail'])}</span></li>" for r in v["replies"])
                main += self.sec("Were waiting for your reply" if past else "Waiting for your reply", f"<ul class='people'>{rows}</ul>")
        elif past:
            main = self.sec("Needed you", self.note("There’s no list without a briefing."))
        else:
            main = self.sec("Needs you", self.missing("No email briefing today.", email["latest"]))

        # The board only knows today's to-dos, so an earlier sheet has none.
        side = "" if past else self.sec("To-do list", self._todos(todos, done), self.todo_url, "Open list")
        if not ok(pods):
            side += self.sec("Podcasts", self.missing("The podcast list couldn't be read.", None))
        elif past and not pods["new"]:
            side += self.sec("Podcasts", self.note("Nothing transcribed that night."))
        else:
            intro = "" if pods["new"] else self.note("Nothing transcribed last night. Your latest two:")
            shown = v["podcasts"][:4]
            rest = len(v["podcasts"]) - len(shown)
            tail = self.note(f"And {rest} more in Obsidian.") if rest else ""
            side += self.sec("Podcasts", intro + self.items(shown) + tail)
        gone = ("" if ok(res) else self.missing("No daily research for this day.", None) if past
                else self.missing("No daily research today.", res["latest"]))
        if past and ok(res) and not v["reading"]:
            gone = self.note("Nothing to pick out here. The full note has the rest.")
        side += self.sec("Worth reading", gone + (self.items(v["reading"]) if v["reading"] else ""),
                         res.get("url"), "Daily research")
        return self.sheet("day", data["date"], d.day, f"{d:%A}", f"{d:%B} {d.year}", ran, lead, main, side,
                          "Tear off today", "Stays here until you do. The next sheet comes tomorrow morning.", nav=nav, past=past)

    # -- weekly -------------------------------------------------------------

    def essay(self, paras, url) -> str:
        more = f"<p class='src'>{self.link(url, 'Open the weekly report')}</p>"
        if not paras:
            what = "The weekly report couldn’t be read." if paras is None else "This report has no Zeitgeist essay."
            return "<h1>Zeitgeist</h1>" + self.missing(what, None) + more
        head = re.fullmatch(r"\*\*([^*]+)\*\*", paras[0])
        title = f"<h1>{self.rich(head[1])}</h1>" if head else "<h1>Zeitgeist</h1>"
        body = "".join(f"<h2>{self.rich(p.lstrip('# '))}</h2>" if p.startswith("#") else f"<p>{self.rich(p)}</p>"
                       for p in (paras[1:] if head else paras))
        return f"{title}<div class='essay'>{body}</div>{more}"

    def predictions(self, preds, today: dt.date, past=False) -> str:
        if preds is None:
            return "<h1>Predictions</h1>" + self.missing("The predictions file couldn’t be read.", None)
        if not preds:
            return "<h1>Predictions</h1>" + self.note("None recorded yet.")
        who = lambda p: re.sub(r"\s*\(.*?\)", "", str(p.get("who") or "")).strip() or "Unknown"  # noqa: E731
        count = Counter(p.get("status") or "open" for p in preds)
        right, judged = count["resolved-true"], count["resolved-true"] + count["resolved-false"]
        won = Counter(who(p) for p in preds if p.get("status") == "resolved-true")
        tried = won + Counter(who(p) for p in preds if p.get("status") == "resolved-false")
        score = f"{right} of {judged} judged calls were right ({right / judged:.0%})." if judged else "No calls judged yet."
        known = {g[0] for g in GROUPS}
        groups = GROUPS + [(s, s.capitalize(), s.capitalize(), "") for s in sorted(count) if s not in known]
        tally = "".join(f"<li><b>{count[s]}</b> {e(name)}</li>" for s, name, _, _ in groups if count[s])

        def day(iso):
            try:
                return dt.date.fromisoformat(str(iso or "")[:10])
            except ValueError:
                return None

        def date(d) -> str:
            return f"{d:%b} {d.day}" + (f", {d.year}" if d.year != today.year else "")

        def row(p, label) -> str:
            due, done, cls = day(p.get("due")), day(p.get("resolved_date")), p.get("status") or "open"
            if cls == "open":
                when = f"Due {date(due)}" if due else "No due date"
                if due and due < today:
                    label, cls = "Overdue", "overdue"
                elif due and (due - today).days <= 30:
                    label, cls = "Due soon", "soon"
            else:
                when = f"Judged {date(done)}" if done else ""
            name, n = who(p), int(p.get("corroborations") or 0)
            facts = [e(str(p.get("who") or "Unknown"))]
            if tried[name]:
                facts.append(f"{won[name]} of {tried[name]} judged calls right")
            if n:
                facts.append(f"backed up {'once' if n == 1 else f'{n} times'} since")
            if p.get("source_note"):
                facts.append("from " + self.note_link(str(p["source_note"])))
            elif p.get("source_url"):
                facts.append(self.link(p["source_url"], "post"))
            why = p.get("resolution_note")
            why = f"<small class='why'>{self.rich(why)}</small>" if why else ""
            return (f"<li><span class='rate {e(cls)}'><b>{e(label)}</b><small>{e(when)}</small></span>"
                    f"<div><p>{self.rich(p['prediction'])}</p>{why}<small>{'; '.join(facts)}</small></div></li>")

        out = []
        for s, name, label, about in groups:
            rows = [p for p in preds if (p.get("status") or "open") == s]
            if not rows:
                continue
            if s == "open":
                rows.sort(key=lambda p: day(p.get("due")) or dt.date.max)
            else:
                rows.sort(key=lambda p: day(p.get("resolved_date")) or dt.date.min, reverse=True)
            out.append(f"<section><header><h2>{e(name)} ({len(rows)})</h2></header>{self.note(about) if about else ''}"
                       f"<ul class='preds'>{''.join(row(p, label) for p in rows)}</ul></section>")
        stand = self.note("As they stand today, not as they stood that week.") if past else ""
        return f"<h1>{e(score)}</h1>{stand}<ul class='tally'>{tally}</ul>{''.join(out)}"

    def week(self, data: dict, day_below: bool = True, extra: dict | None = None, today: dt.date | None = None,
             nav=None, past=False) -> str:
        extra = extra or {"essay": None, "predictions": None}
        self.find = extra.get("find") or (lambda name: name)
        v, url, this = data["view"], data["url"], "that" if past else "this"
        end = dt.date.fromisoformat(data["date"])
        start = end - dt.timedelta(days=6)
        span = (f"{start:%B} {start.day}–{end.day}" if start.month == end.month
                else f"{start:%b} {start.day} – {end:%b} {end.day}")
        ran = [(k, x, "") for k, x in (("Notes read", data["notes"]), ("Theses", data["theses"]),
                                       ("Cost", data["cost"])) if x]
        if v["one"]:
            t, n = v["one"]["title"], data["one_thing_weeks"]
            again = f" {'That was' if past else 'This is'} week {n} of asking." if n > 1 else ""
            lead = f"<h1>One thing {this} week: {e(t[:1].lower() + t[1:] if t[1:2].islower() else t)}</h1><p>{e(v['one']['detail'] + again)} "
        else:
            lead = "<h1>Your week in notes</h1><p>"
        lead += self.link(url, "Read the full digest") + "</p>"

        top = max((r["n"] for r in v["evidence"]), default=1)
        bars = "".join(f'<li><span>{e(r["title"])}</span><i style="--w:{r["n"] / top * 100:.0f}%"></i><em>{r["n"]}</em></li>'
                       for r in v["evidence"])
        main = self.sec("Where the evidence went", f"<p class='cap'>New supporting links {this} week, by thesis</p>"
                        f"<ul class='bars'>{bars}</ul>" if bars else self.note(
                            f"No thesis gained links {this} week." if data["theses"] or not past
                            else "This report didn’t count links by thesis."),
                        url, f"All {data['theses']} theses" if data["theses"] else "All theses")
        if v["blindspots"]:
            rows = "".join(f"<li><b>{e(r['title'])}</b><small>"
                           f"{e(('Open since ' + r['since_text'] + '. ') if r.get('since_text') else '')}{e(r['detail'])}</small></li>"
                           for r in ({**b, "since_text": short_date(b["since"]) if b.get("since") else ""}
                                     for b in v["blindspots"]))
            main += self.sec("Blindspots", f"<ul class='spots'>{rows}</ul>")
        side = ""
        if v["idea"]:
            side += self.sec("The big idea", f"<blockquote>{e(v['idea']['title'])}</blockquote>"
                             + self.note(v["idea"]["detail"]), label="Read the essay", tab="zeitgeist")
        if data["topics"]:
            rows = "".join(f"<tr><td>{e(t['name'])}</td><td>{t['before']}</td><td>{t['now']}</td></tr>" for t in data["topics"])
            side += self.sec("Topics heating up", "<table><thead><tr><th>Topic</th><th>Before</th><th>Now</th></tr></thead>"
                             f"<tbody>{rows}</tbody></table>" + self.note("Notes saved: 5–8 weeks ago, then the last 4 weeks."))
        judged = data["right"] + data["wrong"]
        said = [f"{data['right']} of {judged} judged calls were right"] if judged else []
        said += [f"{data['open']} are open"] if data["open"] else []
        due = "".join(f"<li><span class='when'>{e(short_date(r['due']))}</span> {e(r['title'])}</li>" for r in v["due"])
        if said or due:
            side += self.sec("Predictions", self.note(", ".join(said) + "." + (" Due next:" if due else ""))
                             + (f"<ul class='list plain'>{due}</ul>" if due else ""), label="All predictions", tab="predictions")
        return self.sheet("week", data["date"], end.isocalendar().week, "Week", span, ran, lead, main, side,
                          "Tear off the week", "Today’s sheet is underneath." if day_below else
                          "Stays here until you do. The next sheet comes tomorrow morning.",
                          [("zeitgeist", "Zeitgeist", self.essay(extra["essay"], url)),
                           ("predictions", "Predictions", self.predictions(extra["predictions"], today or end, past))],
                          nav=nav, past=past)


def document(sheets: str) -> str:
    return TEMPLATE.read_text(encoding="utf-8").replace("<!--SHEETS-->", sheets)
