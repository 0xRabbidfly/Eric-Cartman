"""Manifest manager — persistent tracking of processed podcast episodes.

The manifest is the system's memory. It tracks which episodes have been
downloaded, transcribed, and written to the vault, preventing duplicate
processing across runs.

Location: config/podcast-manifest.json (relative to skill root)
"""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Manifest schema
# ---------------------------------------------------------------------------
# {
#   "version": 1,
#   "shows": {
#     "<show_id>": {
#       "name": "Show Name",
#       "rss_url": "https://...",
#       "spotify_id": "...",        # optional
#       "episodes": {
#         "<episode_id>": {
#           "title": "Episode Title",
#           "published": "2026-02-20",
#           "audio_url": "https://...",
#           "transcript_path": "Podcasts/Show/2026-02-20 - Ep.txt",
#           "note_path": "Podcasts/Show/2026-02-20 - Ep.md",
#           "processed_at": "2026-02-28T12:30:00Z",
#           "status": "completed"    # completed | failed | skipped
#         }
#       }
#     }
#   }
# }

MANIFEST_VERSION = 1


class Manifest:
    """Persistent JSON manifest for tracking processed podcast episodes."""

    def __init__(self, manifest_path: Optional[Path] = None):
        if manifest_path is None:
            skill_dir = Path(__file__).parent.parent.parent.resolve()
            manifest_path = skill_dir / "config" / "podcast-manifest.json"
        self.path = Path(manifest_path)
        self._data: Dict[str, Any] = self._load()
        # Episodes this session deliberately removed, as (show_id, episode_id).
        # The episode merge in save() is a union, so a plain `del` is undone by
        # whatever is still on disk; without tombstones a deletion cannot
        # survive a save at all. See _merge_with_disk.
        self._removed: set = set()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load(self) -> Dict[str, Any]:
        """Load manifest from disk, or create empty scaffold."""
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("version", 0) < MANIFEST_VERSION:
                    data = self._migrate(data)
                return data
            except (json.JSONDecodeError, KeyError):
                # Corrupted — back up and start fresh
                backup = self.path.with_suffix(".json.bak")
                if self.path.exists():
                    self.path.rename(backup)
                return self._empty()
        return self._empty()

    def save(self) -> None:
        """Persist manifest to disk, merging in any concurrent changes.

        A run holds its in-memory manifest for the whole session, which can be
        hours. Writing that snapshot verbatim would clobber episodes another
        process recorded in the meantime — a last-writer-wins race that
        silently loses completed work. So re-read from disk first and merge
        episode-level, then write atomically via a process-unique temp file.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)

        merged = self._merge_with_disk(self._data)
        self._data = merged

        # Process-unique temp name: two concurrent writers sharing one temp
        # path can replace() each other's half-written file.
        tmp = self.path.with_suffix(f".json.tmp{os.getpid()}")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(merged, f, indent=2, ensure_ascii=False)
                f.write("\n")
            tmp.replace(self.path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def _merge_with_disk(self, mine: Dict[str, Any]) -> Dict[str, Any]:
        """Merge the in-memory manifest over whatever is currently on disk.

        Disk wins for shows/episodes this process never touched; memory wins
        for entries it did. Watermarks take the later of the two so a
        concurrent run can't roll one backwards.
        """
        if not self.path.exists():
            return mine
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                disk = json.load(f)
        except (json.JSONDecodeError, OSError):
            return mine
        if not isinstance(disk, dict) or "shows" not in disk:
            return mine

        merged = dict(disk)
        merged["version"] = MANIFEST_VERSION
        merged_shows = dict(disk.get("shows") or {})

        for show_id, my_show in (mine.get("shows") or {}).items():
            disk_show = merged_shows.get(show_id)
            if not isinstance(disk_show, dict):
                merged_shows[show_id] = my_show
                continue
            combined = dict(disk_show)
            combined.update({
                k: v for k, v in my_show.items() if k not in ("episodes", "latest_published")
            })
            episodes = dict(disk_show.get("episodes") or {})
            episodes.update(my_show.get("episodes") or {})
            combined["episodes"] = episodes
            # Watermark only ever moves forward.
            watermarks = [
                w for w in (disk_show.get("latest_published"),
                            my_show.get("latest_published")) if w
            ]
            if watermarks:
                combined["latest_published"] = max(watermarks)
            merged_shows[show_id] = combined

        # Re-apply this session's deliberate removals last.
        #
        # The episode merge above is a union, so it faithfully resurrects
        # anything still present on disk — including entries this session
        # removed on purpose. Without this step `--retry-failed` and
        # `--scan-loops --reset-looped` both appear to work and change
        # nothing: the delete happens in memory, save() merges it straight
        # back, and detection then skips the episode as already processed.
        for show_id, episode_id in self._removed:
            show = merged_shows.get(show_id)
            if isinstance(show, dict):
                (show.get("episodes") or {}).pop(episode_id, None)

        merged["shows"] = merged_shows
        return merged

    def remove_episode(self, show_id: str, episode_id: str) -> bool:
        """Delete an episode so the pipeline will consider it new again.

        Removal is tombstoned for the life of this Manifest instance, because
        save() merges with disk and a bare `del` would not survive it.

        Note this does **not** lower the show's watermark, which never moves
        backwards: a caller reprocessing an older episode still needs
        ``--backfill-since`` to get past the recency gate.
        """
        show = self._data.get("shows", {}).get(show_id)
        existed = bool(show and episode_id in (show.get("episodes") or {}))
        if existed:
            del show["episodes"][episode_id]
        self._removed.add((show_id, episode_id))
        return existed

    @staticmethod
    def _empty() -> Dict[str, Any]:
        return {"version": MANIFEST_VERSION, "shows": {}}

    @staticmethod
    def _migrate(data: Dict) -> Dict:
        """Migrate older manifest formats to current version."""
        data["version"] = MANIFEST_VERSION
        # Future migrations go here
        return data

    # ------------------------------------------------------------------
    # Shows
    # ------------------------------------------------------------------

    def list_shows(self) -> List[Dict[str, Any]]:
        """Return list of all tracked shows with episode counts."""
        result = []
        for show_id, show in self._data.get("shows", {}).items():
            episodes = show.get("episodes", {})
            completed = sum(1 for e in episodes.values() if e.get("status") == "completed")
            result.append({
                "id": show_id,
                "name": show.get("name", show_id),
                "rss_url": show.get("rss_url", ""),
                "spotify_id": show.get("spotify_id", ""),
                "total_episodes": len(episodes),
                "completed": completed,
                "failed": sum(1 for e in episodes.values() if e.get("status") == "failed"),
            })
        return result

    def add_show(
        self,
        show_id: str,
        name: str,
        rss_url: str,
        spotify_id: str = "",
    ) -> None:
        """Register a new show in the manifest."""
        shows = self._data.setdefault("shows", {})
        if show_id not in shows:
            shows[show_id] = {
                "name": name,
                "rss_url": rss_url,
                "spotify_id": spotify_id,
                "episodes": {},
            }
        else:
            # Update metadata, preserve episodes
            shows[show_id]["name"] = name
            if rss_url:
                shows[show_id]["rss_url"] = rss_url
            if spotify_id:
                shows[show_id]["spotify_id"] = spotify_id

    def get_show(self, show_id: str) -> Optional[Dict[str, Any]]:
        """Get show data by ID."""
        return self._data.get("shows", {}).get(show_id)

    def get_show_by_name(self, name: str) -> Optional[tuple]:
        """Find a show by name (case-insensitive). Returns (show_id, show_data)."""
        for show_id, show in self._data.get("shows", {}).items():
            if show.get("name", "").lower() == name.lower():
                return (show_id, show)
        return None

    # ------------------------------------------------------------------
    # Episodes
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_title(title: str) -> str:
        """Normalize an episode title for fuzzy dedup matching."""
        return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()

    def find_episode(
        self,
        show_id: str,
        episode_id: str = "",
        title: str = "",
        published: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Find an episode by key, rss_guid, or (title + published) fallback.

        Episodes may be keyed by Spotify ID (Spotify-MCP detection) or RSS
        GUID (RSS detection) for the same underlying episode. Exact-key-only
        matching lets the other detection path see the episode as new and
        reprocess it, so we also match on rss_guid and normalized
        title+published.
        """
        show = self._data.get("shows", {}).get(show_id, {})
        episodes = show.get("episodes", {})
        if episode_id and episode_id in episodes:
            return episodes[episode_id]
        if episode_id:
            for ep in episodes.values():
                if ep.get("rss_guid") == episode_id or ep.get("spotify_id") == episode_id:
                    return ep
        if title and published:
            want = self._normalize_title(title)
            for ep in episodes.values():
                if ep.get("published") == published and self._normalize_title(ep.get("title", "")) == want:
                    return ep
        return None

    def is_processed(
        self,
        show_id: str,
        episode_id: str,
        title: str = "",
        published: str = "",
    ) -> bool:
        """Check if an episode has already been processed (completed).

        Pass title/published when available so episodes recorded under a
        different key (Spotify ID vs RSS GUID) still match.
        """
        ep = self.find_episode(show_id, episode_id, title=title, published=published)
        return bool(ep) and ep.get("status") == "completed"

    def is_known(self, show_id: str, episode_id: str) -> bool:
        """Check if an episode exists in the manifest (any status)."""
        show = self._data.get("shows", {}).get(show_id, {})
        return episode_id in show.get("episodes", {})

    def get_failed_episodes(self, show_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Get all failed episodes, optionally filtered by show."""
        failed = []
        shows = self._data.get("shows", {})
        for sid, show in shows.items():
            if show_id and sid != show_id:
                continue
            for eid, ep in show.get("episodes", {}).items():
                if ep.get("status") == "failed":
                    failed.append({
                        "show_id": sid,
                        "show_name": show.get("name", sid),
                        "episode_id": eid,
                        **ep,
                    })
        return failed

    def mark_episode(
        self,
        show_id: str,
        episode_id: str,
        *,
        title: str = "",
        published: str = "",
        audio_url: str = "",
        transcript_path: str = "",
        note_path: str = "",
        status: str = "completed",
        error: str = "",
    ) -> None:
        """Record an episode in the manifest.

        Call this ONLY after a successful vault write (for completed status).
        """
        shows = self._data.setdefault("shows", {})
        show = shows.setdefault(show_id, {"name": show_id, "rss_url": "", "episodes": {}})
        episodes = show.setdefault("episodes", {})
        episodes[episode_id] = {
            "title": title,
            "published": published,
            "audio_url": audio_url,
            "transcript_path": transcript_path,
            "note_path": note_path,
            "processed_at": datetime.now(timezone.utc).isoformat(),
            "status": status,
        }
        if error:
            episodes[episode_id]["error"] = error

        # Advance the release watermark only on success.  A failed episode
        # must not raise the bar, or a retry would be filtered out as
        # "historical" on the next run.
        if status == "completed" and published:
            self.advance_watermark(show_id, published)

    # ------------------------------------------------------------------
    # Release watermark
    #
    # The watermark is the publish date of the newest episode successfully
    # processed for a show.  Detection ignores anything at or below it, so
    # the pipeline only ever picks up genuinely new releases and never walks
    # backwards into a show's archive.  Backfill is a deliberate manual act
    # (see seed_watermarks / --backfill-since).
    # ------------------------------------------------------------------

    def get_watermark(self, show_id: str) -> str:
        """Newest published date processed for a show ('' if none)."""
        show = self._data.get("shows", {}).get(show_id, {})
        return show.get("latest_published", "") or ""

    def advance_watermark(self, show_id: str, published: str) -> bool:
        """Raise the watermark if `published` is newer.  Never lowers it.

        Returns True if the watermark moved.
        """
        if not published:
            return False
        shows = self._data.setdefault("shows", {})
        show = shows.setdefault(show_id, {"name": show_id, "rss_url": "", "episodes": {}})
        current = show.get("latest_published", "") or ""
        # ISO dates (YYYY-MM-DD) compare correctly as strings.
        if published > current:
            show["latest_published"] = published
            return True
        return False

    def seed_watermarks(self) -> Dict[str, str]:
        """Set each show's watermark from its newest completed episode.

        Used to adopt watermark behaviour on an existing manifest without
        reprocessing everything already in the vault.  Returns
        {show_id: watermark} for shows that were seeded.
        """
        seeded = {}
        for show_id, show in self._data.get("shows", {}).items():
            if show.get("latest_published"):
                continue  # already seeded; don't disturb it
            dates = [
                ep.get("published", "")
                for ep in show.get("episodes", {}).values()
                if ep.get("status") == "completed" and ep.get("published")
            ]
            if dates:
                newest = max(dates)
                show["latest_published"] = newest
                seeded[show_id] = newest
        return seeded

    def get_new_episodes(self, show_id: str, candidate_ids: List[str]) -> List[str]:
        """Filter candidate episode IDs to only those not yet processed."""
        show = self._data.get("shows", {}).get(show_id, {})
        episodes = show.get("episodes", {})
        return [
            eid for eid in candidate_ids
            if eid not in episodes or episodes[eid].get("status") == "failed"
        ]

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    def stats(self) -> Dict[str, int]:
        """Return summary statistics."""
        total_shows = 0
        total_episodes = 0
        completed = 0
        failed = 0
        for show in self._data.get("shows", {}).values():
            total_shows += 1
            for ep in show.get("episodes", {}).values():
                total_episodes += 1
                if ep.get("status") == "completed":
                    completed += 1
                elif ep.get("status") == "failed":
                    failed += 1
        return {
            "shows": total_shows,
            "episodes": total_episodes,
            "completed": completed,
            "failed": failed,
        }
