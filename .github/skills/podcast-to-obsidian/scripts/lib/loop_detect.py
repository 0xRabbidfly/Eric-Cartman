#!/usr/bin/env python3
"""Detection for Whisper repetition-loop collapse.

Whisper conditions each decode window on the text it has just produced
(faster-whisper's ``condition_on_previous_text`` defaults to True).  When one
window decodes badly the model can latch onto its own last sentence and emit
it over and over, replacing real speech for minutes at a time.

This is not hypothetical here.  An observed run collapsed a 78-minute
Moonshots episode into 520 segments of which a single sentence accounted for
97, leaving 46% of the file's words redundant.  The note generated from it
was written to the vault and marked ``completed``.

The reason nothing caught it is that the file which comes out is well-formed
and *longer* than a clean short transcript.  Neither the "exists and is
non-empty" test nor the words-per-minute coverage check fires, because the
loop inflates the very word count the coverage check measures.  Detection has
to look at the text's structure, not its size.

Two signals, because the failure takes two shapes:

``max_run``
    Longest run of *consecutive* identical lines -- the classic latch, where
    one sentence repeats until the decode window moves past it.

``loop_ratio``
    Redundant words as a fraction of total words, over every line occurring
    more than twice.  This catches a loop that recurs in bursts across an
    episode instead of in one block.

Only lines of at least ``MIN_LOOP_WORDS`` words count toward either signal.
Conversational filler ("Yeah.", "Exactly.", "All right.") repeats
legitimately dozens of times in an interview -- one healthy transcript here
has "Yeah." 44 times.  Counting short lines flags 47 of 227 transcripts, the
great majority of them fine.
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

# A line must carry this many words before its repetition means anything.
# At 6 the detector flagged stock interview filler -- "I think that's a good
# question", "and there's a reason for that" -- which a host really does say
# six times in two hours. Every genuine latch observed here repeats a full
# sentence well past this length, so 9 costs nothing in recall.
MIN_LOOP_WORDS = 9

# Re-transcribe at or above either of these.  Measured over the 227
# transcripts already on disk, these pick out ~7% of files; dropping
# SUSPECT_MAX_RUN to 4 instead flags 15%, nearly all of them 4-run latches
# costing a second or two of audio that are not worth a retry.
SUSPECT_MAX_RUN = 6
SUSPECT_LOOP_RATIO = 0.02

# Refuse to summarize at or above either of these, even after a retry.
CORRUPT_MAX_RUN = 12
CORRUPT_LOOP_RATIO = 0.20

CLEAN = "clean"
SUSPECT = "suspect"
CORRUPT = "corrupt"

_WS = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\s]")


def normalize(line: str) -> str:
    """Collapse a line to its comparable core.

    Whisper's repeats are rarely byte-identical -- the same sentence comes
    back with a different trailing comma or capitalisation -- so comparing raw
    lines undercounts a latch badly.
    """
    return _WS.sub(" ", _PUNCT.sub("", line.lower())).strip()


def _verdict(max_run: int, loop_ratio: float) -> str:
    if max_run >= CORRUPT_MAX_RUN or loop_ratio >= CORRUPT_LOOP_RATIO:
        return CORRUPT
    if max_run >= SUSPECT_MAX_RUN or loop_ratio >= SUSPECT_LOOP_RATIO:
        return SUSPECT
    return CLEAN


def analyze(text: str) -> Dict[str, object]:
    """Measure repetition collapse in a transcript."""
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    total_words = len(text.split())

    # Only substantive lines participate in either signal.
    considered: List[str] = []
    for line in raw_lines:
        norm = normalize(line)
        if len(norm.split()) >= MIN_LOOP_WORDS:
            considered.append(norm)

    counts: Dict[str, int] = {}
    for norm in considered:
        counts[norm] = counts.get(norm, 0) + 1

    # Longest run of consecutive identical substantive lines.  Consecutive is
    # measured over the considered lines alone, so a stray "Yeah." dropped
    # into the middle of a latch does not reset the run.
    max_run, run_line = 0, ""
    cur, prev = 0, None
    for norm in considered:
        cur = cur + 1 if norm == prev else 1
        prev = norm
        if cur > max_run:
            max_run, run_line = cur, norm

    redundant_words = sum(
        len(norm.split()) * (n - 1) for norm, n in counts.items() if n > 2
    )
    loop_ratio = (redundant_words / total_words) if total_words else 0.0
    offenders = sorted(((n, s) for s, n in counts.items() if n > 2), reverse=True)

    return {
        "total_words": total_words,
        "total_lines": len(raw_lines),
        "considered_lines": len(considered),
        "max_run": max_run,
        "max_run_line": run_line[:120],
        "redundant_words": redundant_words,
        "loop_ratio": round(loop_ratio, 4),
        "offenders": [{"count": n, "line": s[:120]} for n, s in offenders[:5]],
        "verdict": _verdict(max_run, loop_ratio),
    }


def describe(stats: Dict[str, object]) -> str:
    """One-line human summary for logs."""
    return "verdict=%s max_run=%s loop_ratio=%.1f%% redundant=%s/%s words" % (
        stats.get("verdict"),
        stats.get("max_run"),
        float(stats.get("loop_ratio") or 0) * 100,
        stats.get("redundant_words"),
        stats.get("total_words"),
    )


def is_better(new: Dict[str, object], old: Dict[str, object]) -> bool:
    """True when ``new`` is the less looped of two attempts.

    Ratio decides first; a tie goes to the shorter latch.  A retry that merely
    produced more words is not an improvement, since the loop is itself what
    inflates word count.
    """
    n_ratio = float(new.get("loop_ratio") or 0)
    o_ratio = float(old.get("loop_ratio") or 0)
    if abs(n_ratio - o_ratio) > 1e-6:
        return n_ratio < o_ratio
    return int(new.get("max_run") or 0) < int(old.get("max_run") or 0)
