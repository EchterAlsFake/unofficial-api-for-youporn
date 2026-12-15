"""Authenticated reads of the YouPorn dashboard and its listing formats."""

import json
import re
from collections.abc import Mapping
from copy import copy
from http.cookiejar import CookieJar
from urllib.parse import parse_qs, urljoin, urlsplit

from base_api import BaseCore, LoginFailed, PageInfo
from base_api.modules.urls import FetchedText
from curl_cffi.requests import Cookies
from selectolax.lexbor import LexborHTMLParser

from youporn_api.modules.consts import extract_video_cards


ORIGIN = "https://www.youporn.com"
SessionCookies = CookieJar | Mapping[str, str]


class AccountReader:
    """Share the client's transport while keeping each account's cookies private."""

    def __init__(self, core: BaseCore, cookies: SessionCookies):
        self._core = core
        self._cookies = Cookies()
        if isinstance(cookies, CookieJar):
            for cookie in cookies:
                domain = cookie.domain.lstrip(".").lower()
                if domain in {"www.youporn.com", "youporn.com"} and not cookie.is_expired():
                    scoped = copy(cookie)
                    scoped.secure = True
                    self._cookies.jar.set_cookie(scoped)
        elif isinstance(cookies, Mapping):
            for name, value in cookies.items():
                self._cookies.set(name, value, domain="www.youporn.com", secure=True)
        if not self._cookies:
            raise LoginFailed("Supply YouPorn session cookies from a signed-in account.")

    def copy_cookies(self) -> CookieJar:
        jar = CookieJar()
        for cookie in self._cookies.jar:
            jar.set_cookie(copy(cookie))
        return jar

    def clear_cookies(self) -> None:
        self._cookies.clear()

    def __getattr__(self, name):
        # Media downloads and iterator configuration still belong to the supplied core.
        return getattr(self._core, name)

    async def fetch_text(self, url: str, *, method: str = "GET") -> str:
        parts = urlsplit(url)
        if (parts.scheme, parts.netloc) != ("https", "www.youporn.com"):
            return await self._core.fetch_text(url, method=method)
        self._core.initialize_session()
        await self._core.enforce_delay()
        # BaseCore flattens session cookies for requests to other hosts. Keep
        # credentials request-local, including Set-Cookie from private responses.
        session = self._core.session
        assert session is not None
        response = await session.request(
            method, url, cookies=self._cookies, discard_cookies=True
        )
        if response.status_code in {401, 403}:
            raise LoginFailed("YouPorn rejected the account session.")
        response.raise_for_status()
        return FetchedText(response.text, url=response.url)


def require_login(parser: LexborHTMLParser) -> None:
    if parser.css_first('a[href="/logout/"]') is None:
        raise LoginFailed("YouPorn did not recognize the session. Refresh the login cookies.")


def profile_path(content: str) -> str:
    parser = LexborHTMLParser(content)
    require_login(parser)
    link = parser.css_first("a.js_myCollection[href]")
    path = urlsplit(link.attributes["href"]).path if link else ""
    if not re.fullmatch(r"/user/[^/]+/", path):
        raise ValueError("YouPorn did not return the signed-in profile link.")
    return path


def history_rows(content: str):
    parser = LexborHTMLParser(content)
    require_login(parser)
    listing = parser.css_first("#js_watch-history")
    if listing is None:
        if parser.css_first(".noWatchHistory-wrapper") is not None:
            return []
        raise ValueError("YouPorn did not return the watch history.")
    return extract_video_cards(listing, ORIGIN)


def dashboard(content: str) -> dict:
    try:
        payload = json.loads(content)["data"]
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError("YouPorn did not return a dashboard response.") from error
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise ValueError("YouPorn reported an unsuccessful dashboard request.")
    return payload


def dashboard_page(content, page, rows):
    pagination = dashboard(content)["pagination"]
    current = parse_qs(urlsplit(pagination["currentPage"]).query).get("page", ["1"])
    return PageInfo(current_page=int(current[0]), total_pages=pagination["totalPages"])


def dashboard_rows(content: str, *, tab: str):
    rows = dashboard(content)["data"]
    if not isinstance(rows, list):
        raise ValueError("Expected a list of YouPorn dashboard entries.")
    for row in rows:
        href = row["link"] if tab == "videos" else row["url"]
        if not isinstance(href, str) or not href:
            raise ValueError("YouPorn returned an entry without a link.")
        url = urljoin(ORIGIN, href)
        target = urlsplit(url)
        if (target.scheme, target.netloc) != ("https", "www.youporn.com"):
            raise ValueError("Unexpected YouPorn dashboard entry URL.")
        if tab == "videos":
            yield {
                "url": url,
                "video_id": str(row["id"]),
                "title": row["title"],
                "is_private": row.get("isPrivate"),
                "views": row.get("views"),
                "length": str(row["duration"]) if row.get("duration") is not None else None,
                "rating": f"{row['rating']}%" if row.get("rating") is not None else None,
                "thumbnail": row.get("thumbPC"),
                "uploader_id": str(row["uploaderId"]) if row.get("uploaderId") is not None else None,
                "uploader_name": row.get("uploaderName"),
                "uploader_type": row.get("uploaderType"),
                "author_link": urljoin(ORIGIN, row["uploaderUrl"]) if row.get("uploaderUrl") else None,
            }
        elif tab == "collections":
            yield {
                "url": url,
                "name": row["playlistTitle"],
                "total_videos_count": row["playlistVideoCount"],
                "rating": row.get("votePercentage"),
                "view_count": row.get("views"),
                "last_updated": row.get("updated"),
            }
        elif tab == "pornstars":
            yield {"url": url, "name": row["name"], "avatar": row.get("thumbnail")}
        else:
            yield {"url": url, "name": row["channelName"], "avatar": row.get("channelLogoPc")}
