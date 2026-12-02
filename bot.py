"""Telegram movie-search bot."""

from __future__ import annotations

import html
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus, unquote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).resolve().parent
DB_FILE = BASE_DIR / "bot.db"
SITES_FILE = BASE_DIR / "sites.json"

LOGGER = logging.getLogger("telegram-movie-bot")
TELEGRAM_API = "https://api.telegram.org/bot{}/{}"

REQUEST_TIMEOUT = 12
SEARCH_REQUEST_TIMEOUT = 10
VERIFY_TIMEOUT = 8
CACHE_TTL = 3600
PASSWORD_PROMPT_TTL = 120
MASTER_CHAT_ID = 5589716681
RESULTS_PER_PAGE = 5

STOPWORDS = {
    "a", "an", "the", "of", "and", "in", "on", "at", "to", "for", "with", "by",
}
NOISE_TOKENS = {
    "watch", "online", "free", "full", "movie", "movies", "film", "films",
    "series", "season", "episode", "hd", "fhd", "uhd", "4k", "1080p", "720p",
    "480p", "cam", "hdrip", "webrip", "bluray", "dvdrip", "download",
    "streaming", "stream", "sub", "dub", "dubbed", "subbed", "hindi",
    "english", "tamil", "telugu", "dual", "audio", "episode", "series",
}
BLOCKED_URL_MARKERS = (
    "/search", "?s=", "?q=", "search?", "/search?",
    "/category/", "/categories/", "/genre/", "/genres/",
    "/tag/", "/tags/", "/actor/", "/actors/", "/cast/",
    "/director/", "/directors/", "/year/", "/country/",
    "/page/", "/login", "/register", "/signup", "/account",
    "/dmca", "/contact", "/privacy", "/terms", "/faq", "/about",
    "/404", "/not-found", "/error", "/feed/", "/rss/",
)
BLOCKED_EXTENSIONS = (
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".css", ".js", ".json", ".xml", ".woff", ".woff2", ".ttf", ".pdf"
)
SOFT_404_PHRASES = (
    "page not found", "404 not found", "error 404",
    "nothing found", "no results found", "no matching results",
    "page doesn't exist", "page does not exist", "cannot be found",
    "could not be found", "has been removed", "no longer available",
    "file not found", "oops! that page",
)

def load_env() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))

load_env()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
MASTER_DELETE_PASSWORD = os.getenv("MASTER_DELETE_PASSWORD", "")

_pending_passwords: dict[int, tuple[str, float]] = {}

@dataclass
class SearchSession:
    query: str
    media_type: str
    results: list[dict]
    page: int = 0
    search_time: float = 0.0

_search_sessions: dict[int, SearchSession] = {}
_search_modes: dict[int, str] = {}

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

def supabase_request(table: str, method: str = "GET", query: dict | None = None, payload: object = None) -> list[dict]:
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
    return result if isinstance(result, list) else []

def remote_cache_get(key: str) -> object | None:
    rows = supabase_request("bot_cache", query={"query": f"eq.{key}", "select": "response,created_at", "limit": "1"})
    if not rows or int(time.time()) - int(rows[0]["created_at"]) >= CACHE_TTL:
        return None
    return rows[0]["response"]

def remote_cache_put(key: str, results: object) -> None:
    if results is not None:
        supabase_request(
            "bot_cache", method="POST",
            payload={"query": key, "response": results, "created_at": int(time.time())}
        )

def cached_payload(key: str) -> object | None:
    if supabase_enabled():
        try:
            cached = remote_cache_get(key)
            if cached is not None:
                return cached
        except Exception as exc:
            LOGGER.warning("Supabase cache read failed: %s", exc)

    connection = db()
    row = connection.execute("SELECT response,created_at FROM cache WHERE query=?", (key,)).fetchone()
    connection.close()

    if not row or int(time.time()) - int(row[1]) >= CACHE_TTL:
        return None
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return None

def store_cached_payload(key: str, payload: object) -> None:
    if supabase_enabled():
        try:
            remote_cache_put(key, payload)
        except Exception as exc:
            LOGGER.warning("Supabase cache write failed: %s", exc)

    connection = db()
    connection.execute(
        "INSERT OR REPLACE INTO cache (query,response,created_at) VALUES(?,?,?)",
        (key, json.dumps(payload), int(time.time())),
    )
    connection.commit()
    connection.close()

def save_history(chat_id: int, title: str, category: str) -> None:
    if supabase_enabled():
        try:
            supabase_request(
                "bot_history", method="POST",
                payload={"chat_id": chat_id, "title": title, "category": category, "created_at": int(time.time())}
            )
            return
        except Exception as exc:
            LOGGER.warning("Remote history save failed: %s", exc)
    connection = db()
    connection.execute(
        "INSERT INTO history(chat_id,title,category,created_at) VALUES(?,?,?,?)",
        (chat_id, title, category, int(time.time())),
    )
    connection.commit()
    connection.close()

def save_favorite(chat_id: int, title: str, url: str) -> None:
    if supabase_enabled():
        try:
            supabase_request(
                "bot_favorites", method="POST",
                payload={"chat_id": chat_id, "title": title, "url": url, "created_at": int(time.time())}
            )
            return
        except Exception as exc:
            LOGGER.warning("Remote favorite save failed: %s", exc)
    connection = db()
    connection.execute(
        "INSERT OR IGNORE INTO favorites (chat_id,title,url,created_at) VALUES(?,?,?,?)",
        (chat_id, title, url, int(time.time())),
    )
    connection.commit()
    connection.close()

def list_favorites(chat_id: int) -> list[tuple[str, str]]:
    if supabase_enabled():
        try:
            rows = supabase_request("bot_favorites", query={"chat_id": f"eq.{chat_id}", "select": "title,url", "order": "created_at.desc", "limit": "20"})
            return [(r["title"], r["url"]) for r in rows]
        except Exception as exc:
            LOGGER.warning("Remote favorites failed: %s", exc)
    connection = db()
    rows = connection.execute("SELECT title,url FROM favorites WHERE chat_id=? ORDER BY created_at DESC LIMIT 20", (chat_id,)).fetchall()
    connection.close()
    return rows

def list_history(chat_id: int) -> list[tuple[str, str]]:
    if supabase_enabled():
        try:
            rows = supabase_request("bot_history", query={"chat_id": f"eq.{chat_id}", "select": "title,category", "order": "created_at.desc", "limit": "20"})
            return [(r["title"], r["category"]) for r in rows]
        except Exception as exc:
            LOGGER.warning("Remote history failed: %s", exc)
    connection = db()
    rows = connection.execute("SELECT title,category FROM history WHERE chat_id=? ORDER BY created_at DESC LIMIT 20", (chat_id,)).fetchall()
    connection.close()
    return rows

def delete_local(scope: str) -> None:
    connection = db()
    tables = {"cache": ("cache",), "storage": ("history", "favorites"), "all": ("cache", "history", "favorites")}
    for table in tables[scope]:
        connection.execute(f"DELETE FROM {table}")
    connection.commit()
    connection.close()

def delete_remote(scope: str) -> None:
    if not supabase_enabled():
        return
    if scope in {"storage", "all"}:
        supabase_request("bot_history", method="DELETE", query={"id": "not.is.null"})
        supabase_request("bot_favorites", method="DELETE", query={"id": "not.is.null"})
    if scope in {"cache", "all"}:
        supabase_request("bot_cache", method="DELETE", query={"query": "not.is.null"})

# ---------------------------------------------------------------------------
# Scraper Logic
# ---------------------------------------------------------------------------

class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.current_href = ""
        self.current_text: list[str] = []
        self.best_attr = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = dict(attrs)
        if tag.lower() == "a":
            self.current_href = attr_dict.get("href", "")
            self.current_text = []
            self.best_attr = attr_dict.get("title") or attr_dict.get("aria-label") or ""
        elif tag.lower() == "img" and self.current_href:
            alt = attr_dict.get("alt") or attr_dict.get("title")
            if alt and len(alt) > len(self.best_attr):
                self.best_attr = alt

    def handle_data(self, data: str) -> None:
        if self.current_href:
            self.current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self.current_href:
            text = " ".join("".join(self.current_text).split())
            final_label = self.best_attr if (self.best_attr and len(self.best_attr) > 3) else text
            self.links.append((self.current_href, final_label))
            self.current_href = ""
            self.current_text = []
            self.best_attr = ""

class FormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.search_url_template = None
        self.in_form = False
        self.form_action = ""
        self.has_query_input = False
        self.input_name = "q"

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        if tag == "form":
            self.in_form = True
            self.form_action = attr_dict.get("action", "")
        elif tag == "input" and self.in_form:
            input_type = attr_dict.get("type", "text").lower()
            name = attr_dict.get("name", "").lower()
            if input_type in {"text", "search"} or "q" in name or "search" in name or "s" == name:
                self.has_query_input = True
                self.input_name = attr_dict.get("name", "q")

    def handle_endtag(self, tag):
        if tag == "form" and self.in_form:
            if self.has_query_input:
                self.search_url_template = (self.form_action, self.input_name)
            self.in_form = False
            self.has_query_input = False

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

    def handle_starttag(self, tag: str, _attrs) -> None:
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
        return (
            " ".join("".join(self.title_parts).split()),
            " ".join("".join(self.heading_parts).split()),
            " ".join("".join(self.body_parts).split())
        )

def fetch_with_meta(url: str, timeout: int = SEARCH_REQUEST_TIMEOUT) -> tuple[str, str]:
    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1"
        },
    )
    with urlopen(req, timeout=timeout) as response:
        return response.geturl(), response.read(1_000_000).decode("utf-8", errors="replace")

def fetch(url: str, timeout: int = SEARCH_REQUEST_TIMEOUT) -> str:
    return fetch_with_meta(url, timeout=timeout)[1]

def normalise_domain(value: str) -> str:
    domain = urlparse(value).netloc.lower().split(":")[0].rstrip(".")
    return domain[4:] if domain.startswith("www.") else domain

def canonical_title(title: str) -> str:
    return " ".join(title.lower().replace("-", " ").replace("_", " ").split()).strip()

def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("'", "").replace("\u2019", ""))

def extract_years(text: str) -> set[str]:
    return set(re.findall(r"\b(19|20)\d{2}\b", text))

def clean_movie_label(raw_label: str, query: str) -> str:
    label = raw_label.strip()
    
    # Remove common junk
    junk = ["watch now", "watch online", "download", "full movie", "streaming", "free", "hd", "4k", "1080p", "720p", "480p"]
    for j in junk:
        label = re.sub(rf"(?i)\b{j}\b", "", label).strip()
        
    # Extract year
    year_match = re.search(r"\b(19|20)\d{2}\b", label)
    year = f" ({year_match.group(0)})" if year_match else ""
    
    # Clean up messy text
    digit_count = sum(c.isdigit() for c in label)
    if len(label) > 40 or digit_count > 4 or not label:
        return f"{query.title()}{year}"
        
    return f"{label}{year}"

COMMON_SEARCH_PATHS = ["/?s={q}", "/search?q={q}", "/search/{q}", "/?search={q}", "/search?keyword={q}", "/index.php?search={q}", "/search/{q}/1.html"]

def discover_search_url(base_url: str, title: str) -> list[str]:
    query = quote_plus(canonical_title(title))
    urls = [urljoin(base_url, path.replace("{q}", query)) for path in COMMON_SEARCH_PATHS]
    try:
        body = fetch(base_url, timeout=5)
        parser = FormParser()
        parser.feed(body)
        if parser.search_url_template:
            action, input_name = parser.search_url_template
            action_url = urljoin(base_url, action) if action else base_url
            sep = "&" if "?" in action_url else "?"
            urls.insert(0, f"{action_url}{sep}{input_name}={query}")
    except Exception:
        pass
    return urls

def score_link(title: str, url: str, label: str) -> int:
    q_tokens = tokenize(canonical_title(title))
    core_tokens = [t for t in q_tokens if t not in STOPWORDS] or q_tokens
    if not core_tokens:
        return 0

    parsed = urlparse(url)
    url_path = unquote(parsed.path).lower().strip("/")

    # Absolute block for empty paths (homepages)
    if not url_path:
        return 0
        
    if any(marker in url.lower() for marker in BLOCKED_URL_MARKERS):
        return 0
    if any(url_path.endswith(ext) for ext in BLOCKED_EXTENSIONS):
        return 0

    slug_toks = tokenize(url_path.split("/")[-1])
    slug_match = all(t in slug_toks for t in core_tokens)
    
    label_toks = tokenize(label.lower())
    label_match = all(t in label_toks for t in core_tokens)

    if not slug_match and not label_match:
        return 0

    score = 0
    if slug_match: score += 100
    if label_match: score += 40
    
    q_years = {t for t in q_tokens if re.fullmatch(r"(?:19|20)\d{2}", t)}
    if q_years:
        cand_years = {t for t in (slug_toks + label_toks) if re.fullmatch(r"(?:19|20)\d{2}", t)}
        if cand_years and not (q_years & cand_years):
            return 0

    if any(x in url_path for x in ["/category/", "/genre/", "/tag/", "/page/"]):
        score -= 100

    return score

def verify_page(url: str, title: str) -> str | None:
    try:
        final_url, raw_html = fetch_with_meta(url, timeout=VERIFY_TIMEOUT)
    except Exception:
        return None

    if any(urlparse(final_url.lower()).path.endswith(ext) for ext in BLOCKED_EXTENSIONS):
        return None

    parser = PageContentParser()
    try:
        parser.feed(raw_html)
    except Exception:
        return None
    page_title, headings, body = parser.summary()

    if len(body) < 250:
        return None

    combined_lower = f"{page_title} {headings} {body[:3000]}".lower()
    if any(phrase in combined_lower for phrase in SOFT_404_PHRASES):
        return None

    return final_url

def search_single_site(site_url: str, title: str) -> list[tuple[str, str, str]]:
    domain = normalise_domain(site_url)
    search_urls = discover_search_url(site_url, title)
    candidates = {}
    
    for search_url in search_urls:
        try:
            body = fetch(search_url, timeout=SEARCH_REQUEST_TIMEOUT)
            parser = LinkParser()
            parser.feed(body)
            for href, label in parser.links:
                absolute = urljoin(search_url, href)
                if normalise_domain(absolute) != domain or absolute.rstrip("/") == site_url.rstrip("/"):
                    continue
                score = score_link(title, absolute, label)
                if score > 0:
                    candidates[absolute] = (score, label or title)
            if candidates:
                break
        except Exception:
            continue

    if not candidates:
        ddg_url = f"https://html.duckduckgo.com/html/?q=site%3A{domain}+{quote_plus(title)}"
        try:
            body = fetch(ddg_url, timeout=SEARCH_REQUEST_TIMEOUT)
            parser = LinkParser()
            parser.feed(body)
            for href, label in parser.links:
                if "uddg=" in href:
                    clean_href = unquote(href.split("uddg=")[1].split("&")[0])
                    if normalise_domain(clean_href) == domain:
                        score = score_link(title, clean_href, label)
                        if score > 0:
                            candidates[clean_href] = (score + 10, label or title)
        except Exception:
            pass

    ranked = sorted(candidates.items(), key=lambda x: x[1][0], reverse=True)
    results = []
    
    for url, (score, label) in ranked[:3]:
        final_url = verify_page(url, title)
        if final_url:
            results.append((domain, final_url, label))
        if len(results) >= 2:
            break
    return results

def search_all_sites(title: str) -> list[tuple[str, str, str]]:
    sites = SITES.get("movie", []) + SITES.get("tv", [])
    if not sites:
        return []
        
    merged_results = []
    with ThreadPoolExecutor(max_workers=10) as executor:
        future_to_site = {executor.submit(search_single_site, site, title): site for site in sites}
        for future in as_completed(future_to_site):
            try:
                res = future.result()
                merged_results.extend(res)
            except Exception as exc:
                LOGGER.error("Site search failed: %s", exc)
    return merged_results

# ---------------------------------------------------------------------------
# Telegram Handlers
# ---------------------------------------------------------------------------

def telegram(method: str, **params: object) -> object:
    request = Request(
        TELEGRAM_API.format(BOT_TOKEN, method),
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    api_timeout = max(REQUEST_TIMEOUT + 20, int(params.get("timeout", 0)) + 20)
    with urlopen(request, timeout=api_timeout) as response:
        payload = json.loads(response.read().decode())
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "Telegram API request failed"))
    return payload.get("result")

def send(chat_id: int, text: str, reply_markup: dict | None = None) -> None:
    params: dict[str, object] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    telegram("sendMessage", **params)

def home_markup() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🎥 Movies", "callback_data": "mode:movie"}, {"text": "📺 TV Shows", "callback_data": "mode:tv"}],
            [{"text": "⭐ Favorites", "callback_data": "favorites"}],
            [{"text": "ℹ️ About", "callback_data": "about"}],
        ]
    }

def ask_question_markup(options: list[tuple[str, str]]) -> dict:
    """Builds a keyboard with a list of (Label, CallbackData) options."""
    keyboard = []
    for label, callback in options[:10]: # Max 10 to fit Telegram
        keyboard.append([{"text": label[:60], "callback_data": callback}])
    keyboard.append([{"text": "🏠 Home", "callback_data": "home"}])
    return {"inline_keyboard": keyboard}

def result_page_markup(session: SearchSession, page: int) -> dict:
    page_count = max(1, (len(session.results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    start = page * RESULTS_PER_PAGE
    keyboard: list[list[dict]] = []
    
    for item in session.results[start:start + RESULTS_PER_PAGE]:
        # UI Card format: Movie Name (Year) - [Site Domain]
        button_text = f"🎬 {item['title']} - [{item['site']}]"
        keyboard.append([{"text": button_text[:60], "url": item["url"]}])

    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Previous", "callback_data": f"results:{page - 1}"})
    if page + 1 < page_count:
        nav.append({"text": "Next ➡️", "callback_data": f"results:{page + 1}"})
    if nav:
        keyboard.append(nav)
        
    keyboard.append([{"text": "🏠 Home", "callback_data": "home"}])
    return {"inline_keyboard": keyboard}

def result_page_text(session: SearchSession, page: int) -> str:
    page_count = max(1, (len(session.results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    
    # Futuristic / Clean UI
    text = f'🔍 <b>Results for:</b> "{session.query.title()}"\n'
    text += f"⚡ <i>Found in {session.search_time:.2f}s</i>\n\n"
    text += f"📄 Page {page + 1}/{page_count}"
    return text

def send_result_page(chat_id: int, session: SearchSession, page: int) -> None:
    page_count = max(1, (len(session.results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    session.page = max(0, min(page, page_count - 1))
    # Parse mode HTML lets us use bold text
    telegram("sendMessage", 
             chat_id=chat_id, 
             text=result_page_text(session, session.page), 
             reply_markup=result_page_markup(session, session.page),
             parse_mode="HTML",
             disable_web_page_preview=True)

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

def delete_for_master(chat_id: int, command: str) -> None:
    scope = {"deletecache": "cache", "deletestorage": "storage", "deleteall": "all"}[command]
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

def public_commands() -> list[dict[str, str]]:
    return [
        {"command": "start", "description": "Open the discovery menu"},
        {"command": "movie", "description": "Search for a movie"},
        {"command": "tv", "description": "Search for a TV show"},
        {"command": "about", "description": "About the bot"},
        {"command": "favorites", "description": "Show favorites"},
        {"command": "history", "description": "Show search history"},
    ]

def handle_message(message: dict) -> None:
    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip()
    if not isinstance(chat_id, int) or not text:
        return

    LOGGER.info("Received message from %s", chat_id)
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
        if MASTER_DELETE_PASSWORD and hmac.compare_digest(text, MASTER_DELETE_PASSWORD):
            delete_for_master(chat_id, pending_command)
        else:
            send(chat_id, "Password required or invalid password.")
        return

    if command in {"start", "help"}:
        send(chat_id, "🎥 <b>Welcome to the Movie Bot!</b>\n\nSend me a movie or TV show title to search across all configured sites.\nChoose a category below or just type a title.", home_markup())
        return

    if command == "about":
        send(chat_id, "⚡ <b>Direct Link Scraper</b>\n\nThis bot searches configured movie sites directly to find the exact movie page link you need, avoiding fake links and homepages.")
        return

    if command == "favorites":
        rows = list_favorites(chat_id)
        reply = "\n".join(f"{escape(title)}\n{url}" for title, url in rows) or "No favorites yet."
        send(chat_id, reply)
        return

    if command == "history":
        rows = list_history(chat_id)
        reply = "\n".join(f"{escape(category)}: {escape(title)}" for title, category in rows) or "No search history yet."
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
        if not MASTER_DELETE_PASSWORD or not hmac.compare_digest(argument.strip(), MASTER_DELETE_PASSWORD):
            send(chat_id, "Password required or invalid password.")
            return
        delete_for_master(chat_id, command)
        return

    if command == "masterstatus":
        if chat_id != MASTER_CHAT_ID:
            return
        send(chat_id, "Bot is running.\nSearch: Direct Site Scraper\nBackend: " + ("Supabase" if supabase_enabled() else "local SQLite"))
        return

    category = "tv" if command == "tv" else "movie"
    if command in {"movie", "tv"}:
        _search_modes[chat_id] = category

    title = argument.strip() if command in {"movie", "tv"} else text

    if not title:
        _search_modes[chat_id] = category
        send(chat_id, f"Send a {category} title to search.", home_markup())
        return

    # Check if the title already contains a year (e.g., "Dune 2021")
    year_match = re.search(r"\b(19|20)\d{2}\b", title)
    if year_match:
        year = year_match.group(0)
        title = title.replace(year, "").strip()
    else:
        year = ""

    msg = send(chat_id, f'🔍 <i>Searching all sites for "{title}"...</i>')
    
    # Start timer
    start_time = time.time()

    try:
        results = search_all_sites(title)
        save_history(chat_id, title, category)

        search_time = time.time() - start_time

        if not results:
            send(chat_id, "❌ No matching titles found on any of the configured sites.")
            return

        # 1. Clean the results into a dictionary format
        parsed_results = []
        for s, u, l in results:
            clean_label = clean_movie_label(l, title)
            # Extract the year from the label if it has one
            label_years = extract_years(clean_label)
            found_year = list(label_years)[0] if label_years else ""
            
            parsed_results.append({
                "site": s, "url": u, "title": clean_label,
                "year": found_year
            })

        # 2. Identify if there are multiple unique titles or years
        unique_years = set(r["year"] for r in parsed_results if r["year"])
        unique_titles = set(r["title"] for r in parsed_results)
        
        needs_clarification = False
        questions = []

        # Condition A: The user didn't specify a year, and we found multiple years
        if not year and len(unique_years) > 1:
            needs_clarification = True
            for y in sorted(unique_years):
                questions.append((f"📅 Year: {y}", f"filter_year:{y}"))

        # Condition B: We found very similar titles but with extra words (e.g., "Interstellar" vs "Interstellar Ella")
        if len(unique_titles) > 1 and not needs_clarification:
            # If there are multiple unique titles, let them pick the exact one
            for t in sorted(unique_titles):
                questions.append((f"🎬 {t}", f"filter_title:{t}"))

        if needs_clarification or len(questions) > 1:
            # Ask the user to pick the correct year or title
            session = SearchSession(query=title, media_type=category, results=parsed_results, page=-1, search_time=search_time)
            _search_sessions[chat_id] = session
            
            msg_text = f'⚠️ <b>Multiple matches found for:</b> "{title}"\n\n'
            if not year and len(unique_years) > 1:
                msg_text += "Please select the correct year to narrow the search:"
            else:
                msg_text += "Please select the exact title you are looking for:"
                
            telegram("sendMessage", chat_id=chat_id, text=msg_text, reply_markup=ask_question_markup(questions), parse_mode="HTML")
            return

        # 3. If only 1 clear result, just show it directly
        session = SearchSession(query=title, media_type=category, results=parsed_results, search_time=search_time)
        _search_sessions[chat_id] = session
        send_result_page(chat_id, session, 0)

    except Exception as exc:
        LOGGER.warning("Search failed: %s", exc)
        send(chat_id, "An error occurred during search.")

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
        except Exception:
            pass

    if data == "home":
        send(chat_id, "What would you like to discover?", home_markup())
        return

    if data == "about":
        send(chat_id, "⚡ <b>Direct Link Scraper</b>\n\nThis bot searches configured movie sites directly to find the exact movie page link you need.", parse_mode="HTML")
        return

    if data == "favorites":
        rows = list_favorites(chat_id)
        reply = "\n".join(f"{escape(title)}\n{url}" for title, url in rows) or "No favorites yet."
        send(chat_id, reply, home_markup())
        return

    if data.startswith("mode:"):
        media_type = data.split(":", 1)[1]
        _search_modes[chat_id] = media_type
        send(chat_id, f"Send a {media_type} title to search.")
        return

    if data.startswith("filter_year:"):
        try:
            year = data.split(":", 1)[1]
        except ValueError:
            return
        session = _search_sessions.get(chat_id)
        if not session:
            return
            
        # Filter existing results by this year
        filtered = [r for r in session.results if r["year"] == year]
        
        # Create a new session for the specific links
        new_session = SearchSession(query=f"{session.query} ({year})", media_type=session.media_type, results=filtered, search_time=session.search_time)
        _search_sessions[chat_id] = new_session
        send_result_page(chat_id, new_session, 0)
        return

    if data.startswith("filter_title:"):
        try:
            exact_title = data.split(":", 1)[1]
        except ValueError:
            return
        session = _search_sessions.get(chat_id)
        if not session:
            return
            
        # Filter existing results by this exact title
        filtered = [r for r in session.results if r["title"] == exact_title]
        
        # Create a new session for the specific links
        new_session = SearchSession(query=exact_title, media_type=session.media_type, results=filtered, search_time=session.search_time)
        _search_sessions[chat_id] = new_session
        send_result_page(chat_id, new_session, 0)
        return

    if data.startswith("results:"):
        try:
            page = int(data.split(":", 1)[1])
        except ValueError:
            return
        session = _search_sessions.get(chat_id)
        if not session or session.page == -1:
            send(chat_id, "Search results expired. Start a new search.")
            return
            
        page_count = max(1, (len(session.results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
        session.page = max(0, min(page, page_count - 1))
        message_id = message.get("message_id")
        
        try:
            if isinstance(message_id, int):
                telegram(
                    "editMessageText", chat_id=chat_id, message_id=message_id,
                    text=result_page_text(session, session.page),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=result_page_markup(session, session.page)
                )
                return
        except Exception as exc:
            LOGGER.warning("Could not edit result page: %s", exc)
        send_result_page(chat_id, session, session.page)

def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s | %(levelname)s | %(message)s")
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")
    if not supabase_enabled():
        db().close()

    threading.Thread(target=start_health_server, daemon=True, name="health").start()

    try:
        telegram("setMyCommands", scope={"type": "default"}, commands=public_commands())
    except Exception as exc:
        LOGGER.warning("Could not publish Telegram commands: %s", exc)

    offset = 0
    while True:
        try:
            updates = telegram("getUpdates", offset=offset, timeout=45, allowed_updates=["message", "callback_query"])
            for update in updates or []:
                update_id = update["update_id"]
                try:
                    if "callback_query" in update:
                        handle_callback_query(update["callback_query"])
                    else:
                        handle_message(update.get("message", {}))
                except Exception:
                    LOGGER.exception("Failed to handle update %s", update_id)
                finally:
                    offset = update_id + 1
        except Exception as exc:
            LOGGER.warning("Polling failed: %s", exc)
            time.sleep(5)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        LOGGER.exception("Fatal bot error")
        raise
