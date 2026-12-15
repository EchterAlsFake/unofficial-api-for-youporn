"""Opt in with YOUPORN_TEST_BRAVE=1 to compare the API with your own dashboard."""

import os
from functools import partial
from urllib.parse import urljoin, urlsplit

import pytest
from base_api import BaseCore, LoginFailed
from selectolax.lexbor import LexborHTMLParser

from youporn_api import Client
from youporn_api.api import Channel, Collection, Pornstar, Video


ORIGIN = "https://www.youporn.com"


def brave_cookies():
    if os.environ.get("YOUPORN_TEST_BRAVE") != "1":
        pytest.skip("Set YOUPORN_TEST_BRAVE=1 to read YouPorn session cookies from Brave.")
    import browser_cookie3
    return browser_cookie3.brave(domain_name="youporn.com")


@pytest.mark.asyncio
@pytest.mark.parametrize(("tab", "selection", "model"), [
    ("collections", "my", Collection),
    ("videos", "favorited", Video),
    ("pornstars", "recent", Pornstar),
    ("channels", "recent", Channel),
])
async def test_dashboard(tab, selection, model):
    cookies = brave_cookies()
    async with BaseCore() as core:
        account = Client(core).get_account(cookies)
        home = await core.session.get(ORIGIN, cookies=cookies, discard_cookies=True)
        link = LexborHTMLParser(home.content).css_first("a.js_myCollection[href]")
        assert link is not None, "A signed-in YouPorn account is required."
        profile = urlsplit(link.attributes["href"]).path
        response = await core.session.get(
            f"{ORIGIN}{profile}{tab}-data/", params={"f": selection, "page": 1},
            cookies=cookies, discard_cookies=True,
        )
        payload = response.json()["data"]
        assert payload["success"] is True
        key = "link" if tab == "videos" else "url"
        expected = [urljoin(ORIGIN, row[key]) for row in payload["data"]]

        if tab == "collections":
            listing = account.get_collections
        elif tab == "videos":
            listing = account.get_favorites
        else:
            listing = partial(account.get_subscriptions, kind=tab)

        results = [result.unwrap() async for result in listing()]
        assert all(isinstance(item, model) for item in results)
        assert [item.url for item in results] == expected
        beyond = max(2, payload["pagination"]["totalPages"] + 1)
        assert not [result.unwrap() async for result in listing(start_page=beyond)]
        assert not core.session.cookies


@pytest.mark.asyncio
async def test_watch_history():
    cookies = brave_cookies()
    async with BaseCore() as core:
        account = Client(core).get_account(cookies)
        response = await core.session.get(
            ORIGIN + "/watch-history/", cookies=cookies, discard_cookies=True,
        )
        parser = LexborHTMLParser(response.content)
        assert parser.css_first('a[href="/logout/"]') is not None
        cards = parser.css("#js_watch-history article[data-video-id]")
        expected = [card.attributes["data-video-id"] for card in cards]
        videos = [result.unwrap() async for result in account.get_history()]
        assert all(isinstance(video, Video) for video in videos)
        assert [video.video_id for video in videos] == expected
        assert not core.session.cookies


@pytest.mark.asyncio
async def test_both_subscription_lists_with_cookie_mapping():
    cookies = brave_cookies()
    values = {cookie.name: cookie.value for cookie in cookies
              if cookie.domain.lstrip(".") in {"www.youporn.com", "youporn.com"}}
    async with BaseCore() as core:
        account = Client(core).get_account(values)
        expected = []
        for kind in ("pornstars", "channels"):
            expected.extend([r.unwrap().url async for r in account.get_subscriptions(kind=kind)])
        actual = [r.unwrap().url async for r in account.get_subscriptions()]
        assert actual == expected
        assert not core.session.cookies


@pytest.mark.asyncio
async def test_signed_out_dashboard():
    async with BaseCore() as core:
        account = Client(core).get_account({"platform": "pc"})
        with pytest.raises(LoginFailed):
            async for result in account.get_favorites():
                result.unwrap()
