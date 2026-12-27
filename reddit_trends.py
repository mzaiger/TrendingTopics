#!/usr/bin/env python3
"""
Reddit popular posts (public RSS feed, Apify fallback) -> reddit_trends.json

  * Source: the public r/popular RSS feed, every run (free). Reddit ends RSS support on 13 Nov 2026.
    When the feed fails or comes back empty, the same top 25 come from an Apify Reddit actor instead:
      2nd tier  thirdwatch/reddit-scraper, at most once every 8 hours (REDDIT_APIFY_EVERY_HOURS),
                17 posts (REDDIT_APIFY_POSTS) because every post is billed;
      3rd tier  harshmaur/reddit-scraper-pro ("No RSS"), at most once every 8 hours
                (REDDIT_APIFY3_EVERY_HOURS), tried only when the 2nd tier has just failed.
    In between, the JSON is left as it is. When each tier last ran is kept in the JSON.
    If Apify turns a run down over a limit (free credit used up, or rate limit), the run does not
    fail: the last posts stay and "api_down_since" is added, which the pages show as a notice.
  * Topic = the post title. Description = the post's own text when it has any. Titles that start
    with "me_irl" / "meirl", and titles not written in English letters, are left out.
  * Adult posts are kept out of the Apify results: the 3rd-tier actor runs with its own NSFW switch
    off (includeNSFW: false); the 2nd-tier actor has no such switch, so its only adult-related option
    (includeAdultSearchSupplement) is pinned off, and every row either actor marks as NSFW is dropped.
  * Posts with no text (images, links) are described by Gemini. That is the ONLY Gemini call of
    the run: it also writes image search words for new posts, and it is skipped entirely when
    nothing needs either.
  * Reddit's feed isn't a trend rank, so rank = hours trending (longest = #1). Hours trending
    count from the date the post was ADDED to the JSON ("started_trending"), not from when the
    post was created; the post's creation time is kept as "published" for the "time ago" text.
  * Clicking a topic opens the post on Reddit.
  * One image per new topic from DuckDuckGo (the post's own thumbnail is the fallback).

Env vars:
  APIFY_TOKEN        needed only for the Apify fallback (same secret as social media)
  REDDIT_APIFY_ACTOR optional, fallback actor id (default thirdwatch~reddit-scraper, $2.50 per 1,000 posts on the Free plan)
  REDDIT_APIFY_EVERY_HOURS  optional, minimum hours between Apify runs (default 8)
  REDDIT_APIFY_POSTS optional, posts to ask the 2nd tier for (default 17)
  REDDIT_APIFY_MAX_CHARGE_USD  optional, spending cap per 2nd-tier run (default 0.05)
  REDDIT_APIFY3_ACTOR / REDDIT_APIFY3_EVERY_HOURS / REDDIT_APIFY3_MAX_CHARGE_USD  optional, 3rd tier
  (defaults harshmaur~reddit-scraper-pro / 8 / 0.08)
  REDDIT_MIN_POSTS   optional, fewer Apify posts than this count as a failed run (default 10)
  REDDIT_FEED        optional, RSS feed URL (default https://www.reddit.com/r/popular/.rss)
  REDDIT_TOP_N       optional, posts to keep (default 25)
  REDDIT_USER_AGENT  optional, Reddit asks for a descriptive user agent
  GEMINI_KEY         optional (only used for posts with no text)
  OUT_FILE           optional, default reddit_trends.json
"""
from __future__ import annotations

import html
import os
import re
import sys
from datetime import datetime, timezone
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

import trend_common as tc

FEEDS = [os.environ.get("REDDIT_FEED", "https://www.reddit.com/r/popular/.rss")]
if "old.reddit.com" not in FEEDS[0]:
    FEEDS.append(FEEDS[0].replace("://www.reddit.com", "://old.reddit.com"))
TOP_N = int(os.environ.get("REDDIT_TOP_N", "25"))
USER_AGENT = os.environ.get(
    "REDDIT_USER_AGENT",
    "TrendingTopicsDashboard/1.0 (personal GitHub Pages project; mzaiger/TrendingTopics)")
OUT_FILE = os.environ.get("OUT_FILE", "reddit_trends.json")
APIFY_TOKEN = os.environ.get("APIFY_TOKEN")
# Fallback tiers, tried in order when the RSS feed fails. Each tier has its own minimum gap between runs
# (so the credit lasts) and a hard spending cap per run.
#   2nd: thirdwatch, $2.50 per 1,000 posts on Apify's Free plan, at most every 8 hours. 17 posts x 3 runs
#        a day is about $0.13 a day; with social media (about $0.02) a 31-day month is about $4.70.
#        It reads Reddit's anonymous OAuth API, so it does not depend on RSS.
#   3rd: harshmaur "No RSS" actor (advertised as RSS-free), about $0.0475 a run (start $0.01 + 25 x
#        $0.0015), at most every 8 hours, and only when the 2nd tier has just failed.
APIFY_REDDIT_ACTOR = os.environ.get("REDDIT_APIFY_ACTOR", "thirdwatch~reddit-scraper")
APIFY_EVERY_HOURS = float(os.environ.get("REDDIT_APIFY_EVERY_HOURS", "8"))
APIFY_POSTS = int(os.environ.get("REDDIT_APIFY_POSTS", "17"))
APIFY_REDDIT_MAX_CHARGE = os.environ.get("REDDIT_APIFY_MAX_CHARGE_USD", "0.05")
APIFY3_ACTOR = os.environ.get("REDDIT_APIFY3_ACTOR", "harshmaur~reddit-scraper-pro")
APIFY3_EVERY_HOURS = float(os.environ.get("REDDIT_APIFY3_EVERY_HOURS", "8"))
APIFY3_MAX_CHARGE = os.environ.get("REDDIT_APIFY3_MAX_CHARGE_USD", "0.08")
# A fallback that returns fewer posts than this is treated as a failure (guards against placeholder rows).
MIN_POSTS = int(os.environ.get("REDDIT_MIN_POSTS", "10"))

TASK = ("say in one or two sentences what the Reddit post is about, using only the title and "
        "details shown. Do not guess beyond the title.")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def fetch_feed() -> bytes:
    last = None
    for url in FEEDS:
        sep = "&" if "?" in url else "?"
        full = f"{url}{sep}limit={TOP_N}"
        try:
            r = requests.get(full, headers={"User-Agent": USER_AGENT}, timeout=30)
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            tc.warn(f"  {full} failed: {e}")
            last = e
    raise last  # type: ignore[misc]


def parse_feed(content: bytes) -> list[dict]:
    root = ET.fromstring(content)
    raw = []
    for pos, entry in enumerate(e for e in root if _local(e.tag) == "entry"):
        f = {"title": "", "id": "", "link": "", "updated": "", "published": "", "sub": "",
             "content": "", "thumb": ""}
        for c in entry:
            name = _local(c.tag)
            if name == "title":
                f["title"] = tc.clean_text(c.text)
            elif name == "id":
                f["id"] = (c.text or "").strip()
            elif name == "link" and not f["link"]:
                f["link"] = c.attrib.get("href", "")
            elif name in ("updated", "published"):
                f[name] = (c.text or "").strip()
            elif name == "category":
                f["sub"] = c.attrib.get("label") or ("r/" + c.attrib.get("term", ""))
            elif name == "content":
                f["content"] = c.text or ""
            elif name == "thumbnail":
                f["thumb"] = c.attrib.get("url", "")
        if not f["title"] or not f["link"]:
            continue

        # Post body: the "md" block holds the post's own text; link/image posts don't have one.
        body, domain, thumb = "", "", f["thumb"]
        if f["content"]:
            soup = BeautifulSoup(f["content"], "html.parser")
            md = soup.find("div", class_="md")
            if md:
                body = tc.clean_text(md.get_text(" ", strip=True))
            for a in soup.find_all("a"):
                if a.get_text(strip=True) == "[link]":
                    host = urlparse(a.get("href", "")).netloc.replace("www.", "")
                    if host and "reddit.com" not in host and "redd.it" not in host:
                        domain = host
            if not thumb:
                img = soup.find("img")
                thumb = img.get("src", "") if img else ""

        post_id = f["id"].split("_", 1)[-1] or tc.slugify(f["title"])
        sub = f["sub"].strip() or "reddit"
        desc = tc.shorten(body, 240)
        template = f"Popular post in {sub}" + (f" linking to {domain}." if domain else ".")
        raw.append({
            "id": post_id,
            "topic": f["title"],
            "description": desc,
            "description_source": "feed" if desc else "",
            "url": f["link"],
            "feed_pos": pos,
            "source_start": tc.parse_time(f["published"] or f["updated"]),
            "volume_unit": "hours",        # volume line = hours trending
            "extra": {"subreddit": sub, "domain": domain},
            "_image_hint": thumb if thumb.startswith("http") else None,
            "_material": f"Subreddit: {sub}\nLinked site: {domain or 'none'}\nPost title: {f['title']}",
            "_has_context": True,
            "_template": template,
        })
        if len(raw) == TOP_N:
            break
    tc.unique_ids(raw)
    return raw


def _plain(markdown: str) -> str:
    """Post text from Reddit's markdown as plain text (the RSS feed gives it already rendered)."""
    t = html.unescape(markdown or "")
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)          # [text](url) -> text
    t = re.sub(r"https?://\S+", "", t)                          # bare links
    t = re.sub(r"(?m)^\s{0,3}(#{1,6}|>|[-*+])\s+", "", t)       # headings, quotes, bullets
    t = re.sub(r"[*_~`]+", "", t)                                # bold / italic / code marks
    return tc.clean_text(t)


# --------------------------------------------------------------------------- Apify fallbacks

def _run_actor(actor: str, body: dict, max_charge: str) -> list:
    r = requests.post(
        f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items",
        params={"maxTotalChargeUsd": max_charge},                 # hard cap on what one run can cost
        headers={"Authorization": f"Bearer {APIFY_TOKEN}", "Content-Type": "application/json"},
        json=body,
        timeout=240,
    )
    r.raise_for_status()
    items = r.json()
    if not isinstance(items, list):
        raise ValueError(f"Unexpected Apify response: {str(items)[:200]}")
    return items


def fetch_apify() -> list:
    """2nd tier: the top APIFY_POSTS of r/popular (hot) from thirdwatch/reddit-scraper, $0.0025 per post.
    (dami_studio/reddit-scraper can read single subreddits but answers NOT_FOUND for r/popular.)
    This actor has no "exclude NSFW" input. Its one adult-related switch, includeAdultSearchSupplement
    (extra adult-marked search hits), is pinned off, and parse_apify() drops every row it flags NSFW."""
    return _run_actor(APIFY_REDDIT_ACTOR,
                      {"queries": ["r/popular"], "sort": "hot", "maxResults": APIFY_POSTS,
                       "includeAdultSearchSupplement": False},
                      APIFY_REDDIT_MAX_CHARGE)


def fetch_apify3() -> list:
    """3rd tier: r/popular through a start URL. Comments and community rows are switched off because
    every stored row is billed. includeNSFW is this actor's own safe-search switch (false = no
    adult posts; that is also its default, it is pinned here on purpose)."""
    return _run_actor(APIFY3_ACTOR,
                      {"startUrls": [{"url": "https://www.reddit.com/r/popular/"}],
                       "maxPostsCount": TOP_N, "maxCommentsCount": 0, "maxCommentsPerPost": 0,
                       "maxCommunitiesCount": 0, "crawlCommentsPerPost": False, "includeNSFW": False},
                      APIFY3_MAX_CHARGE)


_NSFW_FLAGS = ("isNSFW", "over18", "over_18", "nsfw", "isNsfw", "is_nsfw", "isOver18", "adult")


def _is_nsfw(row: dict) -> bool:
    """True when the actor marks the post as adult (NSFW). The flag comes under different names
    depending on the actor, as true/false or sometimes as the text "true"/"false"."""
    for k in _NSFW_FLAGS:
        v = row.get(k)
        if v is True or v == 1 or (isinstance(v, str) and v.strip().lower() in ("true", "1", "yes", "y")):
            return True
    return False


def parse_apify(items: list) -> list[dict]:
    """Same item shape as parse_feed(), built from an Apify Reddit actor's rows. Field names from
    both fallback actors are read (title/url/selftext/createdUtc vs postUrl/body/createdAt), and
    rows that are not posts (comments, communities) are skipped."""
    raw = []
    for d in (x for x in items if isinstance(x, dict)):
        if d.get("dataType") not in (None, "post"):
            continue
        title = tc.clean_text(d.get("title"))
        if title.lower().startswith("sample post") or d.get("_sample") or d.get("recordType") == "sample":
            continue                                   # placeholder row some actors return on bad input
        link = d.get("postUrl") or d.get("permalink") or d.get("url") or ""
        if link.startswith("/"):
            link = "https://www.reddit.com" + link
        if not title or not link or _is_nsfw(d):
            continue                                   # adult (NSFW) posts never make the list
        sub = (d.get("communityName") or d.get("community") or d.get("subreddit") or d.get("parsedCommunityName") or "").strip()
        sub = sub if sub.startswith("r/") else ("r/" + sub if sub else "reddit")
        body = _plain(d.get("selftext") or d.get("body") or d.get("narration") or "")
        created = d.get("createdUtc") or d.get("created_utc")
        started = (datetime.fromtimestamp(created, tz=timezone.utc)
                   if isinstance(created, (int, float))
                   else tc.parse_time(d.get("createdAt") or d.get("created")))
        host = (d.get("domain") or urlparse(str(d.get("link") or "")).netloc).replace("www.", "")
        domain = host if host and not host.startswith("self.") and "reddit.com" not in host \
            and "redd.it" not in host else ""
        thumb = d.get("thumbnail") or ""
        if not str(thumb).startswith("http"):
            imgs = d.get("images")
            thumb = imgs[0] if isinstance(imgs, list) and imgs and isinstance(imgs[0], str) else ""
        desc = tc.shorten(body, 240)
        post_id = str(d.get("parsedId") or d.get("id") or "").split("_", 1)[-1] or tc.slugify(title)
        raw.append({
            "id": post_id,
            "topic": title,
            "description": desc,
            "description_source": "feed" if desc else "",
            "url": link,
            "feed_pos": len(raw),
            "source_start": started,
            "volume_unit": "hours",
            "extra": {"subreddit": sub, "domain": domain},
            "_image_hint": thumb if str(thumb).startswith("http") else None,
            "_material": f"Subreddit: {sub}\nLinked site: {domain or 'none'}\nPost title: {title}",
            "_has_context": True,
            "_template": f"Popular post in {sub}" + (f" linking to {domain}." if domain else "."),
        })
        if len(raw) == TOP_N:
            break
    tc.unique_ids(raw)
    return raw


def _due(last_iso, hours: float, now: datetime) -> bool:
    """True when at least `hours` have passed since the recorded time (5 minutes of slack)."""
    last = tc.parse_time(last_iso)
    return last is None or (now - last).total_seconds() >= hours * 3600 - 300


def apify_fallback(previous: dict, now: datetime) -> tuple:
    """Run the Apify fallbacks when the RSS feed gave nothing. Returns (raw_posts, state, source, limited)
    where source is "apify2" or "apify3" (or "" when nothing was fetched). limited means Apify turned
    the run down over an account limit: the other tier would be turned down too, and it says nothing
    about the actor, so apify_last_ok is left alone.

    state holds when each tier last ran (kept in the JSON so the minimum gaps survive between
    runs, even when every tier fails):
      apify_last_run / apify_last_ok   2nd tier (default every 8 hours)
      apify3_last_run                  3rd tier (default every 8 hours), tried only when the 2nd tier
                                       just failed or its last run failed, so you never pay for both"""
    prev = previous or {}
    state = {k: prev[k] for k in ("apify_last_run", "apify_last_ok", "apify3_last_run") if k in prev}

    tier2_failed = state.get("apify_last_ok") is False
    if _due(state.get("apify_last_run"), APIFY_EVERY_HOURS, now):
        state["apify_last_run"] = tc.iso(now)
        try:
            raw = parse_apify(fetch_apify())
        except (requests.RequestException, ValueError) as e:
            tc.warn(f"  Apify Reddit fallback (2nd) {APIFY_REDDIT_ACTOR} failed: {e}")
            if tc.apify_limit_hit(e):
                return [], state, "", True
            raw = []
        if 0 < len(raw) < MIN_POSTS:
            tc.warn(f"  2nd tier returned only {len(raw)} post(s); treating as a failure")
            raw = []
        state["apify_last_ok"] = bool(raw)
        if raw:
            tc.info(f"Reddit posts came from the 2nd-tier Apify actor ({APIFY_REDDIT_ACTOR})")
            return raw, state, "apify2", False
        tier2_failed = True

    if tier2_failed and APIFY3_ACTOR and _due(state.get("apify3_last_run"), APIFY3_EVERY_HOURS, now):
        state["apify3_last_run"] = tc.iso(now)
        try:
            raw = parse_apify(fetch_apify3())
        except (requests.RequestException, ValueError) as e:
            tc.warn(f"  Apify Reddit fallback (3rd) {APIFY3_ACTOR} failed: {e}")
            if tc.apify_limit_hit(e):
                return [], state, "", True
            raw = []
        if 0 < len(raw) < MIN_POSTS:
            tc.warn(f"  3rd tier returned only {len(raw)} post(s); treating as a failure")
            raw = []
        if raw:
            tc.info(f"Reddit posts came from the 3rd-tier Apify actor ({APIFY3_ACTOR})")
            return raw, state, "apify3", False
    return [], state, "", False


def main() -> int:
    now = tc.utcnow()
    previous = tc.load_json(OUT_FILE)

    raw, state, source, limited = [], {}, "rss", False
    try:
        raw = parse_feed(fetch_feed())
    except (requests.RequestException, ET.ParseError) as e:
        tc.warn(f"Could not read the Reddit RSS feed: {e}")
    if not raw:
        if not APIFY_TOKEN:
            tc.warn(f"No posts from the RSS feed and APIFY_TOKEN is not set, so {OUT_FILE} was not changed.")
            return 1
        raw, state, source, limited = apify_fallback(previous, now)
        if limited:
            since = tc.save_api_down(OUT_FILE, previous, state)
            tc.warn(f"Apify limit reached. Kept the last posts; the page shows the API as down since {since}.")
            return 0
        if not raw:
            if previous and state != {k: previous[k] for k in state if k in previous}:
                # Remember that the fallbacks were just tried, so a failing actor is not retried every hour.
                tc.save_json(OUT_FILE, {**previous, **state})
            tc.warn(f"No Reddit posts this run (RSS down; Apify fallbacks not due or empty), so the posts "
                    f"in {OUT_FILE} are left as they are until the next slot.")
            return 0
    tc.info(f"Got {len(raw)} Reddit posts")
    raw = tc.drop_junk(raw)      # me_irl and non-English titles are left out

    # Description: post text -> last run -> Gemini -> template.
    # ONE Gemini call covers both the posts with no text and the image search words for new posts.
    tc.reuse_previous(raw, previous)
    finder = tc.ImageFinder()
    leftovers = [x for x in raw if not x["description"]]
    image_targets = tc.items_needing_images(raw, previous, finder.max_lookups) if finder.enabled else []
    tc.gemini_enrich(leftovers, image_targets, TASK)
    tc.apply_templates(raw)

    items = tc.finalize(raw, previous, rank_mode="duration", now=now)
    tc.apply_images(items, previous, finder)
    doc = tc.build_doc("reddit", "Reddit", items, rank_basis="time_trending",
                       region="United States", source_url=FEEDS[0])
    # Keep the fallback timers (from this run, or carried over from the last file) in the JSON.
    for k in ("apify_last_run", "apify_last_ok", "apify3_last_run"):
        v = state.get(k, (previous or {}).get(k))
        if v is not None:
            doc[k] = v
    doc["data_source"] = source        # "rss" / "apify2" / "apify3": schedule.py slows social media down when dearer
    tc.save_json(OUT_FILE, doc)
    tc.info(f"Wrote {OUT_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
