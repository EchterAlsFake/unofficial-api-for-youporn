"""Offline checks for the URLs requested by the provider's listing streams."""

import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from youporn_api import api


class UrlHandlingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.core = await self.enterAsyncContext(api.BaseCore())
        self.listing_only = api.make_iterator_config(load_specific_sources=())

    async def listing_urls(self, stream, next_query):
        def card(number):
            return (
                f'<article class="video-box pc js_video-box js-pop" data-video-id="{number}" '
                f'aria-label="Example {number}"><a href="/watch/{number}/example/"></a></article>'
            )

        pages = [card(1) + f'<a href="?{urlencode(next_query)}">2</a>', card(2)]
        with patch.object(self.core, "fetch_text", AsyncMock(side_effect=pages)) as fetch:
            videos = [result.unwrap() async for result in stream]
        self.assertEqual(len(videos), fetch.await_count)
        return [call.args[0] for call in fetch.await_args_list]

    async def test_search_query_is_one_value(self):
        query = "a&b/# 日本"
        stream = api.Client(self.core).search_videos(query, pages=2, iterator_config=self.listing_only)
        urls = await self.listing_urls(stream, {"query": query, "page": 2})
        self.assertEqual(len(urls), 2)
        for page, url in enumerate(urls, 1):
            parts = urlsplit(url)
            self.assertEqual(parse_qs(parts.query), {"query": [query], "page": [str(page)]})
            self.assertFalse(parts.fragment)

    async def test_default_search_has_a_page(self):
        stream = api.Client(self.core).search_videos("test", iterator_config=self.listing_only)
        urls = await self.listing_urls(stream, {"query": "test", "page": 2})
        self.assertEqual(urls, ["https://www.youporn.com/search/?query=test&page=1"])

    async def test_filtered_profile_fetches_two_distinct_pages(self):
        media = api.Channel(
            url="https://de.youporn.com/channel/Example/duration/?quality=hd&page=9#videos",
            core=self.core,
        )
        stream = media.videos(pages=2, iterator_config=self.listing_only)
        urls = await self.listing_urls(stream, {"quality": "hd", "page": 2})
        self.assertEqual(
            urls,
            [
                "https://de.youporn.com/channel/Example/duration/?quality=hd&page=1",
                "https://de.youporn.com/channel/Example/duration/?quality=hd&page=2",
            ],
        )


if __name__ == "__main__":
    unittest.main()
