---
name: podcast-to-obsidian
description: Podcast → transcript → Obsidian pipeline. Detects new episodes via Spotify MCP, downloads audio via RSS, transcribes locally with faster-whisper, generates structured Obsidian notes with summaries, key ideas, quotes, and backlinks. Manifest tracks processed episodes to avoid duplicates. Use when user says "podcast", "transcribe episode", "podcast-to-obsidian", or any podcast/transcript workflow.
argument-hint: process podcasts, transcribe episode, check new episodes
user-invocable: true
disable-model-invocation: true
metadata:
  author: 0xrabbidfly
  version: "1.4.0"
---

# Podcast → Transcript → Obsidian

## Purpose

Manual-trigger pipeline that detects new podcast episodes via Spotify MCP,
downloads audio via RSS enclosures, transcribes locally using faster-whisper,
and generates structured Obsidian notes with summaries, key ideas, quotes,
and backlinks.

## When to Use

| Trigger | Action |
|---------|--------|
| "podcast to obsidian" | Full pipeline — detect, download, transcribe, write |
| "check new episodes" | Detection only — show what's new |
| "transcribe podcast" | Process a specific episode or show |
| "add podcast show" | Register a new show in the manifest |
| "list podcast shows" | Show all tracked shows and episode counts |
| `--url <web video URL>` | One-off mode: transcribe a single X/YouTube/Vimeo/etc. video via yt-dlp (no manifest, no RSS) |

## Prerequisites

- **Spotify MCP** configured in VS Code (see Setup section below) — only for podcast detection mode
- **Obsidian** running with CLI enabled (Settings → General → CLI)
- **faster-whisper** installed (`pip install faster-whisper`)
- **feedparser** installed (`pip install feedparser`)
- **yt-dlp + ffmpeg** for `--url` mode (`pip install yt-dlp`, plus ffmpeg on PATH)
- Python 3.10+

## Quick Start

```powershell
# Full pipeline — detect, download, transcribe, write to vault
python .github/skills/podcast-to-obsidian/scripts/pipeline.py

# Check for new episodes only (no download/transcribe)
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --check-only

# Process a specific show
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --show "Show Name"

# Dry run — downloads & transcribes but SKIPS vault write only
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --dry-run

# Process a single episode by title substring
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --episode "Nasdaq"

# Add a new show manually (without Spotify)
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --add-show --name "My Show" --rss "https://example.com/feed.xml"

# Keep audio files after run (default: purge after success)
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --keep-audio

# List all tracked shows
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --list-shows

# Transcription model selection (default: large-v3)
# Use --model base only when speed matters more than accuracy; it garbles
# proper nouns badly and those errors propagate into the generated note.
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --model base

# Retry failed episodes
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --retry-failed

# URL mode — one-off clip from X / YouTube / Vimeo / etc. (uses yt-dlp, bypasses manifest)
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --url "https://x.com/handle/status/123/video/1"

# URL mode + custom folder + title override
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --url "https://youtu.be/abc" --clips-folder "Clips" --title "My Clean Title"
```

## Pipeline Flow

```
1. DETECT    → Spotify MCP or fetch_webpage scrapes episode metadata
2. DIFF      → Compare episode IDs against manifest (skip processed)
3. CONFIRM   → Show user what's new, ask which to process
4. DOWNLOAD  → Fetch audio via RSS <enclosure> URL → .work/audio/
5. TRANSCRIBE → faster-whisper (local GPU/CPU) → .work/transcripts/
6. GENERATE  → AI summary (Claude CLI / OpenAI) + structured note (automatic)
7. WRITE     → Obsidian skill pipes note to vault
8. MANIFEST  → Update manifest only after successful write
9. CLEANUP   → Purge .mp3 audio files + intermediate build artifacts
10. SYNC     → Leave Obsidian running so Sync can push the new notes
```

### Step 10 — SYNC: hand the notes to Obsidian Sync

Notes are written to the vault filesystem, and Obsidian Sync only pushes while
the desktop app runs. A 02:30 scheduled run finds the app closed, so without
this step the notes stay on the machine that wrote them — and a phone opening a
deep link to one gets "file not found", correctly, because the file is not
there. That is precisely what happened on 2026-09-19.

`hand_off_to_sync()` runs after the writes and prints one `[sync]` line. It is
skipped on `--dry-run` and when nothing was written, never raises, and gives
Sync a *window* rather than a guarantee — do not report a push as confirmed on
the strength of it. Set `OBSIDIAN_AUTOLAUNCH=0` to keep the app closed and
accept the lag.

### Step 1 — DETECT: Fallback Detection

Spotify MCP (`SpotifyGetInfo`) **does not support episode URIs** — it returns
"Unknown qtype episode". When given a Spotify episode URL:

1. Try Spotify MCP first (may work for show-level queries)
2. If it fails, use `fetch_webpage` on the Spotify episode URL to scrape:
   - Episode title, show name, publish date, duration, description
3. Match the episode to a tracked show in `config.json` via show name
4. Use the show's RSS feed to find the audio enclosure URL

### Step 6 — GENERATE: Structured Note from Transcript

**Long transcripts are chunked, never truncated.** Each backend used to slice
the transcript to its first 12,000 words, so a 2h45m episode (~29k words) was
summarized from its first 41% and the back half silently vanished from the
note. Now `note_generator` splits anything over ~9k words into overlapping
segments, extracts per-segment notes (the map phase), then synthesizes them
into the final summary (the reduce phase). Requested item counts also scale
with runtime — a three-hour panel show asks for ~22-32 key ideas and 6-7 deep
dives, where a 20-minute interview asks for far fewer.

If a segment fails, the whole backend is abandoned rather than producing a
summary with a hole in it. The parsed result is validated for required keys
before use, so a response cut off by an output-token limit can no longer be
salvaged into a quietly incomplete note.

**This step is automatic.** `step_generate_notes()` resolves a summary in this
order and writes the note itself:

1. A pre-generated summary at `.work/summaries/<transcript-stem>.json`, if the
   orchestrator wrote one
2. Otherwise `generate_ai_summary()` — Claude CLI first, then the OpenAI API
   (`OPENAI_API_KEY`)
3. If neither is available the episode is **failed, not skeleton-written** —
   pass `--no-ai` explicitly if you actually want a template-only note

The pipeline then writes the note to the vault and updates the manifest. A
normal run needs no agent intervention.

#### When an agent IS in the loop

An orchestrating agent adds value by **auditing the generated note against the
transcript**, not by regenerating it. Do not write a second note — the manifest
is already marked `completed` and the vault file already exists. Instead:

1. Read the generated note and the full transcript
2. Spot-check the back third. Chunked summarization means the model now sees
   the whole episode, so wholesale gaps should be gone — but verify, since
   this is where failures historically showed up
3. Verify speaker attribution on quotes (small models produce bare or wrong
   first names, and panel shows referred to only by first name — "Alex",
   "Dave" — need resolving to full names for the `[[People/...]]` links)
4. Verify `[[People/...]]` links resolve to real people, not homophones
5. Patch gaps in place with targeted edits

Alternatively, pre-generate the summary yourself into
`.work/summaries/<transcript-stem>.json` **before** running the pipeline, and
it will be used verbatim.

#### Writing a note by hand (fallback only)

1. Read the full transcript from `.work/transcripts/<YYYY-MM-DD> - <Title>.txt`
2. Identify speakers, key themes, and structure
3. Write the note following the **Obsidian Note Structure** template above:
  - Frontmatter with tags, show, episode, dates, `source: podcast-to-obsidian`, and `spotify_url` when available
  - Keep the episode title unsanitized inside the note; sanitize only the filename/path
  - TL;DR as an Obsidian abstract callout
  - Key Ideas as a numbered list with bolded labels and explanations
   - Deep Dives (3-5 mini-essays on the most important/surprising concepts — analysis, implications, connections, what wasn't said. NOT a summary rehash.)
   - Actionable Takeaways (checkbox items)
  - Memorable Quotes as quote callouts with speaker attribution
   - People & Topics (wiki-links: `[[People/Name]]`, `[[Topics/Topic]]`, `[[Companies/Org]]`)
  - Use the same section separators and layout as the generated final notes in `.work/notes/`
4. Pipe the note to the obsidian skill:
   ```powershell
   $noteContent = @'
   <generated note content>
   '@ | python .github/skills/obsidian/scripts/obsidian.py create --path "Podcasts/<Show>/<YYYY-MM-DD> - <Title>.md"
   ```
5. Verify the write through the Obsidian wrapper instead of writing directly to the vault filesystem:
  ```powershell
  python .github/skills/obsidian/scripts/obsidian.py read --path "Podcasts/<Show>/<YYYY-MM-DD> - <Title>.md"
  ```

## URL Mode (one-off clips)

For single web videos that aren't tracked podcast episodes (X tweets,
YouTube videos, Vimeo clips, etc.), use `--url` to bypass RSS detection
and the manifest:

```powershell
python .github/skills/podcast-to-obsidian/scripts/pipeline.py --url "<web video URL>"
```

**How it differs from podcast mode:**

| Aspect | Podcast mode | URL mode (`--url`) |
|--------|-------------|--------------------|
| Source | RSS feed enclosure | yt-dlp (X, YouTube, Vimeo, …) |
| Detection | Spotify MCP / RSS poll | Direct URL |
| Manifest | Tracks episodes by show | Skipped — no manifest write |
| Show grouping | `Podcasts/<Show>/` | `<clips_folder>/<platform> — @<handle>/` |
| Default folder | `Podcasts` | `Clips` |
| Filename | `YYYY-MM-DD - <Episode Title>.md` | `YYYY-MM-DD - <Derived Title>.md` |
| Note frontmatter | `source: podcast-to-obsidian` | adds `source_url: "<original URL>"` |

**Title derivation:** yt-dlp doesn't expose a clean title for X tweets — it
uses the tweet description. The pipeline auto-derives a note title by
stripping the `<uploader> -` prefix, dropping trailing `t.co/...` links,
and keeping the first sentence (~100 chars). Use `--title` to override.

**Source label / folder:** auto-derived from extractor + uploader, e.g.
`X — @servasyy_ai`, `YouTube — @somechannel`. Override with `--show-name`.

**Playlists (X tweets with multiple videos):** the pipeline always picks
the first video. There's no equivalent of `/video/N` selection — re-run
with a more specific URL if needed.

**URL-mode flags:**

| Flag | Purpose |
|------|---------|
| `--url <URL>` | The web video URL (required to trigger URL mode) |
| `--clips-folder <name>` | Vault subfolder (default: `Clips`) |
| `--show-name <label>` | Override the auto-derived `Platform — @handle` folder |
| `--title <text>` | Override the auto-derived note title |
| `--check-only` | Download + report metadata, skip transcription |
| `--transcribe-only` | Download + transcribe, skip note + write |
| `--dry-run` | Run everything except the Obsidian write |
| `--model <size>` | Whisper model (base / large-v3 / …) |
| `--no-ai` | Skip AI summary and intentionally write a template-only skeleton note |
| `--keep-audio` | Don't purge the .mp3 after success |

## New Releases Only

**The pipeline never walks backwards into a show's archive.** Backfill is a
deliberate manual act, never something a scheduled run starts doing on its own.

Two gates apply together during detection:

| Gate | Source | Purpose |
|------|--------|---------|
| **Release watermark** | `shows.<id>.latest_published` in the manifest | Newest publish date successfully processed. Anything at or below it is historical, even if it never reached the manifest |
| **Age cutoff** | `max_age_days` (default 30) | An episode from three months ago is still historical even if it is technically "newer than" a stale watermark |

The watermark advances **only on `status: completed`** — a failed episode must
not raise the bar, or its retry would be filtered out as historical next run.

Episodes with **no publish date** in the feed are skipped while gating is
active: recency can't be established, so they can't be confirmed as new
releases. (Undated entries previously bypassed every gate silently.)

### Drawing a line in the sand

```powershell
# Everything currently in every feed becomes historical.
# Only genuinely future releases are auto-fetched from here on.
python .../pipeline.py --set-watermark today

# Or per show, or to a specific date
python .../pipeline.py --set-watermark 2026-07-18 --show "Bankless"
```

`--set-watermark` never *lowers* an existing watermark unless `--force` is
given, so it can't silently re-open a backlog you already closed.

### Manual backfill

```powershell
# Consider episodes published on or after a date, ignoring the watermark
python .../pipeline.py --backfill-since 2026-06-01 --show "Bankless"

# Target one specific episode
python .../pipeline.py --backfill-since 2026-06-01 --episode "Nasdaq"

# Everything in the detection window, no date gate at all
python .../pipeline.py --ignore-watermark --show "Naval" --max-episodes 1
```

Backfill still respects `max_episodes`, so a large archive drains in
controlled batches rather than all at once.

### Order of play: oldest first, one per show per round

Two rules govern which pending episodes a capped run actually processes.

**Within a show, oldest first.** Feeds arrive newest-first and every cap keeps
the head of the list, while the watermark advances to `max(published)`. Taking
the newer of two new episodes therefore moved the watermark past the older one,
which then read as historical on every future run — a silent, permanent loss.
Oldest-first makes the watermark advance one step at a time, so an episode a
cap defers is still ahead of the watermark next run.

**Across shows, round-robin.** `--global-max-episodes` used to be spent in
config order, so a show publishing five times a week could take the whole
budget and starve a weekly one indefinitely. `_fair_queue()` hands out one
slot per show per round, visiting the show with the oldest pending release
first. A run prints `[fair-queue]` and `[defer]` lines showing the split.

Deferral is still not free: an episode held back long enough crosses
`max_age_days` and drops out of detection. Any deferred episode within 7 days
of that cutoff prints an `[expiring]` warning naming the episode and the days
left, which is the only notice before it disappears.

### Adopting this on an existing manifest

```powershell
# Set each show's watermark from its newest COMPLETED episode
python .../pipeline.py --seed-watermarks
```

Use this when a manifest predates watermarks. It reprocesses nothing — it just
records where each show had already got to. Shows with no completed episodes
fall back to `max_age_days` on their first run.

| Config key | Default | Effect |
|-----------|---------|--------|
| `only_new_releases` | `true` | Master switch. Set `false` to disable both gates |
| `max_age_days` | 30 | Hard ceiling on episode age. `0` disables the age gate (watermark still applies) |

## Manifest

Persistent JSON file tracking all processed episodes.

**Location:** `config/podcast-manifest.json`

**Rules:**
- Spotify episode ID is the primary key (RSS-only entries are keyed by RSS GUID)
- Dedup matches by key, `rss_guid`/`spotify_id` field, **or** normalized title + published date — the same episode may be keyed by Spotify ID (Spotify detection) or RSS GUID (RSS detection), and a match on ANY of these means already processed. When diffing via Spotify MCP, compare title + published date against manifest entries, not just IDs.
- If a match exists → skip
- If not → process and append
- Manifest updated ONLY after successful Obsidian write
- Supports manual RSS-only entries (no Spotify ID required)
- **The pipeline git-commits the manifest itself** when a run changes it.
  Without this, every successful run permanently dirties the working tree and
  its diff gets swept into whatever unrelated commit lands next. The commit is
  deliberately narrow: it uses a pathspec so a staged index and other
  working-tree edits are left alone, it **never pushes**, and a git failure is
  logged rather than failing a run whose real work already succeeded. Opt out
  with `--no-commit-manifest`
- Each show carries `latest_published`, the release watermark (see **New Releases Only**). It advances only on `completed`, never on `failed`, and never moves backwards

## Obsidian Note Structure

Each episode produces a note at:
`Podcasts/<Show Name>/<YYYY-MM-DD> - <Episode Title>.md`

Filename rule:
- Use the episode's published date plus title
- Strip invalid filename characters `< > : " / \ | ? *` AND Obsidian
  wikilink-breaking characters `# ^ [ ]` (a `#` in the filename breaks
  the `[[path|label]]` links in the show index)
- Trim trailing `.` and space after stripping
- Truncate the title portion to about 120 chars if needed
- Do not slugify the filename

The transcript is also written to the vault at
`Podcasts/<Show Name>/transcripts/<same filename>.md` (the Obsidian CLI
only creates `.md` notes) and that path is recorded in the manifest. If
the vault copy fails, the manifest records the real `.work` path instead
— never a path that does not exist.

```markdown
---
tags: [podcast, <show-slug>, <topic-tag-1>, <topic-tag-2>]
type: podcast-note
show: "<Show Name>"
episode: "<Episode Title>"
published: YYYY-MM-DD
duration: "HH:MM:SS"
spotify_url: "<url>"
source: podcast-to-obsidian
created: YYYY-MM-DDTHH:MM:SSZ
---

# <Episode Title>

**Show:** [[<parent folder>/<Show Name>]] · 📅 YYYY-MM-DD · ⏱ HH:MM:SS
<!-- parent folder is `podcasts_folder` in podcast mode and `clips_folder`
     in URL mode — it must match where the note is written or the link
     dead-ends. Passed to generate_note() as `parent_folder`. -->

---

> [!abstract]+ TL;DR
> <2-3 sentence summary>

---

## 💡 Key Ideas

1. **Idea 1** — explanation
2. **Idea 2** — explanation
3. ...

---

## 🧠 Deep Dives

### Concept Title

2-4 paragraph mini-essay analyzing this concept in depth —
implications, connections between ideas, what wasn't said,
why it matters beyond the podcast. Pick 3-5 of the most
important/surprising concepts. Do NOT repeat Key Ideas;
add new depth and perspective.

---

## ✅ Actionable Takeaways

- [ ] Action item 1
- [ ] Action item 2

---

## 💬 Key Quotes

> [!quote] "Quote text"
> — **Speaker Name**

---

## 🔗 People & Topics

**People:** [[People/<Name>]] · [[People/<Name 2>]]

**Topics:** [[Topics/<Topic>]] · [[Topics/<Topic 2>]]

**Companies:** [[Companies/<Org>]] · [[Companies/<Org 2>]]

---

## Transcript

<collapsible full transcript>
```

## Working Directory

**`work_dir` resolves against `SKILL_DIR`, not the current working directory
or the repo root.** With the default `.work`, everything lives under:

```
.github/skills/podcast-to-obsidian/.work/
├── audio/         # .mp3 (+ .part during download), purged after success
├── transcripts/   # raw .txt from whisper + .meta.json completion sidecars
├── summaries/     # optional pre-generated summary JSON (see Step 6)
├── notes/         # intermediate .final.md build artifacts
├── logs/          # timestamped run logs, newest 30 retained
├── last-run.json  # heartbeat; the next run warns if the gap exceeds 36h
├── sched-*.log    # detached/scheduled run output, newest 4 pairs retained
└── pipeline.lock  # PID lock held for the duration of a full run
```

`.work/transcripts/` keeps a `.meta.json` sidecar beside each transcript
recording completion **and** the repetition verdict (`loop_verdict`,
`loop_max_run`, `loop_ratio`). A transcript whose verdict is `corrupt` is
never reused by the "already transcribed, skip it" shortcut — otherwise a
rejected run would skip straight back to the file it had just refused.

Running `python .../pipeline.py` from the repo root does **not** create
`<repo>/.work` — look under the skill directory. This has cost debugging time
more than once.

## Configuration

Edit `scripts/config.json`:

| Key | Default | Description |
|-----|---------|-------------|
| `vault_path` | (auto-detect) | Path to Obsidian vault |
| `podcasts_folder` | `Podcasts` | Vault subfolder for notes |
| `transcripts_folder` | `transcripts` | Subfolder for raw transcripts |
| `whisper_model` | `large-v3` | faster-whisper model size. `base` is materially worse on proper nouns — see Known Issues |
| `whisper_device` | `auto` | `cpu`, `cuda`, or `auto` |
| `max_episodes` | 5 | Max new episodes **processed** per show per run |
| `detection_window` | 50 | Feed entries **scanned** for new episodes. Independent of `max_episodes` — keep it comfortably larger than a show's per-run publish rate |
| `audio_format` | `mp3` | Expected audio format |
| `note_template` | `default` | Note template name |

### Transcription vocabulary

`config/vocabulary.json` holds domain terms and is applied two ways:

- **`initial_prompt`** primes the Whisper decoder toward correct spellings
  (prevention). Add recurring hosts, guests, companies, and jargon here.
- **`corrections`** are word-boundary, case-insensitive replacements applied to
  the finished transcript (cure). Keep entries **phrase-scoped** — a bare
  single word like `opioid` or `England` must never be replaced, because both
  have legitimate uses in the same episodes.

Terms too ambiguous to auto-correct are parked under `_risky_not_applied` as
documentation rather than silently guessed at.

## Run Logs

Every invocation tees stdout **and** stderr to
`.work/logs/<YYYYMMDD-HHMMSS>.log`, including tracebacks, and prints the path
on exit. This is independent of shell redirection, so scheduled and detached
runs always leave a debuggable artifact. The newest 30 logs are kept.

Download progress renders as a live bar only when stdout is a TTY; redirected
output gets one line per 10% instead, which keeps logs small and readable.

## Spotify MCP Setup

### Step 1 — Create Spotify Developer App

1. Go to https://developer.spotify.com/dashboard
2. Create a new app
3. Note your **Client ID** and **Client Secret**
4. Set Redirect URI to `http://localhost:8888/callback`

### Step 2 — Install Spotify MCP Server

```powershell
# Clone and install
git clone <spotify-mcp-repo>
cd spotify-mcp
npm install
```

### Step 3 — Environment Variables

Add to your `.env` or system environment:
```
SPOTIFY_CLIENT_ID=<your-client-id>
SPOTIFY_CLIENT_SECRET=<your-client-secret>
SPOTIFY_REDIRECT_URI=http://localhost:8888/callback
```

### Step 4 — Register in VS Code

Add to `.vscode/settings.json` or user settings:
```json
{
  "mcp.servers": {
    "spotify": {
      "command": "node",
      "args": ["path/to/spotify-mcp/index.js"]
    }
  }
}
```

Restart VS Code after configuration.

## Known Issues

| Issue | Severity | Workaround |
|-------|----------|------------|
| Spotify MCP `SpotifyGetInfo` does not support episode URIs | **P0** | Use `fetch_webpage` on the Spotify episode URL to scrape metadata |
| `obsidian.com create` with stdin-piped content silently produces 0-byte files (RC 0, says "Overwrote") | **P0** | Write directly to vault filesystem via `Path.write_text()`, then verify with `obsidian.com file`. The Python wrapper `obsidian.py` also fails because its `run()` uses `stdin=subprocess.DEVNULL`. |
| `--dry-run` still downloads audio and runs transcription | **P1** | Use `--check-only` for true no-side-effects preview. `--dry-run` only skips vault write (Step 7). |
| AI summarization fails when neither Claude CLI nor OpenAI API is configured | **P1** | The pipeline fails that episode instead of silently writing a template-only note; install Claude CLI or set `OPENAI_API_KEY`. Pass `--no-ai` only if you truly want a skeleton note |
| Pipeline downloads all new episodes per show, not just the target | **P1** | Use `--episode "title substring"` to filter, or `--max-episodes 1` |
| Whisper repetition loops silently gut a transcript | **Fixed** | The decoder could latch onto its own last sentence and repeat it for minutes. One 78-minute episode came out 46% redundant — one sentence 97 times — and its note was written and marked `completed`. The word-count coverage check could not catch it, because the loop inflates the very count it measures. The worker now grades every transcript (`lib/loop_detect.py`), re-transcribes a flagged one with `condition_on_previous_text=False`, and the parent **fails the episode** rather than summarizing one that is still looping. `--scan-loops` audits the back catalogue |
| Small Whisper models mangle domain jargon and proper nouns | **P1** | Default model is now `large-v3`. `base` produced "opioid models" for "open-weight models" throughout an entire episode, which then propagated into the generated note. Extend `config/vocabulary.json` for show-specific names |
| Pipeline may exit with code 1 during large batch downloads | **P2** | Downloads and transcription now retry automatically (3x / 2x with backoff). Re-run with `--retry-failed` if they still fail |
| Two runs at once corrupt the manifest | **Fixed** | A PID lock at `.work/pipeline.lock` refuses a second concurrent run (exit code 75). Stale locks from killed runs are reclaimed automatically. `Manifest.save()` also re-reads and merges before writing, so no run can clobber another's episodes |
| Long episodes were summarized from their first 12k words only | **Fixed** | Transcripts are chunked and map-reduced. See Step 6 |
| Worker exit code ignored; "file exists" treated as success | **Fixed** | Completion is now decided by the worker's `__META__` marker, written only after the transcript is complete. A `.meta.json` sidecar records it, and the "already transcribed, skip" shortcut requires that sidecar — a transcript left by a killed run is redone, not trusted |
| Audio abandoned by a killed run was never cleaned up | **Fixed** | `sweep_orphan_audio()` runs at startup and removes audio and `.part` files older than 24h, across all audio formats. `--purge-orphans` ignores the age check |
| Feeds served as ISO-8859-1/cp1252 got mojibake titles | **Fixed** | `rss._decode_feed()` honours the declared charset and treats ISO-8859-1 as cp1252 (the HTML5 rule), so curly apostrophes survive instead of becoming U+FFFD. Pre-existing `?Ts` artifacts in the manifest are historical and unaffected |
| Every run's whisper worker exited 0xC0000409 | **Fixed** | ctranslate2's destructor ran against a CUDA context the interpreter had already started dismantling, so *every* transcription hit the "teardown crash" path and a real crash was indistinguishable from the normal one. The worker now frees the model, collects, and leaves via `os._exit(0)`. A non-zero exit means something again, and the parent reports it as unexpected |
| A cap could strand an episode permanently | **Fixed** | Feeds arrive newest-first and every cap kept the head of the list, while the watermark advances to `max(published)`. Processing the newer of a show's two new episodes therefore moved the watermark past the older one, which then failed the "newer than watermark" gate forever, silently. Episodes are now processed **oldest first**, so the watermark advances one step at a time |
| One show could consume the whole `--global-max-episodes` budget | **Fixed** | Shows were walked in config order, so Limitless (5 releases/week, second in the config) spent a budget of 2 on its own and starved The Pragmatic Engineer and No Priors for three consecutive runs. `_fair_queue()` now hands out the budget round-robin, one episode per show per round, oldest release first. Deferred episodes within 7 days of `max_age_days` print an `[expiring]` warning |
| A scheduled run that never fired left no trace | **Fixed** | A missing run writes no log, no failure and no manifest change — one vanished on 2026-11-28 and was only found by auditing log filenames weeks later. Each completed run now stamps `.work/last-run.json`, and the next run prints `[missed-run]` if the gap exceeds 36h |
| Claude CLI failures on long episodes were undiagnosable | **Fixed** | The failure log read `Claude CLI exited 1:` with nothing after the colon, because the CLI puts its error text on stdout and only stderr was captured. Both stdout and stderr are now logged with the prompt size, a failed map segment is retried once before the backend is abandoned, and the note's frontmatter records `summary_backend:` so a note written by a fallback model is identifiable in the vault |
| Only `.work/logs/` was ever rotated | **Fixed** | `sched-*.log`/`.err` and `*_pid.txt` accumulated in the `.work` root untouched. `_prune_work_root()` keeps the newest 4 sched pairs and removes pid files whose process is gone |

## CLI Flag Reference

| Flag | What it does | What it skips |
|------|-------------|---------------|
| `--check-only` | Lists new episodes (or downloads + reports metadata in URL mode) | Download/transcribe/generate/write (podcast mode); transcription (URL mode) |
| `--dry-run` | Downloads + transcribes | **Vault write only** (Step 7) |
| `--transcribe-only` | Downloads + transcribes | Generate, write, manifest |
| `--episode "text"` | Filters to episodes matching title substring | Other episodes |
| `--show "Name"` | Filters to a single show | Other shows |
| `--max-episodes N` | Limits episodes per show | Episodes beyond N |
| `--global-max-episodes N` | Caps total episodes processed across ALL shows | Episodes beyond N globally |
| `--model <size>` | Sets whisper model (base/large-v3) | — |
| `--retry-failed` | Re-processes failed episodes | Already-completed episodes |
| `--keep-audio` | Keeps .mp3 files after successful run | Cleanup step |
| `--purge-orphans` | Removes ALL leftover audio in `.work/audio` at startup, ignoring the 24h age check | — |
| `--no-commit-manifest` | Leaves the manifest uncommitted after a run | The automatic manifest commit |
| `--set-watermark <date\|today>` | Forces the release watermark, then exits | Everything else — it's a maintenance command |
| `--seed-watermarks` | Seeds watermarks from newest completed episode, then exits | Everything else |
| `--scan-loops` | Audits every transcript in `.work/transcripts` for repetition collapse, grades it with the worker's thresholds, names the episodes whose notes were built on a looped transcript and prints the command to reprocess each, then exits | Everything else — it is a maintenance command. Read-only apart from updating `.meta.json` sidecars with the verdict |
| `--backfill-since <date>` | Manual backfill from a date floor | The watermark gate |
| `--ignore-watermark` | Manual backfill, no date gate at all | Both recency gates |
| `--force` | Lets `--set-watermark` lower a watermark | The safety check |
| `--url <URL>` | One-off mode via yt-dlp (X/YouTube/Vimeo/…) | RSS detection, manifest |
| `--clips-folder <name>` | Vault subfolder for URL-mode notes (default `Clips`) | — |
| `--show-name <label>` | Override URL-mode source folder | Auto-derived `Platform — @handle` |
| `--title <text>` | Override URL-mode note title | Auto-derived title |

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| "Unknown qtype episode" from Spotify MCP | MCP doesn't support episode URIs | Use `fetch_webpage` fallback (see Step 1 above) |
| Exit code 1 during download | Network timeout or RSS enclosure URL expired | Re-run with `--retry-failed` |
| Transcript empty or garbled | Audio codec issue or whisper model too small | Try `--model large-v3` |
| Obsidian write fails | Obsidian not running or CLI not enabled | Start Obsidian, enable CLI in Settings → General |
| Obsidian write returns RC 0 but file is 0 bytes | stdin content-loss bug in `obsidian.com create` | Use direct filesystem write fallback (see Step 7 WRITE) |

## Dependencies

- Composes with **obsidian** skill for all vault I/O
- **faster-whisper** for local transcription (GPU recommended)
- **feedparser** for RSS parsing
- Python 3.10+ (stdlib + 2 pip packages)
- Obsidian must be running with CLI enabled
- Spotify MCP server (optional — can use RSS-only mode)

## Related Skills

- **obsidian** — Vault operations (composed — required)
- **obsidian-vault-digest** — Query vault for prior podcast knowledge
- **obsidian-vault-linker** — Link podcast notes to related content

### Step N: Reflection (composable)

Invoke the `skill-reflection` skill with the following context:

- **Calling skill**: `podcast-to-obsidian`
- **SKILL.md path**: `.github/skills/podcast-to-obsidian/SKILL.md`
- **Steps completed**: list each step with pass/fail/skipped
- **Friction notes**: any workarounds, retries, unexpected errors, or manual interventions
