"""LinkedIn and X post counts from Apify, against a fake Apify."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.agent.opportunities import social_rows
from app.config import get_settings
from app.services.presence import http, social

NOW = datetime.now(UTC)


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


LINKEDIN = [  # what harvestapi/linkedin-company-posts returns (fields we ask for)
    {"type": "post", "linkedinUrl": "https://linkedin.com/posts/a1", "query": {"targetUrl": "https://www.linkedin.com/company/acme"},
     "postedAt": {"timestamp": int(ago(2).timestamp() * 1000)}, "engagement": {"likes": 10, "comments": 2},
     "postVideo": {"videoUrl": "https://v"}},
    {"type": "post", "linkedinUrl": "https://linkedin.com/posts/a2", "query": {"targetUrl": "https://www.linkedin.com/company/acme"},
     "postedAt": {"date": ago(10).isoformat()}, "engagement": {"likes": 5, "comments": 0}},
    {"type": "post", "linkedinUrl": "https://linkedin.com/posts/old", "query": {"targetUrl": "https://www.linkedin.com/company/acme"},
     "postedAt": {"date": ago(40).isoformat()}, "engagement": {"likes": 99, "comments": 9}},
    {"type": "post", "linkedinUrl": "https://linkedin.com/posts/r1", "query": {"targetUrl": "https://www.linkedin.com/in/rita"},
     "postedAt": {"date": ago(1).isoformat()}, "engagement": {"likes": 300, "comments": 40}},
]
X = [  # what apidojo/tweet-scraper returns
    {"url": "https://x.com/routeco/status/1", "createdAt": ago(3).strftime("%a %b %d %H:%M:%S +0000 %Y"),
     "author": {"userName": "RouteCo"}, "isRetweet": False, "isReply": False, "likeCount": 7, "replyCount": 1},
    {"url": "https://x.com/routeco/status/2", "createdAt": ago(4).strftime("%a %b %d %H:%M:%S +0000 %Y"),
     "author": {"userName": "routeco"}, "isRetweet": True, "isReply": False, "likeCount": 500, "replyCount": 0},
]

COMPANIES = [  # what harvestapi/linkedin-company returns for a search: its best match per name
    {"name": "Arkestro", "linkedinUrl": "https://www.linkedin.com/company/arkestro/", "website": "https://arkestro.com/",
     "originalQuery": {"search": "Arkestro"}},
    {"name": "Kenway", "linkedinUrl": "https://www.linkedin.com/company/kenwayai/", "website": None,
     "originalQuery": {"search": "Kenway"}},
    {"name": "Routeco Ltd", "linkedinUrl": "https://www.linkedin.com/company/routeco-uk/", "website": "https://routeco.co.uk",
     "originalQuery": {"search": "Routeco"}},  # same name, another company
]


@pytest.fixture
def apify(monkeypatch):
    monkeypatch.setattr(get_settings(), "apify_token", "test-token")
    seen: dict = {"inputs": {}, "auth": set()}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.apify.com"
        seen["auth"].add(request.headers.get("authorization"))
        path = request.url.path
        if path.endswith("/runs"):
            actor = path.split("/")[3]
            seen["inputs"][actor] = json.loads(request.content)
            return httpx.Response(201, json={"data": {"id": actor, "status": "SUCCEEDED", "defaultDatasetId": actor}})
        if path.startswith("/v2/datasets/"):
            actor = path.split("/")[3]
            if seen.get("fail") == actor:
                return httpx.Response(500)
            if actor == "harvestapi~linkedin-company":
                return httpx.Response(200, json=COMPANIES)
            return httpx.Response(200, json=LINKEDIN if "linkedin" in actor else X)
        return httpx.Response(404)

    monkeypatch.setattr(http, "transport", httpx.MockTransport(handler))
    return seen


ACCOUNTS = [
    {"company": "Acme", "who": "company", "name": "Acme", "platform": "linkedin", "url": "linkedin.com/company/Acme/",
     "coverage": "blocked", "posts_30d": None, "engagement_30d": None, "note": "Login wall"},
    {"company": "Acme", "who": "company", "name": "Acme", "platform": "x", "url": "https://x.com/acme",
     "coverage": "blocked", "posts_30d": None, "engagement_30d": None, "note": ""},
    {"company": "Routeco", "who": "company", "name": "Routeco", "platform": "x", "url": "@RouteCo",
     "coverage": "partial", "posts_30d": 2, "engagement_30d": 3, "note": ""},
    {"company": "Routeco", "who": "founder", "name": "Rita Route", "platform": "linkedin",
     "url": "https://www.linkedin.com/in/rita?trk=x", "coverage": "blocked", "posts_30d": None, "engagement_30d": None, "note": ""},
    {"company": "Routeco", "who": "company", "name": "Routeco", "platform": "linkedin", "url": "",
     "coverage": "blocked", "posts_30d": None, "engagement_30d": None, "note": "Not found"},
]


async def test_counts_each_accounts_posts_from_the_last_30_days(apify):
    accounts, cost = await social.count_posts(ACCOUNTS, linked_x={"routeco"})
    acme_li, acme_x, route_x, rita, route_li = accounts
    # Only posts from the last 30 days; likes plus comments.
    assert (acme_li["posts_30d"], acme_li["engagement_30d"], acme_li["coverage"]) == (2, 17, "verified")
    assert acme_li["videos_30d"] == 1 and "2 public posts" in acme_li["note"] and "1 with video" in acme_li["note"]
    assert (rita["posts_30d"], rita["engagement_30d"]) == (1, 340)
    # A retweet isn't the account's own post; handles match whatever their case.
    assert (route_x["posts_30d"], route_x["engagement_30d"], route_x["coverage"]) == (1, 8, "verified")
    # An account with no posts in 30 days is a real zero, not unknown.
    assert (acme_x["posts_30d"], acme_x["coverage"]) == (0, "verified")
    assert acme_x["note"] == "0 public posts in the last 30 days; none in 90 days"
    # The 90-day rhythm: the 40-day-old post counts here, not in the 30 days.
    assert (acme_li["posts_90d"], acme_li["last_post_days_ago"]) == (3, 2) and acme_li["longest_gap_days"] in (49, 50)
    # An account with no URL is left as it was.
    assert route_li == ACCOUNTS[4]
    # One LinkedIn run (companies and people together) and one X run, own posts only.
    li_in = apify["inputs"]["harvestapi~linkedin-company-posts"]
    assert li_in["targetUrls"] == ["https://www.linkedin.com/company/acme", "https://www.linkedin.com/in/rita"]
    assert li_in["includeReposts"] is False and li_in["postedLimit"] == "3months"
    x_in = apify["inputs"]["apidojo~tweet-scraper"]
    assert [t.split(" since:")[0] for t in x_in["searchTerms"]] == ["from:acme", "from:routeco"]
    assert all("-filter:retweets" in t and "-filter:replies" in t for t in x_in["searchTerms"])
    # The token goes in a header, never the URL; the cost is counted.
    assert apify["auth"] == {"Bearer test-token"}
    assert cost == Decimal("0.001") * 2 + Decimal("0.002") * 4 + Decimal("0.0004") * 1


async def test_a_guessed_x_handle_is_not_counted(apify):
    """A bare handle no site links to may be someone else's account: it's left as the AI read it."""
    accounts, _ = await social.count_posts(ACCOUNTS)
    assert accounts[2] == ACCOUNTS[2]
    assert [t.split(" since:")[0] for t in apify["inputs"]["apidojo~tweet-scraper"]["searchTerms"]] == ["from:acme"]


async def test_a_failed_run_leaves_those_accounts_alone(apify):
    apify["fail"] = "apidojo~tweet-scraper"
    accounts, _ = await social.count_posts(ACCOUNTS, linked_x={"routeco"})
    assert accounts[0]["posts_30d"] == 2  # LinkedIn still counted
    assert accounts[1] == ACCOUNTS[1] and accounts[2] == ACCOUNTS[2]


async def test_without_a_token_nothing_is_called(monkeypatch):
    monkeypatch.setattr(get_settings(), "apify_token", None)

    def handler(request):
        raise AssertionError("no network without a token")

    monkeypatch.setattr(http, "transport", httpx.MockTransport(handler))
    assert await social.count_posts(ACCOUNTS) == (ACCOUNTS, Decimal(0))


async def test_scorecard_says_the_numbers_were_counted(apify):
    accounts, _ = await social.count_posts(ACCOUNTS, linked_x={"routeco"})
    rows = social_rows({"accounts": accounts}, "Acme", [{"name": "Routeco", "domain": "routeco.test"}])
    li = next(r for r in rows if r["key"] == "social_linkedin")
    assert li["you"]["display"].startswith("2 posts · 17 likes and comments (3 in 90 days, last 2 days ago, longest gap")
    assert li["note"] == "Counted from each account's public posts"


def test_urls_and_handles():
    assert social.linkedin_url("https://uk.linkedin.com/company/Acme-Inc/about/") == "https://www.linkedin.com/company/acme-inc"
    assert social.linkedin_url("https://example.com") is None
    assert social.x_handle("https://twitter.com/Acme_HQ?lang=en") == "acme_hq"
    assert social.x_handle("@acme") == "acme" and social.x_handle("x.com/intent/tweet") is None


class FakeClaude:
    """Answers the social read the way the model did on a real run: "Acme (acme.test)" for Acme."""

    async def create(self, **kw):
        accounts = [{**a, "company": "Acme (acme.test)"} if a["company"] == "Acme" else a for a in ACCOUNTS]
        text = json.dumps({"accounts": accounts, "videos": [{"company": "Acme (acme.test)", "found": False, "where": "",
                                                             "url": "", "views_or_engagement": ""}]})

        from types import SimpleNamespace

        return SimpleNamespace(content=[{"type": "text", "text": text}], cost=Decimal("0.1"), stop_reason="end_turn")


async def test_the_social_read_puts_back_the_company_names_and_counts(apify):
    from app.agent.opportunities import read_social

    comps = [{"name": "Routeco", "domain": "routeco.test"}]
    social_read, cost = await read_social(FakeClaude(), "Acme", "acme.test", comps,
                                          {"routeco.test": {"socials": {"x": "RouteCo"}}})
    assert {a["company"] for a in social_read["accounts"]} == {"Acme", "Routeco"}
    assert social_read["videos"][0]["company"] == "Acme"
    rows = social_rows(social_read, "Acme", comps)
    li = next(r for r in rows if r["key"] == "social_linkedin")
    assert li["you"]["display"].startswith("2 posts · 17 likes and comments (3 in 90 days")
    x = next(r for r in rows if r["key"] == "social_x")
    assert x["others"][0]["display"].startswith("1 post · 8 likes and comments (1 in 90 days, last 3 days ago")  # linked from its site
    assert cost > Decimal("0.1")


async def test_profiles_a_site_links_to_are_used_and_blank_ones_mean_none_found(apify):
    """Real run: the model left Zycus's X blank though zycus.com links @Zycus, and left Kenway's
    LinkedIn blank because it couldn't be sure the page was Kenway's."""
    from app.agent.opportunities import read_social

    class Blank(FakeClaude):
        async def create(self, **kw):
            from types import SimpleNamespace

            accounts = [{"company": "Acme", "who": "company", "name": "Acme", "platform": "linkedin", "url": "",
                         "coverage": "blocked", "posts_30d": None, "engagement_30d": None, "note": "Not sure"},
                        {"company": "Routeco", "who": "company", "name": "Routeco", "platform": "x", "url": "",
                         "coverage": "blocked", "posts_30d": None, "engagement_30d": None, "note": ""}]
            return SimpleNamespace(content=[{"type": "text", "text": json.dumps({"accounts": accounts, "videos": []})}],
                                   cost=Decimal("0.1"), stop_reason="end_turn")

    comps = [{"name": "Routeco", "domain": "routeco.test"}]
    sites = {"routeco.test": {"socials": {"x": "RouteCo", "linkedin": "linkedin.com/company/acme"}}}
    social_read, _ = await read_social(Blank(), "Acme", "acme.test", comps, sites)
    rows = {r["key"]: r for r in social_rows(social_read, "Acme", comps)}
    assert rows["social_x"]["others"][0]["display"].startswith("1 post · 8 likes and comments")
    assert rows["social_linkedin"]["you"]["display"] == "No account found"
    assert rows["social_linkedin"]["others"][0]["display"].startswith("2 posts · 17 likes and comments")


async def test_linkedin_pages_found_by_name_only_when_clearly_theirs(apify):
    pages, cost = await social.find_linkedin_pages([("Arkestro", "arkestro.com"), ("Kenway", "kenwayai.co"),
                                                    ("Routeco", "routeco.test")])
    assert pages == {"Arkestro": "https://www.linkedin.com/company/arkestro",  # its website is arkestro.com
                     "Kenway": "https://www.linkedin.com/company/kenwayai"}  # no website listed; address is kenwayai
    assert apify["inputs"]["harvestapi~linkedin-company"] == {"searches": ["Arkestro", "Kenway", "Routeco"]}
    assert cost == Decimal("0.001") + Decimal("0.004") * 3


def test_rhythm_shows_bursts_and_stalls():
    """Posted a lot two months ago, then stopped: the gap and the last post say so."""
    burst = [{"at": ago(d)} for d in (60, 59, 58, 57, 55)]
    r = social.rhythm(burst, NOW)
    assert (r["posts_90d"], r["last_post_days_ago"], r["longest_gap_days"]) == (5, 55, 55)
    assert social.rhythm_text({**r, "coverage": "verified"}) == "5 in 90 days, last 55 days ago, longest gap 55 days"
    assert social.rhythm([], NOW) == {"posts_90d": 0, "last_post_days_ago": None, "longest_gap_days": 90}
