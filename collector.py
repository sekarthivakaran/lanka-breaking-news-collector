import os
import json
import hashlib
import logging
import time
import re

from urllib.parse import urljoin, urlparse, urldefrag

import requests
import feedparser
import firebase_admin

from firebase_admin import credentials, firestore
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ==================================================
# LOGGING
# ==================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(message)s"
)


# ==================================================
# NEWS SOURCES
# ==================================================

SOURCES = [
    ("Newsfirst Tamil", "https://www.newsfirst.lk/tamil/latest"),
    ("Tamilwin", "https://tamilwin.com/local-news"),
    ("IBC Tamil", "https://ibctamil.com/"),
    ("Jaffna Zone", "https://jaffnazone.com/"),
    ("Yarlosai", "https://yarlosai.com/"),
    ("Lankadeepa", "https://www.lankadeepa.lk/"),
    ("Sinhala News", "https://sinhala.news.lk/")
]


SOURCE_ALTERNATES = {
    "Newsfirst Tamil": [
        "https://tamil.newsfirst.lk/",
        "https://www.newsfirst.lk/tamil/"
    ],

    "Ada Derana Tamil": [
        "https://adaderanatamil.lk/",
        "https://adaderanatamil.lk/categories/breakingnews"
    ]
}


PRIORITY_SOURCES = [
    "Ada Derana Tamil",
    "Newsfirst Tamil"
]


# ==================================================
# HTTP SESSION
# ==================================================

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,"
        "application/xml;q=0.9,*/*;q=0.8"
    ),
    "Accept-Language": "ta,si,en;q=0.8"
}


SESSION = requests.Session()
SESSION.headers.update(HEADERS)


retry_strategy = Retry(
    total=1,
    connect=1,
    read=0,
    backoff_factor=1,
    status_forcelist=[500, 502, 503, 504],
    allowed_methods=["GET"]
)


adapter = HTTPAdapter(max_retries=retry_strategy)

SESSION.mount("https://", adapter)
SESSION.mount("http://", adapter)


# Separate session for translation

TRANSLATION_SESSION = requests.Session()
TRANSLATION_SESSION.headers.update(HEADERS)


# ==================================================
# TRANSLATION SETTINGS
# ==================================================

TRANSLATION_DELAY = 1.2

MAX_TRANSLATION_CHUNK = 450

MAX_CONTENT_TRANSLATION = 900

LAST_TRANSLATION_TIME = 0

TRANSLATION_DISABLED = False

TRANSLATION_FALLBACKS = 0

TRANSLATION_CACHE = {}


# ==================================================
# LANGUAGE DETECTION
# ==================================================

def detect_language(text):

    if any("\u0B80" <= char <= "\u0BFF" for char in text):
        return "ta"

    if any("\u0D80" <= char <= "\u0DFF" for char in text):
        return "si"

    # English or other unsupported source language.
    # English source news will still be translated
    # into Tamil and Sinhala.
    return "en"


# ==================================================
# TRANSLATION REQUEST
# ==================================================

def translate_chunk(text, source_lang, target_lang):

    global LAST_TRANSLATION_TIME
    global TRANSLATION_DISABLED
    global TRANSLATION_FALLBACKS

    if not text or source_lang == target_lang:
        return text

    if TRANSLATION_DISABLED:
        TRANSLATION_FALLBACKS += 1
        return text

    cache_key = (
        source_lang,
        target_lang,
        text
    )

    if cache_key in TRANSLATION_CACHE:
        return TRANSLATION_CACHE[cache_key]

    try:

        elapsed = time.time() - LAST_TRANSLATION_TIME

        if elapsed < TRANSLATION_DELAY:
            time.sleep(TRANSLATION_DELAY - elapsed)

        params = {
            "q": text,
            "langpair": f"{source_lang}|{target_lang}"
        }

        my_memory_email = os.environ.get(
            "MYMEMORY_EMAIL", ""
        ).strip()

        if my_memory_email:
            params["de"] = my_memory_email

        logging.info(
            "Translation request: %s -> %s",
            source_lang,
            target_lang
        )

        response = TRANSLATION_SESSION.get(
            "https://api.mymemory.translated.net/get",
            params=params,
            timeout=(4, 10)
        )

        LAST_TRANSLATION_TIME = time.time()

        if response.status_code == 429:

            logging.warning(
                "Translation API rate limit reached. "
                "Disabling translation for this run."
            )

            TRANSLATION_DISABLED = True
            TRANSLATION_FALLBACKS += 1

            return text

        response.raise_for_status()

        data = response.json()

        translated = data.get(
            "responseData", {}
        ).get("translatedText", "")

        translated = BeautifulSoup(
            translated,
            "html.parser"
        ).get_text(" ", strip=True)

        if (
            translated
            and data.get("responseStatus") == 200
        ):

            TRANSLATION_CACHE[cache_key] = translated

            return translated

        logging.warning(
            "Translation unavailable: %s -> %s",
            source_lang,
            target_lang
        )

    except requests.exceptions.Timeout:

        logging.warning(
            "Translation timeout: %s -> %s",
            source_lang,
            target_lang
        )

    except Exception as error:

        logging.warning(
            "Translation failed: %s",
            error
        )

    TRANSLATION_FALLBACKS += 1

    return text


# ==================================================
# TRANSLATE LONG TEXT
# ==================================================

def translate_text(text, source_lang, target_lang):

    if not text or source_lang == target_lang:
        return text

    words = text.split()

    chunks = []

    current = ""

    for word in words:

        if len(current) + len(word) + 1 > MAX_TRANSLATION_CHUNK:

            if current:
                chunks.append(current)

            current = word

        else:

            current = (
                current + " " + word
            ).strip()

    if current:
        chunks.append(current)

    translated_chunks = []

    for index, chunk in enumerate(chunks):

        translated = translate_chunk(
            chunk,
            source_lang,
            target_lang
        )

        translated_chunks.append(translated)

        if TRANSLATION_DISABLED:

            translated_chunks.extend(
                chunks[index + 1:]
            )

            break

    return " ".join(translated_chunks)


# ==================================================
# FIREBASE
# ==================================================

def initialize_firebase():

    if not firebase_admin._apps:

        key = os.environ["FIREBASE_SERVICE_ACCOUNT"]

        service_account = json.loads(key)

        cred = credentials.Certificate(
            service_account
        )

        firebase_admin.initialize_app(cred)

    return firestore.client()


# ==================================================
# UNIQUE NEWS ID
# ==================================================

def make_id(url):

    return hashlib.sha256(
        url.encode("utf-8")
    ).hexdigest()


# ==================================================
# GET WEBSITE PAGE
# ==================================================

def get_page(url):

    try:

        response = SESSION.get(
            url,
            timeout=(5, 15)
        )

        response.raise_for_status()

        return response.text

    except requests.exceptions.HTTPError as error:

        status = (
            error.response.status_code
            if error.response is not None
            else "Unknown"
        )

        logging.warning(
            "Page HTTP error %s: %s",
            status,
            url
        )

        return None

    except Exception as error:

        logging.warning(
            "Page error %s: %s",
            error,
            url
        )

        return None


# ==================================================
# DISCOVER RSS FEEDS
# ==================================================

def discover_feeds(home_url, html):

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    feeds = []

    for link in soup.find_all("link"):

        feed_type = link.get(
            "type", ""
        ).lower()

        if "rss" in feed_type or "atom" in feed_type:

            href = link.get("href")

            if href:
                feeds.append(
                    urljoin(home_url, href)
                )

    parsed = urlparse(home_url)

    base = (
        f"{parsed.scheme}://{parsed.netloc}"
    )

    feeds.extend([
        urljoin(base, "/feed/"),
        urljoin(base, "/rss"),
        urljoin(base, "/feed")
    ])

    return list(dict.fromkeys(feeds))


# ==================================================
# GET FULL ARTICLE CONTENT
# ==================================================

def get_article_content(url):

    html = get_page(url)

    if not html:
        return ""

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    for tag in soup([
        "script",
        "style",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "iframe",
        "noscript"
    ]):

        tag.decompose()

    article_area = (
        soup.find("article")
        or soup.find("main")
        or soup.body
        or soup
    )

    paragraphs = []

    seen = set()

    for paragraph in article_area.find_all("p"):

        text = paragraph.get_text(
            " ",
            strip=True
        )

        if len(text) > 40 and text not in seen:

            paragraphs.append(text)
            seen.add(text)

    content = "\n\n".join(paragraphs[:10])

    if len(content) < 80:

        description = soup.find(
            "meta",
            attrs={"name": "description"}
        )

        if description:

            content = description.get(
                "content", ""
            ).strip()

    return content


# ==================================================
# SAVE NEWS IN FIRESTORE
# TAMIL + SINHALA ONLY
# ==================================================

def save_news(db, source, title, content, url):

    global TRANSLATION_FALLBACKS

    if not title or not url:
        return False

    title = re.sub(
        r"\s+",
        " ",
        title
    ).strip()

    content = content.strip()

    if len(title) < 5:
        return False

    document_id = make_id(url)

    reference = (
        db.collection("news")
        .document(document_id)
    )

    if reference.get().exists:

        logging.info(
            "Already exists: %s",
            title
        )

        return False

    if not content:
        content = title

    title_language = detect_language(title)

    content_language = detect_language(content)

    logging.info(
        "Translating Tamil and Sinhala only: %s",
        title
    )

    fallbacks_before = TRANSLATION_FALLBACKS

    # --------------------------------------------------
    # TITLE TRANSLATION
    # Tamil + Sinhala only
    # --------------------------------------------------

    title_ta = translate_text(
        title,
        title_language,
        "ta"
    )

    title_si = translate_text(
        title,
        title_language,
        "si"
    )

    # --------------------------------------------------
    # CONTENT TRANSLATION
    # Translate first 900 characters only
    # --------------------------------------------------

    content_for_translation = content[
        :MAX_CONTENT_TRANSLATION
    ]

    content_was_limited = (
        len(content) > MAX_CONTENT_TRANSLATION
    )

    content_ta = translate_text(
        content_for_translation,
        content_language,
        "ta"
    )

    content_si = translate_text(
        content_for_translation,
        content_language,
        "si"
    )

    # --------------------------------------------------
    # PRESERVE ORIGINAL TAMIL / SINHALA CONTENT
    # --------------------------------------------------

    if content_language == "ta":
        content_ta = content

    elif content_language == "si":
        content_si = content

    # --------------------------------------------------
    # TRANSLATION STATUS
    # --------------------------------------------------

    translation_complete = (
        TRANSLATION_FALLBACKS == fallbacks_before
        and not content_was_limited
        and not TRANSLATION_DISABLED
    )

    # --------------------------------------------------
    # FIRESTORE DATA
    # ENGLISH FIELDS REMOVED
    # --------------------------------------------------

    news_data = {

        "title_ta": title_ta,
        "title_si": title_si,

        "content_ta": content_ta,
        "content_si": content_si,

        "category": "breaking",

        "province": "All Provinces",

        "source_name": source,

        "source_url": url,

        "active": True,

        "translation_status": (
            "complete"
            if translation_complete
            else "partial"
        ),

        "timestamp": firestore.SERVER_TIMESTAMP
    }

    reference.set(news_data)

    if translation_complete:

        logging.info(
            "Saved with Tamil and Sinhala translation: %s",
            title
        )

    else:

        logging.warning(
            "Saved with partial translation: %s",
            title
        )

    return True


# ==================================================
# COLLECT RSS NEWS
# ==================================================

def collect_rss(db, source_name, feed_url):

    try:

        response = SESSION.get(
            feed_url,
            timeout=(5, 15)
        )

        response.raise_for_status()

        feed = feedparser.parse(
            response.content
        )

        if not feed.entries:

            logging.warning(
                "No RSS entries: %s",
                feed_url
            )

            return 0

        count = 0

        for entry in feed.entries[:10]:

            title = entry.get(
                "title", ""
            ).strip()

            link = entry.get(
                "link", ""
            ).strip()

            if not title or not link:
                continue

            summary = BeautifulSoup(
                entry.get("summary", ""),
                "html.parser"
            ).get_text(
                " ",
                strip=True
            )

            content = get_article_content(link)

            if not content:
                content = summary

            if save_news(
                db,
                source_name,
                title,
                content,
                link
            ):

                count += 1

        logging.info(
            "RSS collection %s: %s new news",
            source_name,
            count
        )

        return count

    except Exception as error:

        logging.warning(
            "RSS error %s: %s",
            feed_url,
            error
        )

        return 0


# ==================================================
# COLLECT HTML NEWS
# ==================================================

def collect_html_news(
    db,
    source_name,
    home_url,
    html
):

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    base_domain = (
        urlparse(home_url)
        .netloc
        .lower()
        .replace("www.", "")
    )

    saved = 0

    checked = set()

    ignored_titles = [
        "சமீபத்திய செய்திகள்",
        "செய்தித் தொகுப்பு",
        "மேலும் வாசிக்க",
        "அதிகம் படித்தவை",
        "சிறப்பு கட்டுரைகள்",
        "செய்திகள்",
        "முகப்பு",
        "latest news",
        "read more",
        "news archive",
        "most read",
        "you may also like",
        "more news",
        "home",
        "entertainment",
        "horoscope",
        "இந்த நாள் அன்று"
    ]

    ignored_paths = [
        "/category/",
        "/tag/",
        "/author/",
        "/page/",
        "/feed",
        "/rss",
        "/search",
        "/contact",
        "/about",
        "/login",
        "/register"
    ]

    for a in soup.find_all(
        "a",
        href=True
    ):

        title = a.get_text(
            " ",
            strip=True
        )

        title = re.sub(
            r"\s+",
            " ",
            title
        ).strip()

        if len(title) < 15 or len(title) > 200:
            continue

        title_lower = title.lower()

        if any(
            ignored.lower() in title_lower
            for ignored in ignored_titles
        ):
            continue

        article_url = urljoin(
            home_url,
            a["href"]
        )

        article_url = urldefrag(
            article_url
        )[0]

        parsed = urlparse(article_url)

        article_domain = (
            parsed.netloc
            .lower()
            .replace("www.", "")
        )

        if article_domain != base_domain:
            continue

        if article_url in checked:
            continue

        checked.add(article_url)

        path = parsed.path.lower()

        if not path or path == "/":
            continue

        if any(
            item in path
            for item in ignored_paths
        ):
            continue

        if path.endswith((
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".pdf",
            ".mp4",
            ".mp3",
            ".xml"
        )):
            continue

        content = get_article_content(
            article_url
        )

        if len(content) < 80:
            continue

        if save_news(
            db,
            source_name,
            title,
            content,
            article_url
        ):

            saved += 1

        if saved >= 8:
            break

    logging.info(
        "HTML collection %s: %s new news",
        source_name,
        saved
    )

    return saved


# ==================================================
# COLLECT EACH NEWS WEBSITE
# ==================================================

def collect_source(
    db,
    source_name,
    home_url
):

    logging.info(
        "Checking source: %s",
        source_name
    )

    urls = SOURCE_ALTERNATES.get(
        source_name,
        [home_url]
    )

    urls = list(dict.fromkeys(
        [home_url] + urls
    ))

    total = 0

    for current_url in urls:

        logging.info(
            "Trying website: %s",
            current_url
        )

        html = get_page(current_url)

        if not html:

            logging.warning(
                "Cannot access URL: %s",
                current_url
            )

            continue

        feeds = discover_feeds(
            current_url,
            html
        )

        for feed_url in feeds:

            total += collect_rss(
                db,
                source_name,
                feed_url
            )

        if (
            source_name in PRIORITY_SOURCES
            or total == 0
        ):

            total += collect_html_news(
                db,
                source_name,
                current_url,
                html
            )

    logging.info(
        "Total collected from %s: %s",
        source_name,
        total
    )

    return total


# ==================================================
# MAIN
# ==================================================

def main():

    global TRANSLATION_DISABLED
    global TRANSLATION_FALLBACKS

    db = initialize_firebase()

    total = 0

    for source_name, source_url in SOURCES:

        try:

            count = collect_source(
                db,
                source_name,
                source_url
            )

            total += count

        except Exception as error:

            logging.exception(
                "Source failed %s: %s",
                source_name,
                error
            )

    logging.info(
        "================================"
    )

    logging.info(
        "COLLECTION COMPLETED"
    )

    logging.info(
        "New news: %s",
        total
    )

    logging.info(
        "================================"
    )

    if TRANSLATION_DISABLED:

        logging.warning(
            "Translation disabled because API rate limit was reached."
        )

    logging.info(
        "Translation fallbacks: %s",
        TRANSLATION_FALLBACKS
    )


if __name__ == "__main__":
    main()
