# Trending Topics

A small GitHub Pages site that shows what is trending right now from three places. Every topic has
a title, a full description, a picture, a rank, a "trending for" figure, and the date it was added.

| Tab | Where the topics come from | Rank means | Volume line | Click goes to |
|---|---|---|---|---|
| **Social Media** | the Apify API (US top 20) | the platform's own rank (#1 = top trend) | hours trending (`12hr trend`) | nothing: the tile has per-network search icons instead |
| **Google** | Google's public "Daily Search Trends" RSS feed | search volume (most searches = #1) | searches (e.g. `10K+ searches`) | a Google search for the topic |
| **Reddit** | Reddit's public r/popular RSS feed | hours trending (longest on the list = #1) | hours trending (`12hr trend`) | the post on Reddit |

Google and Reddit don't publish a trend rank of their own, so Google is ranked by search volume and
Reddit by hours trending (worked out from `started_trending` in each topic's JSON). The page footer
says where each tab's data comes from: the Apify API, the Google Trends RSS feed and the Reddit RSS feed.

---

## What's in the folder

```
index.html                       the page (reads the three JSON files)
trend_common.py                  shared code: ranking, history, images, Gemini
social_media_trends.py           -> social_media_trends.json
google_trends.py                 -> google_trends.json
reddit_trends.py                 -> reddit_trends.json
requirements.txt                 pip install -r requirements.txt
social_media_trends.json         starter (empty) files so the page loads before the first run
google_trends.json
reddit_trends.json
.github/workflows/
    social-media-trends.yml      one workflow per feed
    google-trends.yml
    reddit-trends.yml
apps-script/trigger.gs           the Google Apps Script that starts the workflows
```

The workflows have **no schedule**. They run when the Apps Script sends a `repository_dispatch`
event (or when you press **Run workflow** in the Actions tab).

---

## How a run works

1. **Get the list**
   - Social media: one Apify call for the US top 20 (paid/promoted trends are dropped).
   - Google: the public RSS feed. Reddit: the public r/popular RSS feed, or, when the feed fails, an Apify Reddit actor (2nd tier at most every 4 hours, 3rd tier at most every 8 hours, only if the 2nd just failed).
   - **No adult posts from the Apify Reddit actors.** The 3rd tier (`harshmaur/reddit-scraper-pro`) is
     called with its own safe-search switch on (`includeNSFW: false`). The 2nd tier
     (`thirdwatch/reddit-scraper`) has no such input, so its only adult-related option
     (`includeAdultSearchSupplement`) is pinned off and every post it marks NSFW is dropped. The same
     drop applies to the 3rd tier's rows.
2. **Description**
   - Google: Google's own news snippet, or the top news headline. Reddit: the post's own text.
   - Social media has no description of its own, so the script reads the last 24 hours of news
     headlines (Google News RSS) for each topic and Gemini writes the reason from them.
   - **Gemini is only used when a topic has no description, and a run makes at most ONE Gemini call
     per script.** That single call returns the missing descriptions (each with a yes/no `has_info`, see
     below) and the best image search words for new topics (see "Images"). If nothing needs either, there is no call at all. The only
     time a second request is sent is when a model fails (rate limit / retired model / unusable reply)
     and the script falls back along `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite` ->
     `gemini-2.5-flash-lite`. A description from the last run is re-used instead of asking again, except a "no information" one
     (see below). If
     Gemini fails, the old description is kept; Google/Reddit fall back to a plain line such as
     "Popular post in r/pics."
3. **History** - the script reads the previous JSON file to work out when the topic was first added
   (`first_seen` = `started_trending`), the previous rank and how far the rank moved.
4. **Image** - one picture per *new* topic (see "Images" below).
5. **Write** - the JSON file is saved and committed. If a source can't be read, the old file is
   left untouched, so the page keeps showing the last good list.

### Topics that are left out
Some topics are mostly noise, so they are **left out of the results altogether**: they are not
listed, and nothing more is looked up for them.

- a topic that starts with **`me_irl` / `meirl`** (also `me irl`),
- a topic with a **letter that is not in the Latin alphabet** (Chinese, Japanese, Korean, Arabic,
  Cyrillic, Thai and so on), or with no English letter or digit at all (emoji only). Accented Latin
  letters, like the é in Mbappé, still count as English,
- a **hashtag** (starts with `#`) that has **neither a description nor any news about it** (hashtags
  are usually garbage). A hashtag that has one of them stays, like any other topic. A description is
  the topic's own text or one saved by the last run (not a generic line such as "Trending on Google
  Search right now."); news is the headlines the script found (social media) or the news in Google's
  feed. A Reddit post always counts as having its own content, so a Reddit title that starts with `#` stays.

The first two are decided from the topic text alone, so each script drops them as soon as it has its
list, before any lookups. Hashtags are judged once the news lookup has run (social media) or the feed
has been read (Google). `finalize()` repeats both checks as a last line of defence. Google also applies
them to the topics it kept from earlier runs, so ones already in a JSON file disappear on the next
run. The lists can end up a little shorter than 20 (social media) or 25 (Reddit). The rules live in
`trend_common.py` (`is_junk_topic()` and `drop_bare_hashtags()`); edit them there.

### Google: a rolling list
Google retired its old "daily trends" feed. The only feed left is the RSS feed whose title is
**Daily Search Trends**, and it only ever contains the **10 newest** trending searches (all started
within roughly the same 20 minutes). So `google_trends.py` keeps a rolling list: a topic stays in
`google_trends.json` for **48 hours after it was added** (`GOOGLE_KEEP_HOURS`), even once it leaves the
feed, keeping the biggest search volume it reached; older topics are **truncated**. The **page shows
the whole 48-hour list, ranked by search volume (oldest first on ties)**. The more often
the script runs, the fuller the list.

---

## JSON format (all three files)

```json
{
  "source": "google",
  "label": "Google",
  "updated": "2026-10-04T15:07:51Z",
  "region": "US",
  "source_url": "https://trends.google.com/trending/rss?geo=US",
  "rank_basis": "search_volume",
  "keep_hours": 48,
  "count": 14,
  "items": [
    {
      "id": "titans-vs-ravens",
      "rank": 1,
      "previous_rank": 2,
      "rank_change": 1,
      "is_new": false,
      "topic": "titans vs ravens",
      "description": "50 Words or Less: Ravens Must Focus on Winning No Matter Who's Missing (Baltimore Ravens)",
      "description_source": "feed",
      "url": "https://www.google.com/search?q=titans+vs+ravens",
      "image_url": "https://...",
      "image_source": "duckduckgo_thumb",
      "started_trending": "2026-10-04T16:20:00Z",
      "first_seen": "2026-10-04T16:20:00Z",
      "published": "2026-10-04T16:00:00Z",
      "last_seen": "2026-10-04T17:20:00Z",
      "hours_trending": 1,
      "volume": "10K+ searches",
      "volume_value": 10000,
      "volume_unit": "searches",
      "extra": {"news_source": "Baltimore Ravens"}
    }
  ]
}
```

- `rank_basis` is `platform_rank` (social media), `search_volume` (Google) or `time_trending` (Reddit).
- `rank_4h_ago` comes from `rank_history` (one entry per run, last ~6 hours). `rank_change` = rank 4 hours ago minus new rank, so **positive = moved up**, negative = moved down,
  `0` = no change, `null` = it wasn't in the last list. `is_new` is true for a topic that wasn't in
  the previous list (on the very first run nothing is marked new).
- **Two different dates** are stored:
  - `started_trending` (same as `first_seen`) = when the topic was **added to the JSON** (the first run
    that saw it). **Hours trending, the 1/2/6/12/24-hour filters and the "Newest" sort all use this.**
  - `published` = the source's own date: the Reddit post's creation time, or Google's start time. It is
    only used for the "time ago" text on the tile. Social media has no such date (`null`), so its
    "time ago" is the added date.
- A topic that drops off the list and later comes back starts over as a new topic. On the very first
  run everything is "just added", so hours trending starts at 0 for every topic.
- `hours_trending` is whole hours since `started_trending`, measured at the run (the page recalculates it live).
- `volume_unit` is `hours` (social media, Reddit: `volume_value` = whole hours trending, shown as
  `12hr trend`, or `<1hr trend`) or `searches` (Google: `volume_value` = Google's approximate search count).
- `last_seen` is the last run in which the topic was in the feed.
- `description_source` is `feed`, `gemini`, `template`, `no_info`, or whatever it was when carried over.
  `no_info` means Gemini answered `has_info: no` for the topic: the material doesn't tell what it is, and
  the description is just a note saying so.
- `url` is where clicking the topic goes: a Google search (Google) or the post (Reddit). Social media
  topics have no whole-tile link (their tile has per-network search icons), so their `url` is empty.
- `image_source` is `duckduckgo_thumb` (DuckDuckGo's own preview image, hosted by the search engine), or `feed` when DuckDuckGo had no good match and the feed's own picture was used.

---

## The page

- **Tabs**: Social Media / Google / Reddit (the number is how many topics are in that file).
- **Time filter**: 1 Hour / 2 Hours / 6 Hours / 12 Hours / 24 Hours / All - keeps topics that were
  **added** that recently (`started_trending`), not by the article's created date.
- **Sort**: *Ranking* (lowest number first, so #1 is on top) or *Newest* (most recently added, i.e. the
  date it started trending). Google shows only the top 20 by search volume, whichever sort is used.
- **Tiles** show: picture, rank pill, topic, the **whole description**, then one line with the time
  (`3h 10m ago`, the article's created date) and the volume (`12hr trend` or `10K+ searches`), and a
  second line with the source and the link. **Rows** is the compact table version. No decimals anywhere.
- **Rank pill**: `#3` plus an arrow: green `▲ 2` moved up 2, red `▼ 1` moved down 1, `–` unchanged,
  `NEW` just appeared.
- **Stars**: tick the star on a tile and it is copied into the **Favorites** box at the top. Favorites
  are stored in your browser (localStorage), work across all three tabs, and are kept as "saved" even
  after the topic drops out of the feed. **Clear** removes them all.
- The page remembers your tab, filter, sort and layout, re-reads the JSON files every 5 minutes, and
  has a **Refresh** button. The viewport is set to a 0.8 initial scale.

---

## One-time setup

### 1. Put the files in the repo
Copy everything into the root of `mzaiger/TrendingTopics`. The workflows must be in a folder named
exactly **`.github/workflows`** (check the spelling: GitHub ignores any other folder name).
Delete the old files: the previous workflow file (`trends.yml`), `scrape_trends.py`, and `trends.json`.

### 2. Repository secrets
Settings -> Secrets and variables -> Actions -> **New repository secret**:

| Secret | Used by |
|---|---|
| `APIFY_TOKEN` | social media trends, and the Reddit fallback (Apify Console -> Settings -> API & Integrations) |
| `GEMINI_KEY` | all three (same name as your SportsDashboard secret) |

### 3. Let workflows commit
Settings -> Actions -> General -> **Workflow permissions** -> *Read and write permissions* -> Save.
(The workflows also ask for `contents: write` themselves, but an organization or repo setting can
override that.)

### 4. GitHub Pages
Settings -> Pages -> *Deploy from a branch* -> `main` / `(root)`.

### 5. A token for the Apps Script
This is what lets Google Apps Script start the workflows.

- **Fine-grained token** (recommended): GitHub -> Settings -> Developer settings -> Personal access
  tokens -> Fine-grained -> repository access: *Only select repositories* -> `mzaiger/TrendingTopics`
  -> Repository permissions -> **Contents: Read and write**. (If GitHub answers 403 or 404 later, this
  permission is the first thing to check.)
- **Classic token**: tick the `repo` scope. A classic token with `repo` works for every repo you own, so
  your existing Slickdeals token may already be enough.

In Apps Script: Project Settings (gear) -> **Script properties** -> add `GITHUB_TOKEN` = the token.

### 6. The Apps Script trigger
1. Paste `apps-script/trigger.gs` into your Apps Script project (it replaces your function).
2. Run `triggerTrendingTopicsWorkflow` once by hand (approve the permission prompt). The log should say
   *Dispatched ... successfully*, and runs appear in the repo's **Actions** tab.
3. Triggers (clock icon) -> **Add Trigger** -> `triggerTrendingTopicsWorkflow` -> *Time-driven* ->
   *Minutes timer* -> **Every 30 minutes**. Delete the old "every hour" trigger so it doesn't run twice.
   Nothing runs on a schedule unless you add this.
4. *Optional, recommended for Google:* add a second trigger for `triggerFeedsOnly` every 15 or 30
   minutes. It starts only the Google and Reddit workflows (no Apify cost), and Google's feed only
   holds its 10 newest trends, so polling it more often gives a fuller day's list.

### How the trigger works
The script POSTs to `https://api.github.com/repos/mzaiger/TrendingTopics/dispatches` with an
`event_type`:

| `event_type` | Starts |
|---|---|
| `trigger-trending-pull` (or the old `trigger-expiration-pull`) | all three workflows |
| `trigger-feeds-pull` | Google + Reddit only |
| `trigger-social-pull` | social media only |

The workflow files have to be on the default branch (`main`) for GitHub to see the event. A successful
call returns HTTP 204 with no body. The trigger fires every 30 minutes: in the first half of the hour
it sends `trigger-trending-pull` (all three), in the second half `trigger-social-pull` (social media
only), so Google and Reddit refresh hourly. The social media workflow then decides for itself whether
a run is due; see **How often social media runs** below.

### How often social media runs
`schedule.py` slows social media down when Reddit or Twitter fall back to a dearer Apify actor, so the
month stays under Apify's free $5. A tick that is not due exits at once: no Apify call, no cost, no
commit. Clicking "Run workflow" by hand always runs. Run `python schedule.py` to print this table
(prices and the $0.30 safety margin are at the top of that file):

| Twitter actor | Reddit source | Social media runs | Twitter | Reddit | Month total |
|---|---|---|---|---|---|
| cheap (primary) | RSS (free) | every 30 min | $1.44 | $0.00 | **$1.44** |
| cheap (primary) | Apify 2nd tier (every 4 h) | every 30 min | $1.44 | $2.25 | **$3.69** |
| cheap (primary) | Apify 3rd tier (every 8 h) | every 1 h | $0.72 | $3.82 | **$4.54** |
| dearer (fallback) | RSS (free) | every 2 h | $2.74 | $0.00 | **$2.74** |
| dearer (fallback) | Apify 2nd tier | every 4 h | $1.37 | $2.25 | **$3.62** |
| dearer (fallback) | Apify 3rd tier | every 8 h | $0.68 | $3.82 | **$4.51** |

The state is read from the JSON files (`actor_used` in `social_media_trends.json`, `data_source` in
`reddit_trends.json`), so the speed adjusts by itself, and returns to 30 minutes when the cheap options
recover. Each run of the cheap Twitter actor costs about $0.001, a fallback run about $0.0076. Set
`SOCIAL_FORCE_INTERVAL_MINUTES` to override the interval. Every social media run also makes one Gemini
call and some page fetches, so at 30 minutes that is 48 runs a day; if the repo is private, check
GitHub's free Actions minutes (public repos are unlimited).

---

## Cost and limits

- **Apify (social media only):** the default actor, `lurkapi/x-twitter-trends-scraper`, charges
  **$0.05 per 1,000 trends** and has no start fee: 20 trends is about $0.001 a run, so **24 runs a day
  is roughly $0.72 a month**, far inside the free $5. It is a new actor with few users, so the script
  falls back to `automation-lab/twitter-trends-scraper` (Free plan: $0.00023 per trend + $0.003 per run,
  about $0.0076 a run) if the primary fails or returns nothing; you pay for the fallback only on those
  runs. If you set `APIFY_ACTOR` to the automation-lab actor permanently, `schedule.py` runs social media
  every 2 hours or slower (it treats that actor as the dearer "fallback"). Prices change, so check the actor's
  page. Each run has a hard cap (`APIFY_MAX_CHARGE_USD`, default $0.02). When the free credit runs out
  Apify refuses runs until next month and the page keeps showing the last list.
- **Reddit:** the RSS feed is free, but **Reddit ends RSS support on 13 Nov 2026**. When the feed fails
  (or after that date) the same top 25 come from Apify, in this order:
  1. **2nd tier, `dami_studio/reddit-scraper`**, $0.50 per 1,000 posts, **at most once every 4 hours**:
     6 runs x 25 posts x 30 days = 4,500 posts, about **$2.25 a month**. Its keyless mode reads Reddit's
     public feed, so it may stop working on 13 Nov.
  2. **3rd tier, `harshmaur/reddit-scraper-pro`** ("No RSS"), $0.005 start + $0.0015 per post (about
     $0.0425 a run), **at most once every 8 hours, and only when the 2nd tier has just failed**: 3 runs x
     30 days = about **$3.83 a month** if it ran all month.
  Only one tier supplies the data each time, so the Apify total is never both added together. With the
  social media actor (about $0.72): RSS working about **$0.72**; RSS gone and the 2nd tier working about
  **$3.00**; RSS and the 2nd tier gone, 3rd tier carrying everything about **$4.55**, still inside the free
  $5. When the timers say a tier is not due, the Reddit JSON is left as it is. The times each tier last
  ran are stored in `reddit_trends.json` so a failing actor is not retried every hour.
- **Gemini:** at most **one call per script per run** (so up to three per trigger, one per feed). It
  carries the missing descriptions and the image search words together, and is skipped when nothing is
  new.
- **GitHub Actions:** short jobs, free for public repos. Running `triggerFeedsOnly` every 15 minutes is
  about 200 short runs a day across two workflows; on a *private* repo that can use up the free minutes.

---

## Images (DuckDuckGo, with Bing as a strict-mode fallback)

Each new topic gets one picture, in three steps. **A topic is only searched when it has a real
description** (its own text, Gemini's, or one saved by the last run; a generic line such as
"Trending on Google Search right now." doesn't count). A search for a topic with nothing written about
it only finds random pictures, so those tiles get no search: they use the feed's own picture if there is
one, otherwise "No Image". Pictures saved earlier are kept; nothing new is pulled for them.
Gemini is also told to leave the image query empty when a topic has nothing specific to photograph (a
vague word such as "Dozens"); that topic keeps its description but gets no search either, and the log
says `skipped (nothing specific to photograph)`.

**"No information" topics.** For every description it writes, Gemini also answers `has_info` yes or no in
the same call (no extra call). When the material doesn't tell it what a topic is, it answers `no` even
though it still writes a note such as "The material does not make the description clear." For such a topic:

- the note is kept as its description, saved with `description_source: "no_info"`,
- no picture is searched, and a search picture saved earlier is dropped (the feed's own picture, if the
  feed gave one, is still used),
- it is **asked about again on the next run**: a `no_info` description is never carried over like a
  normal one (Google and Reddit would otherwise re-use it and never ask again). The same applies to old
  descriptions saved before the flag existed that say "the material does not make ... clear".

1. **Search words.** DuckDuckGo only matches keywords - it can't follow instructions like "the topic is
   A and the description is B". So Gemini (in the run's single call, new topics only) turns the topic **and its
   description** into a short search query, e.g. topic `cardinals vs giants` + a Week 4 headline ->
   `Arizona Cardinals New York Giants game`. The description is used only to pick the right meaning.
   Without a Gemini key it falls back to the topic plus the most distinctive capitalised words from the
   description. Set `IMAGE_QUERY_GEMINI=0` to always use the fallback.
2. **Pick the best match.** The script asks DuckDuckGo for 12 candidates and scores each one: how many
   of the topic's words appear in the candidate's own title, how many of the query's extra words do,
   decent size and shape, minus points for logos, clip art, tiny images and stock-photo watermarks.
   If nothing shares a word with the topic, it takes no picture rather than a wrong one. The saved
   `image_url` is DuckDuckGo's own **preview thumbnail** of the winning candidate (hosted by the search
   engine), not the original picture on the other site. Topics saved by older versions (`image_source`
   `duckduckgo`) are looked up again, up to `IMAGE_MAX_LOOKUPS` per run, and keep their old picture until then.
3. **Fallback.** Google topics then use Google's own news photo; Reddit uses the post's thumbnail;
   otherwise the tile shows "No Image".

**Safe search is always on, at its strictest level, and there is no setting to loosen it.** Four layers:

1. **DuckDuckGo** is asked with its strict flag (`p=1`).
2. **Bing, only if DuckDuckGo fails** (an empty answer is not a failure), is forced into strict mode with
   `&adlt=strict`, the switch Microsoft documents for content filters; it overrides any other setting.
   The `ddgs` library's own Bing engine never sends it, so the project uses a small subclass that does.
   Turn the fallback off with `IMAGE_BING_FALLBACK=off`.
3. **Every candidate from either engine is screened.** Bing serves thumbnails of content it suspects is
   explicit from `*.explicit.bing.net` hosts, so that host name rejects a candidate on its own. Adult words
   (`porn`, `nude`, `explicit`, `xxx` ...) in the candidate's image URL, page URL, title or site name reject it
   too (`adult_match()` in `trend_common.py`). This is a keyword guess: nothing in a search result says
   "adult" directly, so it can miss things and occasionally skips a harmless picture. The log names what
   matched (`left out 1 result(s) that look adult (matched: nude in title)`) so false alarms are easy to
   spot and the word lists easy to tune.
4. **A topic that itself looks adult is never searched.**

Why Bing is a fallback and not the main engine: the `ddgs` library's DuckDuckGo engine sends a
`Connection: keep-alive` header, which HTTP/2 forbids, so every request failed with `user error: malformed
headers` (and the library quietly used Bing instead, without any safe-search setting). The project's copy of
that engine leaves the header out. If a connection error does happen it is retried with a fresh client.

Pictures are saved in the JSON and **re-used on every later run**, so only new topics are searched. To
be gentle on DuckDuckGo (same approach as `AddImageUrl.py`): one session, random delays, exponential
backoff, a cache, at most 20 searches per script per run, and a stop after 3 failures in a row. The
search is unofficial and the engines may rate-limit GitHub's servers; the run still finishes and the next
run tries again. Pictures are linked from their original sites, so an occasional one may fail to load;
the page then shows "No Image".

---

## Settings you can change (environment variables)

| Variable | Script | Default | Meaning |
|---|---|---|---|
| `APIFY_TOKEN` | social media | - | required |
| `GEMINI_KEY` | all | - | required for social media; optional for the others |
| `APIFY_TRENDS` | social media | 20 | trends requested per run (you pay per trend) |
| `APIFY_LOCATION` | social media | united-states / US | location code (`united-states` for lurkapi, `US` for automation-lab) |
| `APIFY_ACTOR` | social media | `lurkapi~x-twitter-trends-scraper` | primary actor id |
| `APIFY_FALLBACK_ACTOR` | social media | `automation-lab~twitter-trends-scraper` | used only if the primary fails |
| `APIFY_MAX_CHARGE_USD` | social media | 0.02 | spending cap per run |
| `GOOGLE_TRENDS_GEO` | Google | US | country code |
| `GOOGLE_KEEP_HOURS` | Google | 48 | hours a topic is kept after it was added; older ones are truncated |
| `REDDIT_APIFY_ACTOR` | Reddit | `thirdwatch~reddit-scraper` | 2nd-tier Apify actor, used when the RSS feed fails |
| `REDDIT_APIFY_EVERY_HOURS` | Reddit | 4 | minimum hours between Apify runs |
| `REDDIT_APIFY_MAX_CHARGE_USD` | Reddit | 0.05 | spending cap per 2nd-tier run |
| `REDDIT_APIFY3_ACTOR` | Reddit | `harshmaur~reddit-scraper-pro` | 3rd-tier actor, used only when the 2nd tier fails |
| `REDDIT_APIFY3_EVERY_HOURS` | Reddit | 8 | minimum hours between 3rd-tier runs |
| `REDDIT_APIFY3_MAX_CHARGE_USD` | Reddit | 0.08 | spending cap per 3rd-tier run |
| `REDDIT_FEED` | Reddit | r/popular RSS | RSS feed URL (tried first, every run) |
| `REDDIT_TOP_N` | Reddit | 25 | posts kept |
| `REDDIT_USER_AGENT` | Reddit | descriptive default | Reddit wants a real user agent |
| `OUT_FILE` | all | the file names above | output path |
| `SKIP_IMAGES` | all | - | set to `1` to skip DuckDuckGo |
| `IMAGE_QUERY_GEMINI` | all | 1 | `0` = don't ask Gemini for image search words (keyword fallback only) |
| `IMAGE_CANDIDATES` | all | 12 | pictures DuckDuckGo returns to choose from |
| `IMAGE_MAX_LOOKUPS` | all | 20 | picture searches per run |
| `IMAGE_BING_FALLBACK` | all | on | `off` = never use Bing when DuckDuckGo fails (strict mode is forced on Bing either way) |
| `IMAGE_MIN_DELAY` / `IMAGE_MAX_DELAY` | all | 2.0 / 5.0 | seconds between searches |
| `DDG_PROXY` | all | - | e.g. `socks5://127.0.0.1:9150` |

---

## Run it on your own computer

```bash
pip install -r requirements.txt
export GEMINI_KEY=...            # Windows PowerShell:  $env:GEMINI_KEY="..."
export APIFY_TOKEN=...           # social media only
python google_trends.py
python reddit_trends.py
python social_media_trends.py
python -m http.server 8000       # then open http://localhost:8000
```
(Opening `index.html` straight from disk won't work: browsers block `fetch` on `file://` pages.)

---

## Troubleshooting

| Problem | What to check |
|---|---|
| Actions tab shows no workflows | The folder must be `.github/workflows` and the files must be on `main`. |
| Apps Script log says 401 / 403 / 404 | Token wrong or expired, or it lacks **Contents: Read and write** on this repo. 404 also appears when the token can't see the repo. |
| Dispatch works (204) but nothing runs | The workflow files aren't on the default branch, or Actions are disabled for the repo. |
| `push failed` in a workflow log | Workflows finishing together can collide; each retries 5 times with a rebase. Re-run the failed one. |
| Reddit tab empty, log says 403 / 429 | Reddit blocks cloud IPs on the RSS feed at times, and ends RSS on 13 Nov 2026. The Apify fallback (needs `APIFY_TOKEN`) then takes over every 4 hours; or run `reddit_trends.py` from your own computer. |
| Reddit log says "left as they are until the next slot" | The RSS feed is down and the Apify fallbacks are not due yet (4 h / 8 h gaps) or returned nothing; that is the cost limit working. |
| Social media log says "Used the fallback actor" | The primary Apify actor failed or returned nothing; the fallback ran (about $0.0076). Check the primary actor's page if it keeps happening. |
| Social media log says Apify 402 | The free credit is used up for the month. |
| Log says `DuckDuckGo image search error: no response (HTTP 403)` | DuckDuckGo answered with that HTTP status (403 / 429 / 202 mean it is blocking or rate limiting the runner's IP). The run retries, then asks Bing in strict mode, so pictures still arrive; it usually clears by itself. Send the code if it keeps happening. |
| Images missing or wrong | The topic has no description yet (no search is made), the search engines are rate limiting (see Images), every candidate was screened out as adult-looking, or none matched the topic. Re-running later usually fills gaps; a better Gemini query is the main lever. |
| Google tab has few topics | The feed only has 10 at a time; the 48-hour list fills up as runs accumulate. Add the 15/30-minute `triggerFeedsOnly` trigger. |
| Stars disappeared | Favorites live in one browser; a different browser or a cleared cache starts empty. |
| Every topic says `<1hr trend` after the first run | Hours trending count from when a topic was added to the JSON, so they all start at zero together. |

---
