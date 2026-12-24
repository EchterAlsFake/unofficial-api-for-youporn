from __future__ import annotations

from base_api import paginated_stream, PageInfo, validate_pagination
from base_api.modules.pagination import linked_page

import re
from functools import partial
import json
import asyncio
import logging
import argparse
from http.cookiejar import CookieJar
from urllib.parse import unquote, quote_plus, urljoin

from youporn_api.modules import errors as provider_errors
from youporn_api.modules.account import (
    ORIGIN, AccountReader, SessionCookies, dashboard_page, dashboard_rows,
    history_rows, profile_path,
)
from base_api import replace_url_path, update_url_query
from urllib.parse import urlsplit
from base_api import profile_base_url
from base_api.modules.provider import fetch_content, download_errors, prepare_download_config
from base_api.modules.logger import configure_app_logging, get_logger

from base_api.modules.static_functions import str_to_bool

from dataclasses import dataclass
from curl_cffi import AsyncSession
from selectolax.lexbor import LexborHTMLParser
from typing import AsyncGenerator, ClassVar, Literal
from base_api.modules.type_hints import DownloadReport
from base_api.modules.config import IteratorConfig, RuntimeConfig
from base_api import (
    BaseCore,
    BaseMedia,
    DownloadConfigHLS,
    DownloadConfigRAW,
    ErrorAction,
    ErrorMode,
    Helper,
    MediaLoadError,
    MediaLoadErrors,
    RetryPolicy,
    ScrapeErrorContext,
    ScrapeResult,
    media_field,
    make_iterator_config,
    is_resource_gone,
    default_on_error,
    scrape_stream,
)

from youporn_api.modules.consts import (extractor_html, region_locked_pattern, headers, build_master_playlist,
                                        pick_best_mp4)
from youporn_api.modules.errors import (VideoUnavailable, NetworkError, ProxyError, BotDetection, UnknownNetworkError,
                                        RegionBlocked, DownloadFailed)


logger = get_logger(__name__)


_contains_resource_gone = is_resource_gone
on_error = default_on_error


async def get_html_content(core: BaseCore, url: str, *, owner=None) -> str:
    return await fetch_content(core, url, logger=logger, owner=owner,
                               error_types=provider_errors, not_found_error=VideoUnavailable)


@dataclass(slots=True, kw_only=True)
class BaseProfile(BaseMedia):

    def __post_init__(self):
        profile_base_url(self.url, depth=2)

    url: str
    core: BaseCore
    name: str | None = media_field("html")
    avatar: str | None = media_field("html")
    banner: str | None = media_field("html")
    description: str | None = media_field("html")

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self) -> dict[str, object]:
        logger.info(f"Loading {self.__class__.__name__} HTML from {self.url}")
        html_content = await get_html_content(core=self.core, url=self.url, owner=self)
        logger.debug(f"Received HTML Content for: {self.url}")
        return await asyncio.to_thread(self._extract_data, html_content)

    def _extract_common_header(self, parser: LexborHTMLParser) -> dict:
        entity_name = self.__class__.__name__.lower()
        name_node = parser.css_first("h1.name-title") or parser.css_first("h1")
        if name_node:
            name = name_node.text(strip=True).replace("Subscribe", "").strip()
        elif btn := parser.css_first("button.js_subscribe_btn[data-entityname]"):
            name = btn.attributes.get("data-entityname")
        else:
            logger.error("Failed to extract name from %s page: %s", entity_name, self.url)
            name = None

        avatar_img = (
            parser.css_first("div.header-banner-wrapper div.avatar-wrapper img")
            or parser.css_first("div.header-banner-wrapper div.logo-wrapper img")
            or parser.css_first("img.userAvatar")
        )
        avatar = (avatar_img.attributes.get("data-src") or avatar_img.attributes.get("src")) if avatar_img else None
        if not avatar:
            logger.error("Failed to extract avatar from %s page: %s", entity_name, self.url)

        banner_img = parser.css_first("div.header-banner-wrapper div.banner-wrapper img")
        banner = (banner_img.attributes.get("data-src") or banner_img.attributes.get("src")) if banner_img else None
        if not banner:
            logger.error("Failed to extract banner from %s page: %s", entity_name, self.url)

        desc_node = parser.css_first("div.profile-bio.channel-description") or parser.css_first("div.profile-bio")
        description = desc_node.text(strip=True) if desc_node else None
        if not description:
            logger.error("Failed to extract description from %s page: %s", entity_name, self.url)

        return {
            "name": name,
            "avatar": avatar,
            "banner": banner,
            "description": description,
        }

    def _extract_stats_bar(self, parser: LexborHTMLParser) -> dict[str, str]:
        stats = {}
        info_box = parser.css_first("div.main-stats-bar")
        if info_box:
            for stat in info_box.css("li.info-stat"):
                label_node = stat.css_first("p.info-stat-label")
                data_node = stat.css_first("p.info-stat-data")
                if label_node and data_node:
                    label = label_node.text(strip=True).lower()
                    val = data_node.text(strip=True)
                    if "rank" in label:
                        stats["rank"] = val
                    elif "view" in label:
                        stats["views"] = val
                    elif "subscriber" in label:
                        stats["subscribers"] = val
                    elif "video" in label:
                        stats["videos"] = val

            data_elements = info_box.css("p.info-stat-data")
            if "rank" not in stats and len(data_elements) > 0:
                stats["rank"] = data_elements[0].text(strip=True)
            if "views" not in stats and len(data_elements) > 1:
                stats["views"] = data_elements[1].text(strip=True)
            if "subscribers" not in stats and len(data_elements) > 2:
                stats["subscribers"] = data_elements[2].text(strip=True)
            if "videos" not in stats and len(data_elements) > 3:
                stats["videos"] = data_elements[3].text(strip=True)
        else:
            logger.error("Failed to find main-stats-bar on %s page: %s", self.__class__.__name__.lower(), self.url)
        return stats

    def videos(
        self,
        pages: int | str = 1,
        iterator_config: IteratorConfig | None = None,
        *,
        start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        base_url = self.resolved_url or self.url
        page_url = lambda page: update_url_query(base_url, page=page)
        if iterator_config is None:
            iterator_config = make_iterator_config()
        return paginated_stream(
            core=self.core,
            constructor=Video,
            item_extractor=partial(extractor_html, base_url=base_url),
            iterator_config=iterator_config,
            page_url=page_url,
            pages=pages,
            start_page=start_page,
            page_info=lambda content, page, rows: _pagination_info(
                content, page, rows, page_url=page_url
            ),
        )


@dataclass(slots=True, kw_only=True)
class Channel(BaseProfile):
    channel_rank: str | None = media_field("html")
    total_videos_count: str | None = media_field("html")
    channel_view_count: str | None = media_field("html")
    channel_subscribers_count: str | None = media_field("html")
    channel_id: str | None = media_field("html")
    join_url: str | None = media_field("html")

    @property
    def rank(self) -> str | None:
        return self.channel_rank

    @property
    def view_count(self) -> str | None:
        return self.channel_view_count

    @property
    def subscribers_count(self) -> str | None:
        return self.channel_subscribers_count

    @property
    def entity_id(self) -> str | None:
        return self.channel_id

    def _extract_data(self, html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)
        common = self._extract_common_header(parser)
        stats = self._extract_stats_bar(parser)

        channel_rank = stats.get("rank")
        channel_view_count = stats.get("views")
        channel_subscribers_count = stats.get("subscribers")
        total_videos_count = stats.get("videos")

        if not channel_rank:
            logger.error("Failed to extract channel_rank from channel page: %s", self.url)
        if not channel_view_count:
            logger.error("Failed to extract channel_view_count from channel page: %s", self.url)
        if not channel_subscribers_count:
            logger.error("Failed to extract channel_subscribers_count from channel page: %s", self.url)
        if not total_videos_count:
            logger.error("Failed to extract total_videos_count from channel page: %s", self.url)

        btn = parser.css_first("button.js_subscribe_btn")
        channel_id = btn.attributes.get("data-entityid") if btn else None
        if not channel_id:
            if modal := parser.css_first("v-channel-flag-modal[item-id]"):
                channel_id = modal.attributes.get("item-id")
        if not channel_id:
            logger.error("Failed to extract channel_id from channel page: %s", self.url)

        join_btn = parser.css_first("button.join-us a.join-wrapper") or parser.css_first("a.join-wrapper")
        join_url = join_btn.attributes.get("href") if join_btn else None
        if not join_url:
            logger.error("Failed to extract join_url from channel page: %s", self.url)

        return {
            **common,
            "channel_rank": channel_rank,
            "total_videos_count": total_videos_count,
            "channel_view_count": channel_view_count,
            "channel_subscribers_count": channel_subscribers_count,
            "channel_id": channel_id,
            "join_url": join_url,
        }


@dataclass(slots=True, kw_only=True)
class Collection(BaseMedia):

    def __post_init__(self):
        profile_base_url(self.url, depth=3)

    url: str
    core: BaseCore
    name: str | None = media_field("html")
    rating: str | None = media_field("html")
    total_videos_count: str | None = media_field("html")
    view_count: str | None = media_field("html")
    last_updated: str | None = media_field("html")

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self) -> dict[str, object]:
        logger.info(f"Loading Collection HTML from {self.url}")
        html_content = await get_html_content(core=self.core, url=self.url, owner=self)
        data = await asyncio.to_thread(self._extract_data, html_content)
        logger.debug("Finished extracting attributes for Collection")
        return data

    @staticmethod
    def _extract_data(html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)

        def text(selector):
            node = parser.css_first(selector)
            return node.text(strip=True) if node else None

        heading = text("div.top-section h4")
        name = heading.replace("Collection:", "").strip() if heading else None
        rating = text("div.featureCollectionRating")
        total_videos_count = text("p.collection-videos-count")
        view_count = text("div.top-section li:nth-child(2) p")
        last_updated = text("li.lastUpdated > p")
        return {
            "name": name,
            "rating": rating,
            "total_videos_count": total_videos_count,
            "view_count": view_count,
            "last_updated": last_updated
        }

    def videos(
        self,
        pages: int | str = 1,
        iterator_config: IteratorConfig | None = None,
        *,
        start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        url = self.resolved_url or self.url
        page_url = lambda page: update_url_query(url, page=page)
        if iterator_config is None:
            iterator_config = make_iterator_config()
        return paginated_stream(
            core=self.core,
            constructor=Video,
            item_extractor=partial(extractor_html, base_url=url),
            iterator_config=iterator_config,
            page_url=page_url,
            pages=pages,
            start_page=start_page,
            page_info=lambda content, page, rows: _pagination_info(
                content, page, rows, page_url=page_url
            ),
        )


@dataclass(slots=True, kw_only=True)
class Pornstar(BaseProfile):
    profile_info: dict | None = media_field("html")
    pornstar_id: str | None = media_field("html")
    pornstar_rank: str | None = media_field("html")
    subscribers_count: str | None = media_field("html")
    view_count: str | None = media_field("html")
    official_site: str | None = media_field("html")
    more_of_me: str | None = media_field("html")
    featured_in: list[str] | None = media_field("html")

    @property
    def rank(self) -> str | None:
        return self.pornstar_rank

    @property
    def pornstar_subscribers_count(self) -> str | None:
        return self.subscribers_count

    @property
    def pornstar_view_count(self) -> str | None:
        return self.view_count

    @property
    def entity_id(self) -> str | None:
        return self.pornstar_id

    def _extract_data(self, html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)
        common = self._extract_common_header(parser)
        stats = self._extract_stats_bar(parser)

        pornstar_rank = stats.get("rank")
        if not pornstar_rank:
            logger.error("Failed to extract pornstar_rank from pornstar page: %s", self.url)

        view_count = stats.get("views")
        if not view_count:
            logger.error("Failed to extract view_count from pornstar page: %s", self.url)

        subscribers_count = stats.get("subscribers")
        if not subscribers_count:
            logger.error("Failed to extract subscribers_count from pornstar page: %s", self.url)

        btn = parser.css_first("button.js_subscribe_btn")
        pornstar_id = btn.attributes.get("data-entityid") if btn else None
        if not pornstar_id:
            if match := re.search(r"button_pornstar_(\d+)", html_content):
                pornstar_id = match.group(1)
        if not pornstar_id:
            logger.error("Failed to extract pornstar_id from pornstar page: %s", self.url)

        official_site_node = parser.css_first("div.main-stats-bar a.social-link") or parser.css_first("a.social-link")
        official_site = official_site_node.attributes.get("href") if official_site_node else None

        more_node = parser.css_first("div.profile-more-of-me a")
        more_of_me = None
        if more_node and (href := more_node.attributes.get("href")):
            if href.startswith("/redirect/"):
                more_of_me = unquote(href.removeprefix("/redirect/"))
            else:
                more_of_me = href

        featured_in = list(dict.fromkeys(
            a.text(strip=True)
            for a in parser.css("div.known-for-wrapper a")
            if a.text(strip=True)
        ))

        profile_info = {}
        if ul_profile := parser.css_first("ul.profile-info"):
            for tag in ul_profile.css("li.info-stat"):
                label_node = tag.css_first("p.info-stat-label")
                data_node = tag.css_first("p.info-stat-data")
                if label_node and data_node:
                    profile_info[label_node.text(strip=True)] = data_node.text(strip=True)
                else:
                    stuff = tag.css("p")
                    if len(stuff) >= 2:
                        profile_info[stuff[0].text(strip=True)] = stuff[1].text(strip=True)

        return {
            **common,
            "profile_info": profile_info,
            "pornstar_id": pornstar_id,
            "pornstar_rank": pornstar_rank,
            "subscribers_count": subscribers_count,
            "view_count": view_count,
            "official_site": official_site,
            "more_of_me": more_of_me,
            "featured_in": featured_in,
        }


@dataclass(kw_only=True, slots=True)
class User(BaseMedia):
    url: str
    core: BaseCore
    name: str | None = media_field("html")
    collection_urls: list[str] | None = media_field("html")

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self) -> dict[str, object]:
        logger.info(f"Loading User HTML from {self.url}")
        html_content = await get_html_content(core=self.core, url=self.url, owner=self)
        return await asyncio.to_thread(self._extract_data, html_content)

    @staticmethod
    def _extract_data(html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)
        heading = parser.css_first("h1.name-title")
        name = heading.text(strip=True) if heading else None

        container = parser.css_first("ul.playlists_list")
        _collections = container.css("li.playlists-container") if container else []
        urls = []

        for collection_container in _collections:
            link = collection_container.css_first("a[href]")
            if link and (href := link.attributes.get("href")):
                urls.append(urljoin("https://www.youporn.com", href))

        return {
            "name": name,
            "collection_urls": urls
        }

    async def get_collections(self, load_html: bool = True) -> AsyncGenerator[Collection, None]:
        collection_urls = await self.get_field("collection_urls")
        logger.info("Getting collections for User: %s", self.url)
        for collection_url in collection_urls:
            collection = Collection(url=collection_url, core=self.core)
            if load_html:
                await collection.load_sources("html")
            yield collection


@dataclass(slots=True, kw_only=True)
class Video(BaseMedia):
    url: str
    core: BaseCore
    title: str | None = media_field("html")
    publish_date: str | None = media_field("html")
    length: str | None = media_field("html")
    rating: str | None = media_field("html")
    views: str | None = media_field("html")
    thumbnail: str | None = media_field("html")
    categories: list[str] | None = media_field("html")
    tags: list[str] | None = media_field("html")
    m3u8_base_url: str | None = media_field("playback")
    author_link: str | None = media_field("html")
    pornstars_urls: list[str] | None = media_field("html")
    performers: list[dict] | None = media_field("html")

    # Reported on the favorites dashboard.
    is_private: bool | None = None

    # Available from HTML or iterator
    uploader_id: str | None = media_field("html", default=None)
    uploader_status: str | None = None
    uploader_type: str | None = media_field("html", default=None)
    uploader_name: str | None = media_field("html", default=None)
    video_id: str | None = media_field("html", default=None)

    # You don't need this
    variants_url: str | None = media_field("html")
    is_hls: bool | None = media_field("playback")

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html", "playback": "_load_playback"}

    def __post_init__(self):
        match = re.match(r"/embed/(\d+)(?:/|$)", urlsplit(self.url).path)
        if match:
            self.url = replace_url_path(self.url, f"/watch/{match.group(1)}/")

    async def _load_html(self) -> dict[str, object]:

        logger.info(f"Loading Video HTML from {self.url}")
        html_content = await get_html_content(core=self.core, url=self.url, owner=self)

        if region_locked_pattern.search(html_content):
            logger.warning(f"Video {self.url} is region blocked")
            raise RegionBlocked(f"The Video: {self.url} is not available in your region!")

        data = await asyncio.to_thread(self._extract_data, html_content)
        data["variants_url"] = await asyncio.to_thread(self._extract_variants_url, html_content)
        return data

    async def _load_playback(self) -> dict[str, object]:
        variants_url = await self.get_field("variants_url")
        m3u8_base_url = None
        is_hls = None

        if not variants_url:
            logger.error("Failed to extract variants URL for video %s", self.url)
        else:
            try:
                variants_json_str = await get_html_content(core=self.core, url=variants_url, owner=self)
                variants = json.loads(variants_json_str)

                try:
                    m3u8_base_url = build_master_playlist(variants)
                    is_hls = True
                    logger.debug(f"Video {self.url} is using HLS stream")

                except ValueError:
                    logger.warning("Failed to build HLS playlist for %s; trying MP4 variants from %s", self.url, variants_url, exc_info=True)
                    m3u8_base_url = pick_best_mp4(variants)
                    is_hls = False
                    logger.debug(f"Video {self.url} is using raw MP4 stream", exc_info=True)
            except Exception as e:
                logger.exception("Failed to load video stream variants for %s: %s", self.url, e)

        return {"m3u8_base_url": m3u8_base_url, "is_hls": is_hls}

    @staticmethod
    def _extract_variants_url(html_content: str) -> str | None:
        """Runs in a background thread to prevent regex from blocking the async loop."""
        media_definitions_match = re.search(r'mediaDefinition:\s*(.*?)\s*poster:', html_content,
                                            re.DOTALL | re.IGNORECASE)
        if media_definitions_match:
            url_match = re.search(r'videoUrl":"(.*?)"', media_definitions_match.group(1))
            if url_match:
                return url_match.group(1).replace('\\', '')

        alt_match = re.search(r'"mediaDefinitions":\s*\[.*?"videoUrl":"(.*?)".*?\]', html_content, re.DOTALL)
        if alt_match:
            return alt_match.group(1).replace('\\', '')

        return None

    def _extract_data(self, html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)

        title_node = parser.css_first("h1.videoTitle.tm_videoTitle") or parser.css_first("h1.videoTitle")
        if title_node:
            title = title_node.text(strip=True)
        else:
            logger.error("Failed to extract title from video page: %s", self.url)
            title = None

        length = None
        if match := re.search(r'"video_duration":\s*"(\d+)"', html_content):
            length = match.group(1)
        elif match := re.search(r'mainRoll:.*?duration:\s*[\'"](\d+)[\'"]', html_content, re.DOTALL):
            length = match.group(1)
        elif match := re.search(r'"duration":\s*"PT(\d+)S"', html_content):
            length = match.group(1)
        elif dur_node := parser.css_first("span.mgp_duration"):
            length = dur_node.text(strip=True)

        if not length:
            logger.error("Failed to extract length from video page: %s", self.url)

        rating_node = parser.css_first("span.tm_rating_percent")
        if rating_node:
            rating = rating_node.text(strip=True)
        else:
            logger.error("Failed to extract rating from video page: %s", self.url)
            rating = None

        views_node = parser.css_first("span.infoValue.tm_infoValue")
        if views_node:
            views = views_node.text(strip=True)
        else:
            logger.error("Failed to extract views from video page: %s", self.url)
            views = None

        publish_date_node = parser.css_first("span.publishedDate")
        if publish_date_node:
            publish_date = publish_date_node.text(strip=True)
        else:
            logger.error("Failed to extract publish_date from video page: %s", self.url)
            publish_date = None

        author_node = parser.css_first("div.submitByLink > a")
        if author_node and (href := author_node.attributes.get("href")):
            author_link = f"https://www.youporn.com{href}" if href.startswith("/") else href
        else:
            logger.error("Failed to extract author_link from video page: %s", self.url)
            author_link = None

        thumbnail = None
        if match := re.search(r"poster:\s*['\"](.*?)['\"]", html_content):
            thumbnail = match.group(1)
        elif match := re.search(r'"image_url":\s*"(.*?)"', html_content):
            thumbnail = match.group(1).replace(r"\/", "/")
        elif poster_img := parser.css_first("img.videoElementPoster"):
            thumbnail = poster_img.attributes.get("src")

        if not thumbnail:
            logger.error("Failed to extract thumbnail from video page: %s", self.url)

        categories = [
            c.text(strip=True)
            for c in (parser.css("div.js_categoriesWrapper a.categories-tags") or parser.css("a.categories-tags"))
            if c.text(strip=True)
        ]

        wrapper = parser.css_first("div.js_categoriesWrapper") or parser.css_first("div.video-tags-carousel")
        tags = [
            t.text(strip=True)
            for t in (wrapper.css("a[href*='/porntags/'], a[href*='/tags/']") if wrapper else parser.css("a.bubble-porntag[href*='/porntags/']"))
            if t.text(strip=True)
        ]

        pornstars_ = parser.css("a.metaDataPornstarLink.tm_pornstar_link") or parser.css("div#metaDataPornstarInfo a")
        urls = [href for p in pornstars_ if (href := p.attributes.get("href"))]
        performers = [{"name": p.text(strip=True), "url": href} for p in pornstars_
                      if p.text(strip=True) and (href := p.attributes.get("href"))]

        video_id = self.video_id
        if not video_id:
            if v_node := (parser.css_first("[data-video-id]") or parser.css_first("[data-videoid]")):
                video_id = v_node.attributes.get("data-video-id") or v_node.attributes.get("data-videoid")
            elif match := re.search(r'videoId\s*=\s*(\d+)', html_content):
                video_id = match.group(1)
            elif match := re.search(r'/watch/(\d+)', getattr(self, "url", "")):
                video_id = match.group(1)

        btn = parser.css_first("button.js_subscribe_btn")
        uploader_id = self.uploader_id or (btn.attributes.get("data-entityid") if btn else None)
        uploader_name = (
            self.uploader_name
            or (author_node.text(strip=True) if author_node else None)
            or (btn.attributes.get("data-entityname") if btn else None)
        )
        uploader_type = self.uploader_type or (btn.attributes.get("data-entitytype") if btn else None)
        if not uploader_type and author_link:
            if "/channel/" in author_link:
                uploader_type = "channel"
            elif "/pornstar/" in author_link:
                uploader_type = "pornstar"
            elif "/amateur/" in author_link:
                uploader_type = "amateur"

        return {
            "title": title,
            "length": length,
            "rating": rating,
            "views": views,
            "publish_date": publish_date,
            "author_link": author_link,
            "thumbnail": thumbnail,
            "categories": categories,
            "tags": tags,
            "pornstars_urls": urls,
            "performers": performers,
            "video_id": video_id,
            "uploader_id": uploader_id,
            "uploader_name": uploader_name,
            "uploader_type": uploader_type,
        }


    @property
    async def pornstars(self, html: bool = True) -> AsyncGenerator[Pornstar, None]:
        pornstars_urls = await self.get_field("pornstars_urls") or []
        logger.info("Getting pornstars for Video: %s", self.url)
        for url in pornstars_urls:
            star_url = url if url.startswith("http") else f"https://www.youporn.com{url}"
            star = Pornstar(url=star_url, core=self.core)
            if html:
                await star.load_sources("html")
            yield star

    @download_errors(DownloadFailed)
    async def download(self, configuration: DownloadConfigHLS, backup_configuration: DownloadConfigRAW | None = None
                       ) -> bool | DownloadReport:
        await self.load_fields("title", "m3u8_base_url", "is_hls")
        if not self.m3u8_base_url:
            raise DownloadFailed(f"Download failed for {self.url}: No stream URL available")
        config = prepare_download_config(configuration, self.title)
        config_backup = (prepare_download_config(backup_configuration, self.title)
                         if backup_configuration is not None else None)
        logger.info(f"Starting download for video: {self.title or self.url}")
        config.m3u8_base_url = self.m3u8_base_url

        if not self.is_hls:
            assert isinstance(config_backup, DownloadConfigRAW), """
            The video you choose to download does not have an HLS stream. I tried falling back to raw video
            downloading over direct download links, but you did not provide a configuration for this case.

            Please supply a DownloadConfigRAW for the 'back_configuration' argument in this download function.
            Thanks :)
            """
            logger.info(f"Falling back to legacy download for video: {self.title or self.url}")
            return await self.core.legacy_download(configuration=config_backup, url=self.m3u8_base_url)

        return await self.core.download(configuration=config)

    async def author(self, load_html: bool = True) -> Pornstar | Channel:
        link = await self.get_field("author_link")
        if not isinstance(link, str):
            raise ValueError(f"No author link found for {self.url}")
        logger.info("Fetching author for video %s: %s", self.url, link)
        if "channel" in link:
            channel = Channel(url=link, core=self.core)
            if load_html:
                await channel.load_sources("html")
            return channel

        else:
            pornstar = Pornstar(url=link, core=self.core)
            if load_html:
                await pornstar.load_sources("html")
            return pornstar


class Account:
    """Read the signed-in user's dashboard with their YouPorn session cookies."""

    def __init__(self, core: BaseCore, cookies: SessionCookies):
        self._reader = AccountReader(core, cookies)

    async def verify_session(self) -> None:
        """Check the signed-in profile without loading any personal listings."""
        profile_path(await self._reader.fetch_text(ORIGIN + "/"))

    def copy_session_cookies(self) -> CookieJar:
        """Return a scoped copy for callers that manage session storage."""
        return self._reader.copy_cookies()

    def clear_session(self) -> None:
        """Remove cookies from this handle and the media objects it issued."""
        self._reader.clear_cookies()

    async def _dashboard(self, tabs, pages, iterator_config, start_page):
        path = profile_path(await self._reader.fetch_text(ORIGIN + "/"))
        for tab, selection, model in tabs:
            base = f"{ORIGIN}{path}{tab}-data/"

            def numbered_url(page):
                return update_url_query(base, f=selection, page=page)

            stream = paginated_stream(
                core=self._reader, constructor=model,
                item_extractor=partial(dashboard_rows, tab=tab),
                page_info=dashboard_page, page_url=numbered_url, verify_first=True,
                pages=pages, start_page=start_page,
                iterator_config=iterator_config or make_iterator_config(load_specific_sources=()),
            )
            async with stream:
                async for result in stream:
                    yield result

    def get_collections(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None,
        *, start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Collection], None]:
        validate_pagination(pages, start_page)
        return self._dashboard([("collections", "my", Collection)], pages, iterator_config, start_page)

    def get_favorites(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None,
        *, start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        return self._dashboard([("videos", "favorited", Video)], pages, iterator_config, start_page)

    def get_subscriptions(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None,
        *, start_page: int = 1, kind: Literal["all", "pornstars", "channels"] = "all",
    ) -> AsyncGenerator[ScrapeResult[Pornstar | Channel], None]:
        """Yield subscribed performers, then channels. Page limits apply per tab."""
        validate_pagination(pages, start_page)
        if kind not in {"all", "pornstars", "channels"}:
            raise ValueError("kind must be 'all', 'pornstars', or 'channels'")
        tabs = [(tab, "recent", model) for tab, model in (("pornstars", Pornstar), ("channels", Channel))
                if kind in {"all", tab}]
        return self._dashboard(tabs, pages, iterator_config, start_page)

    def get_history(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None,
        *, start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        url = ORIGIN + "/watch-history/"

        def page_url(page):
            return url if page == 1 else update_url_query(url, page=page)

        return paginated_stream(
            core=self._reader, constructor=Video, item_extractor=history_rows,
            iterator_config=iterator_config or make_iterator_config(load_specific_sources=()),
            page_url=page_url, page_info=partial(linked_page, page_url=page_url),
            pages=pages, start_page=start_page, verify_first=True,
        )


class Client:
    def __init__(self, core: BaseCore | None = None):
        if core is None:
            core = BaseCore()
        self.core = core
        self.account: Account | None = None
        self.core.initialize_session()
        assert isinstance(self.core.session, AsyncSession)
        self.core.session.headers.update(headers)

    def get_account(self, cookies: SessionCookies) -> Account:
        self.account = Account(self.core, cookies)
        return self.account

    async def get_video(self, url: str, load_html: bool = True, *, load_playback: bool = True) -> Video:
        """Return page metadata first when load_playback is false. Downloads resolve it lazily."""
        video = Video(url=url, core=self.core)
        if load_html:
            await video.load_sources("html")
            if load_playback:
                await video.load_sources("playback")
        return video

    async def get_pornstar(self, url: str, load_html: bool = True) -> Pornstar:
        pornstar = Pornstar(url=url, core=self.core)
        if load_html:
            await pornstar.load_sources("html")
        return pornstar

    async def get_channel(self, url: str, load_html: bool = True) -> Channel:
        channel = Channel(url=url, core=self.core)
        if load_html:
            await channel.load_sources("html")
        return channel

    async def get_collection(self, url: str, load_html: bool = True) -> Collection:
        collection = Collection(url=url, core=self.core)
        if load_html:
            await collection.load_sources("html")
        return collection

    def search_videos(
        self,
        query: str,
        pages: int | str = 1,
        filter_relevance: Literal["views", "rating", "date", "duration"] | None = None,
        filter_duration_minimum: Literal["10", "20", "30", "40", "50", "60"]
        | None = None,
        filter_duration_maximum: Literal["10", "20", "30", "40", "50", "60"]
        | None = None,
        filter_resolution: Literal["VR", "HD"] | None = None,
        iterator_config: IteratorConfig | None = None,
        *,
        start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        query = quote_plus(query)
        res = ""
        min_minutes = ""
        max_minutes = ""
        query = f"query={query}&"
        filter = "/search/?"
        if filter_relevance:
            filter = f"/search/{filter_relevance}/?"
        if filter_resolution:
            res = f"res={filter_resolution}&"
        if filter_duration_minimum:
            min_minutes = f"min_minutes={filter_duration_minimum}&"
        if filter_duration_maximum:
            max_minutes = f"max_minutes={filter_duration_maximum}&"
        page_url = lambda page: (
            f"https://www.youporn.com{filter}{query}{res}{min_minutes}{max_minutes}page={page}"
        )
        if iterator_config is None:
            iterator_config = make_iterator_config()
        return paginated_stream(
            core=self.core,
            constructor=Video,
            item_extractor=extractor_html,
            iterator_config=iterator_config,
            page_url=page_url,
            pages=pages,
            start_page=start_page,
            page_info=lambda content, page, rows: _pagination_info(
                content, page, rows, page_url=page_url
            ),
        )


def _pagination_info(content, page, rows, *, page_url):
    return linked_page(content, page, rows, page_url=page_url)


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="YouPorn API Command Line Interface")
    parser.add_argument("--download", metavar="URL", type=str, help="URL to download from")
    parser.add_argument("--quality", metavar="best|half|worst", type=str, default="best", help="The video quality (best, half, worst)")
    parser.add_argument("--file", metavar="FILE", type=str, help="(Optional) Specify a file with URLs (separated with new lines)")
    parser.add_argument("--output", metavar="DIR", type=str, required=True, help="The output path (with filename or directory)")
    parser.add_argument("--no-title", metavar="True,False", type=str, nargs="?", const="True", default="False",
                        help="Whether to apply video title automatically to output path or not")
    return parser


async def run_main(args_list: list[str] | None = None):
    parser = create_parser()
    args = parser.parse_args(args_list)
    no_title = str_to_bool(args.no_title) if isinstance(args.no_title, str) else bool(args.no_title)
    config = DownloadConfigHLS(quality=args.quality, path=args.output, no_title=no_title)
    raw_config = DownloadConfigRAW(quality=args.quality, path=args.output, no_title=no_title)

    urls: list[str] = []
    if args.download:
        urls.append(args.download)
    if args.file:
        with open(args.file, "r") as f:
            urls.extend([line.strip() for line in f if line.strip()])

    if not urls:
        parser.print_help()
        return

    async with BaseCore(RuntimeConfig()) as core:
        client = Client(core=core)
        for url in urls:
            print(f"Fetching video information for: {url}")
            try:
                video = await client.get_video(url, load_html=True)
                title = getattr(video, "title", None) or url
                print(f"Starting download for: {title}")
                result = await video.download(configuration=config, backup_configuration=raw_config)
                if result is False or getattr(result, "status", None) == "failed":
                    raise DownloadFailed("Download did not complete")
                print(f"Download complete: {title}")
            except Exception as e:
                logger.exception("CLI failed while processing %s", url)
                print(f"Error downloading {url}: {e}")


def main():
    configure_app_logging(level=logging.INFO)
    try:
        asyncio.run(run_main())
    except KeyboardInterrupt:
        print("\nOperation cancelled by user.")


if __name__ == "__main__":
    main()

