#!/usr/bin/env python3
"""
podcast-to-obsidian — Podcast → Transcript → Obsidian pipeline.

Detects new podcast episodes via Spotify MCP or RSS feeds,
downloads audio, transcribes locally using faster-whisper,
generates structured Obsidian notes, and writes to the vault.

Usage:
    python pipeline.py                         # Full pipeline
    python pipeline.py --check-only            # Detection only
    python pipeline.py --show "Show Name"      # Process specific show
    python pipeline.py --dry-run               # Preview without writing
    python pipeline.py --add-show --name "X" --rss "URL"  # Add show
    python pipeline.py --list-shows            # List tracked shows
    python pipeline.py --model large-v3        # Whisper model override
    python pipeline.py --retry-failed          # Retry failed episodes
    python pipeline.py --no-ai                 # Skip AI summaries
"""

import argparse
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# UTF-8 on Windows
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).parent.resolve()
SKILL_DIR = SCRIPT_DIR.parent
CONFIG_DIR = SKILL_DIR / "config"
CONFIG_FILE = SCRIPT_DIR / "config.json"

# Add script dir to path for local imports
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


# ---------------------------------------------------------------------------
# Run logging
#
# Unattended runs (scheduled tasks, detached processes) previously left no
# artifact to debug from -- if the caller's shell redirection buffered or the
# session died, the run was invisible.  Every run now tees stdout/stderr to
# .work/logs/<timestamp>.log regardless of how the process was launched.
# ---------------------------------------------------------------------------

_LOG_RETENTION = 30  # keep the most recent N run logs


class _Tee:
    """Write to the original stream and a log file simultaneously."""

    def __init__(self, stream, log_handle):
        self._stream = stream
        self._log = log_handle

    def write(self, data):
        try:
            self._stream.write(data)
        except Exception:
            pass
        try:
            self._log.write(data)
            self._log.flush()
        except Exception:
            pass
        return len(data)

    def flush(self):
        for target in (self._stream, self._log):
            try:
                target.flush()
            except Exception:
                pass

    def isatty(self):
        # Delegate so downstream progress rendering still detects a real
        # terminal when one is present.
        try:
            return self._stream.isatty()
        except Exception:
            return False

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _prune_old_logs(log_dir: Path, keep: int = _LOG_RETENTION) -> None:
    """Delete all but the most recent `keep` run logs."""
    try:
        logs = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in logs[keep:]:
            stale.unlink(missing_ok=True)
    except Exception:
        pass  # logging must never break the run


def _prune_work_root(work_dir: Path, keep: int = 4) -> None:
    """Rotate the detached-run logs and pid files in the .work root.

    Only .work/logs/ was ever rotated.  Everything a detached or scheduled
    invocation leaves at the top level -- sched-*.log, sched-*.err and the
    pid files -- accumulated untouched; the oldest found during this work
    dated from a month earlier.  Keeps the newest `keep` sched pairs and
    drops pid files that no longer point at a live process.
    """
    try:
        for pattern in ("sched-*.log", "sched-*.err"):
            files = sorted(work_dir.glob(pattern),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            for stale in files[keep:]:
                stale.unlink(missing_ok=True)

        for pid_file in work_dir.glob("*_pid.txt"):
            # A pid file is a breadcrumb for a detached run; once that process
            # is gone it is just litter. Unparseable ones are litter too.
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
            except (ValueError, OSError):
                pid_file.unlink(missing_ok=True)
                continue
            if not _pid_alive(pid):
                pid_file.unlink(missing_ok=True)
    except Exception:
        pass  # housekeeping must never break the run


def _pid_alive(pid: int) -> bool:
    """True if `pid` is a live process on this machine."""
    if pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10,
            )
            return str(pid) in (out.stdout or "")
        os.kill(pid, 0)
        return True
    except Exception:
        return False


_HEARTBEAT_NAME = "last-run.json"


def _read_heartbeat(work_dir: Path) -> Optional[datetime]:
    try:
        raw = json.loads((work_dir / _HEARTBEAT_NAME).read_text(encoding="utf-8"))
        return datetime.fromisoformat(raw["finished_at"])
    except Exception:
        return None


def _write_heartbeat(work_dir: Path, episodes_written: int) -> None:
    """Record that a run reached the end, for the next run to check."""
    try:
        (work_dir / _HEARTBEAT_NAME).write_text(json.dumps({
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "episodes_written": episodes_written,
        }, indent=2), encoding="utf-8")
    except Exception:
        pass


def _warn_if_run_missed(work_dir: Path, max_gap_hours: int = 36) -> None:
    """Report a gap since the last completed run.

    A scheduled run that never fires leaves nothing behind -- no log, no
    failure, no manifest change.  One vanished entirely on 2026-11-28 and was
    only noticed by auditing log filenames weeks later.  Comparing against
    the previous run's own timestamp is what makes the gap visible from
    inside the next run.
    """
    last = _read_heartbeat(work_dir)
    if last is None:
        return
    gap = datetime.now(timezone.utc) - last
    hours = gap.total_seconds() / 3600
    if hours > max_gap_hours:
        print(f"  [missed-run] Last completed run was {hours:.0f}h ago "
              f"({last.strftime('%Y-%m-%d %H:%M UTC')}) — at least one "
              f"scheduled run did not fire.")


def _start_run_log() -> Optional[Path]:
    """Tee stdout/stderr to a timestamped file under .work/logs/.

    Returns the log path, or None if logging could not be set up (in which
    case the run continues normally with console output only).
    """
    try:
        config = load_config()
        work_dir = SKILL_DIR / config.get("work_dir", ".work")
        log_dir = work_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        log_path = log_dir / f"{stamp}.log"

        handle = open(log_path, "w", encoding="utf-8", buffering=1)
        sys.stdout = _Tee(sys.stdout, handle)
        sys.stderr = _Tee(sys.stderr, handle)

        _prune_old_logs(log_dir)
        _prune_work_root(work_dir)
        return log_path
    except Exception as e:
        print(f"  [warn] Could not open run log: {e}")
        return None


# ---------------------------------------------------------------------------
# Load .env (OPENAI_API_KEY, SPOTIFY_CLIENT_SECRET, etc.)
# ---------------------------------------------------------------------------

def _load_dotenv() -> None:
    """Load key=value pairs from .env into os.environ (no external deps).

    Checks skill-level .env first, then project root .env as fallback.
    Existing env vars are never overwritten.
    """
    env_files = [
        SKILL_DIR / ".env",
        SKILL_DIR.parents[2] / ".env",  # project root
    ]
    for env_file in env_files:
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value

_load_dotenv()


# ---------------------------------------------------------------------------
# Local module loading (avoids name clashes)
# ---------------------------------------------------------------------------

def _load_module(name: str, filepath: Path):
    """Import a Python module by file path."""
    spec = importlib.util.spec_from_file_location(name, str(filepath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_lib = SCRIPT_DIR / "lib"
manifest_mod = _load_module("p2o_manifest", _lib / "manifest.py")
rss_mod = _load_module("p2o_rss", _lib / "rss.py")
downloader_mod = _load_module("p2o_downloader", _lib / "downloader.py")
note_gen_mod = _load_module("p2o_note_generator", _lib / "note_generator.py")

# yt_downloader is loaded lazily (only when --url is used; needs yt-dlp)
_yt_downloader_mod = None


def _get_yt_downloader():
    global _yt_downloader_mod
    if _yt_downloader_mod is None:
        _yt_downloader_mod = _load_module("p2o_yt_downloader", _lib / "yt_downloader.py")
    return _yt_downloader_mod

# Transcriber is loaded lazily (requires faster-whisper)
_transcriber_mod = None


def _get_transcriber():
    global _transcriber_mod
    if _transcriber_mod is None:
        _transcriber_mod = _load_module("p2o_transcriber", _lib / "transcriber.py")
    return _transcriber_mod


# Obsidian wrapper from vendor
_obsidian_mod = _load_module(
    "p2o_obsidian",
    SCRIPT_DIR / "vendor" / "obsidian" / "obsidian.py",
)
Obsidian = _obsidian_mod.Obsidian
ensure_app_running = _obsidian_mod.ensure_app_running

# Classes / functions
Manifest = manifest_mod.Manifest
parse_feed = rss_mod.parse_feed
Episode = rss_mod.Episode
download_audio = downloader_mod.download_audio
generate_note = note_gen_mod.generate_note
generate_ai_summary = note_gen_mod.generate_ai_summary
generate_show_index = note_gen_mod.generate_show_index


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> Dict[str, Any]:
    """Load config.json with defaults."""
    defaults = {
        "vault_path": "",
        "podcasts_folder": "Podcasts",
        "transcripts_folder": "transcripts",
        "whisper_model": "large-v3",
        "whisper_device": "auto",
        "whisper_language": None,
        "max_episodes": 5,
        "detection_window": 50,
        "only_new_releases": True,
        "max_age_days": 30,
        "audio_format": "mp3",
        "note_template": "default",
        "work_dir": ".work",
        "shows": {},
    }
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            user = json.load(f)
        defaults.update(user)
    return defaults


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------

def step_detect_episodes(
    config: Dict[str, Any],
    manifest: Manifest,
    show_filter: Optional[str] = None,
) -> Dict[str, List[Episode]]:
    """Detect new episodes across all tracked shows.

    Returns: {show_id: [Episode, ...]} for episodes not in manifest.
    """
    print("\n=== Step 1: Detect New Episodes ===\n")
    new_episodes: Dict[str, List[Episode]] = {}

    # Get shows from config (RSS-only mode)
    shows = config.get("shows", {})

    for show_id, show_data in shows.items():
        if show_id.startswith("_"):  # Skip comment keys
            continue
        if not isinstance(show_data, dict):  # Skip non-dict entries
            continue
        if not show_data.get("enabled", True):
            continue
        if show_filter:
            name_match = show_data.get("name", "").lower() == show_filter.lower()
            id_match = show_id.lower() == show_filter.lower()
            partial_match = show_filter.lower() in show_data.get("name", "").lower() or show_filter.lower() in show_id.lower()
            if not (name_match or id_match or partial_match):
                continue

        show_name = show_data.get("name", show_id)
        rss_url = show_data.get("rss_url", "")

        if not rss_url:
            print(f"  [skip] {show_name} — no RSS URL configured")
            continue

        print(f"  [fetch] {show_name}: {rss_url[:60]}...")

        # Register show in manifest
        manifest.add_show(
            show_id=show_id,
            name=show_name,
            rss_url=rss_url,
            spotify_id=show_data.get("spotify_id", ""),
        )

        try:
            # Detection window is deliberately decoupled from max_episodes.
            # Previously this was `max_episodes * 2`, which meant --max-episodes 1
            # only ever looked at the 2 most recent entries -- if a show published
            # several episodes between runs, the older ones fell outside the window
            # and were never detected, on this run or any later one.
            window = config.get("detection_window", 50)
            episodes = parse_feed(rss_url, max_episodes=window)
            print(f"  [found] {len(episodes)} episodes in feed (newest {window})")

            # Recency gate: only genuinely new releases, never the archive.
            #
            # The watermark is the newest publish date already processed for
            # this show.  Anything at or below it is historical by definition
            # and is skipped even if it never made it into the manifest --
            # backfill is a deliberate manual act, not something a scheduled
            # run should ever start doing on its own.
            only_new = config.get("only_new_releases", True)
            max_age_days = config.get("max_age_days", 30)
            backfill_since = config.get("backfill_since", "")

            watermark = ""
            age_cutoff = ""
            if backfill_since:
                # Explicit manual backfill: a date floor replaces both gates.
                age_cutoff = backfill_since
            elif only_new:
                # Both gates apply together.  The watermark stops re-processing
                # and the age cutoff stops the archive: an episode from three
                # months ago that was never picked up is still historical, even
                # though it is technically "newer than" a stale watermark.
                watermark = manifest.get_watermark(show_id)
                if max_age_days:
                    age_cutoff = (
                        datetime.now(timezone.utc) - timedelta(days=max_age_days)
                    ).strftime("%Y-%m-%d")

            gating = bool(watermark or age_cutoff)

            # Filter to new episodes only (match by key, rss_guid, or
            # title+published so Spotify-keyed entries aren't reprocessed)
            new = []
            skipped_historical = 0
            skipped_undated = 0
            for ep in episodes:
                if manifest.is_processed(show_id, ep.id, title=ep.title, published=ep.published):
                    continue
                if gating and not ep.published:
                    # No publish date means recency cannot be established, so
                    # it cannot be confirmed as a new release.  Skipping is the
                    # safe default -- otherwise undated feed entries silently
                    # bypass every gate and drag in the whole back catalogue.
                    skipped_undated += 1
                    continue
                if watermark and ep.published <= watermark:
                    skipped_historical += 1
                    continue
                if age_cutoff and ep.published < age_cutoff:
                    skipped_historical += 1
                    continue
                new.append(ep)
                ep.show_name = show_name

            if skipped_historical:
                gates = []
                if watermark:
                    gates.append(f"newer than {watermark}")
                if age_cutoff:
                    label = "on/after" if backfill_since else f"within {max_age_days}d —"
                    gates.append(f"published {label} {age_cutoff}")
                print(
                    f"  [recency] {skipped_historical} older episodes skipped "
                    f"(taking only releases {' and '.join(gates)})"
                )
            if skipped_undated:
                print(
                    f"  [recency] {skipped_undated} episodes skipped — no publish date "
                    f"in feed, cannot confirm as new releases"
                )

            if new:
                # max_episodes is applied later in run_pipeline, AFTER any
                # --episode title filter -- truncating here (before the
                # filter runs) could drop the very episode --episode was
                # asked to target, if it wasn't among the newest max_ep.
                new_episodes[show_id] = new
                print(f"  [new] {len(new)} new episodes to process")
            else:
                print(f"  [uptodate] No new episodes")

        except Exception as e:
            print(f"  [error] Failed to fetch {show_name}: {e}")

    total = sum(len(eps) for eps in new_episodes.values())
    print(f"\n  Total new episodes: {total}")
    return new_episodes


def _with_retry(fn, what: str, attempts: int = 3, delay: float = 3.0):
    """Run ``fn`` with retries and linear backoff. Returns None if all fail.

    Downloads and transcription each had exactly one shot before this; a
    dropped connection or a transient GPU error silently cost the episode
    until someone noticed and re-ran the pipeline by hand.
    """
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as e:
            if attempt == attempts:
                print(f"  [error] Failed to {what} after {attempts} attempt(s): {e}")
                return None
            wait = delay * attempt
            print(f"  [retry] {what} failed (attempt {attempt}/{attempts}): {e}")
            print(f"  [retry] Retrying in {wait:.0f}s...")
            time.sleep(wait)
    return None


def step_download(
    episodes: List[Episode],
    work_dir: Path,
) -> List[Tuple[Episode, Path]]:
    """Download audio for episodes.

    Returns: [(Episode, audio_path), ...] for successful downloads.
    """
    print("\n=== Step 2: Download Audio ===\n")
    audio_dir = work_dir / "audio"
    results = []

    for ep in episodes:
        # Podcast CDNs drop connections on large files often enough that a
        # single attempt loses episodes to transient errors.
        audio_path = _with_retry(
            lambda: download_audio(
                audio_url=ep.audio_url,
                output_dir=audio_dir,
                filename=ep.safe_filename(),
            ),
            what=f"download '{ep.title}'",
            attempts=3,
        )
        if audio_path is not None:
            results.append((ep, audio_path))

    print(f"\n  Downloaded: {len(results)}/{len(episodes)}")
    return results


def step_transcribe(
    downloaded: List[Tuple[Episode, Path]],
    work_dir: Path,
    model: str = "large-v3",
    device: str = "auto",
    language: Optional[str] = None,
) -> List[Tuple[Episode, Path, Path, dict]]:
    """Transcribe downloaded audio files.

    Returns: [(Episode, audio_path, transcript_path, meta), ...]
    """
    print("\n=== Step 3: Transcribe ===\n")
    transcriber = _get_transcriber()
    transcript_dir = work_dir / "transcripts"
    results = []

    engine = transcriber.get_engine()
    print(f"  Engine: {engine}")
    print(f"  Model: {model}")
    print(f"  Device: {device}\n")

    for ep, audio_path in downloaded:
        # GPU/driver hiccups are usually transient; one retry costs a re-run of
        # the model but saves the episode from being dropped for the day.
        outcome = _with_retry(
            lambda: transcriber.transcribe(
                audio_path=audio_path,
                output_dir=transcript_dir,
                model_name=model,
                device=device,
                language=language,
            ),
            what=f"transcribe '{ep.title}'",
            attempts=2,
            delay=10.0,
        )
        if outcome is not None:
            transcript_path, meta = outcome
            results.append((ep, audio_path, transcript_path, meta))

    print(f"\n  Transcribed: {len(results)}/{len(downloaded)}")
    return results


def step_generate_notes(
    transcribed: List[Tuple[Episode, Path, Path, dict]],
    config: Dict[str, Any],
    work_dir: Path,
    use_ai: bool = True,
    parent_folder: Optional[str] = None,
) -> List[Tuple[Episode, str, str, Path]]:
    """Generate Obsidian notes from transcripts.

    Checks .work/summaries/<name>.json for a pre-generated summary first
    (written by the orchestrator/AI).  Falls back to template-only if absent.

    ``parent_folder`` overrides the vault folder used for both the reported
    path and the in-note show backlink — URL mode passes its clips folder so
    the backlink matches where the note is actually written.

    Returns: [(Episode, note_content, vault_path, transcript_path), ...]
    """
    print("\n=== Step 4: Generate Notes ===\n")
    results = []
    skipped_no_ai = []
    podcasts_folder = parent_folder or config.get("podcasts_folder", "Podcasts")
    summaries_dir = work_dir / "summaries"
    summaries_dir.mkdir(parents=True, exist_ok=True)

    for ep, audio_path, transcript_path, meta in transcribed:
        try:
            # Read transcript
            with open(transcript_path, "r", encoding="utf-8") as f:
                transcript_text = f.read()

            print(f"  [generate] {ep.title}")

            # 1. Check for orchestrator-generated summary JSON first
            summary_path = summaries_dir / (transcript_path.stem + ".json")
            ai_summary = None
            if summary_path.exists():
                try:
                    with open(summary_path, "r", encoding="utf-8") as f:
                        ai_summary = json.load(f)
                    print(f"  [summary] Loaded from {summary_path.name}")
                except Exception as e:
                    print(f"  [warn] Could not load summary JSON: {e}")

            # 2. If no pre-generated summary and use_ai, try Claude CLI then OpenAI API
            if ai_summary is None and use_ai:
                api_key = os.environ.get("OPENAI_API_KEY")
                ai_summary = generate_ai_summary(
                    transcript_text=transcript_text,
                    episode_title=ep.title,
                    show_name=ep.show_name,
                    api_key=api_key,
                    # Real runtime scales how much coverage is requested; falls
                    # back to a word-count estimate when metadata is missing.
                    duration_seconds=float((meta or {}).get("duration") or 0),
                )

            if use_ai and ai_summary is None:
                print(
                    "  [error] AI summary unavailable; refusing to write a template-only note. "
                    "Install/configure Claude CLI or explicitly pass --no-ai if you truly want a skeleton note."
                )
                skipped_no_ai.append(ep)
                continue

            # Generate note
            note_content = generate_note(
                episode=ep.to_dict(),
                transcript_text=transcript_text,
                ai_summary=ai_summary,
                parent_folder=podcasts_folder,
            )

            # Vault path
            safe_show = re.sub(r'[<>:"/\\|?*]', '', ep.show_name).strip()
            vault_path = f"{podcasts_folder}/{safe_show}/{ep.safe_filename()}.md"

            results.append((ep, note_content, vault_path, transcript_path))
            print(f"  [ok] → {vault_path}")

        except Exception as e:
            print(f"  [error] Failed to generate note for '{ep.title}': {e}")

    print(f"\n  Generated: {len(results)}/{len(transcribed)}")
    if skipped_no_ai:
        print(
            f"  Skipped (AI unavailable): {len(skipped_no_ai)} — "
            "left unprocessed for retry once Claude CLI is configured:"
        )
        for ep in skipped_no_ai:
            print(f"    - {ep.title}")
    return results


def _cli_failed(result) -> bool:
    """True when an Obsidian CLI call failed.

    The CLI can print "Error: ..." while still exiting 0 (observed with
    append to a missing file), so the exit code alone is not trustworthy.
    """
    if not result.ok:
        return True
    combined = f"{result.stdout}\n{result.stderr}"
    return "Error:" in combined


def _vault_write_large(ob, path: str, text: str, chunk_chars: int = 8000):
    """Write potentially large content to the vault via the Obsidian CLI.

    Constraints discovered the hard way:
    - The CLI takes content as a command-line argument and Windows caps a
      process command line at ~32K chars → create with the first chunk,
      append the rest in line-boundary pieces (inline=True reconstructs the
      original text exactly).
    - The CLI is a notes tool: non-.md paths are silently created as .md,
      so callers MUST pass a .md path (asserted here).
    - Failed appends can exit 0 while printing "Error: ..." → every step is
      checked with _cli_failed, and the final content length is verified by
      reading the note back.
    - The CLI rejects a content argument whose FIRST LINE contains a colon
      (exit -1, no output — observed with "[00:00:12] ..." transcript
      timestamps and any "a: b" text). Workaround: every chunk after the
      first starts with the newline it would otherwise end on, and the first
      chunk gets a leading newline prepended if its first line has a colon
      (Obsidian strips a leading blank line harmlessly).

    Returns (ok: bool, detail: str).
    """
    if not path.endswith(".md"):
        return False, f"vault writes must target .md paths, got: {path}"

    pieces = []
    for line in text.splitlines(keepends=True):
        while len(line) > chunk_chars:
            pieces.append(line[:chunk_chars])
            line = line[chunk_chars:]
        pieces.append(line)

    chunks, buf = [], ""
    for piece in pieces:
        if buf and len(buf) + len(piece) > chunk_chars:
            chunks.append(buf)
            buf = ""
        buf += piece
    if buf:
        chunks.append(buf)
    if not chunks:
        chunks = [""]

    # Colon-in-first-line workaround: shift each chunk's trailing newline to
    # the START of the next chunk so appended chunks begin with an empty
    # first line, which the CLI parses safely.
    for i in range(1, len(chunks)):
        if chunks[i - 1].endswith("\n") and not chunks[i].startswith("\n"):
            chunks[i - 1] = chunks[i - 1][:-1]
            chunks[i] = "\n" + chunks[i]
        elif ":" in chunks[i].split("\n", 1)[0]:
            # hard-split fragment starting with a colon-bearing line and no
            # newline to shift — prepend one (introduces a line break; only
            # possible for single lines longer than chunk_chars)
            chunks[i] = "\n" + chunks[i]
    if ":" in chunks[0].split("\n", 1)[0]:
        chunks[0] = "\n" + chunks[0]

    def _call_with_retry(fn, what):
        r = fn()
        if _cli_failed(r):
            time.sleep(1.0)
            r = fn()
        if _cli_failed(r):
            return f"{what} failed: {r.stderr or r.stdout or 'no output'}"
        return None

    def _verify():
        """Read back and compare length; the app applies writes async, so
        allow it a few seconds to settle before declaring a mismatch.
        ob.read strips leading/trailing whitespace, so compare stripped."""
        expected = len(text.strip())
        written = ""
        for _ in range(4):
            try:
                written = ob.read(path=path)
            except Exception:
                written = ""
            if abs(len(written) - expected) <= 2:
                return None
            time.sleep(1.5)
        return f"read-back length mismatch: wrote {expected} chars, note has {len(written)}"

    last_err = "unknown"
    for _attempt in range(2):  # full-rewrite retry if verification fails
        err = _call_with_retry(
            lambda: ob.create(path=path, content=chunks[0], overwrite=True), "create"
        )
        if err is None:
            for chunk in chunks[1:]:
                err = _call_with_retry(
                    lambda c=chunk: ob.append(c, path=path, inline=True), "append"
                )
                if err:
                    break
        if err is None:
            err = _verify()
        if err is None:
            return True, "ok"
        last_err = err
        time.sleep(1.0)
    return False, last_err


def step_write_to_vault(
    notes: List[Tuple[Episode, str, str, Path]],
    config: Dict[str, Any],
    manifest: Manifest,
    show_id: str,
    dry_run: bool = False,
) -> int:
    """Write generated notes (and their transcripts) to Obsidian vault.

    Returns: Number of successfully written notes.
    """
    print("\n=== Step 5: Write to Vault ===\n")
    success = 0

    if dry_run:
        for ep, content, vault_path, transcript_src in notes:
            print(f"  [dry-run] Would write: {vault_path}")
            print(f"            ({len(content)} chars)")
        return len(notes)

    try:
        ob = Obsidian()
        print(f"  Vault: {ob.vault_name if hasattr(ob, 'vault_name') else 'connected'}")
    except Exception as e:
        print(f"  [error] Cannot connect to Obsidian: {e}")
        print("  [hint] Make sure Obsidian is running with CLI enabled")
        return 0

    podcasts_folder = config.get("podcasts_folder", "Podcasts")

    transcripts_folder = config.get("transcripts_folder", "transcripts")

    for ep, content, vault_path, transcript_src in notes:
        try:
            print(f"  [write] {vault_path}")
            result = ob.create(path=vault_path, content=content, overwrite=True)

            if result.ok:
                # Copy the transcript into the vault so the manifest path is
                # real (previously the manifest recorded a vault path but the
                # transcript was never written out of .work/). Stored as .md —
                # the Obsidian CLI silently converts other extensions anyway.
                safe_show = re.sub(r'[<>:"/\\|?*]', '', ep.show_name).strip()
                transcript_path = ""
                try:
                    transcript_text = Path(transcript_src).read_text(encoding="utf-8")
                    t_vault_path = (
                        f"{podcasts_folder}/{safe_show}/{transcripts_folder}/"
                        f"{ep.safe_filename()}.md"
                    )
                    t_ok, t_detail = _vault_write_large(ob, t_vault_path, transcript_text)
                    if t_ok:
                        transcript_path = t_vault_path
                        print(f"  [transcript] → {t_vault_path}")
                    else:
                        print(f"  [warn] Transcript vault write failed: {t_detail}")
                except (OSError, TypeError) as te:
                    print(f"  [warn] Could not copy transcript to vault: {te}")
                if not transcript_path:
                    # Record the real on-disk location rather than a fiction
                    transcript_path = str(transcript_src) if transcript_src else ""

                # Update manifest ONLY after successful write
                manifest.mark_episode(
                    show_id=show_id,
                    episode_id=ep.id,
                    title=ep.title,
                    published=ep.published,
                    audio_url=ep.audio_url,
                    transcript_path=transcript_path,
                    note_path=vault_path,
                    status="completed",
                )
                manifest.save()
                success += 1
                print(f"  [ok] Written + manifest updated")
            else:
                print(f"  [error] Obsidian write failed: {result.stderr}")
                manifest.mark_episode(
                    show_id=show_id,
                    episode_id=ep.id,
                    title=ep.title,
                    published=ep.published,
                    audio_url=ep.audio_url,
                    status="failed",
                    error=result.stderr,
                )
                manifest.save()

        except Exception as e:
            print(f"  [error] Failed to write '{ep.title}': {e}")
            manifest.mark_episode(
                show_id=show_id,
                episode_id=ep.id,
                title=ep.title,
                published=ep.published,
                status="failed",
                error=str(e),
            )
            manifest.save()

    # Update show index
    if success > 0:
        try:
            show_data = manifest.get_show(show_id)
            if show_data:
                show_name = show_data.get("name", show_id)
                all_eps = [
                    ep_data for ep_data in show_data.get("episodes", {}).values()
                    if ep_data.get("status") == "completed"
                ]
                index_content = generate_show_index(show_name, all_eps)
                safe_show = re.sub(r'[<>:"/\\|?*]', '', show_name).strip()
                index_path = f"{podcasts_folder}/{safe_show}/{safe_show}.md"
                ob.create(path=index_path, content=index_content, overwrite=True)
                print(f"  [index] Updated show index: {index_path}")
        except Exception as e:
            print(f"  [warn] Could not update show index: {e}")

    print(f"\n  Written: {success}/{len(notes)}")
    return success


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

# Extensions download_audio / yt-dlp can produce. The old cleanup globbed
# "*.mp3" only, so every other format leaked.
AUDIO_EXTENSIONS = (".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".flac")

# How long a file may sit in .work/audio before a later run treats it as
# abandoned. Comfortably longer than the slowest end-to-end episode.
ORPHAN_AUDIO_AGE_HOURS = 24.0


def _iter_audio_files(audio_dir: Path):
    """Yield audio files of every format the downloaders can produce."""
    for path in sorted(audio_dir.iterdir()):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
            yield path


def sweep_orphan_audio(
    audio_dir: Path,
    max_age_hours: float = ORPHAN_AUDIO_AGE_HOURS,
    force: bool = False,
) -> Tuple[int, float]:
    """Delete audio and .part files left behind by killed or crashed runs.

    Run-scoped cleanup only purges the episodes a run actually processed, so a
    run that died mid-flight leaks its audio permanently — nothing afterwards
    considers those files in scope. This sweeps by age instead, which is safe
    because the run lock guarantees no other pipeline is mid-download.

    Returns (files_removed, megabytes_freed).
    """
    if not audio_dir.exists():
        return 0, 0.0

    cutoff = time.time() - (max_age_hours * 3600)
    removed = 0
    freed_mb = 0.0

    candidates = list(_iter_audio_files(audio_dir)) + list(audio_dir.glob("*.part"))
    for path in candidates:
        try:
            if not force and path.stat().st_mtime > cutoff:
                continue
            size_mb = path.stat().st_size / (1024 * 1024)
            path.unlink()
            removed += 1
            freed_mb += size_mb
            print(f"  [orphan] Removed abandoned {path.name} ({size_mb:.1f} MB)")
        except OSError as e:
            print(f"  [warn] Could not remove orphan {path.name}: {e}")

    return removed, freed_mb


def step_cleanup(
    work_dir: Path,
    written_episodes: Optional[List[str]] = None,
    keep_audio: bool = False,
) -> None:
    """Purge audio files and intermediate build artifacts after a successful run.


    Audio files are large (100+ MB) and not needed once the transcript exists.
    Intermediate .md files (pre-transcript) are superseded by .final.md.

    written_episodes: audio filename stems (Path.stem, no extension) handled
    THIS run. When provided, only those .mp3 files are purged -- otherwise a
    multi-invocation batch (e.g. one `--show`/`--episode` filtered run per
    episode) would delete audio for episodes queued but not yet processed,
    forcing an unplanned re-download. Pass None only when the caller has
    no way to scope the audio dir to a single run (e.g. legacy callers).
    """
    print("\n=== Cleanup ===")
    audio_dir = work_dir / "audio"
    notes_dir = work_dir / "notes"
    removed = 0
    freed_mb = 0.0

    if not keep_audio and audio_dir.exists():
        stems = set(written_episodes) if written_episodes is not None else None
        for audio in _iter_audio_files(audio_dir):
            if stems is not None and audio.stem not in stems:
                continue
            size_mb = audio.stat().st_size / (1024 * 1024)
            try:
                audio.unlink()
                removed += 1
                freed_mb += size_mb
                print(f"  [purge] {audio.name} ({size_mb:.1f} MB)")
            except OSError as e:
                print(f"  [warn] Could not remove {audio.name}: {e}")

        # Sweep anything a killed run left behind. Run-scoped purging alone
        # can never reclaim these, so they accumulate indefinitely.
        n, mb = sweep_orphan_audio(audio_dir)
        removed += n
        freed_mb += mb

    # Remove intermediate .md files (keep .final.md only)
    if notes_dir.exists():
        for md in notes_dir.glob("*.md"):
            if not md.name.endswith(".final.md"):
                try:
                    md.unlink()
                    removed += 1
                    print(f"  [purge] intermediate {md.name}")
                except OSError as e:
                    print(f"  [warn] Could not remove {md.name}: {e}")

    if removed:
        print(f"  Cleaned {removed} files, freed {freed_mb:.1f} MB")
    else:
        print("  Nothing to clean")


# ---------------------------------------------------------------------------
# URL-mode pipeline (one-off clips via yt-dlp — bypasses RSS + manifest)
# ---------------------------------------------------------------------------

class _UrlEpisode:
    """Episode-like adapter so existing note-gen + write steps work for URL mode.

    Mirrors the relevant fields of rss.Episode without participating in the
    show-based manifest.
    """

    def __init__(self, clip, source_label: str, source_url: str):
        self.id = clip.id
        self.title = _derive_clean_title(clip)
        self.published = clip.published
        self.audio_url = source_url  # original web URL, not the audio CDN URL
        self.duration = clip.duration
        self.description = clip.description
        self.link = source_url
        self.show_name = source_label

    def safe_filename(self) -> str:
        # Same char set as rss.Episode.safe_filename — includes Obsidian
        # wikilink-breaking chars (#, ^, [, ])
        safe_title = re.sub(r'[<>:"/\\|?*\[\]#^]', '', self.title)
        safe_title = safe_title.strip('. ')
        if len(safe_title) > 120:
            safe_title = safe_title[:120].rsplit(' ', 1)[0]
        if not safe_title:
            safe_title = self.id
        return f"{self.published} - {safe_title}"

    def to_dict(self) -> Dict[str, str]:
        return {
            "id": self.id,
            "title": self.title,
            "published": self.published,
            "audio_url": self.audio_url,
            "duration": self.duration,
            "description": self.description,
            "link": self.link,
            "show_name": self.show_name,
        }


def _derive_clean_title(clip) -> str:
    """Build a readable title for the note from yt-dlp metadata.

    yt-dlp titles for X tweets look like "uploader - <description>".
    Strip the uploader prefix and keep the first sentence-ish chunk.
    """
    raw = (clip.title or "").strip()
    uploader = (clip.uploader or "").strip()

    # Strip "<uploader> - " prefix that yt-dlp adds for X
    if uploader and raw.lower().startswith(uploader.lower() + " - "):
        raw = raw[len(uploader) + 3:].strip()

    # Drop trailing t.co URLs
    raw = re.sub(r"\s*https?://t\.co/\S+\s*$", "", raw).strip()

    # Take first sentence-ish chunk (split on newlines, then on "。" or ". ")
    first_line = raw.split("\n", 1)[0].strip()
    for sep in ("。", ". ", "！", "？"):
        if sep in first_line:
            first_line = first_line.split(sep, 1)[0].strip() + sep.strip()
            break

    if not first_line:
        first_line = f"{clip.extractor or 'clip'} {clip.id}"

    if len(first_line) > 100:
        first_line = first_line[:100].rsplit(" ", 1)[0] + "…"

    return first_line


def _source_label_for(clip) -> str:
    """Folder/group label for clips, e.g. "X — @servasyy_ai" or "YouTube — channel"."""
    extractor = (clip.extractor or "").lower()
    platform_map = {
        "twitter": "X",
        "x": "X",
        "youtube": "YouTube",
        "vimeo": "Vimeo",
        "tiktok": "TikTok",
        "instagram": "Instagram",
    }
    platform = "Clip"
    for key, label in platform_map.items():
        if key in extractor:
            platform = label
            break

    handle = clip.uploader_id or clip.uploader or "unknown"
    handle = handle.lstrip("@")
    return f"{platform} — @{handle}"


def run_url_pipeline(args: argparse.Namespace) -> None:
    """One-off pipeline: download a single web video via yt-dlp, transcribe, write note.

    Bypasses RSS detection and the manifest. Used when --url is provided.
    """
    config = load_config()

    print("╔══════════════════════════════════════════════════════╗")
    print("║   podcast-to-obsidian — URL Mode (one-off clip)     ║")
    print("╚══════════════════════════════════════════════════════╝")
    print(f"  URL : {args.url}")
    print(f"  Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")

    # Override config with CLI args
    if args.model:
        config["whisper_model"] = args.model
    if args.device:
        config["whisper_device"] = args.device

    work_dir = SKILL_DIR / config.get("work_dir", ".work")
    work_dir.mkdir(parents=True, exist_ok=True)

    # --- Step 1: Download via yt-dlp ---
    print("\n=== Step 1: Download Audio (yt-dlp) ===\n")
    try:
        yt = _get_yt_downloader()
        clip = yt.download_clip(url=args.url, output_dir=work_dir / "audio")
    except Exception as e:
        import traceback
        print(f"  [error] yt-dlp download failed: {e}")
        traceback.print_exc()
        return

    source_label = args.show_name or _source_label_for(clip)
    if args.title:
        # Manual title override — bypass auto-derivation
        clip_title_override = args.title
        episode = _UrlEpisode(clip, source_label, args.url)
        episode.title = clip_title_override
    else:
        episode = _UrlEpisode(clip, source_label, args.url)

    print(f"  Title    : {episode.title}")
    print(f"  Uploader : {clip.uploader} (@{clip.uploader_id})")
    print(f"  Published: {episode.published}")
    print(f"  Duration : {episode.duration or '(unknown)'}")
    print(f"  Folder   : {source_label}")

    if args.check_only:
        print("\n[check-only] Stopping before transcription.")
        return

    # --- Step 2: Transcribe ---
    transcribed = step_transcribe(
        downloaded=[(episode, clip.audio_path)],
        work_dir=work_dir,
        model=config.get("whisper_model", "large-v3"),
        device=config.get("whisper_device", "auto"),
        language=config.get("whisper_language"),
    )
    if not transcribed:
        print("\n[error] Transcription produced no output.")
        return

    if args.transcribe_only:
        print("\n=== Transcript ready ===")
        for ep, audio_path, transcript_path, meta in transcribed:
            print(f"  Transcript: {transcript_path}")
        return

    # --- Step 3: Generate note ---
    clips_folder = args.clips_folder or config.get("clips_folder", "Clips")

    notes = step_generate_notes(
        transcribed=transcribed,
        config=config,
        work_dir=work_dir,
        use_ai=not args.no_ai,
        parent_folder=clips_folder,
    )
    if not notes:
        print("\n[error] Note generation failed.")
        return

    # --- Step 4: Inject source_url into frontmatter + write to vault ---
    safe_show = re.sub(r'[<>:"/\\|?*]', '', source_label).strip()

    if args.dry_run:
        print("\n=== Step 4: Write to Vault (dry-run) ===\n")
        for ep, content, _vault_path, _transcript_src in notes:
            vault_path = f"{clips_folder}/{safe_show}/{ep.safe_filename()}.md"
            content = _inject_source_url(content, args.url)
            print(f"  [dry-run] Would write: {vault_path}")
            print(f"            ({len(content)} chars)")
        return

    print("\n=== Step 4: Write to Vault ===\n")
    try:
        ob = Obsidian()
    except Exception as e:
        print(f"  [error] Cannot connect to Obsidian: {e}")
        return

    written = 0
    for ep, content, _old_vault_path, _transcript_src in notes:
        vault_path = f"{clips_folder}/{safe_show}/{ep.safe_filename()}.md"
        content = _inject_source_url(content, args.url)
        print(f"  [write] {vault_path}")
        try:
            result = ob.create(path=vault_path, content=content, overwrite=True)
            if result.ok:
                written += 1
                print(f"  [ok] Written")
            else:
                print(f"  [error] Obsidian write failed: {result.stderr}")
        except Exception as e:
            print(f"  [error] Write exception: {e}")

    # --- Cleanup ---
    if written > 0:
        step_cleanup(work_dir=work_dir, written_episodes=[clip.audio_path.stem], keep_audio=args.keep_audio)

    print(f"\n{'='*60}")
    print(f"  URL Pipeline Complete — {written}/{len(notes)} note(s) written")
    print(f"{'='*60}")
    hand_off_to_sync(written)
    print()


def _inject_source_url(note_content: str, source_url: str) -> str:
    """Inject `source_url` field into note frontmatter (after `source:` line)."""
    if "source_url:" in note_content:
        return note_content
    pattern = re.compile(r"^(source: podcast-to-obsidian)$", re.MULTILINE)
    # Single-quoted YAML: no backslash escaping (the Obsidian CLI writer strips
    # backslash escapes from content). Only ' needs doubling. Function
    # replacement so re.sub does not reinterpret the URL.
    safe = "'" + str(source_url).replace("'", "''") + "'"
    return pattern.sub(lambda m: f"{m.group(1)}\nsource_url: {safe}", note_content, count=1)


# ---------------------------------------------------------------------------
# Run lock
# ---------------------------------------------------------------------------

class RunLock:
    """Prevent two pipeline runs from operating on the same manifest at once.

    Concurrent runs race on the manifest, duplicate downloads, and compete for
    the same GPU. The lock is a PID file: if the recorded process is gone the
    lock is stale and gets reclaimed, so a killed run doesn't wedge the
    scheduler forever.
    """

    def __init__(self, path: Path, stale_after_hours: float = 8.0):
        self.path = Path(path)
        self.stale_after = stale_after_hours * 3600
        self.acquired = False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if sys.platform == "win32":
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                    capture_output=True, text=True, timeout=15,
                )
                return str(pid) in (out.stdout or "")
            except Exception:
                return True  # can't tell — assume alive, safer than stomping
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False
        except Exception:
            return True

    def _read(self) -> Optional[Dict[str, Any]]:
        try:
            # utf-8-sig: a lock written by PowerShell's Set-Content carries a
            # BOM, and a lock we cannot read must never look like no lock.
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def acquire(self) -> bool:
        """Try to take the lock. Returns False if another run holds it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)

        if self.path.exists():
            existing = self._read()
            if existing is None:
                # Unreadable lock: fail SAFE, not open. Fall back to the file's
                # own mtime so a corrupt or half-written lock still blocks a
                # concurrent run until it ages out.
                try:
                    age = max(0.0, time.time() - self.path.stat().st_mtime)
                except OSError:
                    age = 0.0
                if age < self.stale_after:
                    print(f"\n  [lock] Found an unreadable lock file "
                          f"({int(age // 60)}min old) at {self.path}")
                    print("  [lock] Treating it as held — refusing to run. "
                          "Delete it manually if you know no run is active.")
                    return False
                print(f"  [lock] Discarding unreadable lock older than "
                      f"{self.stale_after / 3600:.0f}h")
            else:
                pid = int(existing.get("pid") or 0)
                started = float(existing.get("started_at") or 0)
                age = max(0.0, time.time() - started)
                alive = self._pid_alive(pid)
                if alive and age < self.stale_after:
                    print(f"\n  [lock] Another pipeline run is already active "
                          f"(PID {pid}, started {int(age // 60)}min ago).")
                    print(f"  [lock] Lock file: {self.path}")
                    print("  [lock] Refusing to run concurrently — "
                          "manifest writes would race. Exiting.")
                    return False
                reason = "process gone" if not alive else "older than max age"
                print(f"  [lock] Reclaiming stale lock from PID {pid} ({reason})")

        payload = {
            "pid": os.getpid(),
            "started_at": time.time(),
            "started_iso": datetime.now(timezone.utc).isoformat(),
        }
        self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self.acquired = True
        return True

    def release(self) -> None:
        if not self.acquired:
            return
        current = self._read()
        # Only remove our own lock, never one a later run installed.
        if current and int(current.get("pid") or 0) != os.getpid():
            return
        try:
            self.path.unlink(missing_ok=True)
        except Exception:
            pass
        self.acquired = False

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def _sort_oldest_first(
    new_episodes: Dict[str, List[Episode]],
) -> Dict[str, List[Episode]]:
    """Order each show's pending episodes oldest first.

    Feeds arrive newest first, and every cap in this pipeline keeps a list's
    head.  Combined with a watermark that moves to ``max(published)`` on
    success, that silently destroys work: process the newer of a show's two
    new episodes and the watermark jumps past the older one, which then fails
    the "newer than watermark" gate on every future run.  Nothing reports it,
    because from detection's point of view the episode is simply historical.

    Taking the oldest first makes the watermark advance one step at a time, so
    an episode deferred by a cap is still ahead of the watermark next run.
    """
    ordered: Dict[str, List[Episode]] = {}
    for show_id, episodes in new_episodes.items():
        ordered[show_id] = sorted(
            episodes, key=lambda e: (e.published or "", e.title or "")
        )
    return ordered


def _fair_queue(
    new_episodes: Dict[str, List[Episode]], global_max: Optional[int],
) -> Dict[str, List[Episode]]:
    """Spend the global budget round-robin across shows, oldest first.

    The old behaviour walked shows in config order and let each take as much
    of the budget as it wanted.  Limitless sits second in the config and
    publishes about five times a week, so on any day it had two new episodes
    it consumed a ``--global-max-episodes 2`` budget entirely.  The Pragmatic
    Engineer and No Priors episodes behind it were deferred three runs
    running, and an episode deferred past ``max_age_days`` is gone for good.

    One episode per show per round means a daily show can no longer crowd out
    a weekly one: it gets its slot, then waits its turn.
    """
    ordered = {sid: eps for sid, eps in _sort_oldest_first(new_episodes).items()
               if eps}
    if global_max is None:
        # No budget to ration, but still oldest-show-first so the run log
        # reads chronologically and a crash mid-run leaves the newest behind.
        return dict(sorted(ordered.items(),
                           key=lambda kv: kv[1][0].published or ""))

    pending = {sid: list(eps) for sid, eps in ordered.items() if eps}
    selected: Dict[str, List[Episode]] = {sid: [] for sid in pending}
    budget = max(0, int(global_max))

    while budget and pending:
        # Each round visits the shows whose next episode is oldest first, so a
        # tie in episode count is broken toward the longest-waiting release.
        for show_id in sorted(pending, key=lambda s: pending[s][0].published or ""):
            if not budget:
                break
            selected[show_id].append(pending[show_id].pop(0))
            budget -= 1
        pending = {sid: eps for sid, eps in pending.items() if eps}

    chosen = {sid: eps for sid, eps in selected.items() if eps}
    deferred = sum(
        len(ordered[sid]) - len(chosen.get(sid, [])) for sid in ordered
    )
    if deferred:
        print(f"\n  [fair-queue] Budget {global_max} spread across "
              f"{len(chosen)} show(s); {deferred} episode(s) deferred")
        for sid in ordered:
            held = len(ordered[sid]) - len(chosen.get(sid, []))
            if held:
                print(f"    [defer] {sid}: {held} episode(s) wait for the "
                      f"next run")

    # Oldest release first, so the longest-waiting episode is also the one
    # processed first if the run dies partway through.
    return dict(sorted(chosen.items(), key=lambda kv: kv[1][0].published or ""))


def _warn_near_expiry(
    new_episodes: Dict[str, List[Episode]],
    chosen: Dict[str, List[Episode]],
    max_age_days: int,
) -> None:
    """Warn about deferred episodes approaching the age gate.

    ``max_age_days`` is a silent deadline: an episode starved by the cap for
    long enough stops being detected at all, with no failure recorded
    anywhere.  This is the only warning before that happens.
    """
    if not max_age_days:
        return
    today = datetime.now(timezone.utc).date()
    for show_id, episodes in new_episodes.items():
        taken = {id(e) for e in chosen.get(show_id, [])}
        for ep in episodes:
            if id(ep) in taken or not ep.published:
                continue
            try:
                age = (today - datetime.strptime(
                    ep.published[:10], "%Y-%m-%d").date()).days
            except ValueError:
                continue
            left = max_age_days - age
            if left <= 7:
                print(f"  [expiring] {show_id}: {ep.published} — "
                      f"{ep.title[:60]!r} drops out of the detection window "
                      f"in {left} day(s). Run --episode or raise the cap.")


def run_pipeline(args: argparse.Namespace) -> None:
    """Execute the full podcast-to-obsidian pipeline."""
    config = load_config()
    manifest = Manifest(CONFIG_DIR / "podcast-manifest.json")

    print("╔══════════════════════════════════════════════════════╗")
    print("║       podcast-to-obsidian — Pipeline Runner         ║")
    print("╚══════════════════════════════════════════════════════╝")
    print(f"  Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    stats = manifest.stats()
    print(f"  Manifest: {stats['shows']} shows, {stats['completed']} episodes processed")
    _warn_if_run_missed(SKILL_DIR / config.get("work_dir", ".work"))

    # Override config with CLI args
    if args.model:
        config["whisper_model"] = args.model
    if args.device:
        config["whisper_device"] = args.device
    if args.max_episodes is not None:
        config["max_episodes"] = args.max_episodes

    # Manual backfill overrides.  Default behaviour is new releases only;
    # reaching into a show's archive must always be an explicit request.
    if getattr(args, "ignore_watermark", False):
        config["only_new_releases"] = False
        config["max_age_days"] = 0
        print("\n  [backfill] Watermark ignored — considering all episodes in window")
    elif getattr(args, "backfill_since", None):
        config["only_new_releases"] = False
        config["backfill_since"] = args.backfill_since
        print(f"\n  [backfill] Considering episodes published on or after {args.backfill_since}")

    # Work directory
    work_dir = SKILL_DIR / config.get("work_dir", ".work")
    work_dir.mkdir(parents=True, exist_ok=True)

    # Reclaim audio abandoned by a killed run before doing anything else.
    # Run-scoped cleanup can never see these, and the run lock guarantees no
    # other pipeline is mid-download right now.
    n_orphans, mb_orphans = sweep_orphan_audio(
        work_dir / "audio",
        force=getattr(args, "purge_orphans", False),
    )
    if n_orphans:
        print(f"\n  [orphan] Reclaimed {n_orphans} abandoned file(s), "
              f"{mb_orphans:.1f} MB")

    # --- Step 1: Detect ---
    new_episodes = step_detect_episodes(
        config=config,
        manifest=manifest,
        show_filter=args.show,
    )

    if not new_episodes:
        print("\n✓ No new episodes to process. All caught up!")
        return

    # --- Episode filter ---
    if args.episode:
        needle = args.episode.lower()
        filtered = {}
        for show_id, episodes in new_episodes.items():
            matched = [ep for ep in episodes if needle in ep.title.lower()]
            if matched:
                filtered[show_id] = matched
        if not filtered:
            print(f"\n✗ No episodes matching '{args.episode}' found in new episodes.")
            return
        total_before = sum(len(eps) for eps in new_episodes.values())
        total_after = sum(len(eps) for eps in filtered.values())
        print(f"\n  --episode filter: {total_after}/{total_before} episodes match '{args.episode}'")
        new_episodes = filtered

    # --- Processing cap (per show) ---
    # Applied here, after --episode filtering, so a targeted title match is
    # never dropped by an unrelated cap on how many *other* new episodes a
    # show turned up this run.
    # Oldest first, so trimming a list keeps the episodes closest to the
    # watermark and the watermark advances without stepping over anything.
    new_episodes = _sort_oldest_first(new_episodes)

    max_ep = config.get("max_episodes", 5)
    for show_id, episodes in list(new_episodes.items()):
        if len(episodes) > max_ep:
            deferred = len(episodes) - max_ep
            new_episodes[show_id] = episodes[:max_ep]
            print(
                f"  [cap] {show_id}: processing the oldest {max_ep}/"
                f"{len(episodes)} (max_episodes={max_ep}); "
                f"{deferred} deferred to a later run"
            )

    # --- Check-only mode ---
    if args.check_only:
        print("\n=== New Episodes Available ===\n")
        for show_id, episodes in new_episodes.items():
            show_data = manifest.get_show(show_id)
            show_name = show_data["name"] if show_data else show_id
            print(f"  {show_name}:")
            for ep in episodes:
                print(f"    • {ep.published} — {ep.title}")
        return

    # --- Process each show's episodes ---
    total_written = 0
    global_episodes_processed = 0
    global_max = getattr(args, "global_max_episodes", None)
    transcribed_stems: List[str] = []

    # Ration the global budget fairly before any show starts downloading, so
    # the first show in the config can no longer spend all of it.
    detected_before_queue = new_episodes
    new_episodes = _fair_queue(new_episodes, global_max)
    _warn_near_expiry(
        detected_before_queue, new_episodes, config.get("max_age_days", 30)
    )

    for show_id, episodes in new_episodes.items():
        # Global cap: stop processing across all shows once we hit the limit
        if global_max is not None and global_episodes_processed >= global_max:
            print(f"\n  [global-cap] Reached --global-max-episodes={global_max}, stopping")
            break

        # Trim this show's episode list if global cap would be exceeded
        if global_max is not None:
            remaining = global_max - global_episodes_processed
            if len(episodes) > remaining:
                print(f"  [global-cap] Trimming {show_id} from {len(episodes)} to {remaining} episodes")
                episodes = episodes[:remaining]
        show_data = manifest.get_show(show_id)
        show_name = show_data["name"] if show_data else show_id
        print(f"\n{'='*60}")
        print(f"  Processing: {show_name} ({len(episodes)} episodes)")
        print(f"{'='*60}")

        # Step 2: Download
        downloaded = step_download(episodes, work_dir)
        if not downloaded:
            print(f"  [skip] No audio downloaded for {show_name}")
            continue

        # Step 3: Transcribe
        transcribed = step_transcribe(
            downloaded=downloaded,
            work_dir=work_dir,
            model=config.get("whisper_model", "large-v3"),
            device=config.get("whisper_device", "auto"),
            language=config.get("whisper_language"),
        )
        if not transcribed:
            print(f"  [skip] No transcriptions completed for {show_name}")
            continue

        # Audio is safe to purge once transcribed, regardless of whether
        # note generation/vault write later succeeds for this episode --
        # the transcript is already durably on disk.
        transcribed_stems.extend(audio_path.stem for _ep, audio_path, _tp, _meta in transcribed)

        # --- Transcribe-only mode: print paths and stop ---
        if args.transcribe_only:
            summaries_dir = work_dir / "summaries"
            summaries_dir.mkdir(parents=True, exist_ok=True)
            print(f"\n=== Transcripts ready for summarization ===")
            for ep, audio_path, transcript_path, meta in transcribed:
                summary_path = summaries_dir / (transcript_path.stem + ".json")
                print(f"  Episode : {ep.title}")
                print(f"  Transcript: {transcript_path}")
                print(f"  Summary → : {summary_path}")
                print()
            continue

        # Step 4: Generate notes
        notes = step_generate_notes(
            transcribed=transcribed,
            config=config,
            work_dir=work_dir,
            use_ai=not args.no_ai,
        )
        if not notes:
            print(f"  [skip] No notes generated for {show_name}")
            continue

        # Step 5: Write to vault
        written = step_write_to_vault(
            notes=notes,
            config=config,
            manifest=manifest,
            show_id=show_id,
            dry_run=args.dry_run,
        )
        total_written += written
        global_episodes_processed += len(episodes)

    # --- Cleanup ---
    if total_written > 0 and not args.dry_run:
        step_cleanup(
            work_dir=work_dir,
            written_episodes=transcribed_stems,
            keep_audio=args.keep_audio,
        )

    # --- Summary ---
    print(f"\n{'='*60}")
    print(f"  Pipeline Complete")
    print(f"{'='*60}")
    stats = manifest.stats()
    print(f"  Episodes written this run: {total_written}")
    print(f"  Manifest totals: {stats['shows']} shows, {stats['completed']} completed, {stats['failed']} failed")

    hand_off_to_sync(total_written, dry_run=args.dry_run)

    # Stamp completion last, so the next run's missed-run check only ever
    # compares against a run that actually reached the end.
    _write_heartbeat(work_dir, total_written)

    if not args.dry_run:
        commit_manifest(
            manifest,
            reason=f"{total_written} episode(s) written",
            enabled=not args.no_commit_manifest,
        )
    print()


# ---------------------------------------------------------------------------
# Sync hand-off
# ---------------------------------------------------------------------------

def hand_off_to_sync(notes_written: int, *, dry_run: bool = False) -> None:
    """Leave Obsidian running so Sync can push the notes this run wrote.

    Notes land on the vault filesystem, and Obsidian Sync only pushes while
    the desktop app is running. A 02:30 run with the app closed therefore
    leaves them on this machine alone: the phone's reader lists them anyway
    and every deep link fails with "file not found" — Obsidian telling the
    truth about a file that really isn't there.

    This gives Sync a window. It does not prove a push happened, and it does
    not pretend to. Set OBSIDIAN_AUTOLAUNCH=0 to keep the app closed and
    accept the lag instead.
    """
    if notes_written <= 0 or dry_run:
        return

    status = ensure_app_running()
    if status == "running":
        print("  [sync] Obsidian already running - Sync has a window to push")
    elif status == "launched":
        print("  [sync] Obsidian launched - Sync now has a window to push")
    elif status == "disabled":
        print("  [sync] Obsidian closed, OBSIDIAN_AUTOLAUNCH=0 - notes stay on this machine")
    else:
        print(f"  [sync] Obsidian could not be started ({status}) - notes stay on this machine")


# ---------------------------------------------------------------------------
# Manifest version control
# ---------------------------------------------------------------------------

def commit_manifest(manifest, reason: str, enabled: bool = True) -> None:
    """Commit the manifest after a run that changed it.

    The manifest is checked-in state that every successful run mutates, so
    without this it permanently dirties the working tree and its diff gets
    swept into whatever unrelated commit comes next.

    Deliberately narrow:
      * commits ONLY the manifest pathspec, so a staged index and any other
        working-tree edits are left exactly as they were;
      * never pushes — a scheduled run must not publish anything on its own;
      * never raises. A git problem is not a reason to fail a run whose real
        work (transcribe, write to vault) already succeeded.
    """
    if not enabled:
        return

    path = Path(manifest.path).resolve()
    repo = path.parent
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=repo, capture_output=True, text=True, timeout=15,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return  # not a git checkout — nothing to do

        # --quiet exits 1 when the path differs from HEAD.
        changed = subprocess.run(
            ["git", "diff", "--quiet", "HEAD", "--", str(path)],
            cwd=repo, capture_output=True, text=True, timeout=15,
        )
        if changed.returncode == 0:
            return  # manifest identical to HEAD — nothing to commit

        # Pathspec form: commits the working-tree version of this one file and
        # leaves the index untouched.
        done = subprocess.run(
            ["git", "commit", "--only", "--no-verify",
             "-m", f"chore(podcast-to-obsidian): update manifest — {reason}",
             "--", str(path)],
            cwd=repo, capture_output=True, text=True, timeout=60,
        )
        if done.returncode == 0:
            print(f"  [git] Manifest committed ({reason})")
        else:
            detail = (done.stderr or done.stdout).strip().splitlines()
            print(f"  [git] Manifest not committed: {detail[0] if detail else 'unknown error'}")
    except Exception as e:
        print(f"  [git] Manifest commit skipped: {e}")


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_add_show(args: argparse.Namespace) -> None:
    """Add a new show to config and manifest."""
    config = load_config()
    manifest = Manifest(CONFIG_DIR / "podcast-manifest.json")

    name = args.name
    rss_url = args.rss
    show_id = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')

    print(f"Adding show: {name}")
    print(f"  ID: {show_id}")
    print(f"  RSS: {rss_url}")

    # Add to config.json
    config.setdefault("shows", {})[show_id] = {
        "name": name,
        "rss_url": rss_url,
        "enabled": True,
    }
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=4, ensure_ascii=False)

    # Register in manifest
    manifest.add_show(show_id=show_id, name=name, rss_url=rss_url)
    manifest.save()
    commit_manifest(manifest, reason=f"add show {name}",
                    enabled=not args.no_commit_manifest)

    # Verify feed
    try:
        episodes = parse_feed(rss_url, max_episodes=3)
        print(f"  Feed verified: {len(episodes)} recent episodes found")
        for ep in episodes[:3]:
            print(f"    • {ep.published} — {ep.title}")
    except Exception as e:
        print(f"  [warn] Could not verify feed: {e}")

    print(f"\n✓ Show '{name}' added. Run the pipeline to process episodes.")


def cmd_seed_watermarks(args: argparse.Namespace) -> None:
    """Seed each show's release watermark from its newest completed episode.

    Lets an existing manifest adopt new-releases-only detection without the
    pipeline suddenly discovering (and reprocessing) a show's back catalogue.
    """
    manifest = Manifest(CONFIG_DIR / "podcast-manifest.json")

    print("\n=== Seed Release Watermarks ===\n")

    existing = {
        show_id: show.get("latest_published")
        for show_id, show in manifest._data.get("shows", {}).items()
        if show.get("latest_published")
    }
    seeded = manifest.seed_watermarks()

    for show_id, watermark in sorted(seeded.items()):
        print(f"  [seed] {show_id}: {watermark}")
    for show_id, watermark in sorted(existing.items()):
        print(f"  [keep] {show_id}: {watermark} (already set)")

    unseeded = [
        show_id
        for show_id, show in manifest._data.get("shows", {}).items()
        if not show.get("latest_published")
    ]
    for show_id in sorted(unseeded):
        print(f"  [none] {show_id}: no completed episodes — will use max_age_days on first run")

    if seeded:
        manifest.save()
        commit_manifest(manifest, reason=f"seed {len(seeded)} watermark(s)",
                        enabled=not args.no_commit_manifest)
        print(f"\n✓ Seeded {len(seeded)} shows. Episodes at or before each watermark "
              f"will no longer be auto-detected.")
    else:
        print("\n✓ Nothing to seed — all shows already have a watermark.")


def cmd_set_watermark(args: argparse.Namespace) -> None:
    """Force the release watermark for every show (or one) to a given date.

    `--set-watermark today` draws a line in the sand: everything currently in
    every feed becomes historical, and only genuinely future releases are
    auto-fetched.  Backfill stays available via --backfill-since.
    """
    raw = (args.set_watermark or "").strip().lower()
    if raw in ("today", "now"):
        target = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    else:
        target = args.set_watermark.strip()
        try:
            datetime.strptime(target, "%Y-%m-%d")
        except ValueError:
            print(f"\n✗ Invalid date '{target}'. Use YYYY-MM-DD or 'today'.")
            return

    manifest = Manifest(CONFIG_DIR / "podcast-manifest.json")
    shows = manifest._data.get("shows", {})

    print(f"\n=== Set Release Watermark → {target} ===\n")

    changed = 0
    for show_id, show in sorted(shows.items()):
        if args.show:
            needle = args.show.lower()
            if needle not in show_id.lower() and needle not in show.get("name", "").lower():
                continue

        current = show.get("latest_published", "") or ""
        if current and target < current and not args.force:
            print(f"  [keep] {show_id}: {current} (would lower to {target}; use --force)")
            continue
        if current == target:
            print(f"  [same] {show_id}: {target}")
            continue

        show["latest_published"] = target
        changed += 1
        print(f"  [set]  {show_id}: {current or '(none)'} → {target}")

    if changed:
        manifest.save()
        commit_manifest(manifest, reason=f"set watermark {target} on {changed} show(s)",
                        enabled=not args.no_commit_manifest)
        print(f"\n✓ Watermark set on {changed} shows. Episodes published on or before "
              f"{target} will no longer be auto-detected.")
        print("  Backfill manually with: --backfill-since YYYY-MM-DD [--show \"Name\"]")
    else:
        print("\n✓ No changes made.")


def cmd_list_shows(args: argparse.Namespace) -> None:
    """List all tracked shows."""
    manifest = Manifest(CONFIG_DIR / "podcast-manifest.json")
    shows = manifest.list_shows()

    if not shows:
        print("No shows tracked yet. Add one with --add-show --name 'X' --rss 'URL'")
        return

    print(f"\n{'='*60}")
    print(f"  Tracked Podcasts ({len(shows)} shows)")
    print(f"{'='*60}\n")
    for show in shows:
        status = "✓" if show["completed"] > 0 else "○"
        print(f"  {status} {show['name']}")
        print(f"    Episodes: {show['completed']} completed, {show['failed']} failed")
        if show.get("rss_url"):
            print(f"    RSS: {show['rss_url'][:60]}...")
        print()


def cmd_retry_failed(args: argparse.Namespace) -> None:
    """Retry failed episodes."""
    manifest = Manifest(CONFIG_DIR / "podcast-manifest.json")
    failed = manifest.get_failed_episodes()

    if not failed:
        print("No failed episodes to retry.")
        return

    print(f"\nRetrying {len(failed)} failed episodes...")
    for ep in failed:
        print(f"  • {ep['show_name']}: {ep.get('title', ep['episode_id'])}")
        print(f"    Error: {ep.get('error', 'unknown')}")

    # Reset failed status so pipeline picks them up. This must go through
    # remove_episode: a bare `del` is silently undone by the episode union in
    # Manifest.save(), which made this command a no-op.
    for ep in failed:
        manifest.remove_episode(ep["show_id"], ep["episode_id"])
    manifest.save()
    commit_manifest(manifest, reason=f"reset {len(failed)} failed episode(s)",
                    enabled=not args.no_commit_manifest)

    print("\nFailed episodes reset. Run the pipeline to retry them.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_scan_loops(args: argparse.Namespace) -> None:
    """Audit transcripts already on disk for repetition collapse.

    The loop detector runs inside the worker from now on, but it cannot help
    the back catalogue: those transcripts were written before it existed, and
    their notes are in the vault marked ``completed``.  This walks what is on
    disk, grades it with the same thresholds, and names the episodes whose
    notes were built on a looped transcript.

    Read-only apart from the sidecars, which are updated so the verdict
    survives and the "already transcribed, skip it" shortcut will refuse a
    transcript this scan rejected.
    """
    from lib import loop_detect

    config = load_config()
    work_dir = SKILL_DIR / config.get("work_dir", ".work")
    transcript_dir = work_dir / "transcripts"
    manifest = Manifest(CONFIG_DIR / "podcast-manifest.json")

    # stem -> (show name, episode title, note path), via the recorded note path
    index: Dict[str, tuple] = {}
    for show in (manifest._data.get("shows") or {}).values():
        for ep in (show.get("episodes") or {}).values():
            note = ep.get("note_path") or ""
            if note:
                stem = Path(note).stem
                index[stem] = (show.get("name", "?"), ep.get("title", "?"), note)

    # Shows detection will not visit at all, by display name.
    disabled_shows = {
        (cfg or {}).get("name")
        for cfg in (config.get("shows") or {}).values()
        if isinstance(cfg, dict) and not cfg.get("enabled")
    } - {None}

    print("\n=== Transcript repetition audit ===\n")
    print(f"  Thresholds: retry at run>={loop_detect.SUSPECT_MAX_RUN} or "
          f"ratio>={loop_detect.SUSPECT_LOOP_RATIO:.0%}; "
          f"reject at run>={loop_detect.CORRUPT_MAX_RUN} or "
          f"ratio>={loop_detect.CORRUPT_LOOP_RATIO:.0%}\n")

    buckets: Dict[str, List[tuple]] = {
        loop_detect.CORRUPT: [], loop_detect.SUSPECT: [], loop_detect.CLEAN: [],
    }
    for path in sorted(transcript_dir.glob("*.txt")):
        try:
            stats = loop_detect.analyze(path.read_text(encoding="utf-8",
                                                       errors="replace"))
        except OSError as e:
            print(f"  [warn] Could not read {path.name}: {e}")
            continue
        buckets[stats["verdict"]].append((path, stats))

        # Persist the verdict beside the transcript, without disturbing the
        # completion metadata already recorded there.
        sidecar = path.with_suffix(".meta.json")
        if sidecar.exists() and stats["verdict"] != loop_detect.CLEAN:
            try:
                meta = json.loads(sidecar.read_text(encoding="utf-8"))
                meta.update({
                    "loop_verdict": stats["verdict"],
                    "loop_max_run": stats["max_run"],
                    "loop_ratio": stats["loop_ratio"],
                    "loop_redundant_words": stats["redundant_words"],
                    "loop_offenders": stats["offenders"],
                    "loop_scanned_at": datetime.now(timezone.utc).isoformat(),
                })
                sidecar.write_text(json.dumps(meta, indent=2,
                                              ensure_ascii=False),
                                   encoding="utf-8")
            except Exception as e:
                print(f"  [warn] Could not update {sidecar.name}: {e}")

    total = sum(len(v) for v in buckets.values())
    for verdict, label in ((loop_detect.CORRUPT, "REJECTED — note is unreliable"),
                           (loop_detect.SUSPECT, "Minor repetition")):
        rows = sorted(buckets[verdict], key=lambda r: -r[1]["loop_ratio"])
        if not rows:
            continue
        print(f"  {label}: {len(rows)}")
        for path, stats in rows:
            show, title, note = index.get(path.stem, ("?", path.stem, ""))
            print(f"    - {path.stem[:72]}")
            print(f"        {loop_detect.describe(stats)}")
            if stats["offenders"]:
                print(f"        worst: {stats['offenders'][0]['count']}x "
                      f"{stats['offenders'][0]['line'][:70]!r}")
            if verdict == loop_detect.CORRUPT:
                print(f"        show: {show}")
                print(f"        note: {note or '(not in manifest)'}")
                print(f"        reprocess: python {Path(__file__).name} "
                      f"--show {show!r} --episode {title[:40]!r} "
                      f"--backfill-since {path.stem[:10]} --max-episodes 1")
                # Detection only walks shows enabled in config.json, so for a
                # disabled show the command above exits 0 having done
                # nothing. Say so rather than letting it look like a success.
                if show in disabled_shows:
                    print(f"        NOTE: {show!r} is disabled in "
                          f"config.json — that command will find nothing "
                          f"until you set enabled: true for it")
        print()

    print(f"  Scanned {total} transcripts: "
          f"{len(buckets[loop_detect.CLEAN])} clean, "
          f"{len(buckets[loop_detect.SUSPECT])} minor, "
          f"{len(buckets[loop_detect.CORRUPT])} rejected")

    if not buckets[loop_detect.CORRUPT]:
        print()
        return

    if not getattr(args, "reset_looped", False):
        print("\n  Rejected transcripts keep their vault notes for now. Note "
              "that the reprocess commands above only work after the episode "
              "is cleared from the manifest — re-run with --scan-loops "
              "--reset-looped to do that, then run each command.")
        print()
        return

    # --- Reset so the pipeline will actually reprocess them -------------
    #
    # Detection has two independent guards against redoing an episode: the
    # manifest dedup (title/id already present) and the release watermark.
    # Clearing the manifest entry defeats the first; the printed
    # --backfill-since defeats the second. Without both, a reprocess command
    # silently no-ops, which is how this flag came to exist.
    print("\n  --reset-looped: clearing rejected episodes so they can be "
          "reprocessed\n")
    cleared = 0
    doomed_paths: List[Path] = []
    for path, stats in buckets[loop_detect.CORRUPT]:
        show_id = episode_id = None
        for sid, show in (manifest._data.get("shows") or {}).items():
            for eid, ep in (show.get("episodes") or {}).items():
                if Path(ep.get("note_path") or "").stem == path.stem:
                    show_id, episode_id = sid, eid
                    break
            if show_id:
                break

        if show_id and episode_id:
            manifest.remove_episode(show_id, episode_id)
            cleared += 1
            doomed_paths.append(path)
            print(f"    [cleared] {show_id}: {path.stem[:60]}")
        else:
            print(f"    [warn] no manifest entry found for {path.stem[:60]} "
                  f"— nothing to clear")

    # Persist the manifest BEFORE deleting any transcript.
    #
    # Order matters: the transcript is what makes an episode findable by this
    # scan. Delete it first and then fail to save, and the episode becomes
    # invisible to --scan-loops while still sitting in the manifest as
    # completed — unreachable by the very command meant to fix it. That
    # happened once; hence this ordering.
    if cleared:
        manifest.save()
        commit_manifest(manifest,
                        reason=f"reset {cleared} looped episode(s)",
                        enabled=not getattr(args, "no_commit_manifest", False))

        for path in doomed_paths:
            for doomed in (path, path.with_suffix(".meta.json")):
                try:
                    doomed.unlink(missing_ok=True)
                except OSError as e:
                    print(f"    [warn] could not remove {doomed.name}: {e}")
    print(f"\n  {cleared} episode(s) cleared. Run each reprocess command "
          f"above; the vault note is overwritten when it completes.")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="podcast-to-obsidian — Podcast → Transcript → Obsidian pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Pipeline options
    parser.add_argument("--check-only", action="store_true",
                        help="Only detect new episodes, don't process")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run pipeline but don't write to vault")
    parser.add_argument("--show", type=str, default=None,
                        help="Process only this show (by name)")
    parser.add_argument("--model", type=str, default=None,
                        help="Whisper model override (tiny/base/small/medium/large-v3)")
    parser.add_argument("--device", type=str, default=None,
                        help="Compute device (auto/cpu/cuda)")
    parser.add_argument("--no-ai", action="store_true",
                        help="Skip AI summaries, use template-only mode")
    parser.add_argument("--transcribe-only", action="store_true",
                        help="Stop after transcription; print paths for orchestrator summarization")
    parser.add_argument("--max-episodes", type=int, default=None,
                        help="Max episodes to process per show (overrides config)")
    parser.add_argument("--episode", type=str, default=None,
                        help="Filter to episodes matching this title substring (case-insensitive)")
    parser.add_argument("--global-max-episodes", type=int, default=None,
                        help="Max total episodes to process across ALL shows (default: no limit)")

    # URL mode (one-off clips via yt-dlp — bypasses RSS + manifest)
    parser.add_argument("--url", type=str, default=None,
                        help="One-off mode: download + transcribe a single web video (X, YouTube, etc.) via yt-dlp")
    parser.add_argument("--clips-folder", type=str, default=None,
                        help="Vault subfolder for --url notes (default: Clips)")
    parser.add_argument("--show-name", type=str, default=None,
                        help="Override the auto-derived source label/folder (e.g. \"X — @servasyy_ai\")")
    parser.add_argument("--title", type=str, default=None,
                        help="Override the auto-derived note title (URL mode only)")

    # Subcommands
    parser.add_argument("--add-show", action="store_true",
                        help="Add a new show")
    parser.add_argument("--name", type=str, default=None,
                        help="Show name (for --add-show)")
    parser.add_argument("--rss", type=str, default=None,
                        help="RSS feed URL (for --add-show)")
    parser.add_argument("--list-shows", action="store_true",
                        help="List all tracked shows")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Retry failed episodes")
    parser.add_argument("--keep-audio", action="store_true",
                        help="Don't purge .mp3 files after successful run")
    parser.add_argument("--purge-orphans", action="store_true",
                        help="Remove ALL leftover audio in .work/audio at startup, "
                             "ignoring the 24h age check (audio abandoned by killed runs)")
    parser.add_argument("--no-commit-manifest", action="store_true",
                        help="Don't git-commit the manifest after a run that changed it "
                             "(default: commit it, so runs stop dirtying the working tree)")
    parser.add_argument("--backfill-since", type=str, default=None, metavar="YYYY-MM-DD",
                        help="Manual backfill: also consider episodes published on or "
                             "after this date, ignoring the release watermark. "
                             "Combine with --show and --episode to target precisely.")
    parser.add_argument("--ignore-watermark", action="store_true",
                        help="Manual backfill: consider every episode in the detection "
                             "window regardless of publish date. Use with care.")
    parser.add_argument("--seed-watermarks", action="store_true",
                        help="Set each show's release watermark from its newest completed "
                             "episode, then exit. Adopts new-releases-only behaviour on an "
                             "existing manifest without reprocessing anything.")
    parser.add_argument("--set-watermark", type=str, default=None, metavar="YYYY-MM-DD|today",
                        help="Force the release watermark for every show (or just --show X) "
                             "to a date, then exit. '--set-watermark today' draws a line in "
                             "the sand: nothing currently in any feed is auto-fetched again, "
                             "only future releases. Never lowers an existing watermark unless "
                             "--force is given.")
    parser.add_argument("--force", action="store_true",
                        help="Allow --set-watermark to lower an existing watermark")
    parser.add_argument("--scan-loops", action="store_true",
                        help="Audit every transcript in .work/transcripts for "
                             "Whisper repetition collapse, then exit. Grades "
                             "each with the same thresholds the worker uses and "
                             "names the episodes whose notes were built on a "
                             "looped transcript.")
    parser.add_argument("--reset-looped", action="store_true",
                        help="With --scan-loops: clear every rejected episode "
                             "from the manifest and delete its looped "
                             "transcript, so the printed reprocess commands "
                             "actually re-run it. Without this, dedup makes "
                             "them no-ops.")
    parser.add_argument("--add-corrections", type=str, default=None,
                        metavar='"wrong1=right1,wrong2=right2"',
                        help="Append vocabulary corrections to the glossary. "
                             "Format: comma-separated wrong=right pairs.")

    args = parser.parse_args()

    # Tee all output to .work/logs/<timestamp>.log before doing any work, so
    # unattended and detached runs always leave a debuggable artifact.
    log_path = _start_run_log()

    try:
        # Route to subcommands
        if args.add_corrections:
            # Parse "wrong1=right1,wrong2=right2" into a dict
            pairs = {}
            for pair in args.add_corrections.split(","):
                pair = pair.strip()
                if "=" not in pair:
                    parser.error(f"Invalid correction pair (missing '='): {pair!r}")
                wrong, right = pair.split("=", 1)
                wrong, right = wrong.strip(), right.strip()
                if wrong and right:
                    pairs[wrong] = right
            if pairs:
                transcriber = _get_transcriber()
                added = transcriber.add_corrections(pairs)
                print(f"Done: {added} new corrections added, {len(pairs) - added} already existed.")
            else:
                print("No valid correction pairs provided.")
            return
        elif args.add_show:
            if not args.name or not args.rss:
                parser.error("--add-show requires --name and --rss")
            cmd_add_show(args)
        elif args.seed_watermarks:
            cmd_seed_watermarks(args)
        elif args.set_watermark:
            cmd_set_watermark(args)
        elif args.scan_loops:
            cmd_scan_loops(args)
        elif args.list_shows:
            cmd_list_shows(args)
        elif args.retry_failed:
            cmd_retry_failed(args)
        elif args.url:
            run_url_pipeline(args)
        else:
            # Only the manifest-mutating full pipeline needs the lock. Read-only
            # maintenance commands above can safely run alongside it.
            lock = RunLock(SKILL_DIR / ".work" / "pipeline.lock")
            if not lock.acquire():
                sys.exit(75)  # EX_TEMPFAIL — scheduler should retry later
            try:
                run_pipeline(args)
            finally:
                lock.release()
    except Exception:
        # Make sure the traceback reaches the log file, not just the console.
        import traceback
        traceback.print_exc()
        raise
    finally:
        if log_path:
            print(f"\n  [log] {log_path}")


if __name__ == "__main__":
    main()
