#!/usr/bin/env python3
"""
obsidian-daily-research — Lightweight daily research pipeline.

Scans 5 topic tracks (agents, skills, models, MCP, RAG) using the
last30days lib in 'scan' mode, deduplicates against your Obsidian vault,
and writes a structured daily note.

Usage:
    python run.py                      # Full daily pipeline
    python run.py --topic agents       # Single topic only
    python run.py --dry-run            # Fetch + score, print to stdout
    python run.py --show-dedup         # Dump seen URLs from vault
    python run.py --costs              # Show token cost estimate after run

Scheduled via Windows Task Scheduler (see schedule.ps1).
"""

import argparse
import copy
import io
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Force UTF-8 on Windows
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# Resolve paths
SCRIPT_DIR = Path(__file__).parent.resolve()
SKILL_DIR = SCRIPT_DIR.parent
PIPELINE_MD = SKILL_DIR / "pipeline.md"

# Vendor dir holds selective copies of last30days + obsidian modules
# (no external skill dependencies at runtime)
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# Import our own modules via direct file import (avoids 'lib' name clash)
import importlib.util

def _load_local_module(name: str, filepath: Path):
    """Load a module from the obsidian-daily-research scripts/lib/ directory."""
    spec = importlib.util.spec_from_file_location(name, str(filepath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

_local_lib = SCRIPT_DIR / "lib"
topics_mod = _load_local_module("dr_topics", _local_lib / "topics.py")
vault = _load_local_module("dr_vault", _local_lib / "vault_v2.py")

# Feedback file path (relative to vault)

CLAUDE_CLI = r"C:\Users\nuno_\.local\bin\claude.exe"


# ---------------------------------------------------------------------------
# Model auto-resolution — query xAI API for latest available models
# ---------------------------------------------------------------------------

def resolve_xai_model(api_key: str, preferred: str = "grok-4-1-fast") -> str:
    """Query xAI API for available models and return the best one.

    Strategy: prefer the configured model if available, otherwise pick the
    latest grok text/chat model. Filters out image/video/build models.
    Falls back to preferred if the API call fails.
    """
    # Substrings that indicate non-text models (image gen, video gen, build tools)
    _EXCLUDE = ["imagine", "image", "video", "build", "embed"]

    try:
        req = urllib.request.Request(
            "https://api.x.ai/v1/models",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        models = data.get("data", [])
        if not models:
            return preferred

        # Extract grok text/chat model IDs (exclude image/video/build models)
        grok_models = []
        for m in models:
            mid = m.get("id", "")
            if "grok" not in mid.lower():
                continue
            if any(exc in mid.lower() for exc in _EXCLUDE):
                continue
            grok_models.append(mid)

        if not grok_models:
            return preferred

        # If preferred is available, use it
        if preferred in grok_models:
            return preferred

        # Pick the best model:
        # 1. Prefer non-reasoning variants (cheaper, faster for search tasks)
        # 2. Sort by version number descending (extract numeric version from name)
        # 3. Among same version, prefer shorter names (simpler = more stable)
        non_reasoning = [m for m in grok_models if "reasoning" not in m and "multi-agent" not in m]
        candidates = non_reasoning if non_reasoning else grok_models

        def _version_key(model_id: str) -> tuple:
            """Extract version number for sorting. grok-4.5 → (4, 5), grok-4.20-0309 → (4, 20)."""
            match = re.search(r'grok-(\d+)\.?(\d+)?', model_id)
            if match:
                major = int(match.group(1))
                minor = int(match.group(2)) if match.group(2) else 0
                return (major, minor, -len(model_id))
            return (0, 0, -len(model_id))

        candidates.sort(key=_version_key, reverse=True)
        chosen = candidates[0]
        print(f"[model] Configured model '{preferred}' not found. Available text models: {grok_models}")
        print(f"[model] Selected '{chosen}'")
        return chosen

    except Exception as e:
        print(f"[model] Could not query xAI models API ({e}), using '{preferred}'")
        return preferred


# ---------------------------------------------------------------------------
# Token / cost tracking
# ---------------------------------------------------------------------------

# Default cost rates per 1M tokens (USD) — used ONLY as fallback when the API
# does not return an exact cost.  xAI responses include `cost_in_usd_ticks`
# (exact cost), so rates below are irrelevant for Grok models in practice.
# Override via DEFAULT_COST_RATES dict above.
DEFAULT_COST_RATES = {
    # Anthropic — synthesis
    "claude-sonnet-4-6": {"input": 3.00, "output": 15.00},
    "claude-haiku-4-5":  {"input": 0.80, "output": 4.00},
    # xAI — fallback only; prefer cost_in_usd_ticks from API response
    "grok-4-1-fast": {"input": 2.00, "output": 8.00},
    "grok-3":        {"input": 3.00, "output": 15.00},
}


class TokenTracker:
    """Accumulates token usage and costs across all API calls.

    Uses exact cost from `cost_in_usd_ticks` when available (xAI),
    otherwise falls back to rate-based estimation (OpenAI).
    """

    def __init__(self, cost_rates: dict | None = None):
        self.calls: list[dict] = []  # individual call records
        self.rates = {**DEFAULT_COST_RATES, **(cost_rates or {})}

    def record(self, label: str, model: str, usage: dict | None):
        """Record a single API call's usage.

        Args:
            label:  Human-readable call label (e.g. 'X/agents')
            model:  Model name used
            usage:  Raw usage dict from API response (or None)
        """
        if not usage:
            self.calls.append({"label": label, "model": model,
                               "input": 0, "output": 0, "total": 0,
                               "exact_cost": None})
            return
        # OpenAI Responses API uses input_tokens/output_tokens
        # OpenAI Chat Completions uses prompt_tokens/completion_tokens
        inp = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
        out = usage.get("output_tokens") or usage.get("completion_tokens") or 0
        total = usage.get("total_tokens") or (inp + out)

        # xAI returns exact cost in cost_in_usd_ticks (1 tick = 1e-10 USD)
        exact_cost = None
        ticks = usage.get("cost_in_usd_ticks")
        if ticks is not None:
            exact_cost = ticks / 10_000_000_000

        # Keep the raw usage too: xAI bills server-side tool calls (x_search,
        # web_search) on top of tokens, and only the full object shows them.
        self.calls.append({"label": label, "model": model,
                           "input": inp, "output": out, "total": total,
                           "exact_cost": exact_cost, "raw_usage": usage})

    # --- Aggregations -------------------------------------------------------

    @property
    def total_input(self) -> int:
        return sum(c["input"] for c in self.calls)

    @property
    def total_output(self) -> int:
        return sum(c["output"] for c in self.calls)

    @property
    def total_tokens(self) -> int:
        return sum(c["total"] for c in self.calls)

    @property
    def num_calls(self) -> int:
        return len(self.calls)

    def _estimate_cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        """Estimate cost in USD from per-token rates (fallback when no exact cost)."""
        rate = self.rates.get(model)
        if not rate:
            # Try prefix match (e.g. 'gpt-4o-2024-08-06' → 'gpt-4o')
            for key in self.rates:
                if model.startswith(key):
                    rate = self.rates[key]
                    break
        if not rate:
            return 0.0
        return (input_tokens * rate["input"] + output_tokens * rate["output"]) / 1_000_000

    def _call_cost(self, c: dict) -> float:
        """Return cost for a single call: exact if available, otherwise estimated."""
        if c.get("exact_cost") is not None:
            return c["exact_cost"]
        return self._estimate_cost(c["model"], c["input"], c["output"])

    @property
    def total_cost(self) -> float:
        return sum(self._call_cost(c) for c in self.calls)

    @property
    def has_exact_costs(self) -> bool:
        """True if at least one call provided exact cost from the API."""
        return any(c.get("exact_cost") is not None for c in self.calls)

    def by_model(self) -> dict:
        """Aggregate tokens and cost grouped by model."""
        agg: dict[str, dict] = {}
        for c in self.calls:
            m = c["model"]
            if m not in agg:
                agg[m] = {"input": 0, "output": 0, "total": 0, "calls": 0,
                          "cost": 0.0, "has_exact": False}
            agg[m]["input"] += c["input"]
            agg[m]["output"] += c["output"]
            agg[m]["total"] += c["total"]
            agg[m]["calls"] += 1
            agg[m]["cost"] += self._call_cost(c)
            if c.get("exact_cost") is not None:
                agg[m]["has_exact"] = True
        return agg

    def summary_dict(self) -> dict:
        """Return a summary dict for frontmatter / serialization."""
        bm = self.by_model()
        all_exact = all(d["has_exact"] for d in bm.values()) if bm else False
        cost_key = "cost_usd" if all_exact else "estimated_cost_usd"
        return {
            "total_tokens": self.total_tokens,
            "input_tokens": self.total_input,
            "output_tokens": self.total_output,
            "api_calls": self.num_calls,
            cost_key: round(self.total_cost, 4),
            "by_model": {
                m: {"tokens": d["total"], "calls": d["calls"],
                    "cost_usd": round(d["cost"], 4),
                    "exact": d["has_exact"]}
                for m, d in bm.items()
            },
        }


def _extract_usage(response: dict) -> dict | None:
    """Extract usage dict from an API response (OpenAI or xAI).

    Top-level tool-usage fields (e.g. xAI's server_side_tool_usage) are folded
    in under their own keys so the per-call report can show them.
    """
    if not isinstance(response, dict):
        return None
    usage = response.get("usage")
    if usage is None:
        return None
    usage = dict(usage)
    for key, val in response.items():
        if key != "usage" and ("tool" in key or "source" in key) and not isinstance(val, list):
            usage.setdefault(key, val)
    return usage


def print_cost_report(tracker: "TokenTracker") -> None:
    """Print run totals plus a per-call breakdown with any tool-usage fields."""
    ts = tracker.summary_dict()
    total_cost = ts.get("cost_usd") or ts.get("estimated_cost_usd", 0)
    cost_tag = "" if "cost_usd" in ts else "~"
    print(f"\n[tokens] {ts['api_calls']} API calls | {ts['total_tokens']:,} tokens | {cost_tag}${total_cost:.4f}")
    for model, data in tracker.by_model().items():
        tag = "" if data["has_exact"] else "~"
        print(f"  {model}: {data['calls']}× | {data['total']:,} tokens | {tag}${data['cost']:.4f}")
    token_keys = {"input_tokens", "output_tokens", "prompt_tokens",
                  "completion_tokens", "total_tokens", "cost_in_usd_ticks"}
    for c in tracker.calls:
        raw = c.get("raw_usage") or {}
        extras = {k: v for k, v in raw.items() if k not in token_keys and v not in (None, 0, {}, [])}
        print(f"  [call] {c['label']}: {c['input']:,} in / {c['output']:,} out | "
              f"${tracker._call_cost(c):.4f} | {json.dumps(extras, default=str)}")


# ---------------------------------------------------------------------------
# Pipeline config — parsed from pipeline.md (single source of truth)
# ---------------------------------------------------------------------------

# Quality filter defaults. X account membership is derived from pipeline.md,
# not hardcoded here.
DEFAULT_QUALITY_FILTERS = {
    "min_engagement": {"x_likes": 100},
    "long_form_bonus": 15,
    # NOTE: scan-mode tweet text is capped at 2000 chars by parse_x_response;
    # this threshold must stay comfortably below that cap or deep-dive
    # classification becomes unreachable (it was 800 vs a 500-char cap for
    # months — every deep_dives count was 0).
    "long_form_min_chars": 400,
    "article_domains": [
        "medium.com", "substack.com", "arxiv.org", "github.com",
        "huggingface.co", "openai.com", "anthropic.com", "blog.",
        "notion.site", "dev.to", "towardsdatascience.com",
        "newsletter.", "mirror.xyz", "deepmind.google",
        "latent.space", "mckinsey.com", "cursor.com/blog",
        "manus.im/blog", "cognition.ai", "langchain.com",
        "paddo.dev", "honra.io", "philschmid.de",
    ],
    "priority_accounts": {
        "x": [],
    },
    "priority_account_bonus": 20,
    "spam_detection": {
        "enabled": True,
        "claim_link_mismatch_patterns": [
            {"claim_regex": r"official\s+(anthropic|openai|google|meta)\b",
             "link_must_contain": ["anthropic.com", "openai.com", "google.com",
                                   "deepmind.google", "meta.com",
                                   "github.com/anthropics", "github.com/openai",
                                   "github.com/google"]},
            {"claim_regex": r"official\s+guide|official\s+docs",
             "link_must_contain": [".com/anthropics/", ".com/openai/",
                                   ".com/google/", "docs.anthropic.com",
                                   "platform.openai.com"]},
        ],
        "low_effort_patterns": [
            "follow me for more", "like and retweet",
            "DM me for", "link in bio", r"drop a .* if you",
        ],
    },
    "lab_accounts": {},
}

# Group names in pipeline.md that mark an account as speaking for a lab.
# Membership here is functional, not cosmetic: these accounts bypass the
# engagement floor and are promoted into the daily note's Lab Pulse section.
# A group name absent from this map is display-only.
LAB_GROUP_MAP = {
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "google",
    "meta": "meta",
    "mistral": "mistral",
    "xai": "xai",
    "spacexai": "xai",  # post-merger brand; same lab key so downstream is unchanged
    "moonshot": "moonshot",
}

# xAI's `allowed_x_handles` accepts at most 10 handles and truncates silently
# past that (see xai_x.py), so must-follow handles are scanned in chunks.
MUST_FOLLOW_BATCH_SIZE = 10

# Prominent Voices asks the model for 8-15 items but has averaged 5.7/day. Retry
# below this floor instead of only on a completely empty response.
PROMINENT_MIN_ITEMS = 8


def _apply_derived_quality_filters(config: dict) -> dict:
    """Populate quality filter account lists from pipeline-defined accounts."""
    qf = copy.deepcopy(config.get("quality_filters") or DEFAULT_QUALITY_FILTERS)

    priority = qf.setdefault("priority_accounts", {})
    priority["x"] = [
        acct["handle"].lstrip("@").lower()
        for acct in config.get("must_follow_accounts", [])
    ]

    lab_accounts: dict[str, list[str]] = {}
    for acct in config.get("must_follow_accounts", []):
        group = (acct.get("group") or "").strip().lower()
        lab_key = LAB_GROUP_MAP.get(group)
        if not lab_key:
            continue
        lab_accounts.setdefault(lab_key, []).append(acct["handle"].lstrip("@").lower())
    qf["lab_accounts"] = lab_accounts

    config["quality_filters"] = qf
    return config


def _parse_pipeline_md(path: Path) -> dict:
    """Parse pipeline.md into a config dict.

    Extracts three sections:
      # Topics      → config["topics"]  (list of dicts)
      # Must-Follow → config["must_follow_accounts"]  (list of dicts with group)
      # Settings    → merged into config top-level keys

    Lines starting with `>` are comments. Blank lines are ignored.
    """
    config = {
        # Sensible defaults
        "vault_path": str(Path.home() / "Documents" / "Obsidian Vault"),
        "dailies_folder": "Research/Dailies",
        "library_folder": "Research/Library",
        "items_per_topic": 8,
        "reading_list_max": 15,
        "depth": "scan",
        "quality_filters": DEFAULT_QUALITY_FILTERS,
        "topics": [],
        "must_follow_accounts": [],
        "discovery_accounts": [],
        "auto_capture_accounts": [],
        "capture_feeds": [],
    }

    if not path.exists():
        return config

    section = None  # "topics" | "must-follow" | "settings"
    current_group = "Other"

    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()

            # Skip blanks and comments
            if not line or line.startswith(">"):
                continue

            # Top-level section headers (# Topics, # Must-Follow, # Settings)
            if line.startswith("# ") and not line.startswith("## "):
                header = line[2:].strip().lower()
                if "topic" in header:
                    section = "topics"
                elif "must" in header or "follow" in header:
                    section = "must-follow"
                elif "discovery" in header:
                    section = "discovery"
                elif "setting" in header:
                    section = "settings"
                elif "capture" in header and "feed" in header:
                    section = "capture-feeds"
                elif "auto" in header and "capture" in header:
                    section = "auto-capture"
                else:
                    section = None
                continue

            # Ignore horizontal rules
            if line.startswith("---"):
                continue

            # Group sub-headers (## Group Name) — only for must-follow
            if line.startswith("## "):
                current_group = line[3:].strip()
                continue

            # Parse items based on current section
            if section == "topics" and line.startswith("- "):
                parts = line[2:].split("|")
                if len(parts) >= 2:
                    slug = parts[0].strip()
                    display = parts[1].strip()
                    weight = float(parts[2].strip()) if len(parts) >= 3 else 1.0
                    config["topics"].append({
                        "slug": slug,
                        "display_name": display,
                        "weight": weight,
                    })

            elif section == "must-follow" and line.startswith("- @"):
                rest = line[3:]  # strip "- @"
                # Detect (org) tag — an official company/product account rather
                # than a person. Only org accounts feed the Lab Pulse rollup;
                # researchers at the same labs render under Prominent Voices.
                org = False
                if rest.rstrip().endswith("(org)"):
                    org = True
                    rest = rest[:rest.rfind("(org)")].rstrip()
                for sep in (" — ", " – ", " - "):
                    if sep in rest:
                        handle, label = rest.split(sep, 1)
                        config["must_follow_accounts"].append({
                            "handle": handle.strip(),
                            "label": label.strip(),
                            "group": current_group,
                            "org": org,
                        })
                        break
                else:
                    config["must_follow_accounts"].append({
                        "handle": rest.strip(),
                        "label": rest.strip(),
                        "group": current_group,
                        "org": org,
                    })

            elif section == "settings" and line.startswith("- "):
                kv = line[2:]
                if ":" in kv:
                    key, val = kv.split(":", 1)
                    key = key.strip()
                    val = val.strip()
                    # Type coercion
                    if val.isdigit():
                        val = int(val)
                    elif val.startswith("~/"):
                        val = str(Path.home() / val[2:])
                    config[key] = val

            elif section == "discovery" and line.startswith("- @"):
                rest = line[3:]  # strip "- @"
                for sep in (" — ", " – ", " - "):
                    if sep in rest:
                        handle, label = rest.split(sep, 1)
                        config["discovery_accounts"].append({
                            "handle": handle.strip(),
                            "label": label.strip(),
                        })
                        break
                else:
                    config["discovery_accounts"].append({
                        "handle": rest.strip(),
                        "label": rest.strip(),
                    })

            elif section == "capture-feeds" and line.startswith("- http"):
                config["capture_feeds"].append(line[2:].split()[0])

            elif section == "auto-capture" and line.startswith("- @"):
                handle = line[3:].strip()
                config["auto_capture_accounts"].append(handle.lower())

    return config


def load_config() -> dict:
    """Load pipeline config from pipeline.md."""
    return _apply_derived_quality_filters(_parse_pipeline_md(PIPELINE_MD))


# ---------------------------------------------------------------------------
# Text sanitization for markdown output
# ---------------------------------------------------------------------------

def _oneline(text: str, max_len: int = 120) -> str:
    """Collapse text to a single line safe for markdown list items and links.

    Strips newlines, tabs, pipe chars (break tables), and square brackets
    (break markdown links). Collapses whitespace, then truncates only when
    max_len is a positive integer.
    """
    # Replace newlines/tabs with a space
    t = re.sub(r'[\n\r\t]+', ' ', text)
    # Remove characters that break markdown link syntax or tables
    t = t.replace('[', '').replace(']', '').replace('|', '-')
    # Collapse multiple spaces
    t = re.sub(r' {2,}', ' ', t).strip()
    if max_len and max_len > 0 and len(t) > max_len:
        return t[:max_len] + "..."
    return t


# ---------------------------------------------------------------------------
# Quality filters — engagement floor, long-form bias, priority accounts
# ---------------------------------------------------------------------------

def _is_spam(item, config: dict, source: str = "x") -> bool:
    """Detect spam/misleading content using config-driven patterns.

    Catches:
    - Claim/link mismatch (e.g., "official Anthropic guide" linking to random GitHub)
    - Low-effort engagement bait ("follow me for more", "like and retweet")
    """
    spam_cfg = config.get("quality_filters", {}).get("spam_detection", {})
    if not spam_cfg.get("enabled", False):
        return False

    text = (item.text if source == "x" else item.title).lower()
    url = item.url.lower()

    # --- Claim/link mismatch ---
    for pattern in spam_cfg.get("claim_link_mismatch_patterns", []):
        claim_re = pattern.get("claim_regex", "")
        link_must = [d.lower() for d in pattern.get("link_must_contain", [])]
        if claim_re and re.search(claim_re, text, re.IGNORECASE):
            # The text makes a claim — does the link back it up?
            if link_must and not any(domain in url for domain in link_must):
                return True  # Claim made but link is to a random domain

    # --- Low-effort engagement bait ---
    for bait in spam_cfg.get("low_effort_patterns", []):
        if re.search(bait, text, re.IGNORECASE):
            return True

    return False


# Patterns indicating a tweet is reporting on someone else's work rather than being that work.
# Examples: "X just dropped a 10-step guide", "@boris just published an article", "check out this thread by @Y"
_AMPLIFIER_PATTERNS = [
    r"\bjust\s+(?:dropped|released|published|shared|launched|posted|wrote|announced|put\s+out)\b",
    r"\bjust\s+(?:came\s+out\s+with|dropped\s+a)\b",
    r"\b(?:check\s+out|go\s+read|you\s+(?:need\s+to\s+)?(?:check|read|see|watch))\b",
    r"\bhere(?:'s|\s+is)\s+(?:a\s+)?(?:thread|article|guide|summary|breakdown|writeup|post)\s+(?:by|from)\b",
    r"\bthread\s+by\s+@",
    r"\bsummary\s+(?:of|from)\b",
    r"\bmy\s+notes\s+on\b",
    r"\b@\w+\s+(?:just\s+)?(?:dropped|released|published|wrote|posted|shared|announced)\b",
]

# Counter-signals: explicit first-person experimentation that adds original value.
_NOVEL_ANALYSIS_SIGNALS = [
    r"\bI\s+(?:tested|tried|built|ran|measured|benchmarked|deployed|implemented|reproduced|validated|replicated)\b",
    r"\bI\s+found\s+(?:that\s+)?(?:it|this|the)\b",
    r"\bmy\s+(?:analysis|results|findings|benchmark|experiment|test)\b",
    r"\bhere(?:'s|\s+is)\s+(?:what\s+(?:I\s+found|happened|it\s+does)|my\b)\b",
]

_AMPLIFIER_RE = [re.compile(p, re.IGNORECASE) for p in _AMPLIFIER_PATTERNS]
_NOVEL_RE = [re.compile(p, re.IGNORECASE) for p in _NOVEL_ANALYSIS_SIGNALS]
_NOVEL_ANALYSIS_MIN_CHARS = 600


def _is_amplifier(item) -> bool:
    """Drop tweets that only report someone else's work with no original contribution.

    Catches patterns like "X just dropped a 10-step guide..." or "@Y just published
    an article on...". Exception: long posts (≥600 chars) with first-person analysis
    signals ("I tested", "I built", "I found") are kept — they add genuine value.
    """
    text = item.text.strip()
    if not any(p.search(text) for p in _AMPLIFIER_RE):
        return False
    # Amplifier pattern matched — check for novel-analysis exception
    has_novel = any(p.search(text) for p in _NOVEL_RE)
    is_long = len(text) >= _NOVEL_ANALYSIS_MIN_CHARS
    if has_novel and is_long:
        return False
    return True


def _links_article_domain(item, article_domains: list[str]) -> bool:
    """True if the item's URL or any URL in its text points at a known article/blog domain."""
    item_url = (getattr(item, 'url', '') or "").lower()
    text = (getattr(item, 'text', '') or "").lower()
    all_urls = [item_url] + re.findall(r'https?://\S+', text)
    return any(domain in url for url in all_urls for domain in article_domains)


def _classify_content(item, config: dict, source: str = "x") -> str:
    """Classify an item as 'deep-dive', 'lab-pulse', or 'general'.

    deep-dive:  Long-form threads (≥400 chars) or article links
    lab-pulse:  Posts from model providers / their lead devs
    general:    Everything else
    """
    qf = config.get("quality_filters", {})
    lab_accounts = qf.get("lab_accounts", {})
    long_form_min = qf.get("long_form_min_chars", 400)
    article_domains = [d.lower() for d in qf.get("article_domains", [])]

    # Build flat set of all lab handles
    lab_handles = set()
    for handles in lab_accounts.values():
        lab_handles.update(h.lower() for h in handles)

    # Lab pulse check
    if source == "x" and item.author_handle.lower() in lab_handles:
        return "lab-pulse"

    # Deep dive check — long threads OR posts linking to article domains
    if source == "x":
        if len(item.text) >= long_form_min:
            return "deep-dive"
        if _links_article_domain(item, article_domains):
            return "deep-dive"
    return "general"


def apply_quality_filters(result: dict, config: dict) -> dict:
    """Apply post-scoring quality filters to a topic scan result.

    Five passes, all driven by DEFAULT_QUALITY_FILTERS:
      0. Spam detection  — drop misleading/bait content
      1. Engagement floor — drop low-engagement noise
      2. Long-form bonus  — boost articles / long threads
      3. Priority accounts — boost followed accounts & frontier labs
      4. Content classify  — tag each item as deep-dive/lab-pulse/general

    Modifies items in-place and removes filtered items from the result.
    """
    qf = config.get("quality_filters", {})
    if not qf:
        return result

    # --- 0. Spam detection (remove misleading content) ---
    result["x_items"] = [
        item for item in result["x_items"]
        if not _is_spam(item, config, "x")
    ]

    # --- 0b. Reply filtering (drop replies from topic scans) ---
    # Replies leak through when the API returns them despite prompt instructions.
    # Two checks: is_reply field from API, and text starting with @someone.
    filtered_x = []
    for item in result["x_items"]:
        # Check is_reply flag (carried through from xAI response)
        if getattr(item, 'is_reply', False):
            continue
        # Check text pattern: starts with @someone (but not self-mention)
        text = item.text.strip()
        if text.startswith("@") and not text.lower().startswith(f"@{item.author_handle.lower()}"):
            continue
        filtered_x.append(item)
    result["x_items"] = filtered_x

    # --- 0c. Amplifier filtering (drop "X just dropped a guide" signal-laundering) ---
    # Exception: posts linking to a known article domain are kept — they are the
    # primary carriers for the Deep Dives section, and "X just published..." posts
    # that link to the actual article still have reference value.
    _amp_article_domains = [d.lower() for d in qf.get("article_domains", [])]
    result["x_items"] = [
        item for item in result["x_items"]
        if not _is_amplifier(item) or _links_article_domain(item, _amp_article_domains)
    ]

    min_eng = qf.get("min_engagement", {})
    x_likes_floor = min_eng.get("x_likes", 0)

    long_form_bonus = qf.get("long_form_bonus", 0)
    long_form_min_chars = qf.get("long_form_min_chars", 400)
    article_domains = [d.lower() for d in qf.get("article_domains", [])]

    priority = qf.get("priority_accounts", {})
    priority_x = {h.lower() for h in priority.get("x", [])}
    priority_bonus = qf.get("priority_account_bonus", 0)

    # --- 1. Engagement floor (drop low-engagement items) ---
    # Exception: priority/lab accounts bypass engagement floor
    lab_handles = set()
    for handles in qf.get("lab_accounts", {}).values():
        lab_handles.update(h.lower() for h in handles)

    if x_likes_floor > 0:
        result["x_items"] = [
            item for item in result["x_items"]
            if item.author_handle.lower() in lab_handles  # lab accounts bypass floor
            or item.author_handle.lower() in priority_x   # priority accounts bypass floor
            or (item.engagement is not None
                and item.engagement.likes is not None
                and item.engagement.likes >= x_likes_floor)
        ]

    # --- 2. Long-form content bonus ---
    if long_form_bonus > 0:
        for item in result["x_items"]:
            if len(item.text) >= long_form_min_chars:
                item.score = min(100, item.score + long_form_bonus)

    # --- 3. Priority account boost ---
    if priority_bonus > 0:
        for item in result["x_items"]:
            if item.author_handle.lower() in priority_x:
                item.score = min(100, item.score + priority_bonus)

    # --- 4. Classify content (attach category metadata) ---
    for item in result["x_items"]:
        item._category = _classify_content(item, config, "x")

    return result


def run_topic_scan(
    topic: topics_mod.Topic,
    config: dict,
    l30_config: dict,
    selected_models: dict,
    from_date: str,
    to_date: str,
    seen_urls: set,
    seen_titles: set,
    tracker: TokenTracker | None = None,
) -> dict:
    """Run a single topic scan. Returns a result dict.

    Uses last30days lib modules directly, at the depth configured in pipeline.md.
    """
    depth = config.get("depth", "scan")
    from vendor.last30days import (
        xai_x,
        normalize,
        score,
        dedupe,
        schema,
    )

    result = {
        "topic": topic,
        "x_items": [],
        "errors": [],
    }

    combined_query = topic.display_name

    # --- X scan ---
    if l30_config.get("XAI_API_KEY"):
        try:
            model = l30_config.get("xai_model", "grok-4-1-fast")
            raw = xai_x.search_x(
                l30_config["XAI_API_KEY"],
                model,
                combined_query,
                from_date,
                to_date,
                depth=depth,
            )
            if tracker:
                tracker.record(f"X/{topic.slug}", model, _extract_usage(raw))
            items = xai_x.parse_x_response(raw)
            normalized = normalize.normalize_x_items(items, from_date, to_date)
            filtered = normalize.filter_by_date_range(normalized, from_date, to_date)
            scored = score.score_x_items(filtered)
            sorted_items = score.sort_items(scored)
            deduped = dedupe.dedupe_x(sorted_items)
            result["x_items"] = deduped
        except Exception as e:
            result["errors"].append(f"X/{topic.slug}: {e}")

    # --- Quality filters: engagement floor, long-form bias, priority accounts ---
    result = apply_quality_filters(result, config)

    # --- Vault dedup: remove items already seen ---
    result["x_items"] = [
        item for item in result["x_items"]
        if item.url not in seen_urls
    ]

    return result


CLAUDE_CLI = r"C:\Users\nuno_\.local\bin\claude.exe"  # kept as fallback reference


def _call_xai_chat(api_key: str, model: str, prompt: str, max_tokens: int = 4096, effort: str = "medium") -> tuple[str, dict | None]:
    """Call xAI chat completions API directly. Returns (content_text, usage_dict)."""
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.3,
        "reasoning_effort": effort,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.x.ai/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    usage = data.get("usage")
    return content, usage


def _extract_json_object(text: str) -> dict | None:
    """Robustly extract a JSON object from text that may contain prose or code fences."""
    # Strip markdown code fences
    text = re.sub(r'^```(?:json)?\s*', '', text.strip())
    text = re.sub(r'\s*```$', '', text.strip())
    # Try direct parse first
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass
    # Find first { and last } — extract the JSON object
    first_brace = text.find('{')
    last_brace = text.rfind('}')
    if first_brace >= 0 and last_brace > first_brace:
        try:
            return json.loads(text[first_brace:last_brace + 1])
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def synthesize_all(
    topic_results: list,
    from_date: str,
    to_date: str,
    tracker: TokenTracker | None = None,
    api_key: str = "",
    model: str = "grok-4.5",
    news_items: list | None = None,
    prominent_results: list | None = None,
    must_follow_results: list | None = None,
    article_candidates: list | None = None,
    capture_max: int = 3,
) -> dict:
    """Single batched synthesis call across the whole day, via Claude CLI (Max account).

    Takes every source the run gathered, not just topic scans. Topic scans alone
    cap the briefing at ~25 tweets and leave it blind to the day's news headlines
    and the high-engagement Prominent Voices set, which is where the lead story
    usually is.
    """

    # Build per-topic summaries
    sections = []
    for tr in topic_results:
        topic = tr["topic"]
        x_lines = []
        for item in tr["x_items"][:5]:
            eng = ""
            if item.engagement:
                parts = []
                if item.engagement.likes is not None:
                    parts.append(f"{item.engagement.likes}likes")
                eng = f" [{', '.join(parts)}]" if parts else ""
            text = _oneline(item.text, 120)
            x_lines.append(f"  - @{item.author_handle}{eng}: \"{text}\"")

        section = f"### {topic.display_name}\n"
        if x_lines:
            section += "X:\n" + "\n".join(x_lines) + "\n"
        else:
            section += "(No new results)\n"
        sections.append(section)

    # News headlines — the day's published stories, often where the lead is
    if news_items:
        news_lines = [
            f"  - [{it.get('source', '')}] {_oneline(it.get('title', ''), 140)}"
            for it in news_items[:10]
        ]
        sections.append("### News headlines\n" + "\n".join(news_lines) + "\n")

    # Prominent voices — the highest-engagement posts of the day
    if prominent_results:
        prom_lines = []
        for item in prominent_results[:12]:
            likes = item.engagement.likes if item.engagement and item.engagement.likes else 0
            prom_lines.append(f"  - @{item.author_handle} [{likes}likes]: \"{_oneline(item.text, 140)}\"")
        sections.append("### Prominent voices\n" + "\n".join(prom_lines) + "\n")

    # Lab org accounts — the companies speaking for themselves. Researchers at
    # those labs are folded into prominent_results instead, so they reach the
    # briefing rather than the rollup.
    if must_follow_results:
        lab_lines = []
        for r in must_follow_results:
            if not r.get("is_org"):
                continue
            for item in r.get("items", [])[:3]:
                lab_lines.append(f"  - @{r['handle'].lstrip('@')}: \"{_oneline(item.text, 140)}\"")
        if lab_lines:
            sections.append("### Lab org accounts\n" + "\n".join(lab_lines[:15]) + "\n")

    # Article candidates — real publisher URLs linked from today's posts. The
    # model picks which deserve a permanent Library note.
    if article_candidates:
        cand_lines = []
        for i, c in enumerate(article_candidates, 1):
            cand_lines.append(f"  {i}. {c['url']}")
            cand_lines.append(f"     via @{c['author']}: {_oneline(c['context'], 160)}")
        sections.append("### Article candidates\n" + "\n".join(cand_lines) + "\n")

    prompt = f"""You are a research analyst writing a DAILY morning briefing for an AI practitioner.
This is NOT a weekly summary. This covers what happened TODAY ({to_date}).

DATE: {to_date}
SCAN WINDOW: {from_date} to {to_date}

## SOURCE DATA
{chr(10).join(sections)}

## YOUR TASK
Produce a JSON daily briefing:

{{
  "briefing": "3-5 SHORT PARAGRAPHS separated by blank lines (\n\n), one per theme. See the briefing rules below.",
  "lab_pulse_summary": "2-3 sentences summarizing what the major model providers (Anthropic, OpenAI, Google, Meta, Mistral, Moonshot, SpaceXAI) and their lead devs said or shipped, per the Lab org accounts posts. If nothing notable, say so.",
  "capture": [
    {{"url": "exact url copied from Article candidates", "title": "short title", "why": "one line"}}
  ]
}}

RULES:
- This is a DAILY briefing, not weekly. Use "today" language.
- briefing: draw from Topic scans, News headlines and Prominent voices. Do NOT
  use the "Lab org accounts" section for the briefing — those posts are covered by
  lab_pulse_summary and must not appear in both.

BRIEFING FORMAT — follow exactly:
- 3-5 paragraphs, separated by a blank line. ONE theme per paragraph. Do not mix
  two unrelated stories into the same paragraph.
- The first paragraph is the lead: the single most important thing today.
- 2-4 sentences per paragraph.
- NO RUN-ON SENTENCES. Hard cap of 25 words per sentence. If a sentence needs a
  comma-spliced clause, an "and, more to the point", or a trailing "which
  signals...", split it into two sentences instead.
- At most ONE em dash in the entire briefing. Do not use em dashes to bolt an
  extra clause onto a finished sentence.
- Be specific: name the companies, people, models and numbers. Plain declarative
  sentences beat clever ones.
- End the final paragraph with one short forward-looking sentence.

CAPTURE RULES — these become permanent notes in a research library:
- Choose at most {capture_max}. Returning an EMPTY list is normal and expected on
  most days. Do not fill slots to be helpful.
- The bar: a PRIMARY SOURCE a practitioner would want to RE-READ IN THREE MONTHS.
  Lab announcements, papers, technical writeups, deep architectural posts.
- Reject: news-about-news, roundups, listicles, opinion columns, marketing pages,
  release notes without substance, and anything whose value expires this week.
- "url" MUST be copied exactly from the Article candidates list. Never invent a
  URL and never use one that is not on that list.
- If there are no Article candidates, return an empty list.
- lab_pulse_summary: use the "Lab org accounts" section. Roll up what the providers
  said or shipped in their own words — this is the ONLY place lab posts appear,
  so name the specific releases, numbers and claims rather than gesturing at
  them. Focus on Anthropic, OpenAI and Google, plus anything notable from the
  others. If nothing notable, say so in one sentence.
- Output ONLY valid JSON, no prose before or after"""

    # Try Claude CLI first (free on Max)
    try:
        print("[synth] Trying Claude CLI...")
        result = subprocess.run(
            [CLAUDE_CLI, "--print", "-p", prompt],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        content = result.stdout.strip()
        if content and "Failed to authenticate" not in content:
            parsed = _extract_json_object(content)
            if parsed and "briefing" in parsed:
                print("[synth] [claude] Synthesis complete")
                return parsed
            print(f"[synth] [claude] Response not valid JSON, falling back to xAI")
        else:
            print(f"[synth] [claude-cli] Failed ({result.stderr[:100]}), falling back to xAI")
    except Exception as e:
        print(f"[synth] [claude-cli] Error ({e}), falling back to xAI")

    # Fall back to xAI API with retries
    max_retries = 2
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            content, usage = _call_xai_chat(api_key, model, prompt, max_tokens=4096, effort="medium")
            if tracker and usage:
                tracker.record("Synthesis", model, usage)
            if not content:
                last_error = "empty response from API"
                if attempt < max_retries:
                    print(f"[synth] [xai-fallback] Attempt {attempt+1} failed: no output, retrying...")
                    continue
                return {"briefing": f"Synthesis failed after {max_retries+1} attempts: {last_error}", "topics": [], "error": last_error}
            print(f"[synth] [xai-fallback] xAI synthesis done (attempt {attempt+1})")
            parsed = _extract_json_object(content)
            if parsed and "briefing" in parsed:
                return parsed
            # JSON extraction failed — retry
            preview = content[:200].replace('\n', '\\n')
            last_error = f"Could not extract valid JSON from output ({len(content)} chars): {preview}"
            if attempt < max_retries:
                print(f"[synth] [xai-fallback] Attempt {attempt+1} failed: {last_error}, retrying...")
                continue
            return {"briefing": f"Synthesis failed: {last_error}", "topics": [], "error": last_error}
        except Exception as e:
            last_error = str(e)
            if attempt < max_retries:
                print(f"[synth] [xai-fallback] Attempt {attempt+1} failed: {e}, retrying...")
                continue
    return {"briefing": f"Synthesis failed after {max_retries+1} attempts: {last_error}", "topics": [], "error": last_error}


# ---------------------------------------------------------------------------
# Must-Follow Account Scanning (hybrid batch/solo)
# ---------------------------------------------------------------------------

# Minimum text length for must-follow tweets (after stripping URLs/mentions)
_MF_MIN_SUBSTANCE_CHARS = 40

# Patterns indicating a tweet is just a social reaction, not research-relevant
_MF_LOW_SUBSTANCE_PATTERNS = [
    re.compile(r'^[\U0001f300-\U0001faff☀-➿‍️\s]+$'),  # pure emoji
    re.compile(r'^(?:lm[fa]+o|haha|wow|nice|ty|thanks|thank you|congrats|yep|yes|no|agreed|exactly|this|same|100%|real|true|fr|w$)', re.IGNORECASE),
    re.compile(r'^(?:glad you|great meeting|good to see|nice to meet|was great|had a great|so glad)', re.IGNORECASE),
]


def _filter_must_follow_substance(items: list) -> list:
    """Drop must-follow tweets that lack substance (reactions, emojis, social chat).

    Keeps tweets that are either:
    - Long enough to contain real content (40+ chars after stripping URLs/mentions)
    - Contain a URL (likely sharing something worth reading)
    """
    filtered = []
    for item in items:
        text = item.text.strip()
        # Always keep if the tweet contains a non-x.com URL (sharing an article/resource)
        urls_in_text = re.findall(r'https?://\S+', text)
        external_urls = [u for u in urls_in_text if 'x.com/' not in u and 'twitter.com/' not in u]
        if external_urls:
            filtered.append(item)
            continue
        # Strip URLs and @mentions for substance check
        clean = re.sub(r'https?://\S+', '', text)
        clean = re.sub(r'@\w+', '', clean).strip()
        # Check minimum length
        if len(clean) < _MF_MIN_SUBSTANCE_CHARS:
            continue
        # Check low-substance patterns
        if any(p.match(clean) for p in _MF_LOW_SUBSTANCE_PATTERNS):
            continue
        filtered.append(item)
    return filtered


# ---------------------------------------------------------------------------
# Auto-capture: run linked-research on article URLs from specified accounts
# ---------------------------------------------------------------------------

# Domains that indicate a real article (not just a tweet link)
_ARTICLE_DOMAINS = [
    "anthropic.com", "openai.com", "blog.", "substack.com", "arxiv.org",
    "github.com", "huggingface.co", "deepmind.google", "medium.com",
    "notion.site", "dev.to", "latent.space", "cursor.com", "docs.",
]


def _extract_article_candidates(
    topic_results: list,
    prominent_results: list | None,
    must_follow_results: list | None = None,
    vault_urls: set | None = None,
    limit: int = 25,
) -> list:
    """Collect article URLs linked from scanned X posts.

    Only real publisher domains. Google News items deliberately cannot feed this:
    their RSS links are opaque `news.google.com/rss/articles/...` wrappers that
    neither redirect nor carry a publisher href, so there is no URL to hand to
    the linked-research skill.

    Returns [{url, author, context}], deduplicated and filtered against vault
    history so nothing already in the Library is offered up again.
    """
    vault_urls = vault_urls or set()
    seen: set[str] = set()
    out: list[dict] = []

    def _scan(items):
        for item in items or []:
            text = getattr(item, "text", "") or ""
            for raw in re.findall(r'https?://[^\s\)\]"<>]+', text):
                url = raw.rstrip('.,;:!?)"\'')
                low = url.lower()
                if any(s in low for s in ("x.com/", "twitter.com/", "t.co/")):
                    continue
                if not any(d in low for d in _ARTICLE_DOMAINS):
                    continue
                if url in seen or url in vault_urls:
                    continue
                seen.add(url)
                out.append({
                    "url": url,
                    "author": getattr(item, "author_handle", ""),
                    "context": _oneline(text, 200),
                })

    for tr in topic_results or []:
        _scan(tr.get("x_items", []))
    _scan(prominent_results)
    # Lab accounts too. A link posted by @OpenAI or @AnthropicAI to their own
    # announcement or paper is the most reliable primary source in the run —
    # exactly the bar the capture step is meant to clear.
    for r in (must_follow_results or []):
        _scan(r.get("items", []))
    return out[:limit]


REPO_ROOT = SKILL_DIR.parent.parent.parent


def _norm_url(url: str) -> str:
    return (url or "").strip().split("#", 1)[0].rstrip("/").lower()


def _library_note_urls(config: dict) -> set:
    """Normalized `url:` frontmatter values of every Research/Library note.

    Read-only filesystem scan, recursive — the library is split into numbered
    subfolders. This is the ground truth for "is it captured": a URL that only
    appears in a daily note's reading list is NOT captured.
    """
    lib = Path(os.path.expanduser(str(config.get("vault_path", "")))) / config.get(
        "library_folder", "Research/Library")
    urls = set()
    for p in lib.rglob("*.md"):
        try:
            head = p.read_text(encoding="utf-8", errors="ignore")[:3000]
        except OSError:
            continue
        # `url:` frontmatter, plus the `**Cross-posted**:` line a note captured
        # from an X post carries for the blog it links (e.g. a claude.dev post
        # first seen as a tweet) — that article is already in the Library.
        for m in re.finditer(r'^(?:url:|\*\*Cross-posted\*\*:)\s*["\']?(https?://[^\s"\'>)]+)',
                             head, re.MULTILINE):
            urls.add(_norm_url(m.group(1)))
    return urls


def _capture_url(url: str, config: dict, timeout: int = 600) -> bool:
    """Run the linked-research skill on one URL in a headless Claude CLI.

    Success is judged by the note appearing in Research/Library, never by the
    exit code: a headless run whose tool calls are denied prints a refusal and
    exits 0. That is exactly how every capture failed silently from 2026-09-25
    to 2026-10-02 — the scheduled task starts in `.github\\`, where the repo's
    `.claude/settings.local.json` allowlist does not apply, so every python call
    was refused. Always run from the repo root.
    """
    try:
        proc = subprocess.run(
            [CLAUDE_CLI, "--print", "-p",
             "Follow .github/skills/obsidian-linked-research/SKILL.md to capture "
             f"this URL as a Research Library note: {url}\n"
             "This run is unattended; nobody can answer questions. If a note on "
             "the same article already exists under a different URL (e.g. the X "
             "post that announced it), do not stop: write this note and mark the "
             "older one superseded per Step 2.5d."],
            capture_output=True, text=True, encoding="utf-8",
            timeout=timeout, cwd=str(REPO_ROOT),
        )
    except Exception as e:
        print(f"  [capture] error: {e}")
        return False
    if _norm_url(url) in _library_note_urls(config):
        return True
    tail = _oneline((proc.stdout or "") + " " + (proc.stderr or ""), 300)
    print(f"  [capture] FAILED (exit {proc.returncode}, no note written): {tail}")
    return False


def _parse_rss_links(xml_text: str) -> list:
    """Return [{url, title}] from an RSS 2.0 or Atom feed, newest first."""
    root = ET.fromstring(xml_text)
    out = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        if link:
            out.append({"url": link, "title": (item.findtext("title") or "").strip()})
    atom = "{http://www.w3.org/2005/Atom}"
    for entry in root.iter(f"{atom}entry"):
        el = entry.find(f"{atom}link")
        link = (el.get("href") if el is not None else "") or ""
        if link:
            out.append({"url": link.strip(),
                        "title": (entry.findtext(f"{atom}title") or "").strip()})
    return out


def run_feed_captures(config: dict) -> list:
    """Capture every not-yet-captured article from the always-capture feeds.

    Unlike synthesis picks, these are never judged — every post from a listed
    feed is wanted. The vault is the manifest: a feed item is pending until a
    Library note carries its URL, so a failed capture simply retries tomorrow.
    """
    feeds = config.get("capture_feeds") or []
    if not feeds:
        return []
    try:
        max_items = int(config.get("feed_capture_max", 5) or 0)
    except (TypeError, ValueError):
        max_items = 5
    have = _library_note_urls(config)
    pending = []
    for feed in feeds:
        try:
            req = urllib.request.Request(feed, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                items = _parse_rss_links(resp.read().decode("utf-8", errors="replace"))
        except Exception as e:
            print(f"[feeds] {feed}: fetch failed ({e}) — retrying next run")
            continue
        new = [i for i in items if _norm_url(i["url"]) not in have]
        print(f"[feeds] {feed}: {len(items)} item(s), {len(new)} not yet in Library")
        pending.extend(new)

    captured = []
    for item in pending[:max_items]:
        print(f"  [feeds] capturing: {item['title'][:70]} -> {item['url']}")
        if _capture_url(item["url"], config):
            captured.append({"url": item["url"], "title": item["title"],
                             "why": "always-capture feed"})
    if len(pending) > max_items > 0:
        print(f"[feeds] {len(pending) - max_items} more pending — next run")
    if captured:
        print(f"[feeds] {len(captured)} article(s) added to Research/Library")
    return captured


def run_article_captures(picks: list, candidates: list, config: dict) -> list:
    """Run the linked-research skill over the articles synthesis chose to keep.

    `picks` comes from the model and is untrusted: URLs are validated against the
    candidate list before anything is fetched, so a hallucinated link can never
    reach the vault. Capped by `auto_capture_max` because each capture is a
    Claude CLI subprocess that can run for minutes.
    """
    if not picks:
        return []

    try:
        max_items = int(config.get("auto_capture_max", 3) or 0)
    except (TypeError, ValueError):
        max_items = 3
    if max_items <= 0:
        return []

    by_url = {c["url"]: c for c in candidates}
    linked_research = SKILL_DIR.parent / "obsidian-linked-research"
    if not linked_research.exists():
        print("[capture] obsidian-linked-research skill not found — skipping")
        return []

    captured = []
    for pick in picks[:max_items]:
        url = (pick.get("url") or "").strip()
        if url not in by_url:
            print(f"  [capture] skipped (not a candidate): {url[:70]}")
            continue
        title = _oneline(pick.get("title", "") or url, 120)
        why = _oneline(pick.get("why", ""), 160)
        print(f"  [capture] {title[:60]} -> {url[:60]}")
        if _capture_url(url, config):
            captured.append({"url": url, "title": title, "why": why})

    if captured:
        print(f"[capture] {len(captured)} article(s) added to Research/Library")
    return captured


def auto_capture_articles(must_follow_results: list, config: dict):
    """Check must-follow tweets from auto-capture accounts for article URLs.

    If a tweet contains an article URL, spawn the linked-research skill
    to create a Research Library note automatically.
    """
    auto_accounts = set(config.get("auto_capture_accounts", []))
    if not auto_accounts:
        return

    linked_research_script = SKILL_DIR.parent / "obsidian-linked-research"
    if not linked_research_script.exists():
        return

    captured = 0
    for result in must_follow_results:
        handle = result.get("handle", "").lstrip("@").lower()
        if handle not in auto_accounts:
            continue

        for item in result.get("items", []):
            text = item.text if hasattr(item, "text") else ""
            # Extract URLs from the tweet text
            urls = re.findall(r'https?://\S+', text)
            for url in urls:
                # Skip X/Twitter links (those are just tweet references)
                if "x.com/" in url or "twitter.com/" in url:
                    continue
                # Check if it's an article domain
                url_lower = url.lower()
                if any(domain in url_lower for domain in _ARTICLE_DOMAINS):
                    print(f"  [auto-capture] @{handle}: {url[:80]}")
                    if _norm_url(url) in _library_note_urls(config):
                        continue
                    if _capture_url(url, config):
                        captured += 1
                        print(f"  [auto-capture] Captured: {url[:60]}")

    if captured:
        print(f"[auto-capture] Captured {captured} article(s) from auto-capture accounts")


def run_must_follow_scan(
    config: dict,
    l30_config: dict,
    from_date: str,
    to_date: str,
    tracker: TokenTracker | None = None,
) -> list:
    """Scan lab-group accounts on X, batched in chunks of 10.

    Only accounts whose pipeline.md group is in LAB_GROUP_MAP are scanned —
    those are the ones that feed the Lab Pulse section. Accounts in non-lab
    groups stay in the roster because every must-follow handle bypasses the
    topic-scan engagement floor and earns a priority score bonus, but they cost
    no API calls; Prominent Voices covers them at 500+ likes.

    `allowed_x_handles` accepts at most 10 handles and xai_x truncates silently
    past that, so handles are chunked rather than sent in a single call.

    Returns a list of dicts: {handle, label, group, items: [x_item, ...]}
    """
    from vendor.last30days import xai_x, normalize

    accounts = config.get("must_follow_accounts", [])
    if not accounts or not l30_config.get("XAI_API_KEY"):
        return []

    lab_accounts = [
        a for a in accounts
        if LAB_GROUP_MAP.get((a.get("group") or "").strip().lower())
    ]
    if not lab_accounts:
        return []

    model = l30_config.get("xai_model", "grok-4-1-fast")
    depth = config.get("depth", "scan")
    results = []

    chunks = [
        lab_accounts[i:i + MUST_FOLLOW_BATCH_SIZE]
        for i in range(0, len(lab_accounts), MUST_FOLLOW_BATCH_SIZE)
    ]

    for n, chunk in enumerate(chunks, 1):
        handles = [a["handle"].lstrip("@") for a in chunk]
        handle_set = {h.lower() for h in handles}
        print(f"  [batch {n}/{len(chunks)}] {', '.join('@' + h for h in handles)}...",
              end=" ", flush=True)

        try:
            raw = xai_x.search_x_must_follow_batch(
                l30_config["XAI_API_KEY"],
                model,
                handles,
                from_date,
                to_date,
                depth=depth,
            )
            if tracker:
                tracker.record(f"MustFollow/batch{n}", model, _extract_usage(raw))

            items = xai_x.parse_x_response(raw)
            normalized = normalize.normalize_x_items(items, from_date, to_date)

            # Hard post-filter: only keep items from handles in this chunk
            filtered = []
            dropped = 0
            for item in normalized:
                if item.author_handle.lower().lstrip("@") in handle_set:
                    filtered.append(item)
                else:
                    dropped += 1
            if dropped:
                print(f"(dropped {dropped} wrong-author)", end=" ")

            # Filter out replies
            final = []
            for item in filtered:
                text = item.text.strip()
                author = item.author_handle.lower().lstrip("@")
                if text.startswith("@") and not text.lower().startswith(f"@{author}"):
                    continue
                if getattr(item, 'is_reply', False):
                    continue
                final.append(item)

            # Substance filter: drop low-value posts (reactions, emojis, social chat)
            final = _filter_must_follow_substance(final)

            # NO engagement floor — the whole point of the lab scan is to catch
            # sub-500 posts that Prominent Voices structurally cannot see.

            # Distribute items back to per-account results
            per_handle: dict[str, list] = {h.lower(): [] for h in handles}
            for item in final:
                author = item.author_handle.lower().lstrip("@")
                if author in per_handle:
                    per_handle[author].append(item)

            for acct in chunk:
                clean = acct["handle"].lstrip("@").lower()
                results.append({
                    "handle": acct["handle"],
                    "label": acct.get("label", acct["handle"]),
                    "group": acct["group"],
                    "is_org": bool(acct.get("org")),
                    "items": per_handle.get(clean, []),
                })

            print(f"-> {len(final)} tweets")

        except Exception as e:
            print(f"error - {e}")
            for acct in chunk:
                results.append({
                    "handle": acct["handle"],
                    "label": acct.get("label", acct["handle"]),
                    "group": acct["group"],
                    "is_org": bool(acct.get("org")),
                    "items": [],
                    "error": str(e),
                })

    return results


# (Discovery feed removed — use must-follow for tracked accounts)


# ---------------------------------------------------------------------------
# Prominent AI Voices Scan (single broad search, engagement-gated)
# ---------------------------------------------------------------------------


def run_prominent_ai_scan(
    config: dict,
    l30_config: dict,
    from_date: str,
    to_date: str,
    seen_urls: set,
    tracker: TokenTracker | None = None,
    vault_only_urls: set | None = None,
) -> list:
    """Run a single broad X search for high-engagement AI tweets.

    Instead of spending tokens on per-account searches, this does ONE API
    call asking for high-engagement original tweets from prominent AI
    voices. The like floor comes from pipeline.md (`prominent_ai_min_likes`,
    default 500) and is enforced twice: in the search query the model runs
    (min_faves) and in the post-filter below.

    Returns a list of XItem objects (already filtered for quality).
    """
    from vendor.last30days import xai_x, normalize, score, dedupe

    if not l30_config.get("XAI_API_KEY"):
        return []

    model = l30_config.get("xai_model", "grok-4-1-fast")
    depth = config.get("depth", "scan")
    try:
        min_likes = int(config.get("prominent_ai_min_likes", 500) or 500)
    except (TypeError, ValueError):
        min_likes = 500

    print(f"  [prominent-ai] Searching for high-engagement AI tweets ({min_likes}+ likes)...", end=" ", flush=True)

    try:
        raw = xai_x.search_x_prominent_ai(
            l30_config["XAI_API_KEY"],
            model,
            from_date,
            to_date,
            depth=depth,
            min_likes=min_likes,
        )
        if tracker:
            tracker.record("ProminentAI", model, _extract_usage(raw))

        items = xai_x.parse_x_response(raw)

        # The model routinely returns fewer items than the prompt's own floor —
        # measured mean 5.7/day against a stated 8-15, with days as low as 1.
        # The old guard only fired on a completely empty list, so thin days were
        # silently accepted. Retry whenever we're under the minimum — but by
        # continuing the first response with no tools, so the model re-reads
        # posts it already fetched. A fresh search cost ~40 billed posts
        # ($0.23) per retry once xAI moved to per-post pricing (2026-09-21).
        if len(items) < PROMINENT_MIN_ITEMS:
            n_hits = len(xai_x._extract_citation_urls(raw))
            retry_raw = None
            if n_hits > 0:
                print(f"({len(items)} items, {n_hits} search hits — reformatting)", end=" ", flush=True)
                try:
                    retry_raw = xai_x.reformat_previous_response(
                        l30_config["XAI_API_KEY"], model, raw, PROMINENT_MIN_ITEMS,
                    )
                except Exception as e:
                    # A failed retry must not cost us the first sample.
                    print(f"(reformat failed: {str(e)[:80]})", end=" ", flush=True)
            if retry_raw is not None:
                if tracker:
                    tracker.record("ProminentAI/retry", model, _extract_usage(retry_raw))
                # The continuation ran without tools, so it carries no citations
                # of its own. Check its URLs against the first search's hits and
                # keep only those — a URL outside them was not actually fetched.
                cited = xai_x._extract_citation_urls(raw)
                retry_items = xai_x._fix_urls_from_citations(
                    xai_x.parse_x_response(retry_raw), cited)
                status_id = lambda u: (re.search(r"/status/(\d+)", u or "") or [None, None])[1]
                cited_ids = {status_id(u) for u in cited} - {None}
                retry_items = [it for it in retry_items
                               if isinstance(it, dict) and status_id(it.get("url")) in cited_ids]
                # Merge rather than replace — the first sample may be thin but
                # non-empty, and overwriting it would discard real items.
                have = {it.get("url") for it in items if isinstance(it, dict)}
                added = [it for it in retry_items
                         if not isinstance(it, dict) or it.get("url") not in have]
                items = list(items) + added
                print(f"(retry added {len(added)})", end=" ", flush=True)

        normalized = normalize.normalize_x_items(items, from_date, to_date)
        scored = score.score_x_items(normalized)

        # Filter: drop replies, and drop items only when likes are KNOWN and
        # below the floor. The model's x_search query already enforces
        # min_faves, so items with unverifiable engagement are kept — the old
        # behavior (drop unknowns) plus a "500+ non-negotiable" prompt made
        # the model return empty lists whenever counts weren't visible.
        high_signal = [
            item for item in scored
            if not getattr(item, 'is_reply', False)
            and not (
                item.engagement is not None
                and item.engagement.likes is not None
                and item.engagement.likes < min_likes
            )
        ]

        # Also filter reply patterns from text, and drop lab ORG accounts — they
        # have their own rollup, so surfacing them here printed the same post
        # twice in one note. Lab researchers are deliberately kept.
        lab_handles = _lab_handle_set(config, org_only=True)
        final = []
        for item in high_signal:
            text = item.text.strip()
            if text.startswith("@") and not text.lower().startswith(f"@{item.author_handle.lower()}"):
                continue
            if item.author_handle.lower().lstrip("@") in lab_handles:
                continue
            final.append(item)

        # Dedup against vault history only (not this run's topic/must-follow URLs).
        # Prominent Voices surfaces WHO is talking — a tweet found by topic scan
        # should still appear here if from a prominent voice.
        dedup_set = vault_only_urls if vault_only_urls is not None else seen_urls
        final = [
            item for item in final
            if item.url not in dedup_set
        ]

        print(f"-> {len(final)} high-signal tweets")
        return final

    except Exception as e:
        print(f"error - {e}")
        return []


# ---------------------------------------------------------------------------
# Feedback Processing (#good / #bad tags)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Feedback Analysis & Proposals
# ---------------------------------------------------------------------------

# Canonical bad-reason buckets with regex patterns for classification
_BAD_REASON_BUCKETS = [
    ("reply",       [r"reply", r"not\s+an?\s+OP", r"not\s+original", r"response\s+to"]),
    ("low-engagement", [r"low\s+(?:like|engagement)", r"\d+\s+likes?", r"no\s+likes", r"low\s+quality"]),
    ("bot",         [r"bot", r"generated", r"obviously\s+(?:written\s+)?by\s+(?:a\s+)?(?:bot|AI|LLM)", r"spam"]),
    ("self-promo",  [r"promo", r"promoting\s+(?:their|his|her)", r"shill", r"github\s+repo", r"plug"]),
    ("misleading",  [r"mislead", r"fake", r"clickbait", r"bait", r"claim.*mismatch"]),
    ("off-topic",   [r"off.?topic", r"irrelevant", r"not\s+related", r"wrong\s+topic"]),
    ("duplicate",   [r"duplicate", r"already\s+seen", r"repeat", r"dupe"]),
    ("stale",       [r"old", r"stale", r"outdated", r"not\s+new"]),
]

# Good-reason buckets for positive signal classification
_GOOD_REASON_BUCKETS = [
    ("long-form",     [r"long.?form", r"deep\s+dive", r"thread", r"detailed", r"comprehensive"]),
    ("original-research", [r"original", r"research", r"paper", r"arxiv", r"novel"]),
    ("practical",     [r"practical", r"tutorial", r"how.?to", r"example", r"code", r"implementation"]),
    ("insider",       [r"insider", r"first.?hand", r"from\s+(?:the\s+)?team", r"official", r"announcement"]),
    ("high-signal",   [r"signal", r"insight", r"important", r"breaking", r"major"]),
]


# ---------------------------------------------------------------------------
# Self-Healing Pipeline — 4 levels of automatic recovery
# ---------------------------------------------------------------------------

def validate_note(note_content: str) -> list[str]:
    """Level 2: Check rendered note for quality issues after writing.

    Returns a list of issue keys (empty = all good):
      'pow_failed'     — synthesis text contains a failure message
      'news_missing'   — no News section rendered
      'note_too_sparse' — fewer than 5 non-boilerplate content lines
    """
    issues = []
    if "Synthesis failed" in note_content or "Synthesis failed" in note_content:
        issues.append("pow_failed")
    if "## News" not in note_content:
        issues.append("news_missing")
    # Count real content lines (not frontmatter, blockquotes, headers, dividers)
    content_lines = [
        l for l in note_content.split("\n")
        if l.strip()
        and not l.strip().startswith("---")
        and not l.strip().startswith(">")
        and not l.strip().startswith("#")
        and not l.strip().startswith("|--")
    ]
    if len(content_lines) < 5:
        issues.append("note_too_sparse")
    return issues


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def topic_scan_schedule(config: dict, now: datetime | None = None) -> tuple[bool, str]:
    """Return (scan_today, next_scan_date) from the `topic_scan_day` setting.

    `daily` (or an unrecognised value, so a typo never silently stops scans)
    scans every run. A weekday name scans on that day only.
    """
    now = now or datetime.now()
    day = str(config.get("topic_scan_day", "daily")).strip().lower()
    if day not in WEEKDAYS:
        return True, now.strftime("%Y-%m-%d")
    ahead = (WEEKDAYS.index(day) - now.weekday()) % 7
    return ahead == 0, (now + timedelta(days=ahead or 7)).strftime("%Y-%m-%d")


def _last_account_scan(config: dict, now: datetime, lookback_days: int = 30) -> datetime | None:
    """Date of the newest earlier daily note holding lab or Prominent Voices posts.

    The notes are the record, so there is no state file to drift. `skipped` is
    not a scan, and neither is 0 in both sections: that is a failed scan (there
    are always some voices), which should be retried the next night.
    """
    root = Path(config.get("vault_path", "")) / config.get("dailies_folder", "Research/Dailies")
    for i in range(1, lookback_days + 1):
        day = now - timedelta(days=i)
        note = root / day.strftime("%Y/%m") / f"{day:%Y-%m-%d}.md"
        try:
            head = note.read_text(encoding="utf-8", errors="replace").split("\n---", 1)[0]
        except OSError:
            continue
        counts = re.findall(r"^(?:lab_pulse|prominent_voices):\s*(\d+)\s*$", head, re.M)
        if any(int(c) > 0 for c in counts):
            return day
    return None


def account_scan_schedule(config: dict, now: datetime | None = None) -> tuple[bool, str, int]:
    """Return (scan_today, next_scan_date, days_to_cover) for the lab and
    Prominent Voices scans, from the `account_scan_every` setting (in days).

    Counted from the last scan, not from odd/even dates, so a missed or failed
    night is made up on the next run. `days_to_cover` reaches back to that last
    scan (at most 7 days), so skipped days are still searched.
    """
    now = now or datetime.now()
    try:
        every = max(1, int(config.get("account_scan_every", 1)))
    except (TypeError, ValueError):
        every = 1  # a typo never silently stops scans
    last = _last_account_scan(config, now)
    if last is None:
        return True, now.strftime("%Y-%m-%d"), every
    gap = (now.date() - last.date()).days
    return gap >= every, (last + timedelta(days=every)).strftime("%Y-%m-%d"), min(gap, 7)


def detect_drift(config: dict, lookback_days: int = 30) -> list[dict]:
    """Level 3: Scan recent dailies for multi-day metric decay.

    Reads YAML frontmatter from the last N daily notes and flags any
    tracked metric that has been 0 for 3+ consecutive days, reporting the
    true streak length and the last non-zero date within the lookback
    window (a 7-day lookback made months-old breakage read as a week old).
    Also detects repeated synthesis failures (last 7 days).

    Returns a list of warning dicts (empty = healthy):
      {"metric": <frontmatter key or "_synth"/"_total">, "label": str,
       "streak": int, "message": <markdown string>}
    The structured fields let the renderer reconcile each warning against
    TODAY's counts — a warning about past zeros in a note whose own run
    just produced items reads as a false alarm otherwise.
    """
    warnings = []
    vault_path = Path(config.get("vault_path", ""))
    dailies_folder = config.get("dailies_folder", "Research/Dailies")

    # Collect frontmatter metrics from recent notes (newest first)
    metrics_history = []
    for i in range(1, lookback_days + 1):
        date = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        year, month = date[:4], date[5:7]
        note_path = vault_path / dailies_folder / year / month / f"{date}.md"
        if not note_path.exists():
            continue
        try:
            text = note_path.read_text(encoding="utf-8")
            fm = {}
            if text.startswith("---"):
                end = text.find("---", 3)
                if end > 0:
                    for line in text[3:end].strip().split("\n"):
                        if ":" in line:
                            k, v = line.split(":", 1)
                            k, v = k.strip(), v.strip()
                            try:
                                fm[k] = int(v)
                            except ValueError:
                                fm[k] = v
            fm["_date"] = date
            fm["_has_synth_failure"] = "Synthesis failed" in text
            metrics_history.append(fm)
        except Exception:
            continue

    if len(metrics_history) < 3:
        return warnings

    # Check each metric for consecutive zeros (newest first)
    # (key, label, legacy_key). Notes written before the section consolidation
    # use the old names, so history is read through both.
    tracked_metrics = [
        ("prominent_voices", "Prominent Voices", None),
        ("lab_pulse", "Lab Pulse", None),
        ("research_feed", "Research Feed", "x_items"),
        ("news", "News", "news_items"),
    ]
    for key, label, legacy in tracked_metrics:
        # Days the section was skipped on purpose (see topic_scan_day and
        # account_scan_every) are dropped, so three zero-result scan days in a
        # row still warn.
        history = [fm for fm in metrics_history if fm.get(key) != "skipped"]
        consecutive_zeros = 0
        for fm in history:
            val = fm.get(key, fm.get(legacy, -1) if legacy else -1)
            if isinstance(val, int) and val == 0:
                consecutive_zeros += 1
            else:
                break
        if consecutive_zeros >= 3:
            def _val(fm):
                return fm.get(key, fm.get(legacy, -1) if legacy else -1)
            last_nonzero = next(
                (fm["_date"] for fm in history[consecutive_zeros:]
                 if isinstance(_val(fm), int) and _val(fm) > 0),
                None,
            )
            if consecutive_zeros >= len(history):
                streak = f"0 for all {consecutive_zeros} days checked"
            else:
                streak = f"0 for {consecutive_zeros} consecutive days"
            tail = (
                f" (last non-zero: {last_nonzero})" if last_nonzero
                else f" (no non-zero value in the last {len(history)} notes)"
            )
            warnings.append({
                "metric": key,
                "label": label,
                "streak": consecutive_zeros,
                "message": (
                    f"**{label}** was {streak}"
                    f" — possible filter, search query, or API issue{tail}"
                ),
            })

    # Check for repeated synthesis failures (recent window only)
    recent = metrics_history[:7]
    synth_failures = sum(1 for fm in recent if fm.get("_has_synth_failure"))
    if synth_failures >= 3:
        warnings.append({
            "metric": "_synth",
            "label": "POW synthesis",
            "streak": synth_failures,
            "message": (
                f"**POW synthesis** failed {synth_failures}/{len(recent)} "
                f"recent days — check model availability or API auth"
            ),
        })

    # Check for consistently low total items
    def _int(v):
        return v if isinstance(v, int) else 0
    total_items = [
        _int(fm.get("research_feed", fm.get("x_items", 0))) + _int(fm.get("lab_pulse", 0))
        + _int(fm.get("news", fm.get("news_items", 0)))
        for fm in metrics_history[:5]
    ]
    if total_items and all(t < 3 for t in total_items):
        warnings.append({
            "metric": "_total",
            "label": "Total content",
            "streak": len(total_items),
            "message": (
                f"**Total content** has been very low ({total_items}) for the "
                f"last {len(total_items)} days — API may be degraded"
            ),
        })

    return warnings


def auto_repair_config(config: dict, resolved_model: str):
    """Level 4: Update pipeline.md when configured model was deprecated.

    If the model resolver found a different model than what's in pipeline.md,
    update the config file so future runs don't need to re-resolve.
    Only updates if the current setting isn't 'auto'.
    """
    if not PIPELINE_MD.exists():
        return

    text = PIPELINE_MD.read_text(encoding="utf-8")
    configured = config.get("xai_model", "")

    # Don't update if set to 'auto' — that's intentional
    if not configured or configured == "auto":
        return

    if configured != resolved_model:
        old_line = f"- xai_model: {configured}"
        new_line = f"- xai_model: {resolved_model}"
        if old_line in text:
            text = text.replace(old_line, new_line)
            PIPELINE_MD.write_text(text, encoding="utf-8")
            print(f"[heal] Auto-updated pipeline.md: xai_model {configured} → {resolved_model}")


def _render_health_warnings(
    warnings: list[dict],
    today_counts: dict | None = None,
    synth_ok: bool = False,
) -> list[str]:
    """Render pipeline health section, reconciled against TODAY's results.

    A metric that was 0 on previous days but produced items in this run is
    reported as recovered, not warned about — otherwise the first healthy
    note after a fix still carries stale alarms.
    """
    if not warnings:
        return []
    today_counts = today_counts or {}
    rendered = []
    for w in warnings:
        metric = w.get("metric")
        if metric in today_counts:
            n = today_counts[metric]
            if n > 0:
                rendered.append(
                    f"✅ **{w['label']}** recovered today ({n} item{'s' if n != 1 else ''}) "
                    f"— was 0 for the previous {w['streak']} day(s)"
                )
            else:
                rendered.append(f"{w['message']} — still 0 today")
        elif metric == "_synth" and synth_ok:
            rendered.append(
                f"✅ **POW synthesis** succeeded today — had failed "
                f"{w['streak']}/7 recent days before this run"
            )
        else:
            rendered.append(w["message"])
    lines = [
        "## Pipeline Health ⚠️",
        "",
        "> Auto-detected signals from recent daily runs, reconciled against today's results:",
        "",
    ]
    for r in rendered:
        lines.append(f"- {r}")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# Cost summary + efficiency recommendations (rendered in daily note)
# ---------------------------------------------------------------------------

def _render_cost_summary(tracker: TokenTracker) -> list[str]:
    """Render a compact cost/token summary block for the top of the daily note."""
    ts = tracker.summary_dict()
    by_model = tracker.by_model()
    total_cost = ts.get("cost_usd") or ts.get("estimated_cost_usd", 0)
    cost_label = "Cost" if "cost_usd" in ts else "~Cost"

    lines = [
        f"> **Pipeline {cost_label}** | "
        f"**{ts['api_calls']}** API calls | "
        f"**{ts['total_tokens']:,}** tokens "
        f"({ts['input_tokens']:,} in / {ts['output_tokens']:,} out) | "
        f"**${total_cost:.4f}**",
        ">",
    ]
    # Per-model breakdown on one line
    model_parts = []
    for model, data in sorted(by_model.items()):
        tag = "" if data["has_exact"] else "~"
        model_parts.append(
            f"{model}: {data['calls']}× {data['total']:,}tok {tag}${data['cost']:.4f}"
        )
    lines.append(f"> {' · '.join(model_parts)}")
    lines.append("")
    return lines


def _render_efficiency_recommendations(tracker: TokenTracker, config: dict,
                                        topic_count: int,
                                        mf_account_count: int) -> list[str]:
    """Generate self-improvement recommendations based on this run's usage."""
    lines = [
        "## Efficiency Recommendations",
        "",
        "> Auto-generated analysis of this run's token/cost profile.",
        "",
    ]

    ts = tracker.summary_dict()
    by_model = tracker.by_model()
    total_cost = ts.get("cost_usd") or ts.get("estimated_cost_usd", 0)
    total_tokens = ts["total_tokens"]

    recs: list[str] = []

    # 1. Check if must-follow accounts dominate cost
    mf_tokens = sum(
        c["total"] for c in tracker.calls if c["label"].startswith("MustFollow/")
    )
    mf_cost = sum(
        tracker._call_cost(c)
        for c in tracker.calls if c["label"].startswith("MustFollow/")
    )
    if total_cost > 0 and mf_cost / total_cost > 0.5:
        recs.append(
            f"**Must-follow accounts consume {mf_cost/total_cost:.0%} of total cost** "
            f"({mf_account_count} accounts, ${mf_cost:.4f}). "
            f"Consider batching multiple handles into fewer API calls, or reducing "
            f"the account list to high-signal accounts only."
        )

    # 2. Check output-heavy calls (model generating a lot of text)
    for c in tracker.calls:
        if c["output"] > 0 and c["input"] > 0:
            ratio = c["output"] / c["input"]
            if ratio > 3.0 and c["output"] > 2000:
                recs.append(
                    f"**{c['label']}** has a {ratio:.1f}× output/input ratio "
                    f"({c['output']:,} output tokens). The prompt may be under-constraining "
                    f"the response length. Adding a `max_tokens` cap could save cost."
                )
                break  # One example is enough

    # 3. Per-topic cost outliers
    topic_costs = {}
    for c in tracker.calls:
        if "/" in c["label"] and not c["label"].startswith("MustFollow/") and c["label"] != "Synthesis":
            prefix = c["label"].split("/")[1] if "/" in c["label"] else c["label"]
            topic_costs.setdefault(prefix, 0.0)
            topic_costs[prefix] += tracker._call_cost(c)
    if topic_costs:
        avg_topic_cost = sum(topic_costs.values()) / len(topic_costs)
        for slug, cost in topic_costs.items():
            if avg_topic_cost > 0 and cost > avg_topic_cost * 2:
                recs.append(
                    f"**Topic '{slug}'** costs ${cost:.4f} — "
                    f"{cost/avg_topic_cost:.1f}× the average topic. "
                    f"Its search query may be too broad."
                )

    # 4. Model selection hints
    for model, data in by_model.items():
        if "grok" in model.lower() and data["cost"] > 0:
            avg_per_call = data["cost"] / data["calls"] if data["calls"] > 0 else 0
            if avg_per_call > 0.02:
                recs.append(
                    f"**{model}** averages ${avg_per_call:.4f}/call. "
                    f"If xAI offers a cheaper model with x_search, switching could save "
                    f"${data['cost'] * 0.4:.4f}/run (~40%)."
                )
                break

    # 5. Overall budget check, each scan weighted by how often it runs. Days
    # without the account scans say nothing about a typical month.
    def _runs_per_month(label: str) -> float:
        if label.startswith("X/"):
            weekly = str(config.get("topic_scan_day", "daily")).strip().lower() in WEEKDAYS
            return 30 / 7 if weekly else 30
        if label.startswith(("MustFollow/", "ProminentAI")):
            every = config.get("account_scan_every", 1)
            return 30 / every if isinstance(every, int) and every > 0 else 30
        return 30

    monthly_est = sum(tracker._call_cost(c) * _runs_per_month(c["label"]) for c in tracker.calls)
    if not any(c["label"].startswith(("MustFollow/", "ProminentAI")) for c in tracker.calls):
        pass
    elif monthly_est > 10:
        recs.append(
            f"**Projected monthly cost: ${monthly_est:.2f}**. "
            f"Target is $6/month. Consider reducing `items_per_topic`, "
            f"switching to cheaper models for low-priority topics, "
            f"or scanning fewer must-follow accounts."
        )
    elif monthly_est < 3:
        recs.append(
            f"Projected monthly cost: ${monthly_est:.2f} — well within budget. "
            f"Room to add more topics or deeper scans if desired."
        )

    # 6. Zero-usage calls (API didn't return token counts)
    zero_calls = [c for c in tracker.calls if c["total"] == 0]
    if zero_calls:
        labels = ", ".join(c["label"] for c in zero_calls[:3])
        extra = f" (+{len(zero_calls)-3} more)" if len(zero_calls) > 3 else ""
        recs.append(
            f"**{len(zero_calls)} API calls returned no usage data** ({labels}{extra}). "
            f"Cost estimates may be understated. Check if the API version reports usage."
        )

    if recs:
        for i, rec in enumerate(recs, 1):
            lines.append(f"{i}. {rec}")
        lines.append("")
    else:
        lines.extend([
            "No issues detected — pipeline is running efficiently.",
            "",
        ])

    return lines


# ---------------------------------------------------------------------------
# Vault Connections — wikilink today's note to existing Library notes
# ---------------------------------------------------------------------------

# Map topic slugs → search terms for vault search (tight, specific terms)
_TOPIC_SEARCH_TERMS: dict[str, list[str]] = {
    "agents": ["agentic workflow", "multi-agent", "agent development"],
    "skills": ["agent skill", "SKILL.md", "skillsbench"],
    "models": ["frontier model", "GPT-5", "Claude Opus", "Grok 4"],
    "mcp": ["Model Context Protocol", "MCP server"],
    "rag": ["RAG pipeline", "retrieval augmented", "vector search", "hybrid search"],
}


def _find_vault_connections(topic_slugs: list[str], config: dict) -> dict[str, list[str]]:
    """Search the Obsidian vault for Library notes related to each topic.

    Uses the vendored Obsidian client to search the Library folder.
    Returns {topic_slug: [note_stem, ...]} — note stems are suitable
    for [[wikilink]] syntax.

    No new scripts — uses the same Obsidian CLI wrapper the vault module uses.
    """
    try:
        ob = vault._client()
    except Exception:
        return {}

    library_folder = config.get("library_folder", "Research/Library")
    connections: dict[str, list[str]] = {}

    for slug in topic_slugs:
        terms = _TOPIC_SEARCH_TERMS.get(slug, [slug])
        matched_stems: set[str] = set()

        for term in terms:
            try:
                results = ob.search(term, path=library_folder)
                text = results.text if hasattr(results, "text") else str(results)
                for line in text.strip().split("\n"):
                    line = line.strip()
                    if not line or not line.endswith(".md"):
                        continue
                    # Extract stem (filename without .md)
                    stem = Path(line).stem
                    # Skip the MOC itself — it's linked via frontmatter `up:`
                    if "MOC" in stem:
                        continue
                    matched_stems.add(stem)
            except Exception:
                continue

        if matched_stems:
            # Cap at 5 most relevant notes per topic
            connections[slug] = sorted(matched_stems)[:5]

    return connections


# ---------------------------------------------------------------------------
# Google News RSS
# ---------------------------------------------------------------------------


def _fetch_google_news_topic(query: str, max_items: int = 10, max_age_days: int = 7) -> list:
    """Fetch Google News RSS for a single query. Returns list of article dicts.

    Only returns items published within the last `max_age_days` days.
    """
    encoded = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en"
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            xml_data = resp.read()
        root = ET.fromstring(xml_data)
        items = []
        for item_el in root.findall(".//item")[:max_items * 2]:  # fetch extra to compensate for date filter
            title = item_el.findtext("title", "").strip()
            link = item_el.findtext("link", "").strip()
            pub_date = item_el.findtext("pubDate", "").strip()
            source_el = item_el.find("source")
            source = source_el.text.strip() if source_el is not None else ""
            raw_desc = item_el.findtext("description", "")
            description = re.sub(r"<[^>]+>", " ", raw_desc).strip()
            description = re.sub(r"\s{2,}", " ", description)[:200]

            # Date filter: only keep items from the last max_age_days
            try:
                dt = datetime.strptime(pub_date, "%a, %d %b %Y %H:%M:%S %Z")
                dt = dt.replace(tzinfo=timezone.utc)
                if dt < cutoff:
                    continue
            except ValueError:
                pass  # keep items with unparseable dates

            items.append({
                "title": title,
                "url": link,
                "source": source,
                "pub_date": pub_date,
                "description": description,
                "query": query,
            })
            if len(items) >= max_items:
                break
        return items
    except Exception as e:
        print(f"  [news] Error fetching '{query}': {e}")
        return []


def _score_news_with_llm(items: list, api_key: str = "", model: str = "grok-4.5",
                         tracker: TokenTracker | None = None) -> list:
    """Use xAI API to score, deduplicate, and select top 10 news items for relevance."""
    if not items:
        return []

    item_lines = []
    for i, item in enumerate(items, 1):
        desc = f": {item['description'][:120]}" if item.get("description") else ""
        item_lines.append(f"{i}. [{item.get('source', '')}] {item['title']}{desc}")

    prompt = (
        "You are scoring AI news headlines for relevance to an AI practitioner focused on: "
        "agent development, LLM models, MCP (Model Context Protocol), RAG, and AI-assisted SDLC.\n\n"
        "IMPORTANT: Many items may cover the SAME story from different outlets. "
        "Group items by story first, then pick only the BEST item (highest quality source) per story. "
        "Do NOT return multiple items about the same event.\n\n"
        "Score each UNIQUE story 1-10 for relevance. Return ONLY a JSON array of the top 10:\n"
        '[{"index": 1, "score": 9, "also_covered_by": ["Source2", "Source3"]}, ...]\n\n'
        "The 'also_covered_by' field lists other sources covering the same story (use the source name from brackets). "
        "Only include stories with score >= 5. Sort by score descending.\n\n"
        "Items:\n" + "\n".join(item_lines)
    )

    def _parse_news_rankings(content: str) -> list:
        """Parse JSON array of news rankings from LLM output."""
        content = content.strip()
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
        first_bracket = content.find('[')
        last_bracket = content.rfind(']')
        if first_bracket >= 0 and last_bracket > first_bracket:
            content = content[first_bracket:last_bracket + 1]
        rankings = json.loads(content)
        scored = []
        for r in rankings[:10]:
            idx = r.get("index", 0) - 1
            if 0 <= idx < len(items):
                item_copy = dict(items[idx])
                item_copy["llm_score"] = r.get("score", 0)
                also = r.get("also_covered_by", [])
                if also:
                    item_copy["also_covered_by"] = also
                scored.append(item_copy)
        return sorted(scored, key=lambda x: x.get("llm_score", 0), reverse=True)

    # Try Claude CLI first (free on Max)
    try:
        result = subprocess.run(
            [CLAUDE_CLI, "--print", "-p", prompt],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        content = result.stdout.strip()
        if content and "Failed to authenticate" not in content:
            scored = _parse_news_rankings(content)
            if scored:
                print(f"  [news] [claude] Scored {len(scored)} articles")
                return scored
    except Exception:
        pass

    # Fall back to xAI API
    try:
        content, usage = _call_xai_chat(api_key, model, prompt, max_tokens=2048, effort="low")
        # Record it — this path is billable and used to be invisible in the
        # cost report, which understated every run where the CLI hiccuped.
        if tracker and usage:
            tracker.record("News/scoring", model, usage)
        scored = _parse_news_rankings(content)
        if scored:
            print(f"  [news] [xai-fallback] Scored {len(scored)} articles")
        return scored
    except Exception as e:
        print(f"  [news] LLM scoring failed: {e}")
        return items[:10]


# General AI backfill queries used when topic-specific news yields < 10 items
_GENERAL_AI_QUERIES = [
    "artificial intelligence news",
    "AI breakthrough",
    "machine learning latest",
]

# Outlets that clear the relevance bar on topic match but publish equity
# commentary rather than anything an AI practitioner can use.
_NEWS_SOURCE_DENYLIST = {
    "yahoo finance", "seeking alpha", "simply wall st", "motley fool",
    "zacks", "insider monkey", "benzinga", "investorplace", "barchart",
    "24/7 wall st", "investing.com", "marketbeat", "tipranks",
}


def _news_source_key(source: str) -> str:
    """Normalize an RSS source name for denylist matching.

    Feeds report the same outlet inconsistently ('The Motley Fool' vs
    'Motley Fool', 'Yahoo Finance UK'), so strip a leading article and any
    trailing region suffix before comparing.
    """
    s = re.sub(r"^(the|a)\s+", "", (source or "").strip().lower())
    s = re.sub(r"\s+(uk|us|india|canada|australia)$", "", s)
    return s.strip()


def _news_title_strip_outlet(title: str) -> str:
    """Drop the trailing ' - Outlet Name' that Google News appends to RSS titles."""
    return re.sub(r"\s+-\s+[^-]+$", "", (title or "").strip())


def fetch_google_news(topics: list, config: dict, api_key: str = "", model: str = "grok-4.5",
                      tracker: TokenTracker | None = None,
                      vault_only_urls: set | None = None,
                      seen_titles: set | None = None) -> list:
    """Fetch Google News RSS across all topics, LLM-score, return top 10.

    Only includes articles from the last 7 days. If topic-specific queries yield
    fewer than 10 scored items, backfills with general AI news.

    Dedups against vault history. Without it the 7-day RSS window re-served the
    same article every day — measured at 53% of the rendered section, with one
    story running 7 days straight.
    """
    all_items = []
    seen_urls: set[str] = set()
    seen_run_titles: set[str] = set()

    vault_urls = vault_only_urls or set()
    vault_titles = seen_titles or set()

    def _accept(item: dict) -> bool:
        url = item.get("url", "")
        if not url or url in seen_urls or url in vault_urls:
            return False
        if _news_source_key(item.get("source", "")) in _NEWS_SOURCE_DENYLIST:
            return False
        title = _news_title_strip_outlet(item.get("title", ""))
        key = title.lower()
        if key in seen_run_titles:
            return False
        if vault.title_is_seen(title, vault_titles):
            return False
        seen_urls.add(url)
        seen_run_titles.add(key)
        return True

    for topic in topics:
        # Only append "AI" when the display name doesn't already say it, or
        # topics like "Software development lifecycle & AI" search for
        # "... & AI AI" and match badly.
        name = topic.display_name
        query = name if re.search(r"\bAI\b", name) else f"{name} AI"
        items = _fetch_google_news_topic(query, max_items=10, max_age_days=7)
        kept = [it for it in items if _accept(it)]
        all_items.extend(kept)
        print(f"  [news/{topic.slug}] {len(items)} articles, {len(kept)} new (last 7 days)")

    if not all_items:
        # Nothing from topics — try general queries directly
        for gq in _GENERAL_AI_QUERIES:
            items = _fetch_google_news_topic(gq, max_items=10, max_age_days=7)
            kept = [it for it in items if _accept(it)]
            all_items.extend(kept)
            print(f"  [news/general] {len(items)} articles, {len(kept)} new for '{gq}'")
        if not all_items:
            return []

    print(f"  [news] Scoring {len(all_items)} articles...")
    scored = _score_news_with_llm(all_items, api_key=api_key, model=model, tracker=tracker)

    # Backfill: if fewer than 10 scored items, fetch general AI news
    if len(scored) < 10:
        shortfall = 10 - len(scored)
        print(f"  [news] Only {len(scored)} topic items — backfilling {shortfall} from general AI news...")
        backfill_items = []
        for gq in _GENERAL_AI_QUERIES:
            items = _fetch_google_news_topic(gq, max_items=10, max_age_days=7)
            backfill_items.extend(it for it in items if _accept(it))
        if backfill_items:
            extra_scored = _score_news_with_llm(backfill_items, api_key=api_key,
                                                model=model, tracker=tracker)
            scored.extend(extra_scored[:shortfall])
            print(f"  [news] Backfilled {min(len(extra_scored), shortfall)} general AI articles")

    return scored[:10]


def render_daily_note(
    date_str: str,
    topic_results: list,
    synthesis: dict,
    config: dict,
    must_follow_results: list = None,
    prominent_results: list = None,
    news_items: list = None,
    captured_articles: list = None,
    tracker: TokenTracker | None = None,
    health_warnings: list[str] = None,
    next_topic_scan: str | None = None,
    next_account_scan: str | None = None,
) -> str:
    """Render the full daily note markdown.

    `next_topic_scan` / `next_account_scan` are set on days those scans were
    skipped by schedule.
    """
    # Build the research feed up front: frontmatter should describe the note as
    # rendered, not the raw scan.
    reading_list = _build_reading_list(topic_results, config)
    prom_count = len(prominent_results or [])
    news_count = len(news_items or [])

    # Tag only the topics that actually put something in this note. Tagging every
    # configured topic wrote tags for categories the note has no content for.
    topic_slugs = sorted({item["topic_slug"] for item in reading_list})

    # Collect categorized items across all topics
    deep_dives = []
    lab_pulse_items = []
    for tr in topic_results:
        topic = tr["topic"]
        for item in tr["x_items"]:
            cat = getattr(item, '_category', 'general')
            if cat == 'deep-dive':
                deep_dives.append((item, topic, 'x'))
            elif cat == 'lab-pulse':
                lab_pulse_items.append((item, topic, 'x'))

    # Lab Pulse also draws from must-follow results: the dedicated per-account
    # scan is the reliable source for lab posts — broad topic scans almost
    # never surface posts authored by the labs themselves (lab_pulse sat at 0
    # for months when topic scans were the only source).
    _lab_seen_urls = {getattr(item, 'url', '') for item, _, _ in lab_pulse_items}
    _mf_topic = SimpleNamespace(slug="must-follow", display_name="Must Follow")
    for r in (must_follow_results or []):
        group_key = (r.get("group") or "").strip().lower()
        if group_key not in LAB_GROUP_MAP:
            continue
        for item in r.get("items", []):
            url = getattr(item, 'url', '')
            if url and url in _lab_seen_urls:
                continue
            _lab_seen_urls.add(url)
            lab_pulse_items.append((item, _mf_topic, 'x'))

    # Highest engagement first — the render caps at 10 rows
    lab_pulse_items.sort(
        key=lambda t: (t[0].engagement.likes if t[0].engagement and t[0].engagement.likes else 0),
        reverse=True,
    )

    # Build frontmatter
    fm_lines = [
        "---",
        f"date: {date_str}",
        "type: daily-research",
        f"tags: [{', '.join(topic_slugs)}]",
        "status: unread",
        f"up: \"[[🤖 MOC - AI Agent Development]]\"",
        # One key per section that actually renders. `must_follow_tweets` and
        # `deep_dives` were kept long after both sections were removed.
        # account_scan_schedule reads these two back to find the last scan.
        f"lab_pulse: {'skipped' if next_account_scan else len(lab_pulse_items)}",
        f"prominent_voices: {'skipped' if next_account_scan else prom_count}",
        f"news: {news_count}",
        f"research_feed: {'skipped' if next_topic_scan else len(reading_list)}",
        f"captured_articles: {len(captured_articles or [])}",
    ]
    # Name what went to the Library so the note records the vault write itself,
    # not just a count. Separate key — a scalar cannot take a list beneath it.
    if captured_articles:
        fm_lines.append("captured:")
        for c in captured_articles:
            safe = c["title"].replace('"', "'")
            fm_lines.append(f'  - "{safe}"')
    fm_lines.extend(["---", ""])

    lines = fm_lines + [
        f"# Daily Research — {_format_date(date_str)}",
        "",
    ]

    # Token / cost summary — right after the title
    if tracker and tracker.num_calls > 0:
        lines.extend(_render_cost_summary(tracker))

    # Pipeline health warnings (Level 3: drift detection), reconciled
    # against what THIS run actually produced
    if health_warnings:
        _today_counts = {
            "research_feed": len(reading_list),
            "prominent_voices": prom_count,
            "lab_pulse": len(lab_pulse_items),
            "news": news_count,
        }
        # A section skipped by schedule has no count today, so it is neither
        # "recovered" nor "still 0".
        if next_topic_scan:
            del _today_counts["research_feed"]
        if next_account_scan:
            del _today_counts["lab_pulse"], _today_counts["prominent_voices"]
        _briefing = synthesis.get("briefing", "")
        _synth_ok = bool(_briefing) and "Synthesis failed" not in _briefing
        lines.extend(_render_health_warnings(health_warnings, _today_counts, _synth_ok))

    # Briefing — the POW moment (Level 1: omit section if synthesis failed)
    briefing = synthesis.get("briefing", "")
    if briefing and "Synthesis failed" not in briefing:
        lines.extend([
            "## Today's POW",
            "",
            briefing,
            "",
        ])

    # (Must Follow section removed — lab posts render under Lab Pulse, which
    #  already duplicated 56% of them. Non-lab tracked accounts arrive via
    #  Prominent Voices.)

    # Lab Pulse — what the model providers said/shipped. With no lab scan the
    # summary can only be "nothing notable", which would be misleading.
    lab_pulse_summary = "" if next_account_scan else synthesis.get("lab_pulse_summary", "")
    if lab_pulse_summary:
        lines.extend([
            "## Lab Pulse 🧪",
            "",
            lab_pulse_summary,
            "",
        ])

    # Prominent AI Voices — high-engagement tweets from top AI minds (broad search)
    if prominent_results:
        lines.extend([
            "## Prominent Voices \U0001f399️",
            "",
            f"> {config.get('prominent_ai_min_likes', 500)}+ likes, from across the AI space.",
            "",
        ])
        # Sort by likes descending for impact
        sorted_prom = sorted(
            prominent_results,
            key=lambda item: (item.engagement.likes if item.engagement and item.engagement.likes else 0),
            reverse=True,
        )
        for item in sorted_prom[:15]:
            likes = item.engagement.likes if item.engagement and item.engagement.likes else 0
            # Attribution on the first line, the tweet itself on the second.
            # Putting the full text in the link title is what made the old Deep
            # Dives section unreadable on a phone — a paragraph of underlined
            # link text with the URL invisible.
            lines.append(f"- **@{item.author_handle}** · {likes}❤ · [open]({item.url})")
            lines.append(f"  {_oneline(item.text, 600)}")
        lines.append("")

    # News — top stories, deduplicated by story (one headline per event)
    if news_items:
        lines.extend([
            "## News \U0001f4f0",
            "",
        ])
        for i, item in enumerate(news_items[:10], 1):
            title = _oneline(item.get("title", ""), 0)
            source = _oneline(item.get("source", ""), 0)
            raw_date = item.get("pub_date", "")
            try:
                dt = datetime.strptime(raw_date, "%a, %d %b %Y %H:%M:%S %Z")
                pub_short = dt.strftime("%b %d")
            except ValueError:
                pub_short = raw_date[:12]
            url = item.get("url", "")
            lines.append(f"{i}. [{title}]({url}) — {source}, {pub_short}")
        lines.append("")

    # (Deep Dives section removed — every row already appeared in Research Feed
    #  below. Long-form items now carry a 📖 badge there instead.)

    # (Topic Summaries removed — the synthesis prompt no longer emits `topics[]`.
    #  It never rendered: the prompt labelled source data with display names while
    #  the render looked items up by slug, so the lookup missed for 155 days.)

    # Research Feed — one merged list, ranked by weighted score.
    # List rather than a table: tables overflow horizontally on mobile Obsidian.
    deep_dive_urls = {getattr(i, "url", "") for i, _t, _s in deep_dives}
    if reading_list:
        lines.extend([
            "---",
            "",
            "## Research Feed",
            "",
        ])
        for i, item in enumerate(reading_list, 1):
            badge = "\U0001f4d6 " if item["url"] in deep_dive_urls else ""
            lines.append(
                f"{i}. {badge}[{item['title']}]({item['url']}) "
                f"— {item['author']} #{item['topic_slug']}"
            )
        lines.append("")
    elif next_topic_scan:
        lines.extend([f"*Topic scans run weekly — next on {next_topic_scan}.*", ""])
    else:
        lines.extend(["*No new research results today.*", ""])
    if next_account_scan:
        lines.extend([
            f"*Lab Pulse and Prominent Voices run every {config.get('account_scan_every')} days "
            f"— next on {next_account_scan}.*", "",
        ])

    # Articles promoted to the Library this run. Rendered so a vault write is
    # never a silent side effect of a scan.
    if captured_articles:
        lines.extend(["> 📥 **Captured to Library**", ">"])
        for c in captured_articles:
            why = f" — {c['why']}" if c.get("why") else ""
            lines.append(f"> - [{c['title']}]({c['url']}){why}")
        lines.append("")

    lines.extend(["---", ""])

    # (The #good/#bad feedback loop was removed entirely. Once Feedback Insights
    #  was cut, nothing consumed the collected tags — they accumulated in
    #  feedback.json with no reader — so the footer was inviting work that
    #  changed nothing.)

    # Efficiency recommendations — only render if there are actual issues
    if tracker and tracker.num_calls > 0:
        topic_count = len(topic_results)
        mf_count_accts = len(config.get("must_follow_accounts", []))
        recs = _render_efficiency_recommendations(
            tracker, config, topic_count, mf_count_accts,
        )
        # Only include if there are actual recommendations (not just "No issues")
        has_recs = any("**" in line for line in recs)
        if has_recs:
            lines.extend(["---", ""])
            lines.extend(recs)

    return "\n".join(lines)


def _lab_handle_set(config: dict, org_only: bool = False, people_only: bool = False) -> set:
    """Lowercased handles of scanned lab accounts.

    Lab groups hold two different kinds of account and they belong in different
    places. `(org)` accounts — the official company and product handles — feed the
    Lab Pulse rollup and appear nowhere else. The people at those same labs render
    under Prominent Voices, where a named researcher reads naturally alongside the
    rest of the field.

    The split is also what the data shows: over 14 days every sub-500-like post
    came from an org account and every researcher post cleared 500. Orgs need the
    floorless lab scan; people would have surfaced anyway.
    """
    handles = set()
    for a in config.get("must_follow_accounts", []):
        if not LAB_GROUP_MAP.get((a.get("group") or "").strip().lower()):
            continue
        if org_only and not a.get("org"):
            continue
        if people_only and a.get("org"):
            continue
        handles.add(a["handle"].lower().lstrip("@"))
    return handles


def _build_reading_list(topic_results: list, config: dict) -> list:
    """Build a merged, ranked reading list across all topics."""
    max_items = config.get("reading_list_max", 15)
    all_items = []
    lab_handles = _lab_handle_set(config)

    for tr in topic_results:
        topic = tr["topic"]
        for item in tr["x_items"]:
            if item.author_handle.lower().lstrip("@") in lab_handles:
                continue  # covered by the Lab Pulse rollup
            all_items.append({
                "title": _oneline(item.text, 80),
                "url": item.url,
                # `author` is the actual handle. The old `summary` field held
                # `why_relevant` — LLM justification prose — but rendered under a
                # column headed "Author", which is what it looked like to readers.
                "author": f"@{item.author_handle}",
                "summary": item.why_relevant or f"@{item.author_handle}",
                "topic_slug": topic.slug,
                "score": item.score * topic.weight,
                "source": "x",
            })

    # Sort by weighted score descending
    all_items.sort(key=lambda x: x["score"], reverse=True)
    return all_items[:max_items]


def _format_date(date_str: str) -> str:
    """Format YYYY-MM-DD as 'Feb 23, 2026'."""
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        return dt.strftime("%b %d, %Y")
    except ValueError:
        return date_str


class _TeeStream(io.TextIOBase):
    """Mirror writes to the original stream and a log file.

    The scheduled task invokes run.py directly (bypassing run-scheduled.ps1),
    which left nightly runs with no log at all — errors like a failing scan
    vanished. This guarantees a per-run log regardless of how the script is
    launched. Log-file write errors are swallowed so logging can never break
    the pipeline itself.
    """

    def __init__(self, stream, logfile):
        self._stream = stream
        self._logfile = logfile

    def write(self, s):
        try:
            self._stream.write(s)
        except (UnicodeEncodeError, OSError):
            pass
        try:
            self._logfile.write(s)
        except (ValueError, OSError):
            pass
        return len(s)

    def flush(self):
        for f in (self._stream, self._logfile):
            try:
                f.flush()
            except (ValueError, OSError):
                pass


def _setup_run_logging() -> Path | None:
    """Tee stdout/stderr to logs/daily-research-<timestamp>.log; prune logs >30 days old."""
    logs_dir = SKILL_DIR / "logs"
    try:
        logs_dir.mkdir(exist_ok=True)
        for old in logs_dir.glob("daily-research-*.log"):
            age_days = (datetime.now() - datetime.fromtimestamp(old.stat().st_mtime)).days
            if age_days > 30:
                old.unlink()
        log_path = logs_dir / f"daily-research-{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.log"
        logfile = open(log_path, "w", encoding="utf-8", errors="replace")
    except OSError:
        return None
    sys.stdout = _TeeStream(sys.stdout, logfile)
    sys.stderr = _TeeStream(sys.stderr, logfile)
    return log_path


def main():
    parser = argparse.ArgumentParser(description="Daily research pipeline → Obsidian")
    parser.add_argument("--topic", help="Run only this topic slug (e.g., agents)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch + score, print to stdout only")
    parser.add_argument("--show-dedup", action="store_true", help="Show all seen URLs from vault")
    parser.add_argument("--costs", action="store_true", help="Show estimated token costs after run")
    parser.add_argument("--debug", action="store_true", help="Enable verbose debug logging")
    parser.add_argument("--force-rerun", action="store_true", help="Ignore same-day note protection and rerun intentionally")
    parser.add_argument("--note-suffix", default="", help="Append a suffix to the output note filename (e.g. '_new' → 2026-04-20_new.md). Bypasses same-day protection.")
    parser.add_argument("--test-synth", action="store_true", help="Test synthesis with mock data and exit")
    parser.add_argument("--feeds-only", action="store_true", help="Only capture new always-capture feed articles into Research/Library, then exit")
    parser.add_argument("--topics-now", action="store_true", help="Run topic scans today even if it is not topic_scan_day")
    args = parser.parse_args()

    log_path = _setup_run_logging()
    if log_path:
        print(f"[log] Run log: {log_path}")

    # --test-synth: call synthesize_all with mock data and exit
    if args.test_synth:
        from types import SimpleNamespace
        mock_item = SimpleNamespace(
            text="Anthropic released Claude 4 with 200K context and new tool use features today.",
            author_handle="AnthropicAI",
            engagement=SimpleNamespace(likes=1200),
            url="https://x.com/AnthropicAI/status/mock",
        )
        mock_topic = SimpleNamespace(slug="agents", display_name="AI Agents")
        mock_result = {"topic": mock_topic, "x_items": [mock_item]}
        today = datetime.now().strftime("%Y-%m-%d")
        print(f"[test-synth] Calling synthesize_all with mock data...")
        result = synthesize_all([mock_result], today, today)
        if "error" in result:
            print(f"[test-synth] FAILED: {result['error']}")
        else:
            print(f"[test-synth] SUCCESS")
            print(f"  POW: {result.get('briefing', '')[:120]}...")
            print(f"  lab_pulse: {result.get('lab_pulse_summary', '')[:80]}...")
            topics = result.get("topics", [])
            print(f"  topics: {len(topics)} returned")
        return

    # Load config
    config = load_config()
    today = datetime.now().strftime("%Y-%m-%d")
    note_date_key = today + args.note_suffix  # used for filename; today kept for dedup/date logic

    # --show-dedup: just dump URLs and exit
    if args.show_dedup:
        seen = vault.load_seen_urls(config)
        print(f"Seen URLs in vault: {len(seen)}")
        for url in sorted(seen):
            print(f"  {url}")
        return

    # Enable debug
    if args.debug:
        os.environ["LAST30DAYS_DEBUG"] = "1"

    if args.feeds_only:
        run_feed_captures(config)
        return

    if not args.dry_run and not args.force_rerun and not args.note_suffix and vault.daily_exists(config, today):
        print(f"[skip] Daily research note already exists for {today}. Use --force-rerun to run again intentionally.")
        return

    from vendor.last30days import env as l30_env
    l30_config = l30_env.get_config()

    # (#keep → Library promote pass removed. Research/Library is still written by
    #  auto_capture_articles and still read for dedup — only the manual tag path
    #  is gone.)

    if not l30_config.get("XAI_API_KEY"):
        print("Error: No XAI_API_KEY found. Set it in ~/.config/last30days/.env", file=sys.stderr)
        sys.exit(1)

    # Load topics
    all_topics = topics_mod.load_topics(config)
    if args.topic:
        topic = topics_mod.get_topic_by_slug(all_topics, args.topic)
        if not topic:
            print(f"Error: Unknown topic '{args.topic}'. Available: {[t.slug for t in all_topics]}", file=sys.stderr)
            sys.exit(1)
        all_topics = [topic]

    # Load vault dedup set (zero tokens — pure filesystem, single pass)
    print(f"[dedup] Scanning vault for seen URLs and titles...")
    seen_urls, seen_titles = vault.load_seen_dedup(config)
    print(f"[dedup] Found {len(seen_urls)} seen URLs, {len(seen_titles)} seen titles")

    # Save vault-only URLs before scanning adds to the set (used by prominent AI dedup)
    vault_only_urls = set(seen_urls)

    # Date range: last 7 days for daily scan (not 30)
    from vendor.last30days import dates
    from_date, _ = dates.get_date_range(7)
    to_date = today

    # Lab accounts and Prominent Voices run every `account_scan_every` days and
    # search back to the last scan, so the days in between are covered.
    scan_accounts, next_account_scan, account_days = account_scan_schedule(config)
    if scan_accounts:
        next_account_scan = None
    mf_from_date = (datetime.now() - timedelta(days=account_days)).strftime("%Y-%m-%d")

    # Prominent voices: at least 48 hours — a 24h window plus vault dedup starved
    # the section (viral tweets found yesterday get deduped, and too few new
    # ones cross the like floor within a single day). Dedup handles repeats.
    prom_days = max(2, account_days)
    prom_from_date = (datetime.now() - timedelta(days=prom_days)).strftime("%Y-%m-%d")

    # Select models (reuse last30days model selection with caching)
    from vendor.last30days import models as l30_models
    selected_models = l30_models.get_models(l30_config)

    # Auto-resolve xAI model: check API for latest available
    configured_xai = l30_config.get("xai_model") or config.get("xai_model", "grok-4-1-fast")
    if configured_xai == "auto":
        configured_xai = "grok-4-1-fast"  # default seed for auto-resolution
    resolved_xai = resolve_xai_model(l30_config["XAI_API_KEY"], configured_xai)
    if resolved_xai != configured_xai:
        print(f"[model] xAI model resolved: {configured_xai} → {resolved_xai}")
    l30_config["xai_model"] = resolved_xai

    # Level 4: Auto-repair config if model changed
    auto_repair_config(config, resolved_xai)

    # Level 3: Detect cross-day metric drift
    print("[health] Checking recent daily notes for drift...")
    health_warnings = detect_drift(config)
    if health_warnings:
        print(f"[health] Detected {len(health_warnings)} issue(s) in recent notes (reconciled against today's results in the note):")
        for w in health_warnings:
            print(f"  ⚠ {w['message']}")
    else:
        print("[health] All metrics healthy")

    # Initialize token tracker
    tracker = TokenTracker(config.get("cost_rates"))

    # Topic scans are weekly (see topic_scan_day in pipeline.md); --topic and
    # --topics-now force one.
    scan_topics, next_topic_scan = topic_scan_schedule(config)
    if args.topic or args.topics_now:
        scan_topics = True
    topic_results = []
    total_errors = []
    if scan_topics:
        next_topic_scan = None
        # Run topic scans sequentially (to stay within rate limits)
        print(f"\n[scan] Starting {len(all_topics)} topic scans (scan mode)...")
    else:
        print(f"\n[scan] Topic scans skipped — weekly on {config.get('topic_scan_day')}, next {next_topic_scan}")

    for topic in (all_topics if scan_topics else []):
        print(f"  [{topic.slug}] Scanning...", end=" ", flush=True)
        result = run_topic_scan(
            topic, config, l30_config, selected_models,
            from_date, to_date, seen_urls, seen_titles,
            tracker=tracker,
        )
        x_count = len(result["x_items"])
        print(f"-> {x_count}X items (new)")
        topic_results.append(result)
        total_errors.extend(result["errors"])

        # Add found URLs to seen set to dedup across topics
        for item in result["x_items"]:
            seen_urls.add(item.url)

    # Show errors if any
    if total_errors:
        print(f"\n[warn] {len(total_errors)} errors during scan:")
        for err in total_errors:
            print(f"  ! {err}")

    # Level 1: Resilient step execution — each step recovers independently

    if not scan_accounts:
        print(f"\n[scan] Lab and Prominent Voices scans skipped — every "
              f"{config.get('account_scan_every')} days, next {next_account_scan}")

    # Must-follow account scan (hybrid batch/solo, no quality filters)
    must_follow_results = []
    mf_accounts = config.get("must_follow_accounts", [])
    if scan_accounts and mf_accounts and l30_config.get("XAI_API_KEY"):
        n_lab = sum(1 for a in mf_accounts
                    if LAB_GROUP_MAP.get((a.get("group") or "").strip().lower()))
        n_calls = -(-n_lab // MUST_FOLLOW_BATCH_SIZE)  # ceil
        print(f"\n[must-follow] Scanning {n_lab} lab accounts of {len(mf_accounts)} tracked "
              f"({n_calls} batched calls) | last {account_days}d ({mf_from_date} -> {to_date})...")
        try:
            must_follow_results = run_must_follow_scan(
                config, l30_config, mf_from_date, to_date,
                tracker=tracker,
            )
            mf_total = sum(len(r["items"]) for r in must_follow_results)
            print(f"[must-follow] Captured {mf_total} tweets from {len(mf_accounts)} accounts")

            # Auto-capture articles from designated accounts
            if config.get("auto_capture_accounts"):
                try:
                    auto_capture_articles(must_follow_results, config)
                except Exception as e:
                    print(f"[auto-capture] Error ({e}) — continuing")
        except Exception as e:
            print(f"[heal] Must-follow scan failed ({e}) — continuing without it")

    # Prominent AI voices scan (single broad search, engagement floor from config)
    prominent_results = []
    if scan_accounts and l30_config.get("XAI_API_KEY"):
        print(f"\n[prominent-ai] Scanning for high-engagement AI voices | last {prom_days}d ({prom_from_date} -> {to_date})...")
        try:
            prominent_results = run_prominent_ai_scan(
                config, l30_config, prom_from_date, to_date,
                seen_urls,
                tracker=tracker,
                vault_only_urls=vault_only_urls,
            )
            # Add to seen_urls so synthesis doesn't double-count
            for item in prominent_results:
                seen_urls.add(item.url)
        except Exception as e:
            print(f"[heal] Prominent AI scan failed ({e}) — continuing without it")

    # Fold lab RESEARCHERS into Prominent Voices. They are scanned with the lab
    # batch (which has no engagement floor, so nothing is lost), but a named
    # person reads better next to the rest of the field than inside a rollup of
    # company announcements. Only `(org)` accounts stay in the Lab Pulse rollup.
    _people = _lab_handle_set(config, people_only=True)
    if _people and must_follow_results:
        _have = {getattr(i, "url", "") for i in prominent_results}
        _added = []
        for r in must_follow_results:
            if r["handle"].lower().lstrip("@") not in _people:
                continue
            for item in r.get("items", []):
                url = getattr(item, "url", "")
                if url and url not in _have:
                    _have.add(url)
                    _added.append(item)
                    seen_urls.add(url)
        if _added:
            prominent_results = list(prominent_results) + _added
            print(f"[prominent-ai] +{len(_added)} lab researcher posts folded in")

    # Analysis (synthesis, news scoring) runs on Claude CLI; this model is only
    # the fallback when the CLI is unavailable. Judgment work, so it gets the
    # stronger model even though search is pinned to a cheaper one.
    synth_model = config.get("xai_synthesis_model") or resolved_xai

    # Google News RSS — top 10 LLM-scored articles across all topics
    print(f"\n[news] Fetching Google News RSS for {len(all_topics)} topics...")
    try:
        news_items = fetch_google_news(
            all_topics, config,
            api_key=l30_config["XAI_API_KEY"],
            model=synth_model,
            tracker=tracker,
            vault_only_urls=vault_only_urls,
            seen_titles=seen_titles,
        )
        print(f"[news] Selected {len(news_items)} articles")
    except Exception as e:
        news_items = []
        print(f"[heal] News fetch failed ({e}) — continuing without news")

    # Synthesize (single batched Claude CLI call — uses Max account, no API key)
    synthesis = {}
    total_items = sum(len(tr["x_items"]) for tr in topic_results)
    # Gate on ALL sources, not just topic scans. Now that the briefing reads news,
    # prominent voices and lab posts too, a quiet topic day is no longer a reason
    # to skip it — that produced "No new research results today" on days with 10
    # news items and 8 prominent voices sitting right below it.
    lab_item_count = sum(len(r.get("items", [])) for r in (must_follow_results or []))
    synth_inputs = total_items + len(news_items or []) + len(prominent_results or []) + lab_item_count
    if synth_inputs > 0:
        print(f"\n[synth] Synthesizing {synth_inputs} items "
              f"({total_items} topic / {len(news_items or [])} news / "
              f"{len(prominent_results or [])} prominent / {lab_item_count} lab)...")
        article_candidates = _extract_article_candidates(
            topic_results, prominent_results, must_follow_results, vault_only_urls,
        )
        if article_candidates:
            print(f"[capture] {len(article_candidates)} article candidate(s) for review")
        synthesis = synthesize_all(
            topic_results,
            from_date,
            to_date,
            tracker=tracker,
            api_key=l30_config["XAI_API_KEY"],
            model=synth_model,
            news_items=news_items,
            prominent_results=prominent_results,
            must_follow_results=must_follow_results,
            article_candidates=article_candidates,
            capture_max=int(config.get("auto_capture_max", 3) or 3),
        )
        if synthesis.get("briefing"):
            print(f"[synth] Briefing: {synthesis['briefing'][:120]}...")
        if synthesis.get("error"):
            print(f"[synth] Error: {synthesis['error']}", file=sys.stderr)
    else:
        print("\n[synth] No new items to synthesize")
        synthesis = {"briefing": "No new research results today."}
        article_candidates = []

    # Capture the articles synthesis judged worth keeping. Skipped on --dry-run:
    # this writes notes to the vault, which a preview must never do.
    captured_articles = []
    if not args.dry_run:
        captured_articles = run_article_captures(
            synthesis.get("capture") or [], article_candidates, config,
        )
        try:
            captured_articles += run_feed_captures(config)
        except Exception as e:
            print(f"[feeds] Error ({e}) — continuing")

    # Render daily note
    note_content = render_daily_note(
        today, topic_results, synthesis, config,
        must_follow_results=must_follow_results,
        prominent_results=prominent_results,
        news_items=news_items,
        tracker=tracker,
        health_warnings=health_warnings,
        captured_articles=captured_articles,
        next_topic_scan=next_topic_scan,
        next_account_scan=next_account_scan,
    )

    if args.dry_run:
        print("\n" + "=" * 60)
        print("DRY RUN - would write this to vault:")
        print("=" * 60)
        print(note_content)
        print_cost_report(tracker)
        return

    # Write to vault via Obsidian CLI
    filepath = vault.write_daily_note(config, note_date_key, note_content, overwrite=args.force_rerun)
    print(f"\n[vault] Written -> {filepath}")

    # Level 2: Post-write validation — check note quality and attempt repair
    validation_issues = validate_note(note_content)
    if validation_issues:
        print(f"\n[validate] Issues detected: {validation_issues}")
        repaired = False
        # Attempt repair: re-run synthesis if POW failed
        if "pow_failed" in validation_issues and total_items > 0:
            print("[validate] Attempting synthesis repair with fallback model...")
            # Try a different model variant
            fallback_models = ["grok-4.20-0309-non-reasoning", "grok-4.5", resolved_xai]
            # Remove the model we already tried
            fallback_models = [m for m in fallback_models if m != resolved_xai]
            for fb_model in fallback_models[:2]:
                print(f"[validate] Trying fallback model: {fb_model}")
                repair_synth = synthesize_all(
                    topic_results, from_date, to_date,
                    tracker=tracker,
                    api_key=l30_config["XAI_API_KEY"],
                    model=fb_model,
                )
                if repair_synth.get("briefing") and "Synthesis failed" not in repair_synth.get("briefing", ""):
                    print(f"[validate] Synthesis repaired with {fb_model}")
                    synthesis = repair_synth
                    note_content = render_daily_note(
                        today, topic_results, synthesis, config,
                        must_follow_results=must_follow_results,
                        prominent_results=prominent_results,
                        news_items=news_items,
                        tracker=tracker,
                        health_warnings=health_warnings,
                        next_topic_scan=next_topic_scan,
                        next_account_scan=next_account_scan,
                    )
                    filepath = vault.write_daily_note(config, note_date_key, note_content, overwrite=True)
                    print(f"[validate] Repaired note written -> {filepath}")
                    repaired = True
                    break
            if not repaired:
                print("[validate] All fallback models failed — note shipped without POW")
    else:
        print("[validate] Note passed all quality checks")

    # Cost summary (always print — replaces old --costs heuristic)
    print_cost_report(tracker)

    # Hand the writes to Obsidian Sync before we exit — a scheduled run leaves
    # the app closed otherwise, and the note never leaves this machine.
    vault.hand_off_to_sync()

    # Final summary
    total_x = sum(len(tr["x_items"]) for tr in topic_results)
    mf_total = sum(len(r["items"]) for r in must_follow_results)
    prom_total = len(prominent_results)
    news_total = len(news_items)
    print(f"\nDone! {total_x}X + {mf_total}MF + {prom_total}PA + {news_total}News items across {len(all_topics)} topics.")


if __name__ == "__main__":
    main()
