#!/usr/bin/env python3
"""
Shared helpers for social_media_trends.py, google_trends.py and reddit_trends.py.

  * JSON load/save (atomic)
  * time parsing + "started trending" bookkeeping
  * ranking (platform rank, or "how long has it been trending") + rank change vs last run
  * DuckDuckGo image lookup (same approach as AddImageUrl.py: one session, jittered delays,
    backoff, per-run cache, and a bail-out when DuckDuckGo starts rate limiting)
  * one-call Gemini batch for topics that have no description of their own
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import sys
import time
import unicodedata
import warnings
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Optional

import requests
from bs4 import BeautifulSoup

try:  # bs4 warns when text "looks like" a URL/filename
    from bs4 import MarkupResemblesLocatorWarning
    warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)
except ImportError:  # pragma: no cover
    pass

_DDGS_BACKENDS = False     # True with the new `ddgs` package; its image search takes a `backend`
try:
    from ddgs import DDGS
    from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException
    _DDGS_BACKENDS = True
except ImportError:  # pragma: no cover - older, renamed package
    try:
        from duckduckgo_search import DDGS
        from duckduckgo_search.exceptions import (
            DuckDuckGoSearchException as DDGSException,
            RatelimitException,
            TimeoutException,
        )
    except ImportError:
        DDGS = None

        class DDGSException(Exception):
            pass

        class RatelimitException(DDGSException):
            pass

        class TimeoutException(DDGSException):
            pass


# The two engines used for picture lookups: small subclasses of the `ddgs` library's own engines.
#  * DuckDuckGo: the stock engine adds a "Connection: keep-alive" header. HTTP/2 forbids that header, so
#    every request to DuckDuckGo died with "user error: malformed headers" (and the library quietly fell
#    back to Bing, whose engine sends no safe-search setting at all). This copy leaves that one header out.
#  * Bing: adds &adlt=strict, the switch Microsoft documents for forcing strict SafeSearch whatever the
#    session's own setting is. Used only as a fallback when DuckDuckGo fails.
try:
    from ddgs.engines.bing_images import BingImages as _BingImages
    from ddgs.engines.duckduckgo_images import DuckduckgoImages as _DuckImages

    class _RemembersStatus:
        """The library's request(), but it keeps the HTTP status so a failure can say what it was."""
        last_status = None

        def request(self, *args, **kwargs):
            resp = self.http_client.request(*args, **kwargs)
            self.last_status = resp.status_code
            return resp.text if resp.status_code == 200 else None

    class SafeDuckImages(_RemembersStatus, _DuckImages):
        headers_update = {k: v for k, v in _DuckImages.headers_update.items() if k.lower() != "connection"}

    class StrictBingImages(_RemembersStatus, _BingImages):
        def build_payload(self, *args, **kwargs):
            payload = super().build_payload(*args, **kwargs)
            payload["adlt"] = "strict"
            return payload
except Exception:  # pragma: no cover - older package, or the library's layout changed
    SafeDuckImages = StrictBingImages = None


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}

# Same chain as SportsDashboard/scripts/gemini_predictions.py, tried top to bottom.
GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
)


def info(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- basics

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_time(value: Any) -> Optional[datetime]:
    """RSS (RFC 822) or ISO 8601 timestamp -> aware UTC datetime, or None."""
    if not value:
        return None
    s = str(value).strip()
    dt = None
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        dt = None
    if dt is None:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:80] or "topic"


def clean_text(s: Any) -> str:
    if not s:
        return ""
    s = html.unescape(str(s))
    s = BeautifulSoup(s, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", s).strip()


def shorten(text: str, limit: int = 240) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:- ")
    return cut + "…"


def fmt_count(n: float) -> str:
    n = float(n)
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            v = n / div
            return f"{v:.1f}".rstrip("0").rstrip(".") + suffix
    return str(int(n))


def fmt_hours_trend(hours: float) -> str:
    """Whole hours, no decimals: "12hr trend" ("<1hr trend" under an hour)."""
    return "<1hr trend" if hours < 1 else f"{int(hours)}hr trend"


def parse_traffic(text: Any) -> Optional[float]:
    """Google's "approx traffic" ("200+", "10000+", "2K+", "1M+") -> a number, or None."""
    m = re.match(r"^\s*([\d.,]+)\s*([KMB]?)\s*\+?\s*$", str(text or ""), re.I)
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return value * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2).upper()]


def load_json(path: str | Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path: str | Path, data: dict) -> None:
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(path)


# --------------------------------------------------------------------------- Apify limits

APIFY_RESET_DAY = 4     # day of the month Apify's free credit comes back


def apify_reset_date(down_since: datetime) -> str:
    """The first APIFY_RESET_DAY on or after the day the outage began, as YYYY-MM-DD."""
    year, month = down_since.year, down_since.month
    if down_since.day > APIFY_RESET_DAY:
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year}-{month:02d}-{APIFY_RESET_DAY:02d}"


def apify_limit_hit(err: Exception) -> bool:
    """True when Apify turned a run down because of a limit: the month's free credit is used up
    (403 "Monthly usage hard limit exceeded", or 402) or too many requests (429). Anything else
    (bad token, broken actor, network) is False, so it is still reported as before."""
    resp = getattr(err, "response", None)
    if resp is None:
        return False
    if resp.status_code in (402, 429):
        return True
    body = (resp.text or "").lower()
    return resp.status_code == 403 and ("usage hard limit" in body or "platform-feature-disabled" in body)


def save_api_down(path: str | Path, previous: dict, extra: Optional[dict] = None) -> str:
    """Keep the last good list and mark it "api_down_since" (the time of that last good update) and
    "api_resets" (the date the credit comes back). The pages show a notice while the marks are there;
    the next good run writes a fresh document without them."""
    doc = {**(previous or {}), **(extra or {})}
    doc.setdefault("items", [])
    doc["api_down_since"] = doc.get("api_down_since") or doc.get("updated") or iso(utcnow())
    doc["api_resets"] = apify_reset_date(parse_time(doc["api_down_since"]) or utcnow())
    if doc != previous:
        save_json(path, doc)
    return doc["api_down_since"]


def unique_ids(raw_items: list[dict]) -> None:
    seen: dict[str, int] = {}
    for it in raw_items:
        base = it["id"]
        n = seen.get(base, 0)
        seen[base] = n + 1
        if n:
            it["id"] = f"{base}-{n + 1}"


# --------------------------------------------------------------- topics left out of the lists

# Some topics are noise, so they are left out of the results altogether: they are not listed and
# nothing more is looked up for them. Two checks, both repeated in finalize() as a last line of defence:
#   * drop_junk()          me_irl titles and topics not written in English letters. The topic text alone
#                          decides, so every script runs it first, before any lookups.
#   * drop_bare_hashtags() hashtags with neither a description nor any news. It needs the news lookup
#                          (or the feed's own text) first, so it runs once a script has that.
_ME_IRL = re.compile(r"^[\W_]*me[\s_.\-]*irl(?![A-Za-z0-9])", re.I)


def is_junk_topic(topic: Any) -> bool:
    """True when a topic is left out of the results whatever else is known about it:
      * it starts with "me_irl" / "meirl" / "me irl" (Reddit's one-word meme titles)
      * it has a letter outside the Latin alphabet (Chinese, Japanese, Korean, Arabic, Cyrillic,
        Thai ...), or nothing English at all (no letter and no digit: emoji, symbols)
    Accented Latin letters (the e-acute in Mbappe) still count as English, and so do punctuation,
    digits and emoji that sit next to English words. Hashtags are judged by drop_bare_hashtags()."""
    t = str(topic or "").strip()
    if not t:
        return False
    if _ME_IRL.match(t):
        return True
    english = False
    for ch in unicodedata.normalize("NFKC", t):    # NFKC: fullwidth / fancy-font letters -> plain
        if ch.isalpha():
            if not unicodedata.name(ch, "").startswith("LATIN"):
                return True
            english = True
        elif ch in "0123456789":
            english = True
    return not english


def is_hashtag(topic: Any) -> bool:
    return str(topic or "").strip().startswith(("#", "\uff03"))


def log_dropped(names: list, why: str = "me_irl / not English") -> None:
    """One log line naming the topics that were left out (nothing when there are none)."""
    if names:
        shown = ", ".join(str(n)[:40] for n in names[:10])
        info(f"Left out {len(names)} topic(s) ({why}): {shown}" + (" ..." if len(names) > 10 else ""))


def drop_junk(items: list[dict]) -> list[dict]:
    """The items without the topics is_junk_topic() rejects; the dropped ones are logged."""
    log_dropped([it.get("topic") for it in items if is_junk_topic(it.get("topic"))])
    return [it for it in items if not is_junk_topic(it.get("topic"))]


def drop_bare_hashtags(items: list[dict], previous_doc: dict) -> list[dict]:
    """Hashtag topics ("#...") stay only when they have a description or news about them; a hashtag
    with neither is usually garbage and is left out (and logged). A hashtag Gemini has no information on
    is left out whatever news it has. Other topics are never touched.
      description  one of its own that says something (not a generic template line), or one the last
                   run saved
      news         the script found news / feed text for it (the private "_has_context" flag)"""
    prev = {x.get("id"): x for x in (previous_doc.get("items") or []) if isinstance(x, dict)}
    kept, bare, no_info = [], [], []
    for it in items:
        if is_hashtag(it.get("topic")):
            old = prev.get(it.get("id")) or {}
            if no_info_description(it):
                no_info.append(it.get("topic"))
                continue
            if not (has_real_description(it) or has_real_description(old) or it.get("_has_context")):
                bare.append(it.get("topic"))
                continue
        kept.append(it)
    log_dropped(bare, "hashtag with no description or news")
    log_dropped(no_info, "hashtag Gemini has no information on")
    return kept


# --------------------------------------------------------- ranking + history bookkeeping

MOVE_HOURS = 4          # rank movement is measured against the rank this many hours ago
HISTORY_KEEP_HOURS = 6  # how much per-topic rank history is stored in the JSON


def _rank_baseline(history: list, now: datetime):
    """Rank from about MOVE_HOURS ago: the newest history entry that is at least that old.
    A topic with no entry that old yet is compared with its oldest entry instead, so movement
    starts showing before it has been listed for a full 4 hours. Returns None if no history."""
    cutoff = now.timestamp() - MOVE_HOURS * 3600
    parsed = []
    for h in history or []:
        t = parse_time(h.get("t")) if isinstance(h, dict) else None
        r = h.get("r") if isinstance(h, dict) else None
        if t and isinstance(r, int):
            parsed.append((t, r))
    if not parsed:
        return None
    parsed.sort(key=lambda x: x[0])
    old = [x for x in parsed if x[0].timestamp() <= cutoff]
    return (old[-1] if old else parsed[0])[1]


def _next_history(history: list, now: datetime, rank: int) -> list:
    """Add this run's rank, drop entries older than HISTORY_KEEP_HOURS (but always keep the
    newest entry that is at least MOVE_HOURS old, because it is the comparison point)."""
    cutoff_keep = now.timestamp() - HISTORY_KEEP_HOURS * 3600
    cutoff_move = now.timestamp() - MOVE_HOURS * 3600
    parsed = []
    for h in history or []:
        t = parse_time(h.get("t")) if isinstance(h, dict) else None
        r = h.get("r") if isinstance(h, dict) else None
        if t and isinstance(r, int):
            parsed.append((t, r))
    parsed.sort(key=lambda x: x[0])
    old = [x for x in parsed if x[0].timestamp() <= cutoff_move]
    anchor = old[-1] if old else None
    kept = [x for x in parsed if x[0].timestamp() >= cutoff_keep or x is anchor]
    kept = [x for x in kept if (now - x[0]).total_seconds() > 300]   # re-runs within 5 min replace
    kept.append((now, rank))
    return [{"t": iso(t), "r": r} for t, r in kept]


def finalize(raw_items: list[dict], previous_doc: dict, *, rank_mode: str,
             now: datetime) -> list[dict]:
    """Turn raw feed items into the final JSON items.

    raw item keys: id, topic, description, description_source, url, feed_pos (0-based order in
    the feed), source_start (the feed's own date for the item, or None), volume / volume_value /
    volume_unit, last_seen (datetime, optional), extra (dict), and any private keys starting with
    "_" (used by later steps, stripped before saving).

    Two different dates are kept:
      started_trending / first_seen  the moment the topic was ADDED to the JSON (first run that
                                     saw it). Hours trending, the time filters and the "Newest"
                                     sort all use this one.
      published                      the feed's own date (Reddit post time, Google's start time).
                                     The page shows it as the "time ago" text.

    rank_mode:
      "feed"      the feed's own order (social media)
      "duration"  longest on the list first, i.e. most hours trending (Reddit)
      "volume"    biggest volume_value first, ties -> longer on the list (Google)

    rank_change = rank 4 hours ago - new rank (positive = moved up). The rank 4 hours ago comes from
    "rank_history" (one entry per run, kept for a few hours) stored on every item.
    For volume_unit "hours" the volume is the whole hours trending as of this run.
    """
    raw_items = drop_junk(raw_items)       # last line of defence: no junk topic is ever written
    raw_items = drop_bare_hashtags(raw_items, previous_doc)
    for it in raw_items:                   # every topic with no information looks the same: blank description
        if no_info_description(it):
            it["description"] = ""
            it["description_source"] = NO_INFO_SOURCE
    prev_items = {x.get("id"): x for x in (previous_doc.get("items") or []) if isinstance(x, dict)}
    had_previous = bool(prev_items)

    staged = []
    for it in raw_items:
        p = prev_items.get(it["id"])
        added = (parse_time(p.get("first_seen")) if p else None) or now
        staged.append((it, p, added))

    if rank_mode == "duration":
        staged.sort(key=lambda s: (s[2], s[0].get("feed_pos", 0)))
    elif rank_mode == "volume":
        staged.sort(key=lambda s: (-(s[0].get("volume_value") or 0), s[2], s[0].get("feed_pos", 0)))
    else:
        staged.sort(key=lambda s: s[0].get("feed_pos", 0))

    out = []
    for rank, (it, p, added) in enumerate(staged, start=1):
        history = (p.get("rank_history") if p else None) or []
        prev_rank = _rank_baseline(history, now) if p else None
        if p and prev_rank is None:
            prev_rank = p.get("rank") if isinstance(p.get("rank"), int) else None
        hours = int(max(0.0, (now - added).total_seconds()) // 3600)
        unit = it.get("volume_unit") or ""
        if unit == "hours":
            volume_value, volume = hours, fmt_hours_trend(hours)
        else:
            volume_value, volume = it.get("volume_value"), it.get("volume")
        published = it.get("source_start")
        final = {
            "id": it["id"],
            "rank": rank,
            "previous_rank": prev_rank,
            "rank_4h_ago": prev_rank,
            "rank_history": _next_history(history, now, rank),
            "rank_change": (prev_rank - rank) if isinstance(prev_rank, int) else None,
            "is_new": bool(had_previous and p is None),
            "topic": it["topic"],
            "description": it.get("description") or "",
            "description_source": it.get("description_source") or "",
            "url": it.get("url") or "",
            "image_url": "",
            "image_source": "",
            "image_verified": False,
            "started_trending": iso(added),
            "first_seen": iso(added),
            "published": iso(min(published, now)) if published else None,
            "last_seen": iso(it.get("last_seen") or now),
            "hours_trending": hours,
            "volume": volume,
            "volume_value": volume_value,
            "volume_unit": unit,
            "extra": it.get("extra") or {},
        }
        for k, v in it.items():          # keep private "_..." keys for the image step
            if k.startswith("_"):
                final[k] = v
        out.append(final)
    return out


def build_doc(source: str, label: str, items: list[dict], *, rank_basis: str,
              region: str, source_url: str, models: Optional[list[str]] = None) -> dict:
    for it in items:
        for k in [k for k in it if k.startswith("_")]:
            del it[k]
    doc = {
        "source": source,
        "label": label,
        "updated": iso(utcnow()),
        "region": region,
        "source_url": source_url,
        "rank_basis": rank_basis,
        "count": len(items),
        "items": items,
    }
    if models:
        doc["models"] = models
    return doc


# --------------------------------------------------------------- descriptions + Gemini

def reuse_previous(raw_items: list[dict], previous_doc: dict) -> int:
    """Fill empty descriptions from the last run. A generic template line is never re-used. A topic Gemini
    has no information on is never filled in either: one it just answered "no" for keeps no description,
    and one the last run marked no_info keeps that mark (still blank, no template line) until Gemini, asked
    again, has something to say."""
    prev = {x.get("id"): x for x in (previous_doc.get("items") or []) if isinstance(x, dict)}
    n = 0
    for it in raw_items:
        if it.get("description"):
            continue
        p = prev.get(it["id"])
        if not p or it.get("_no_info"):
            continue
        if no_info_description(p):
            it["description_source"] = NO_INFO_SOURCE
            continue
        if p.get("description") and p.get("description_source") != "template":
            it["description"] = p["description"]
            it["description_source"] = p.get("description_source") or "carried_over"
            n += 1
    return n


def apply_templates(raw_items: list[dict]) -> None:
    for it in raw_items:
        if not it.get("description") and it.get("_template") and not no_info_description(it):
            it["description"] = it["_template"]
            it["description_source"] = "template"


class ModelUnavailable(Exception):
    pass


_NO_QUERY = ("none", "n/a", "null", "no image", "-")


def _parse_topics(raw: str) -> Optional[dict[int, dict]]:
    """{id: {"description": ..., "image_query": ...}} from the model's JSON, or None."""
    try:
        data = json.loads(raw)
        rows = data["topics"] if isinstance(data, dict) else data
        out = {}
        for row in rows:
            entry = {}
            d = str(row.get("description") or "").strip()
            q = str(row.get("image_query") or "").strip()
            if d:
                entry["description"] = d
            if str(row.get("has_info")).strip().lower() in ("no", "n", "false", "0"):
                entry["no_info"] = True        # Gemini says the material tells nothing about the topic
            if q and q.lower() not in _NO_QUERY:
                entry["image_query"] = q
            elif isinstance(row.get("image_query"), str):
                entry["no_image"] = True       # asked for a query, answered "" / "none": nothing to photograph
            if entry:
                out[int(row["id"])] = entry
        return out or None
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def _call_model(model: str, prompt: str, api_key: str) -> Optional[dict[int, dict]]:
    """One model. Returns {id: {...}}, or None if the reply was unusable.
    Raises ModelUnavailable on any 4xx so the caller can fall through to the next model."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    for attempt in range(3):
        try:
            r = requests.post(url, headers=headers, json=body, timeout=120)
        except requests.RequestException as e:
            warn(f"  {model}: request error ({e})")
            time.sleep(2 ** attempt * 3)
            continue
        if 400 <= r.status_code < 500:
            raise ModelUnavailable(f"{r.status_code} {r.reason}: {r.text[:150]}")
        if r.status_code >= 500:
            warn(f"  {model}: HTTP {r.status_code} SERVER ERROR")
            warn(f"  {model}: RESPONSE: {r.text[:4000]}")
            time.sleep(2 ** attempt * 3)
            continue

        try:
            response = r.json()
            raw = response["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, ValueError, TypeError) as e:
            warn(f"  {model}: RESPONSE ERROR: {e}")
            warn(f"  {model}: HTTP STATUS: {r.status_code}")
            warn(f"  {model}: FULL RESPONSE: {json.dumps(response if 'response' in locals() else r.text, indent=2)[:4000]}")
            return None

        out = _parse_topics(raw)
        if out is None:
            warn(f"  {model}: JSON PARSE FAILED")
            warn(f"  {model}: RAW GEMINI TEXT: {raw[:4000]}")
        return out

    return None


def _gemini_batch(prompt: str) -> tuple[dict[int, dict], Optional[str]]:
    """The one Gemini request of a run (with the model fallback chain on 4xx / unusable replies,
    which only happens when a model fails). Returns ({id: {...}}, model_used)."""
    api_key = os.environ.get("GEMINI_KEY")
    if not api_key:
        warn("GEMINI_KEY not set - skipping Gemini.")
        return {}, None
    for model in GEMINI_MODELS:
        try:
            result = _call_model(model, prompt, api_key)
        except ModelUnavailable as e:
            warn(f"  {model} unavailable, trying next: {e}")
            continue
        if result:
            return result, model
        warn(f"  {model} gave no usable answer, trying next.")
    return {}, None


_QUERY_STOP = {
    "the", "this", "that", "these", "those", "here", "there", "after", "before", "with", "from",
    "what", "when", "where", "why", "how", "who", "will", "would", "could", "should", "also",
    "reportedly", "unconfirmed", "trending", "popular", "latest", "today", "week", "says",
    "said", "amid", "over", "about", "into", "than", "their", "they", "your", "have", "been",
}


def heuristic_query(topic: str, description: str = "") -> str:
    """Fallback image query when Gemini isn't available: the topic plus up to two distinctive
    capitalised words from its description (usually a name)."""
    t = re.sub(r"\s+", " ", (topic or "").lstrip("#")).strip()
    known = {w.lower() for w in re.findall(r"[A-Za-z0-9']+", t)}
    extras: list[str] = []
    for w in re.findall(r"\b[A-Z][A-Za-z'\u2019-]{3,}\b", description or ""):
        wl = w.lower()
        if wl in known or wl in _QUERY_STOP or wl in (e.lower() for e in extras):
            continue
        extras.append(w)
        if len(extras) == 2:
            break
    return " ".join([t] + extras)[:120].strip()


NO_INFO_SOURCE = "no_info"      # description_source of a topic Gemini has no information on (description left blank)

# The filler Gemini writes when the material doesn't tell it anything ("The material does not make the
# description clear."). New answers are flagged by Gemini itself (has_info = no); this catches the same
# filler in descriptions saved before that flag existed, or when Gemini forgets to send it.
_NO_INFO_TEXT = re.compile(r"(?i)\bmaterial\b[^.]{0,60}\b(?:does not|doesn't|do not|don't)\s+"
                           r"(?:make|say|tell|show|explain|give|provide|contain|include|mention)\b"
                           r"|\bnot clear from (?:the|this) (?:provided )?material\b")


def no_info_description(it: dict) -> bool:
    """True when Gemini has no information on the topic: flagged this run, marked no_info by an earlier
    run, or carrying the usual 'the material doesn't make it clear' filler text."""
    return (bool(it.get("_no_info")) or it.get("description_source") == NO_INFO_SOURCE
            or bool(_NO_INFO_TEXT.search(it.get("description") or "")))


def has_real_description(it: dict) -> bool:
    """A description of its own that says something: not a generic template line, and not a note that
    there is no information on the topic."""
    return (bool(it.get("description")) and it.get("description_source") != "template"
            and not no_info_description(it))


def items_needing_images(raw_items: list[dict], previous_doc: dict, limit: int) -> list[dict]:
    """Items that still need a picture: none saved yet, or the saved DuckDuckGo/Bing preview is
    broken (download fails, not an image, or Bing's grey 80x80 "no image" placeholder).
    Saved pictures that were never verified are downloaded and checked first (see ThumbChecker).
    Only topics that have a description - or are about to get one from Gemini (they have news /
    context) or keep the one saved last run - are looked up: a search for a topic with nothing
    written about it only finds random pictures."""
    prev = {x.get("id"): x for x in (previous_doc.get("items") or []) if isinstance(x, dict)}
    unverified = [
        old["image_url"] for it in raw_items
        for old in [prev.get(it["id"])]
        if old and old.get("image_url") and old.get("image_source") == DDG_SOURCE
        and not old.get("image_verified")
    ]
    if unverified:
        CHECKER.audit(unverified)
    out = []
    for it in raw_items:
        old = prev.get(it["id"])
        if not (has_real_description(it) or it.get("_has_context") or has_real_description(old or {})):
            continue
        if old and old.get("image_url") and old.get("image_source") == DDG_SOURCE:
            if old.get("image_verified") or CHECKER.status(old["image_url"]) is not False:
                continue
            info(f"  bad saved image for {it['topic']!r} - will look it up again")
        out.append(it)
        if len(out) >= limit:
            break
    return out


def _enrich_prompt(entries: list[dict], task: str) -> str:
    blocks = []
    for e in entries:
        needed = [name for name, flag in (("description", e["need_desc"]), ("has_info", e["need_desc"]),
                                          ("image_query", e["need_query"])) if flag]
        lines = [f"=== TOPIC id={e['id']}: {e['topic']} ===", "Needed: " + ", ".join(needed)]
        if e["description"]:
            lines.append(f"Existing description (context only): {e['description']}")
        if e["material"]:
            lines.append("Material:\n" + e["material"])
        blocks.append("\n".join(lines))
    return (
        "You write short text for a trending-topics page.\n\n"
        f"There are {len(entries)} topics below. Each says what is Needed:\n"
        f"- description: {task} Write ONE or TWO short sentences (max 40 words).\n"
        "- has_info: \"yes\" or \"no\", always answered together with description. \"no\" means the material "
        "does not actually tell what the topic is or why it is trending; then leave description empty. "
        "\"yes\" means it does.\n"
        "- image_query: ONE short query (2 to 7 words) that will find a photo of the topic's main "
        "subject on an image search engine. The topic is the subject of the picture; use the "
        "description/material only to pick the right meaning (which person, team, event, product or "
        "place). Prefer proper names. For a match-up like \"A vs B\" include both sides. Do not add "
        "words like photo, image, picture, news or today. No hashtags or quotes. If there is no "
        "specific person, team, event, product or place to photograph (the topic is a vague word "
        "or phrase), return an empty string for image_query instead of guessing.\n\n"
        "Rules:\n"
        "- Use only the material shown under that topic. Do not invent facts or add background.\n"
        "- Do not mix up topics: each answer must come from its own topic's material.\n"
        "- If something is unconfirmed, say \"reportedly\" or \"unconfirmed\".\n"
        "- Ignore spam, ads, insults and unrelated arguments. Never repeat slurs or personal attacks.\n"
        "- If the material doesn't make a description clear, answer has_info \"no\" and leave description empty.\n"
        "- Plain language. No hashtags, emojis or usernames. Never name the social network a post "
        "came from; just say \"social media\".\n\n"
        "Return JSON only, one entry per topic id, including a field ONLY when it is Needed:\n"
        "{\"topics\": [{\"id\": 1, \"description\": \"...\", \"has_info\": \"yes\", \"image_query\": \"...\"}]}\n\n"
        + "\n\n".join(blocks)
    )


def gemini_enrich(desc_targets: list[dict], image_targets: list[dict], task: str) -> Optional[str]:
    """The ONE Gemini call of a run.

    desc_targets   items that need a description (they need a "_material" string)
    image_targets  items that need a picture -> gets "_image_query" (topic + description in, best
                   search words out). A keyword fallback is set first, in case Gemini can't help.
    Items can be in both lists. Returns the model used, or None if no call was made / it failed.
    """
    for t in image_targets:
        t["_image_query"] = heuristic_query(t["topic"], t.get("description", ""))
    desc_ids = {id(t) for t in desc_targets}
    img_ids = set() if os.environ.get("IMAGE_QUERY_GEMINI", "1") == "0" else {id(t) for t in image_targets}

    union, seen = [], set()
    for t in list(desc_targets) + list(image_targets):
        if id(t) in seen or (id(t) not in desc_ids and id(t) not in img_ids):
            continue
        seen.add(id(t))
        union.append(t)
    if not union:
        return None

    entries = [{
        "id": i, "topic": t["topic"], "material": t.get("_material", ""),
        "description": t.get("description", ""),
        "need_desc": id(t) in desc_ids, "need_query": id(t) in img_ids,
    } for i, t in enumerate(union, start=1)]
    info(f"Asking Gemini once: {len(desc_ids)} description(s) + {len(img_ids)} image query(ies) "
         f"for {len(entries)} topic(s)...")
    result, model = _gemini_batch(_enrich_prompt(entries, task))
    n_no_info = 0
    for i, t in enumerate(union, start=1):
        r = result.get(i) or {}
        if id(t) in desc_ids and r.get("no_info"):
            t["description"] = ""              # whatever generic note Gemini wrote is thrown away
            t["description_source"] = NO_INFO_SOURCE
            t["_no_info"] = True               # no picture, no template line, asked again next run
            t["_no_image"] = True
            n_no_info += 1
            continue
        if id(t) in desc_ids and r.get("description"):
            t["description"] = shorten(r["description"], 300)
            t["description_source"] = "gemini"
        if id(t) in img_ids and r.get("image_query"):
            q = re.sub(r"\s+", " ", r["image_query"]).replace('"', "").strip()
            if q:
                t["_image_query"] = q[:120]
        elif id(t) in img_ids and r.get("no_image"):
            t["_no_image"] = True            # nothing specific to photograph: no picture, not a random one
    if result:
        info(f"Got {len(result)} answer(s) from {model}"
             + (f"; {n_no_info} marked 'no info' (blank description, no picture, asked again next run)" if n_no_info else ""))
    return model


# ----------------------------------------------------------------- DuckDuckGo images

# image_source tag for pictures saved from DuckDuckGo's own preview (thumbnail) of a result.
# Items saved earlier with the old "duckduckgo" tag hotlinked the full picture on another site,
# so they don't match this tag and get looked up again (their old picture stays until then).
DDG_SOURCE = "duckduckgo_thumb"
# Safe search for every image pull: DuckDuckGo's strictest level ("on"). Bing, used only as a fallback, is
# forced into strict mode separately (StrictBingImages adds &adlt=strict). IMAGE_BACKEND is only used when
# the engine classes above can't be imported and the library's own search has to do the job.
SAFESEARCH = "on"
IMAGE_BACKEND = "duckduckgo"

_TITLE_STOP = {"the", "a", "an", "of", "and", "vs", "v", "in", "on", "at", "to", "for", "with",
               "is", "are", "by", "from", "new", "news", "photo", "image", "pictures", "picture",
               "official", "live"}
_JUNK_WORDS = ("logo", "icon", "clipart", "clip art", "vector", "wallpaper", "template", "mockup")
_WATERMARK_HOSTS = ("alamy.", "shutterstock.", "gettyimages.", "dreamstime.", "istockphoto.",
                    "depositphotos.", "123rf.", "pinterest.")


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(t) > 1 and t not in _TITLE_STOP}


# ----------------------------------------------- keeping adult results out of the pictures

# Extra safety on top of the engines' own safe search. A search result has no "adult" field, so words in
# its URLs, title and site name are the only give-away. Bing also serves thumbnails of content it suspects
# is explicit from hosts like ts2.explicit.bing.net (Microsoft documents this for content filters), so the
# word "explicit" in a host name flags it by itself.
_ADULT_PARTS = ("porn", "hentai", "onlyfans", "xvideos", "xnxx", "xhamster", "redtube", "youporn",
                "brazzers", "chaturbate", "rule34", "fapello", "nsfw", "erotic", "camgirl", "bdsm")
_ADULT_WORDS = frozenset({"xxx", "nude", "nudes", "naked", "sex", "sexy", "sexual", "explicit", "adult",
                          "fetish", "lingerie", "topless", "boobs", "nipple", "nipples", "milf",
                          "stripper", "strippers", "playboy"})
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def adult_match(*texts: Any) -> Optional[str]:
    """The adult word found in any of the texts (a URL, a title, a topic ...), or None. Parts such as
    "porn" match inside a longer word (pornhub, freeporn); the others only as whole words, so XXXTentacion
    or Essex don't match. Over-cautious on purpose: the cost of a false alarm is one skipped picture."""
    for t in texts:
        low = str(t or "").lower()
        if not low:
            continue
        for part in _ADULT_PARTS:
            if part in low:
                return part
        hit = _ADULT_WORDS.intersection(_NON_ALNUM.split(low))
        if hit:
            return sorted(hit)[0]
    return None


def looks_adult(*texts: Any) -> bool:
    return adult_match(*texts) is not None


def unsafe_match(r: dict) -> Optional[str]:
    """Why a search result looks adult ("word in field"), or None when it doesn't."""
    for field in ("title", "source", "image", "thumbnail", "url"):
        word = adult_match(r.get(field))
        if word:
            return f"{word} in {field}"
    return None


def unsafe_result(r: dict) -> bool:
    """A search result that looks adult (see adult_match)."""
    return unsafe_match(r) is not None


def _as_dict(r: Any) -> dict:
    """An engine result (a dataclass) as a plain dict; width / height as numbers when they are digits."""
    d = asdict(r) if is_dataclass(r) else dict(r)
    for k in ("width", "height"):
        v = d.get(k)
        if isinstance(v, str) and v.strip().isdigit():
            d[k] = int(v)
    return d


def rank_images(results: list[dict], topic: str, query: str) -> list[str]:
    """DuckDuckGo's candidates, best first, as their search-engine previews.

    The search engine only matches keywords, so we check each candidate's own title/source against
    the topic (weighted most) and the query, prefer decent-sized, normal-shaped pictures, and avoid
    logos / clip art / stock-photo watermarks. Returns the candidate's DuckDuckGo thumbnail (hosted
    by the search engine, not the original site), or None if nothing shares a word with the topic.
    """
    topic_t = _tokens(topic)
    extra_t = _tokens(query) - topic_t
    scored: list[tuple[float, str]] = []
    for idx, r in enumerate(results):
        url = r.get("image") or ""            # original picture: only used to judge the candidate
        thumb = r.get("thumbnail") or ""      # DuckDuckGo's own preview: this is what we keep
        if not thumb.startswith("http"):
            continue
        title = f"{r.get('title') or ''} {r.get('source') or ''}"
        title_t = _tokens(title)
        topic_cov = len(topic_t & title_t) / max(1, len(topic_t))
        extra_cov = len(extra_t & title_t) / max(1, len(extra_t)) if extra_t else 0.0
        score = 4.0 * topic_cov + 2.0 * extra_cov
        w, h = r.get("width"), r.get("height")
        if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
            if min(w, h) < 200:
                score -= 3.0
            elif w >= 500:
                score += 0.5
            score += 0.5 if 0.6 <= w / h <= 2.4 else -1.0
        low = f"{title} {url}".lower()
        if any(j in low for j in _JUNK_WORDS) and not any(j in topic.lower() for j in _JUNK_WORDS):
            score -= 1.5
        if url.lower().split("?")[0].endswith(".svg"):
            score -= 3.0
        if any(hst in url.lower() for hst in _WATERMARK_HOSTS):
            score -= 0.5
        score -= idx * 0.05            # DuckDuckGo's own order breaks ties
        if topic_cov > 0 or extra_cov > 0:       # must share a word with the topic / query
            scored.append((score, thumb))
    scored.sort(key=lambda x: -x[0])
    seen: set[str] = set()
    return [t for _, t in scored if not (t in seen or seen.add(t))]


def pick_best_image(results: list[dict], topic: str, query: str) -> Optional[str]:
    ranked = rank_images(results, topic, query)
    return ranked[0] if ranked else None


def _retryable(msg: str) -> bool:
    m = msg.lower()
    return any(k in m for k in (
        "malformed headers", "error sending request", "no response", "connection", "connecterror",
        "readerror", "remoteprotocolerror", "temporarily unavailable", "timeout",
        "502", "503", "504",
    ))


# ------------------------------------------------------------ verifying the picture itself

def _image_size(data: bytes) -> Optional[tuple[int, int]]:
    """(width, height) from the first bytes of a PNG / GIF / JPEG / WebP, or None."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:4] == b"GIF8" and len(data) >= 10:
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
        if data[:2] == b"\xff\xd8":                       # JPEG: walk the segments to a SOFn
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg = int.from_bytes(data[i + 2:i + 4], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
                i += 2 + seg
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8X" and len(data) >= 30:
                return (int.from_bytes(data[24:27], "little") + 1,
                        int.from_bytes(data[27:30], "little") + 1)
            if kind == b"VP8L" and len(data) >= 25:
                b = int.from_bytes(data[21:25], "little")
                return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
            if kind == b"VP8 " and len(data) >= 30:
                return (int.from_bytes(data[26:28], "little") & 0x3FFF,
                        int.from_bytes(data[28:30], "little") & 0x3FFF)
    except (IndexError, ValueError):
        pass
    return None


class ThumbChecker:
    """Downloads a picture URL and decides whether it is a real picture.

    Bing's preview server (what DuckDuckGo hands back) sometimes answers 200 with its grey
    80x80 "no image" icon, so a URL that merely loads is not good enough. A picture is BAD when the
    download fails (HTTP error, not an image) or when it is tiny: both sides under IMAGE_MIN_SIDE
    (default 100 px, which catches the 80x80 placeholder) or fewer than 1.2 KB.
    Temporary trouble (timeouts, 5xx, connection errors) is retried and, if it keeps failing, the
    answer is "unknown" (None) - nothing is thrown away on a flaky connection.
    """

    def __init__(self) -> None:
        self.enabled = os.environ.get("IMAGE_VERIFY", "1") != "0"
        self.min_side = int(os.environ.get("IMAGE_MIN_SIDE", "100"))
        self.max_audit = int(os.environ.get("IMAGE_MAX_VERIFY", "250"))   # old pictures per run
        self.retries = int(os.environ.get("IMAGE_VERIFY_RETRIES", "3"))
        self.cache: dict[str, bool] = {}
        self.audited = 0
        self._session = None

    def _sess(self):
        if self._session is None:
            self._session = requests.Session()
            self._session.headers.update({"User-Agent": UA, "Accept": "image/*,*/*;q=0.8"})
        return self._session

    def status(self, url: str) -> Optional[bool]:
        """True / False if this URL has been checked this run, None if not (or inconclusive)."""
        if not self.enabled:
            return True
        return self.cache.get(url)

    def check(self, url: str) -> tuple[Optional[bool], str]:
        """(True, '') good; (False, why) bad; (None, why) couldn't tell."""
        if not self.enabled:
            return True, ""
        if url in self.cache:
            return self.cache[url], "" if self.cache[url] else "cached bad"
        why = "unreachable"
        for attempt in range(self.retries):
            try:
                with self._sess().get(url, timeout=15, stream=True) as r:
                    code = r.status_code
                    if code >= 500 or code == 429:
                        why = f"http {code}"
                    elif code >= 400:
                        self.cache[url] = False
                        return False, f"http {code}"
                    else:
                        ctype = (r.headers.get("content-type") or "").lower()
                        data = b""
                        for chunk in r.iter_content(16384):
                            data += chunk
                            if len(data) >= 262144:
                                break
                        if not ctype.startswith("image/"):
                            self.cache[url] = False
                            return False, f"not an image ({ctype or 'no type'})"
                        size = _image_size(data)
                        if size and max(size) < self.min_side:
                            self.cache[url] = False
                            return False, f"placeholder-size {size[0]}x{size[1]}"
                        if len(data) < 1200:
                            self.cache[url] = False
                            return False, f"tiny file ({len(data)} bytes)"
                        self.cache[url] = True
                        return True, ""
            except requests.RequestException as e:
                why = f"error ({type(e).__name__})"
            if attempt + 1 < self.retries:
                time.sleep(1.5 * 2 ** attempt + random.uniform(0, 1))
        return None, why

    def audit(self, urls: list[str]) -> None:
        """Check saved pictures (not yet verified) in parallel, within the per-run budget."""
        if not self.enabled:
            return
        todo = [u for u in dict.fromkeys(urls) if u not in self.cache][:max(0, self.max_audit - self.audited)]
        if not todo:
            return
        from concurrent.futures import ThreadPoolExecutor
        info(f"Checking {len(todo)} saved image(s) for broken / placeholder pictures...")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self.check, todo))
        self.audited += len(todo)
        bad = [(u, w) for u, (ok, w) in zip(todo, results) if ok is False]
        for u, w in bad[:10]:
            info(f"  bad image: {w}  {u[:90]}")
        info(f"  {len(todo) - len(bad)} fine/unknown, {len(bad)} bad")


CHECKER = ThumbChecker()


class ImageFinder:
    """Looks up one image per new topic on DuckDuckGo Images (strict safe search). If DuckDuckGo fails,
    Bing is asked instead, forced into strict mode (turn that off with IMAGE_BING_FALLBACK=off). Every
    candidate from either engine is also screened for adult words (see looks_adult).

    Rate-limit friendliness (same ideas as AddImageUrl.py): a single DDGS session, a random
    delay between requests, exponential backoff with jitter, a per-run cache, a cap on lookups
    per run, and a bail-out after a few failures in a row (the next run simply tries again).
    """

    def __init__(self) -> None:
        self.enabled = os.environ.get("SKIP_IMAGES", "") != "1"
        self.max_lookups = int(os.environ.get("IMAGE_MAX_LOOKUPS", "20"))
        self.min_delay = float(os.environ.get("IMAGE_MIN_DELAY", "2.0"))
        self.max_delay = float(os.environ.get("IMAGE_MAX_DELAY", "5.0"))
        self.max_retries = int(os.environ.get("IMAGE_MAX_RETRIES", "3"))
        self.abort_after = int(os.environ.get("IMAGE_ABORT_AFTER", "3"))
        self.proxy = os.environ.get("DDG_PROXY") or None
        self.region = os.environ.get("IMAGE_REGION", "us-en")
        # Safe search is always ON (strictest); there is deliberately no setting to loosen it.
        self.safesearch = SAFESEARCH
        self.bing_fallback = os.environ.get("IMAGE_BING_FALLBACK", "on").strip().lower() not in ("off", "0", "false", "no")
        self.timeout = 20
        self.candidates = int(os.environ.get("IMAGE_CANDIDATES", "12"))
        self.verify_candidates = int(os.environ.get("IMAGE_VERIFY_CANDIDATES", "6"))
        self.lookups = 0
        self.failures_in_a_row = 0
        self.blocked = False
        self.cache: dict[str, Optional[str]] = {}
        self._client_obj = None
        self._duck_obj = None
        self._bing_obj = None
        if self.enabled and DDGS is None:
            warn("ddgs isn't installed (pip install ddgs) - skipping image lookups.")
            self.enabled = False
        elif self.enabled and SafeDuckImages is None:
            warn("The ddgs engine classes weren't found (library changed?) - using the library's own "
                 "DuckDuckGo search, with no Bing fallback.")

    def _client(self):
        if self._client_obj is None:
            self._client_obj = DDGS(proxy=self.proxy, timeout=self.timeout)
        return self._client_obj

    def _reset_clients(self) -> None:
        """Drop every HTTP client so the next request starts from a fresh one."""
        self._client_obj = self._duck_obj = self._bing_obj = None

    def _request(self, which: str, query: str) -> list[dict]:
        """One request to one engine: the candidates as plain dicts (possibly none), or an exception."""
        kw = dict(region=self.region, safesearch=self.safesearch, max_results=self.candidates)
        eng = None
        if which == "bing":
            if self._bing_obj is None:
                self._bing_obj = StrictBingImages(proxy=self.proxy, timeout=self.timeout)
            eng = self._bing_obj
            raw = eng.search(query, **kw)
        elif SafeDuckImages is not None:
            if self._duck_obj is None:
                self._duck_obj = SafeDuckImages(proxy=self.proxy, timeout=self.timeout)
            eng = self._duck_obj
            raw = eng.search(query, **kw)
        else:   # engine classes unavailable (older package / changed layout): the library's own search
            extra = {"backend": IMAGE_BACKEND} if _DDGS_BACKENDS else {}
            raw = list(self._client().images(query, **kw, **extra))
        if raw is None:                      # the engine got an HTTP error or a block page
            status = getattr(eng, "last_status", None)
            raise DDGSException(f"no response (HTTP {status})" if status else "no response (HTTP error or block page)")
        return [_as_dict(r) for r in raw][:self.candidates]

    def _search_engine(self, which: str, query: str) -> tuple[list[dict], str]:
        """Candidates for a query from one engine, with retries. Results that look adult are dropped."""
        label = "Bing" if which == "bing" else "DuckDuckGo"
        backoff = 4.0
        reason = "retry_exhausted"
        for attempt in range(1, self.max_retries + 1):
            try:
                results = self._request(which, query)
                why_not = [unsafe_match(r) for r in results]
                safe = [r for r, why in zip(results, why_not) if not why]
                if len(safe) != len(results):
                    hits = sorted({w for w in why_not if w})
                    info(f"  {label}: left out {len(results) - len(safe)} result(s) that look adult "
                         f"(matched: {', '.join(hits)})")
                return safe, ("ok" if safe else "no_results")
            except RatelimitException:
                reason = "ratelimit"
            except TimeoutException:
                reason = "timeout"
            except Exception as e:  # DDGSException and anything the HTTP layer raises
                reason = f"error: {e}"
                if not _retryable(str(e)) or "malformed headers" in str(e).lower():
                    return [], reason        # not worth retrying (a header problem never fixes itself)
                self._reset_clients()        # a connection error: the next attempt starts from a fresh client
            if attempt < self.max_retries:
                wait = min(backoff + random.uniform(0, backoff * 0.5), 60.0)
                warn(f"  {label} image search {reason} on {query!r} (attempt {attempt}/{self.max_retries}) "
                     f"- retrying in {wait:.0f}s")
                time.sleep(wait)
                backoff = min(backoff * 2, 60.0)
        return [], reason

    def _search(self, query: str) -> tuple[list[dict], str]:
        results, reason = self._search_engine("duckduckgo", query)
        if results or reason == "no_results" or not self.bing_fallback or StrictBingImages is None:
            return results, reason
        # DuckDuckGo itself failed (an empty answer is normal and is not retried elsewhere).
        warn(f"  DuckDuckGo failed ({reason}) - asking Bing in strict safe-search mode instead")
        results, why = self._search_engine("bing", query)
        if results:
            return results, "ok"
        return [], ("no_results" if why == "no_results" else reason)

    def find(self, query: str, topic: Optional[str] = None) -> Optional[str]:
        """A verified picture for the topic, or None. Tries the best-ranked candidates in turn
        (each is downloaded and checked), then a plainer search with just the topic."""
        q = re.sub(r"\s+", " ", query or "").replace('"', "").strip()[:200]
        if not q or not self.enabled or self.blocked:
            return None
        if looks_adult(q, topic):
            info(f"  image: {q!r} -> skipped (the topic looks adult)")
            return None
        key = f"{q.lower()}|{(topic or '').lower()}"
        if key in self.cache:
            return self.cache[key]
        if self.lookups >= self.max_lookups:
            return None
        self.lookups += 1
        queries = [q]
        plain = re.sub(r"\s+", " ", (topic or "").lstrip("#").replace('"', "")).strip()[:200]
        if plain and plain.lower() != q.lower():
            queries.append(plain)

        url, reason, searched = None, "no_results", False
        for n, qq in enumerate(queries):
            if n:
                time.sleep(random.uniform(self.min_delay, self.max_delay))
            results, why = self._search(qq)
            searched = True
            if not results:
                if why != "no_results":
                    reason = why
                continue
            ranked = rank_images(results, topic or qq, qq)
            if not ranked:
                reason = "no_match"
                continue
            bad = 0
            for thumb in ranked[:self.verify_candidates]:
                ok, ck = CHECKER.check(thumb)
                if ok:
                    url = thumb
                    break
                bad += 1
                warn(f"    skipped candidate: {ck}")
            if url:
                reason = "ok"
                break
            reason = f"all_{bad}_candidates_bad"

        if url or reason in ("no_results", "no_match") or reason.startswith("all_"):
            self.failures_in_a_row = 0
            self.cache[key] = url
        elif searched:
            self.failures_in_a_row += 1
            if self.failures_in_a_row >= self.abort_after:
                self.blocked = True
                warn("Image search keeps failing (DuckDuckGo" + (" and Bing" if self.bing_fallback else "") + ") - "
                     "skipping the remaining image lookups this run. They'll be retried on the next run.")
        info(f"  image: {q!r} -> {url or reason}")
        time.sleep(random.uniform(self.min_delay, self.max_delay))
        return url


def apply_images(items: list[dict], previous_doc: dict, finder: ImageFinder) -> None:
    """image_url for each item: keep last run's DuckDuckGo image if it is still a real picture,
    else look one up (verified), else use an image the feed itself provided ("_image_hint"),
    else leave it empty so the next run tries again. Broken / placeholder pictures are never kept."""
    prev = {x.get("id"): x for x in (previous_doc.get("items") or []) if isinstance(x, dict)}
    for it in items:
        old = prev.get(it["id"])
        old_url = (old or {}).get("image_url") or ""
        no_info = no_info_description(it)
        if no_info and old_url and old.get("image_source") == DDG_SOURCE:
            info(f"  image: {it['topic']!r} -> dropped the saved picture (no information on the topic)")
        if old_url and old.get("image_source") == DDG_SOURCE and not no_info:
            st = True if old.get("image_verified") else CHECKER.status(old_url)
            if st is not False:      # good, or not checked this run (budget / flaky network)
                it["image_url"], it["image_source"] = old_url, DDG_SOURCE
                it["image_verified"] = st is True
                continue
        url = None
        if no_info:
            pass                           # Gemini has no information on it: a search would only find random pictures
        elif it.get("_no_image"):
            info(f"  image: {it['topic']!r} -> skipped (nothing specific to photograph)")
        elif has_real_description(it):     # no description, no search: it would only find random pictures
            query = it.get("_image_query") or heuristic_query(it["topic"], it.get("description", ""))
            url = finder.find(query, topic=it["topic"])
        if url:
            it["image_url"], it["image_source"], it["image_verified"] = url, DDG_SOURCE, True
            continue
        hint = it.get("_image_hint")
        if hint:
            ok, _ = CHECKER.check(hint)
            if ok is not False:
                it["image_url"], it["image_source"], it["image_verified"] = hint, "feed", ok is True
                continue
        if old_url and old.get("image_source") != DDG_SOURCE and CHECKER.status(old_url) is not False:
            it["image_url"], it["image_source"] = old_url, old.get("image_source") or "feed"
    info(f"Images: {sum(1 for i in items if i['image_url'])}/{len(items)} topics have one "
         f"({finder.lookups} image lookup(s) this run).")
