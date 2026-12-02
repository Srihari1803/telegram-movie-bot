cat << 'EOF' > /home/hari/telegram-movie-bot/bot.py
"""Telegram movie-search bot."""

from __future__ import annotations

import base64
import binascii
import html
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote_plus, unquote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).resolve().parent
DB_FILE = BASE_DIR / "bot.db"
SITES_FILE = BASE_DIR / "sites.json"

LOGGER = logging.getLogger("telegram-movie-bot")
TELEGRAM_API = "https://api.telegram.org/bot{}/{}"

REQUEST_TIMEOUT = 12
SEARCH_REQUEST_TIMEOUT = 5
VERIFY_TIMEOUT = 5
CACHE_TTL = 3600
MAX_SEARCH_SITES = 16
MAX_SEARCH_BATCHES = 3
MAX_RESULTS = 10
SEARCH_TIMEOUT = 28
PASSWORD_PROMPT_TTL = 120
MASTER_CHAT_ID = 5589716681

STOPWORDS = {
    "a", "an", "the", "of", "and", "in", "on", "at", "to", "for", "with", "by",
}
NOISE_TOKENS = {
    "watch", "online", "free", "full", "movie", "movies", "film", "films",
    "series", "season", "episode", "hd", "fhd", "uhd", "4k", "1080p", "720p",
    "480p", "cam", "hdrip", "webrip", "bluray", "dvdrip", "download",
    "streaming", "stream", "sub", "dub", "dubbed", "subbed", "hindi",
    "english", "tamil", "telugu", "dual", "audio",
}
BLOCKED_URL_MARKERS = (
    "/search", "?s=", "?q=", "search?", "/search?",
    "/category/", "/categories/", "/genre/", "/genres/",
    "/tag/", "/tags/", "/actor/", "/actors/", "/cast/",
    "/director/", "/directors/", "/year/", "/country/",
    "/page/", "/login", "/register", "/signup", "/account",
    "/dmca", "/contact", "/privacy", "/terms", "/faq", "/about",
    "/404", "/not-found", "/error",
)
BLOCKED_EXTENSIONS = (
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".css", ".js", ".json", ".xml", ".woff", ".woff2", ".ttf",
)
SOFT_404_PHRASES = (
    "page not found",
    "404 not found",
    "error 404",
    "nothing found",
    "no results found",
    "no matching results",
    "page doesn't exist",
    "page does not exist",
    "cannot be found",
    "could not be found",
    "has been removed",
    "no longer available",
    "file not found",
    "oops! that page",
)
GENERIC_LABELS = {
    "watch", "watch now", "play", "play now", "download", "stream",
    "hd", "1080p", "720p", "link", "click here", "more", "view",
}


def load_env() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.is_file():
        return

    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(
            key.strip(),
            value.strip().strip("\"'"),
        )


load_env()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
MASTER_DELETE_PASSWORD = os.getenv(
    "MASTER_DELETE_PASSWORD",
    "New_Creation",
)

_pending_passwords: dict[int, tuple[str, float]] = {}
_search_pages: dict[int, tuple[list[tuple[str, str]], int]] = {}
_alert_lock = threading.Lock()
_last_alert: dict[str, float] = {}


def supabase_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def db() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_FILE, timeout=10)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS history "
        "(chat_id INTEGER, title TEXT, category TEXT, created_at INTEGER)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS favorites "
        "(chat_id INTEGER, title TEXT, url TEXT, created_at INTEGER, "
        "PRIMARY KEY(chat_id, title, url))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS cache "
        "(query TEXT PRIMARY KEY, response TEXT, created_at INTEGER)"
    )
    connection.commit()
    return connection


def valid_site(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def load_sites() -> dict[str, list[str]]:
    try:
        data = json.loads(SITES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.error("Could not load sites.json: %s", exc)
        return {}

    return {
        key: [url for url in urls if valid_site(url)]
        for key, urls in data.items()
        if isinstance(urls, list)
    }


SITES = load_sites()


def supabase_request(
    table: str,
    method: str = "GET",
    query: dict[str, str] | None = None,
    payload: object | None = None,
) -> list[dict]:
    if not supabase_enabled():
        raise RuntimeError("Supabase is not configured")

    url = f"{SUPABASE_URL}/rest/v1/{table}"
    if query:
        url += "?" + urlencode(query)

    request = Request(
        url,
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Prefer": "return=representation,resolution=merge-duplicates",
        },
    )

    with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        result = json.loads(response.read().decode() or "[]")

    if not isinstance(result, list):
        raise RuntimeError("Unexpected Supabase response")

    return result


def notify_master(subject: str, details: str) -> None:
    now = time.time()

    with _alert_lock:
        if now - _last_alert.get(subject, 0) < 300:
            return
        _last_alert[subject] = now

    try:
        telegram(
            "sendMessage",
            chat_id=MASTER_CHAT_ID,
            text=f"Movie bot alert: {subject}\n{details}",
            disable_web_page_preview=True,
        )
    except Exception as exc:
        LOGGER.error("Could not notify master: %s", exc)


def remote_cache_get(key: str) -> list[tuple[str, str]] | None:
    rows = supabase_request(
        "bot_cache",
        query={
            "query": f"eq.{key}",
            "select": "response,created_at",
            "limit": "1",
        },
    )

    if not rows:
        return None

    if int(time.time()) - int(rows[0]["created_at"]) >= CACHE_TTL:
        return None

    cached = [tuple(item) for item in rows[0]["response"]]
    return cached or None


def remote_cache_put(
    key: str,
    results: list[tuple[str, str]],
) -> None:
    if results:
        supabase_request(
            "bot_cache",
            method="POST",
            payload={
                "query": key,
                "response": results,
                "created_at": int(time.time()),
            },
        )


def save_history(
    chat_id: int,
    title: str,
    category: str,
) -> None:
    if supabase_enabled():
        try:
            supabase_request(
                "bot_history",
                method="POST",
                payload={
                    "chat_id": chat_id,
                    "title": title,
                    "category": category,
                    "created_at": int(time.time()),
                },
            )
            return
        except Exception as exc:
            LOGGER.warning("Remote history save failed: %s", exc)

    connection = db()
    connection.execute(
        "INSERT INTO history(chat_id,title,category,created_at) "
        "VALUES(?,?,?,?)",
        (chat_id, title, category, int(time.time())),
    )
    connection.commit()
    connection.close()


def save_favorite(
    chat_id: int,
    title: str,
    url: str,
) -> None:
    if supabase_enabled():
        try:
            supabase_request(
                "bot_favorites",
                method="POST",
                payload={
                    "chat_id": chat_id,
                    "title": title,
                    "url": url,
                    "created_at": int(time.time()),
                },
            )
            return
        except Exception as exc:
            LOGGER.warning("Remote favorite save failed: %s", exc)

    connection = db()
    connection.execute(
        "INSERT OR IGNORE INTO favorites "
        "(chat_id,title,url,created_at) VALUES(?,?,?,?)",
        (chat_id, title, url, int(time.time())),
    )
    connection.commit()
    connection.close()


def list_favorites(chat_id: int) -> list[tuple[str, str]]:
    if supabase_enabled():
        try:
            rows = supabase_request(
                "bot_favorites",
                query={
                    "chat_id": f"eq.{chat_id}",
                    "select": "title,url",
                    "order": "created_at.desc",
                    "limit": "20",
                },
            )
            return [(row["title"], row["url"]) for row in rows]
        except Exception as exc:
            LOGGER.warning("Remote favorites failed: %s", exc)

    connection = db()
    rows = connection.execute(
        "SELECT title,url FROM favorites "
        "WHERE chat_id=? "
        "ORDER BY created_at DESC LIMIT 20",
        (chat_id,),
    ).fetchall()
    connection.close()
    return rows


def list_history(chat_id: int) -> list[tuple[str, str]]:
    if supabase_enabled():
        try:
            rows = supabase_request(
                "bot_history",
                query={
                    "chat_id": f"eq.{chat_id}",
                    "select": "title,category",
                    "order": "created_at.desc",
                    "limit": "20",
                },
            )
            return [(row["title"], row["category"]) for row in rows]
        except Exception as exc:
            LOGGER.warning("Remote history failed: %s", exc)

    connection = db()
    rows = connection.execute(
        "SELECT title,category FROM history "
        "WHERE chat_id=? "
        "ORDER BY created_at DESC LIMIT 20",
        (chat_id,),
    ).fetchall()
    connection.close()
    return rows


def delete_local(scope: str) -> None:
    connection = db()
    tables = {
        "cache": ("cache",),
        "storage": ("history", "favorites"),
        "all": ("cache", "history", "favorites"),
    }

    for table in tables[scope]:
        connection.execute(f"DELETE FROM {table}")

    connection.commit()
    connection.close()


def delete_remote(scope: str) -> None:
    if not supabase_enabled():
        return

    tables = {
        "cache": ("bot_cache", "query"),
        "storage": ("bot_history", "id"),
        "all": ("bot_cache", "query"),
    }

    if scope in {"storage", "all"}:
        supabase_request(
            "bot_history",
            method="DELETE",
            query={"id": "not.is.null"},
        )
        supabase_request(
            "bot_favorites",
            method="DELETE",
            query={"id": "not.is.null"},
        )

    if scope in {"cache", "all"}:
        table, column = tables["cache"]
        supabase_request(
            table,
            method="DELETE",
            query={column: "not.is.null"},
        )


class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.current_href = ""
        self.current_attr_label = ""
        self.current_text: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag_name = tag.lower()
        attributes = dict(attrs)
        if tag_name in {"a", "link"}:
            self.current_href = (
                attributes.get("href")
                or ("__text__" if tag_name == "link" else "")
            )
            self.current_attr_label = (
                attributes.get("title")
                or attributes.get("aria-label")
                or attributes.get("data-title")
                or ""
            ).strip()
            self.current_text = []
        elif tag_name == "img" and self.current_href and not self.current_attr_label:
            alt = (attributes.get("alt") or attributes.get("title") or "").strip()
            if alt:
                self.current_attr_label = alt

    def handle_data(self, data: str) -> None:
        if self.current_href:
            self.current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"a", "link"} and self.current_href:
            text = " ".join("".join(self.current_text).split())
            href = (
                text
                if self.current_href == "__text__"
                else self.current_href
            )
            if (not text or text.lower() in GENERIC_LABELS) and self.current_attr_label:
                label = " ".join(self.current_attr_label.split())
            else:
                label = text or " ".join(self.current_attr_label.split())
            self.links.append((href, label))
            self.current_href = ""
            self.current_attr_label = ""


class PageContentParser(HTMLParser):
    IGNORED_TAGS = {"script", "style", "noscript", "svg", "header", "nav", "footer"}

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.in_title = False
        self.in_heading = False
        self.title_parts: list[str] = []
        self.heading_parts: list[str] = []
        self.body_parts: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        _attrs: list[tuple[str, str | None]],
    ) -> None:
        t = tag.lower()
        if t in self.IGNORED_TAGS:
            self.skip_depth += 1
        elif t == "title":
            self.in_title = True
        elif t in {"h1", "h2", "h3"} and self.skip_depth == 0:
            self.in_heading = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.IGNORED_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
        elif t == "title":
            self.in_title = False
        elif t in {"h1", "h2", "h3"}:
            self.in_heading = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        if self.skip_depth > 0:
            return
        if self.in_heading:
            self.heading_parts.append(data)
        self.body_parts.append(data)

    def summary(self) -> tuple[str, str, str]:
        page_title = " ".join("".join(self.title_parts).split())
        headings = " ".join("".join(self.heading_parts).split())
        body = " ".join("".join(self.body_parts).split())
        return page_title, headings, body


def fetch_with_meta(
    url: str,
    timeout: int = SEARCH_REQUEST_TIMEOUT,
) -> tuple[str, str]:
    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )

    with urlopen(request, timeout=timeout) as response:
        final_url = response.geturl()
        body = response.read(512_000).decode("utf-8", errors="replace")
        return final_url, body


def fetch(url: str, timeout: int = SEARCH_REQUEST_TIMEOUT) -> str:
    _, body = fetch_with_meta(url, timeout=timeout)
    return body


def normalise_domain(value: str) -> str:
    domain = urlparse(value).netloc.lower().split(":")[0].rstrip(".")
    if domain.startswith("www."):
        domain = domain[4:]
    return domain


def unwrap_redirect(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]

    if host.endswith("duckduckgo.com"):
        redirect = parse_qs(parsed.query).get("uddg", [])
        if redirect:
            return redirect[0]

    if host.endswith("search.yahoo.com"):
        match = re.search(r"/RU=([^/]+)/R[EK]=", url)
        if match:
            decoded = unquote(match.group(1))
            if decoded.startswith(("http://", "https://")):
                return decoded

    if host.endswith("bing.com"):
        redirect = parse_qs(parsed.query).get("u", [])
        if redirect:
            value = redirect[0]
            if value.startswith("a1"):
                encoded = value[2:]
                try:
                    padding = "=" * (-len(encoded) % 4)
                    decoded = base64.urlsafe_b64decode(
                        encoded + padding
                    ).decode("utf-8", errors="replace")
                    if decoded.startswith(("http://", "https://")):
                        return decoded
                except (ValueError, binascii.Error):
                    pass
            return value

    if host in {"google.com", "www.google.com"}:
        query_params = parse_qs(parsed.query)
        redirect = query_params.get("q", []) or query_params.get("url", [])
        if redirect and redirect[0].startswith(("http://", "https://")):
            return redirect[0]

    return url


def canonical_title(title: str) -> str:
    normalized = " ".join(
        title.lower()
        .replace("-", " ")
        .replace("_", " ")
        .split()
    )

    replacements = {
        "vampire daires": "vampire diaries",
        "vampire dairy": "vampire diaries",
        "vampire dairies": "vampire diaries",
    }
    return replacements.get(normalized, title.strip())


def tokenize(text: str) -> list[str]:
    cleaned = text.lower().replace("'", "").replace("\u2019", "")
    return re.findall(r"[a-z0-9]+", cleaned)


def title_tokens(title: str) -> list[str]:
    return tokenize(canonical_title(title))


def slugify_url_title(url: str) -> str:
    path = urlparse(url).path.lower().strip("/")
    if not path:
        return ""

    segments = [segment for segment in path.split("/") if segment]
    slug = re.sub(r"\.(html?|php|aspx?)$", "", segments[-1])
    return " ".join(tokenize(slug))


def contains_token_sequence(haystack: list[str], needle: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    span = len(needle)
    return any(
        haystack[idx:idx + span] == needle
        for idx in range(len(haystack) - span + 1)
    )


def strip_noise_and_years(tokens: list[str]) -> list[str]:
    return [
        token for token in tokens
        if token not in NOISE_TOKENS and not re.fullmatch(r"(?:19|20)\d{2}", token)
    ]


def relevant_result(
    title: str,
    url: str,
    label: str,
) -> bool:
    parsed = urlparse(url)
    path_lower = parsed.path.lower()
    url_lower = url.lower()

    if any(path_lower.endswith(ext) for ext in BLOCKED_EXTENSIONS):
        return False
    if any(marker in url_lower for marker in BLOCKED_URL_MARKERS):
        return False

    parsed_path = parsed.path.strip("/")
    if not parsed_path and not parsed.query:
        return False

    q_tokens = title_tokens(title)
    if not q_tokens:
        return False

    query_years = {t for t in q_tokens if re.fullmatch(r"(?:19|20)\d{2}", t)}
    core_tokens = [
        t for t in q_tokens
        if t not in STOPWORDS and not re.fullmatch(r"(?:19|20)\d{2}", t)
    ] or q_tokens

    slug_tokens = tokenize(slugify_url_title(url))
    label_tokens = tokenize(label)

    slug_match = bool(slug_tokens) and all(t in slug_tokens for t in core_tokens)
    label_match = bool(label_tokens) and all(t in label_tokens for t in core_tokens)

    joined_core = "".join(core_tokens)
    if not slug_match and len(joined_core) >= 5 and joined_core in "".join(slug_tokens):
        slug_match = True

    if not (slug_match or label_match):
        return False

    if query_years:
        candidate_years = {
            t for t in (slug_tokens + label_tokens)
            if re.fullmatch(r"(?:19|20)\d{2}", t)
        }
        if candidate_years and not (query_years & candidate_years):
            return False

    if len(core_tokens) == 1 and len(core_tokens[0]) <= 3:
        cleaned_slug = strip_noise_and_years(slug_tokens)
        cleaned_label = strip_noise_and_years(label_tokens)
        if cleaned_slug != core_tokens and cleaned_label != core_tokens:
            return False

    if len(core_tokens) >= 2:
        ordered_in_slug = contains_token_sequence(
            [t for t in slug_tokens if t in core_tokens],
            core_tokens,
        )
        ordered_in_label = contains_token_sequence(
            [t for t in label_tokens if t in core_tokens],
            core_tokens,
        )
        if not (ordered_in_slug or ordered_in_label):
            return False

    return True


def verify_candidate_page(
    url: str,
    clean_title: str,
    fallback_label: str,
) -> tuple[str, str] | None:
    try:
        final_url, raw_html = fetch_with_meta(url, timeout=VERIFY_TIMEOUT)
    except (HTTPError, URLError, TimeoutError, ValueError):
        return None

    final_lower = final_url.lower()
    if any(urlparse(final_lower).path.endswith(ext) for ext in BLOCKED_EXTENSIONS):
        return None
    if any(marker in final_lower for marker in BLOCKED_URL_MARKERS):
        return None
    if not urlparse(final_url).path.strip("/") and not urlparse(final_url).query:
        return None

    parser = PageContentParser()
    parser.feed(raw_html)
    page_title, headings, body = parser.summary()

    if len(body) < 250:
        return None

    combined_lower = f"{page_title} {headings} {body[:3000]}".lower()
    if any(phrase in combined_lower for phrase in SOFT_404_PHRASES):
        return None

    q_tokens = title_tokens(clean_title)
    core_tokens = [
        t for t in q_tokens
        if t not in STOPWORDS and not re.fullmatch(r"(?:19|20)\d{2}", t)
    ] or q_tokens

    content_tokens = set(tokenize(f"{page_title} {headings} {body[:6000]}"))
    if not all(t in content_tokens for t in core_tokens):
        return None

    best_label = fallback_label
    if fallback_label.lower() in GENERIC_LABELS or fallback_label == clean_title:
        if headings and all(t in tokenize(headings) for t in core_tokens):
            best_label = headings[:120]
        elif page_title and all(t in tokenize(page_title) for t in core_tokens):
            best_label = page_title[:120]

    return (final_url, best_label[:120])


def fetch_wp_api_candidates(
    base_url: str,
    domain: str,
    clean_title: str,
    title_query: str,
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    api_url = f"{base_url}/wp-json/wp/v2/search?search={title_query}&per_page=10"
    try:
        raw = fetch(api_url, timeout=SEARCH_REQUEST_TIMEOUT)
        items = json.loads(raw)
    except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError):
        return found

    if not isinstance(items, list):
        return found

    for item in items:
        if not isinstance(item, dict):
            continue
        item_url = item.get("url")
        item_title = html.unescape(str(item.get("title") or clean_title)).strip()
        if (
            isinstance(item_url, str)
            and item_url.startswith(("http://", "https://"))
            and normalise_domain(item_url) == domain
        ):
            found.append((item_url, item_title[:120]))
    return found


def search_site(
    site: str,
    title: str,
    category: str,
) -> list[tuple[str, str]]:
    del category

    domain = normalise_domain(site)
    base_url = site.rstrip("/")
    clean_title = canonical_title(title)
    slug = quote_plus(re.sub(r"[^a-z0-9]+", "-", clean_title.lower()).strip("-"))
    title_query = quote_plus(clean_title)
    query = quote_plus(f'site:{domain} "{clean_title}"')

    candidates: dict[str, str] = {}

    def add_candidate(raw_url: str, raw_label: str) -> None:
        if not raw_url.startswith(("http://", "https://")):
            return
        if normalise_domain(raw_url) != domain:
            return
        if raw_url.rstrip("/") == base_url:
            return
        label = (raw_label or clean_title)[:120]
        if not relevant_result(clean_title, raw_url, label):
            return
        if raw_url not in candidates or (
            candidates[raw_url] == clean_title and label != clean_title
        ):
            candidates[raw_url] = label

    for item_url, item_title in fetch_wp_api_candidates(
        base_url,
        domain,
        clean_title,
        title_query,
    ):
        add_candidate(item_url, item_title)

    if not candidates:
        direct_search_urls = (
            f"{base_url}/?s={title_query}",
            f"{base_url}/search?q={title_query}",
            f"{base_url}/search/{slug}",
            f"{base_url}/search/{title_query}",
            f"{base_url}/search?query={title_query}",
            f"{base_url}/?q={title_query}",
        )
        for search_url in direct_search_urls:
            try:
                parser = LinkParser()
                page_body = fetch(search_url, timeout=SEARCH_REQUEST_TIMEOUT)
                parser.feed(page_body)
            except (HTTPError, URLError, TimeoutError, ValueError) as exc:
                LOGGER.debug("Direct search failed for %s: %s", search_url, exc)
                continue

            for href, text in parser.links:
                add_candidate(urljoin(search_url, href), text)

            if candidates:
                break

    if not candidates:
        search_urls = (
            f"https://www.bing.com/search?format=rss&q={query}",
            f"https://lite.duckduckgo.com/lite/?q={query}",
            f"https://html.duckduckgo.com/html/?q={query}",
            f"https://search.brave.com/search?q={query}",
            f"https://search.yahoo.com/search?p={query}",
        )
        for search_url in search_urls:
            try:
                parser = LinkParser()
                parser.feed(fetch(search_url, timeout=SEARCH_REQUEST_TIMEOUT))
            except (HTTPError, URLError, TimeoutError, ValueError) as exc:
                LOGGER.debug("Search provider failed for %s: %s", domain, exc)
                continue

            for href, text in parser.links:
                absolute = unwrap_redirect(urljoin(search_url, href))
                add_candidate(absolute, text)

            if candidates:
                break

    q_tokens = title_tokens(clean_title)
    core_tokens = [
        t for t in q_tokens
        if t not in STOPWORDS and not re.fullmatch(r"(?:19|20)\d{2}", t)
    ] or q_tokens

    def result_rank(candidate: tuple[str, str]) -> tuple[int, int, str]:
        url, label = candidate
        slug_toks = tokenize(slugify_url_title(url))
        label_toks = tokenize(label)

        score = 0
        if contains_token_sequence(slug_toks, core_tokens):
            score += 100
        if contains_token_sequence(label_toks, core_tokens):
            score += 80
        if strip_noise_and_years(slug_toks) == core_tokens:
            score += 50
        if strip_noise_and_years(label_toks) == core_tokens:
            score += 40
        score -= len(slug_toks)
        return (score, -len(url), url)

    ranked = sorted(candidates.items(), key=result_rank, reverse=True)

    verified: list[tuple[str, str]] = []
    seen_final: set[str] = set()
    for cand_url, cand_label in ranked[:5]:
        checked = verify_candidate_page(cand_url, clean_title, cand_label)
        if checked and checked[0] not in seen_final:
            seen_final.add(checked[0])
            verified.append(checked)
        if len(verified) >= 2:
            break

    return verified


def search(
    title: str,
    category: str,
) -> list[tuple[str, str]]:
    title = canonical_title(title)
    key = f"{category}:{title.lower().strip()}"

    if supabase_enabled():
        try:
            cached = remote_cache_get(key)
            if cached is not None:
                usable = [
                    item
                    for item in cached
                    if relevant_result(title, item[0], item[1])
                ]
                if usable:
                    return usable[:MAX_RESULTS]
        except Exception as exc:
            LOGGER.warning("Supabase cache read failed: %s", exc)

    connection = db()
    row = connection.execute(
        "SELECT response,created_at FROM cache WHERE query=?",
        (key,),
    ).fetchone()

    if row and int(time.time()) - row[1] < CACHE_TTL:
        cached = [tuple(item) for item in json.loads(row[0])]
        cached = [
            item
            for item in cached
            if relevant_result(title, item[0], item[1])
        ]
        if cached:
            connection.close()
            return cached[:MAX_RESULTS]

    sites = SITES.get(category, [])
    results: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    search_deadline = time.monotonic() + SEARCH_TIMEOUT

    for batch_start in range(0, len(sites), MAX_SEARCH_SITES):
        if time.monotonic() >= search_deadline:
            break

        if batch_start // MAX_SEARCH_SITES >= MAX_SEARCH_BATCHES:
            break

        batch = sites[batch_start:batch_start + MAX_SEARCH_SITES]
        pool = ThreadPoolExecutor(max_workers=min(8, max(1, len(batch))))
        futures = [
            pool.submit(search_site, site, title, category)
            for site in batch
        ]

        try:
            remaining = max(0.1, search_deadline - time.monotonic())
            for future in as_completed(futures, timeout=remaining):
                try:
                    for item in future.result():
                        if item[0] not in seen_urls:
                            seen_urls.add(item[0])
                            results.append(item)
                except Exception as exc:
                    LOGGER.warning("Search worker failed: %s", exc)

                if len(results) >= MAX_RESULTS:
                    break
        except TimeoutError:
            LOGGER.debug("Search stopped after %s seconds", SEARCH_TIMEOUT)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if len(results) >= MAX_RESULTS:
            break

    results = results[:MAX_RESULTS]

    if results:
        if supabase_enabled():
            try:
                remote_cache_put(key, results)
            except Exception as exc:
                LOGGER.warning("Supabase cache write failed: %s", exc)

        sql_insert = "INSERT OR REPLACE INTO cache (query,response,created_at) VALUES(?,?,?)"
        connection.execute(
            sql_insert,
            (key, json.dumps(results), int(time.time())),
        )
        connection.commit()

    connection.close()
    return results


def telegram(
    method: str,
    **params: object,
) -> object:
    request = Request(
        TELEGRAM_API.format(BOT_TOKEN, method),
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )

    api_timeout = max(
        REQUEST_TIMEOUT + 20,
        int(params.get("timeout", 0)) + 20,
    )

    with urlopen(request, timeout=api_timeout) as response:
        payload = json.loads(response.read().decode())

    if not payload.get("ok"):
        raise RuntimeError(
            payload.get("description", "Telegram API request failed")
        )

    return payload.get("result")


def send(
    chat_id: int,
    text: str,
    reply_markup: dict | None = None,
) -> None:
    params: dict[str, object] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }

    if reply_markup is not None:
        params["reply_markup"] = reply_markup

    telegram("sendMessage", **params)


def result_page_markup(
    chat_id: int,
    page: int,
    page_count: int,
) -> dict:
    del chat_id
    buttons: list[dict] = []
    if page > 0:
        buttons.append(
            {
                "text": "Previous",
                "callback_data": f"results:{page - 1}",
            }
        )
    if page + 1 < page_count:
        buttons.append(
            {
                "text": "Next",
                "callback_data": f"results:{page + 1}",
            }
        )
    return {"inline_keyboard": [buttons]} if buttons else {}


def send_result_page(
    chat_id: int,
    results: list[tuple[str, str]],
    page: int,
) -> None:
    page_size = 5
    page_count = (len(results) + page_size - 1) // page_size
    page = max(0, min(page, page_count - 1))
    start = page * page_size
    current = results[start:start + page_size]

    text = "\n\n".join(
        f"{escape(label)}\n{url}"
        for url, label in current
    )
    text += f"\n\nPage {page + 1}/{page_count}"

    markup = result_page_markup(chat_id, page, page_count)
    send(chat_id, text, markup if markup else None)


def escape(text: str) -> str:
    return html.escape(text, quote=False)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok\n")

    def log_message(self, *_args: object) -> None:
        return


def start_health_server() -> None:
    try:
        port = int(os.getenv("PORT", "8080"))
        server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
        LOGGER.info("Health server listening on port %d", port)
        server.serve_forever()
    except (OSError, ValueError) as exc:
        LOGGER.error("Health server failed: %s", exc)


def delete_for_master(
    chat_id: int,
    command: str,
) -> None:
    scope = {
        "deletecache": "cache",
        "deletestorage": "storage",
        "deleteall": "all",
    }[command]

    if supabase_enabled():
        try:
            delete_remote(scope)
        except Exception as exc:
            LOGGER.error("Remote delete failed: %s", exc)
            send(chat_id, "Remote deletion failed.")
            return

    try:
        delete_local(scope)
    except sqlite3.Error as exc:
        LOGGER.error("Local delete failed: %s", exc)
        send(chat_id, "Local deletion failed.")
        return

    send(chat_id, "Deletion completed.")


def category_command(command: str) -> str:
    return {
        "movie": "movie",
        "tv": "tv",
        "anime": "anime",
        "game": "game",
    }.get(command, "movie")


def public_commands() -> list[dict[str, str]]:
    return [
        {"command": "start", "description": "Show help"},
        {"command": "movie", "description": "Search for a movie"},
        {"command": "tv", "description": "Search for a TV show"},
        {"command": "anime", "description": "Search for anime"},
        {"command": "game", "description": "Search for a game"},
        {"command": "sites", "description": "Show configured sites"},
        {"command": "favorites", "description": "Show favorites"},
        {"command": "history", "description": "Show search history"},
    ]


def handle_message(message: dict) -> None:
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()

    if not isinstance(chat_id, int) or not text:
        return

    LOGGER.info("Received message from %s: %s", chat_id, text[:200])

    command, _, argument = text.partition(" ")
    command = command.lstrip("/").split("@", 1)[0].lower()

    pending = _pending_passwords.get(chat_id)
    if pending:
        pending_command, created_at = pending

        if time.time() - created_at >= PASSWORD_PROMPT_TTL:
            _pending_passwords.pop(chat_id, None)
            send(chat_id, "Password prompt expired.")
            return

        _pending_passwords.pop(chat_id, None)

        if hmac.compare_digest(text, MASTER_DELETE_PASSWORD):
            delete_for_master(chat_id, pending_command)
        else:
            send(chat_id, "Password required or invalid password.")
        return

    if command in {"start", "help"}:
        send(
            chat_id,
            "Send a title or use /movie, /tv, /anime, or "
            "/game followed by a title.\n"
            "Example: /movie Inception",
        )
        return

    if command == "sites":
        counts = ", ".join(
            f"{key}: {len(value)}"
            for key, value in SITES.items()
        )
        send(chat_id, f"Configured search sites: {counts or 'none'}")
        return

    if command == "favorites":
        rows = list_favorites(chat_id)
        reply = "\n".join(
            f"{escape(title)}\n{url}"
            for title, url in rows
        ) or "No favorites yet."
        send(chat_id, reply)
        return

    if command == "history":
        rows = list_history(chat_id)
        reply = "\n".join(
            f"{escape(category)}: {escape(title)}"
            for title, category in rows
        ) or "No search history yet."
        send(chat_id, reply)
        return

    if command == "favorite":
        if "|" not in argument:
            send(chat_id, "Usage: /favorite <title> | <url>")
            return

        title, url = (part.strip() for part in argument.split("|", 1))

        if not title or not valid_site(url):
            send(chat_id, "Provide a title and valid http(s) URL.")
            return

        save_favorite(chat_id, title, url)
        send(chat_id, "Saved to favorites.")
        return

    if command in {"deletecache", "deletestorage", "deleteall"}:
        if chat_id != MASTER_CHAT_ID:
            send(chat_id, "This command is restricted.")
            return

        if not argument.strip():
            _pending_passwords[chat_id] = (command, time.time())
            send(chat_id, "Send the password in your next message.")
            return

        if not hmac.compare_digest(argument.strip(), MASTER_DELETE_PASSWORD):
            send(chat_id, "Password required or invalid password.")
            return

        delete_for_master(chat_id, command)
        return

    if command == "masterstatus":
        if chat_id != MASTER_CHAT_ID:
            return
        send(
            chat_id,
            "Bot is running.\n"
            f"Sites: {sum(map(len, SITES.values()))}\n"
            "Backend: "
            + ("Supabase" if supabase_enabled() else "local SQLite"),
        )
        return

    category = (
        category_command(command)
        if command in {"movie", "tv", "anime", "game"}
        else "movie"
    )

    title = (
        argument.strip()
        if command in {"movie", "tv", "anime", "game"}
        else text
    )

    if not title:
        send(chat_id, f"Usage: /{category} <title>")
        return

    send(chat_id, f"Searching for {title}...")

    try:
        results = search(title, category)
        save_history(chat_id, title, category)

        if results:
            _search_pages[chat_id] = (results, 0)
            send_result_page(chat_id, results, 0)
        else:
            send(
                chat_id,
                "No matching links found. Try a different title.",
            )

    except Exception as exc:
        LOGGER.warning("Search failed: %s", exc)
        send(chat_id, "The search service is temporarily unavailable.")


def handle_callback_query(callback_query: dict) -> None:
    callback_id = callback_query.get("id")
    data = callback_query.get("data") or ""
    message = callback_query.get("message", {})
    chat_id = message.get("chat", {}).get("id")

    if not isinstance(chat_id, int):
        return

    if callback_id:
        try:
            telegram("answerCallbackQuery", callback_query_id=callback_id)
        except Exception as exc:
            LOGGER.warning("Could not answer callback query: %s", exc)

    if not data.startswith("results:"):
        return

    try:
        page = int(data.split(":", 1)[1])
    except ValueError:
        return

    state = _search_pages.get(chat_id)
    if not state:
        send(chat_id, "Search results expired.")
        return

    results, _old_page = state
    page_size = 5
    page_count = (len(results) + page_size - 1) // page_size
    page = max(0, min(page, page_count - 1))
    _search_pages[chat_id] = (results, page)

    message_id = message.get("message_id")
    if isinstance(message_id, int):
        start = page * page_size
        current = results[start:start + page_size]
        text = "\n\n".join(
            f"{escape(label)}\n{url}"
            for url, label in current
        )
        text += f"\n\nPage {page + 1}/{page_count}"
        markup = result_page_markup(chat_id, page, page_count)
        try:
            telegram(
                "editMessageText",
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                disable_web_page_preview=True,
                reply_markup=markup if markup else None,
            )
            return
        except Exception as exc:
            LOGGER.warning("Could not edit result page: %s", exc)

    send_result_page(chat_id, results, page)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")

    if not supabase_enabled():
        db().close()

    threading.Thread(
        target=start_health_server,
        daemon=True,
        name="health",
    ).start()

    try:
        telegram(
            "setMyCommands",
            scope={"type": "default"},
            commands=public_commands(),
        )
    except (
        HTTPError,
        URLError,
        TimeoutError,
        RuntimeError,
        json.JSONDecodeError,
    ) as exc:
        LOGGER.warning("Could not publish Telegram commands: %s", exc)

    offset = 0

    while True:
        try:
            updates = telegram(
                "getUpdates",
                offset=offset,
                timeout=45,
                allowed_updates=["message", "callback_query"],
            )

            for update in updates or []:
                update_id = update["update_id"]
                try:
                    if "callback_query" in update:
                        handle_callback_query(update["callback_query"])
                    else:
                        handle_message(update.get("message", {}))
                except Exception as exc:
                    LOGGER.exception("Failed to handle update %s", update_id)
                    message = update.get("message", {})
                    chat_id = message.get("chat", {}).get("id")
                    if isinstance(chat_id, int):
                        try:
                            send(
                                chat_id,
                                "The bot encountered an error. Please try again.",
                            )
                        except Exception:
                            LOGGER.exception("Could not send update failure reply")
                finally:
                    offset = update_id + 1

        except (
            HTTPError,
            URLError,
            TimeoutError,
            RuntimeError,
            json.JSONDecodeError,
        ) as exc:
            LOGGER.warning("Polling failed: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        LOGGER.exception("Fatal bot error")
        raise
EOF
python3 -c 'import sqlite3; c=sqlite3.connect("/home/hari/telegram_data/storage/bot.db"); c.execute("DELETE FROM cache"); c.commit(); c.close()'
python3 -m py_compile /home/hari/telegram-movie-bot/bot.py && sudo systemctl reset-failed telegram-movie-bot.service && sudo systemctl restart telegram-movie-bot.service && sleep 6 && sudo systemctl is-active telegram-movie-bot.service
