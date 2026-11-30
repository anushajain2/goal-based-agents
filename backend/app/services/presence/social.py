"""Real post counts for LinkedIn and X accounts, from Apify.

LinkedIn and X show almost nothing to a logged-out reader, so reading public pages leaves most
accounts uncounted. With APIFY_TOKEN set, each account's last 30 days of posts are fetched by
two Apify Store actors (no cookies, no one's account used) and counted exactly:

* LinkedIn (company pages and people): harvestapi/linkedin-company-posts, which takes both.
* X: apidojo/tweet-scraper, one search per handle for its own posts since the start date.

Both runs go at once; a run that fails leaves those accounts as they were. A company whose
LinkedIn page nobody found is looked up by name first (harvestapi/linkedin-company), and the
page is used only if it is clearly that company's (see find_linkedin_pages).
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from itertools import pairwise

from app.config import get_settings

from .http import get_json, post_json

log = logging.getLogger(__name__)

API = "https://api.apify.com/v2"
LINKEDIN_ACTOR = "harvestapi~linkedin-company-posts"
X_ACTOR = "apidojo~tweet-scraper"
COMPANY_ACTOR = "harvestapi~linkedin-company"
PER_COMPANY = Decimal("0.004")
# What a run costs, from the actors' Store prices (pay per result), for the setup cost shown.
LINKEDIN_PER_POST = Decimal("0.002")
X_PER_TWEET = Decimal("0.0004")
PER_RUN = Decimal("0.001")
DAYS = 30
HISTORY_DAYS = 90  # the rhythm: posting in bursts with long gaps reads differently from steady posting
MAX_POSTS = 100  # per account, over the 90 days
WAIT_SECONDS = 150


def enabled() -> bool:
    return bool(get_settings().apify_token)


def linkedin_url(url: str) -> str | None:
    """A LinkedIn company or person URL in one form, or None."""
    m = re.search(r"linkedin\.com/(company|school|showcase|in)/([^/?#\s]+)", url or "", re.IGNORECASE)
    return f"https://www.linkedin.com/{m.group(1).lower()}/{m.group(2).strip().lower()}" if m else None


def x_handle(url: str) -> str | None:
    raw = (url or "").strip()
    m = re.search(r"(?:x|twitter)\.com/@?([A-Za-z0-9_]{1,15})", raw, re.IGNORECASE)
    if m:
        h = m.group(1)
    elif re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", raw):
        h = raw.lstrip("@")
    else:
        return None
    return None if h.lower() in {"intent", "share", "home", "i", "search", "hashtag"} else h.lower()


def _domain(url: str) -> str:
    raw = (url or "").strip().lower()
    raw = re.sub(r"^[a-z]+://", "", raw).split("/")[0].split(":")[0]
    return raw.removeprefix("www.")


async def find_linkedin_pages(companies: list[tuple[str, str]]) -> tuple[dict[str, str], Decimal]:
    """{name: LinkedIn page URL} for companies (name, domain), from a LinkedIn search by name.

    A search returns its best match, which may be another company with the same name, so a page
    counts only if its website is the company's domain or, when it lists no website, its
    address is the domain's name (e.g. linkedin.com/company/kenwayai for kenwayai.co)."""
    names = [n for n, _ in companies if n]
    if not names or not enabled():
        return {}, Decimal(0)
    items = await _run(COMPANY_ACTOR, {"searches": names}, "name,linkedinUrl,website,universalName,originalQuery")
    if items is None:
        return {}, Decimal(0)
    by_name = {n.lower(): d for n, d in companies}
    out: dict[str, str] = {}
    for it in items:
        asked = str(_get(it, "originalQuery.search") or "")
        domain = by_name.get(asked.lower())
        url = linkedin_url(str(it.get("linkedinUrl") or ""))
        if not domain or not url:
            continue
        site = _domain(str(it.get("website") or ""))
        slug = url.rsplit("/", 1)[-1]
        label = domain.split(".")[0]
        if (site and (site == domain or site.endswith("." + domain))) or (not site and slug.replace("-", "") == label.replace("-", "")):
            out[next(n for n, _ in companies if n.lower() == asked.lower())] = url
    return out, PER_RUN + PER_COMPANY * len(items)


async def _run(actor: str, run_input: dict, fields: str) -> list[dict] | None:
    """Run an actor, wait for it, and return its items (None if it didn't finish)."""
    headers = {"Authorization": f"Bearer {get_settings().apify_token}"}
    started = await post_json(f"{API}/acts/{actor}/runs", run_input, headers=headers,
                              params={"waitForFinish": 60}, timeout=75.0)
    run = (started or {}).get("data") or {}
    waited = 60
    while run.get("id") and run.get("status") in {"READY", "RUNNING"} and waited < WAIT_SECONDS:
        polled = await get_json(f"{API}/actor-runs/{run['id']}", params={"waitForFinish": 45},
                                headers=headers, timeout=60.0)
        run = (polled or {}).get("data") or run
        waited += 45
    if run.get("status") != "SUCCEEDED":
        log.info("apify %s ended %s", actor, run.get("status") or "without starting")
        return None
    items = await get_json(f"{API}/datasets/{run['defaultDatasetId']}/items", headers=headers, timeout=60.0,
                           params={"clean": "true", "fields": fields, "limit": 5000})
    return items if isinstance(items, list) else None


def _when(value) -> datetime | None:
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, tz=UTC)
        if isinstance(value, str) and value[:4].isdigit():
            return datetime.fromisoformat(value)
        if isinstance(value, str):
            return parsedate_to_datetime(value)  # X: "Fri Nov 27 08:54:10 +0000 2026"
    except (ValueError, TypeError, OverflowError):
        return None
    return None


def _get(item: dict, dotted: str):
    if dotted in item:  # "fields" flattens nested names
        return item[dotted]
    cur = item
    for part in dotted.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def _num(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


async def _linkedin(urls: list[str], since: datetime) -> dict[str, list[dict]] | None:
    items = await _run(LINKEDIN_ACTOR, {
        "targetUrls": urls, "maxPosts": MAX_POSTS, "postedLimit": "3months",
        "includeReposts": False, "includeQuotePosts": True, "scrapeReactions": False, "scrapeComments": False,
    }, "type,linkedinUrl,postedAt,engagement,postVideo,query")
    if items is None:
        return None
    out: dict[str, list[dict]] = {u: [] for u in urls}
    for it in items:
        target = linkedin_url(str(_get(it, "query.targetUrl") or ""))
        when = _when(_get(it, "postedAt.timestamp") or _get(it, "postedAt.date"))
        if target not in out or (it.get("type") and it.get("type") != "post") or not when or when < since:
            continue
        out[target].append({"url": it.get("linkedinUrl") or "", "at": when, "video": bool(_get(it, "postVideo.videoUrl")),
                            "engagement": _num(_get(it, "engagement.likes")) + _num(_get(it, "engagement.comments"))})
    return out


async def _x(handles: list[str], since: datetime) -> dict[str, list[dict]] | None:
    day = since.date().isoformat()
    items = await _run(X_ACTOR, {
        "searchTerms": [f"from:{h} since:{day} -filter:replies -filter:retweets" for h in handles],
        "maxItems": MAX_POSTS * len(handles), "sort": "Latest",
    }, "url,createdAt,isRetweet,isReply,likeCount,replyCount,author,extendedEntities")
    if items is None:
        return None
    out: dict[str, list[dict]] = {h: [] for h in handles}
    for it in items:
        who = str(_get(it, "author.userName") or "").lower()
        when = _when(it.get("createdAt"))
        if who not in out or it.get("isRetweet") or it.get("isReply") or not when or when < since:
            continue
        media = _get(it, "extendedEntities.media") or []
        out[who].append({"url": it.get("url") or "", "at": when,
                         "video": any(isinstance(m, dict) and m.get("type") == "video" for m in media),
                         "engagement": _num(it.get("likeCount")) + _num(it.get("replyCount"))})
    return out


def rhythm(posts: list[dict], now: datetime) -> dict:
    """Posts in the last 90 days, days since the last one, and the longest gap without one."""
    times = sorted(p["at"] for p in posts)
    if not times:
        return {"posts_90d": 0, "last_post_days_ago": None, "longest_gap_days": HISTORY_DAYS}
    edges = [now - timedelta(days=HISTORY_DAYS), *times, now]
    gap = max((b - a).days for a, b in pairwise(edges))
    return {"posts_90d": len(times), "last_post_days_ago": (now - times[-1]).days, "longest_gap_days": gap}


def rhythm_text(a: dict) -> str:
    """'14 in 90 days, last 3 days ago, longest gap 41 days', or '' when not counted."""
    n = a.get("posts_90d")
    if n is None:
        return ""
    if not n:
        return f"none in {HISTORY_DAYS} days"
    last = a.get("last_post_days_ago")
    when = "today" if last == 0 else "yesterday" if last == 1 else f"{last} days ago"
    return (f"{n}{'+' if a.get('coverage') == 'partial' else ''} in {HISTORY_DAYS} days, last {when}, "
            f"longest gap {a.get('longest_gap_days')} days")


def _x_of(a: dict, linked_x: set[str] | None) -> str | None:
    """The account's X handle, if it's an x.com URL or a handle a company's site links to."""
    url = str(a.get("url") or "")
    h = x_handle(url)
    if h and (re.search(r"(?:x|twitter)\.com/", url, re.IGNORECASE) or h in (linked_x or set())):
        return h
    return None


async def count_posts(accounts: list[dict], linked_x: set[str] | None = None) -> tuple[list[dict], Decimal]:
    """The same accounts, with posts_30d and engagement_30d counted from their actual posts, and
    their rhythm over 90 days (posts_90d, last_post_days_ago, longest_gap_days).

    Accounts Apify can't place (no usable URL, or a bare X handle no site links to) or whose
    run failed come back unchanged."""
    if not enabled():
        return accounts, Decimal(0)
    now = datetime.now(UTC)
    since = now - timedelta(days=DAYS)
    history = now - timedelta(days=HISTORY_DAYS)
    li = sorted({u for a in accounts if a.get("platform") == "linkedin" and (u := linkedin_url(a.get("url") or ""))})
    xs = sorted({h for a in accounts if a.get("platform") == "x" and (h := _x_of(a, linked_x))})

    async def none():
        return None

    li_posts, x_posts = await asyncio.gather(_linkedin(li, history) if li else none(), _x(xs, history) if xs else none(),
                                             return_exceptions=True)
    li_posts = li_posts if isinstance(li_posts, dict) else None
    x_posts = x_posts if isinstance(x_posts, dict) else None
    cost = Decimal(0)
    if li_posts is not None:
        cost += PER_RUN + LINKEDIN_PER_POST * sum(len(v) for v in li_posts.values())
    if x_posts is not None:
        cost += PER_RUN + X_PER_TWEET * sum(len(v) for v in x_posts.values())

    out = []
    for a in accounts:
        key, found = None, None
        if a.get("platform") == "linkedin" and li_posts is not None:
            key = linkedin_url(a.get("url") or "")
            found = li_posts.get(key) if key else None
        elif a.get("platform") == "x" and x_posts is not None:
            key = _x_of(a, linked_x)
            found = x_posts.get(key) if key else None
        if found is None:
            out.append(a)
            continue
        recent = [p for p in found if p["at"] >= since]
        videos = sum(1 for p in recent if p["video"])
        # At the cap, the 90-day count is a floor; the 30-day count is still exact if the cap
        # reached back past 30 days.
        capped = len(found) >= MAX_POSTS
        row = {**a, "url": a.get("url") or key, "source": "apify",
               "coverage": "partial" if capped and min(p["at"] for p in found) >= since else "verified",
               "posts_30d": len(recent), "engagement_30d": sum(p["engagement"] for p in recent), "videos_30d": videos,
               **rhythm(found, now)}
        if capped:
            row["coverage_90d"] = "partial"
        row["note"] = (f"{len(recent)} public post{'s' if len(recent) != 1 else ''} in the last {DAYS} days"
                       + (f", {videos} with video" if videos else "")
                       + f"; {rhythm_text({**row, 'coverage': row.get('coverage_90d', 'verified')})}")
        out.append(row)
    return out, cost
