
import os
import json
import hashlib
import logging
import time
from urllib.parse import urljoin, urlparse, urldefrag

import requests
import feedparser
import firebase_admin
from firebase_admin import credentials, firestore
from bs4 import BeautifulSoup

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(message)s"
)

SOURCES = [
    ("Ada Derana Tamil", "https://adaderanatamil.lk/"),
    ("Newsfirst Tamil", "https://tamil.newsfirst.lk/"),
    ("Tamilwin", "https://tamilwin.com/srilanka"),
    ("IBC Tamil", "https://ibctamil.com/"),
    ("Jaffna Zone", "https://jaffnazone.com/"),
    ("Yarlosai", "https://yarlosai.com/"),
    ("Ada Derana Sinhala", "https://sinhala.adaderana.lk/"),
    ("Lankadeepa", "https://www.lankadeepa.lk/"),
    ("Sinhala News", "https://sinhala.news.lk/"),
    ("Hiru News", "https://hirunews.lk/")
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
    )
}


# --------------------------------
# LANGUAGE DETECTION
# --------------------------------

def detect_language(text):
    if any("\u0B80" <= char <= "\u0BFF" for char in text):
        return "ta"

    if any("\u0D80" <= char <= "\u0DFF" for char in text):
        return "si"

    return "en"


# --------------------------------
# TRANSLATION
# --------------------------------

def translate_chunk(text, source_lang, target_lang):
    if not text or source_lang == target_lang:
        return text

    try:
        response = requests.get(
            "https://api.mymemory.translated.net/get",
            params={
                "q": text,
                "langpair": f"{source_lang}|{target_lang}"
            },
            headers=HEADERS,
            timeout=30
        )

        response.raise_for_status()
        data = response.json()

        translated = data.get(
            "responseData", {}
        ).get("translatedText", "")

        if (
            translated
            and data.get("responseStatus") == 200
        ):
            return translated

        logging.warning(
            "Translation unavailable: %s to %s",
            source_lang,
            target_lang
        )

    except Exception as error:
        logging.warning("Translation error: %s", error)

    return text


def translate_text(text, source_lang, target_lang):
    if not text or source_lang == target_lang:
        return text

    # MyMemory request size is limited.
    # Split longer text into smaller word-based chunks.
    words = text.split()
    chunks = []
    current = ""

    for word in words:
        if len(current) + len(word) + 1 > 450:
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

    for chunk in chunks:
        translated_chunks.append(
            translate_chunk(
                chunk,
                source_lang,
                target_lang
            )
        )

        time.sleep(0.3)

    return " ".join(translated_chunks)


# --------------------------------
# FIREBASE
# --------------------------------

def initialize_firebase():
    if not firebase_admin._apps:
        key = os.environ["FIREBASE_SERVICE_ACCOUNT"]
        service_account = json.loads(key)

        cred = credentials.Certificate(service_account)

        firebase_admin.initialize_app(cred)

    return firestore.client()


# --------------------------------
# UNIQUE NEWS ID
# --------------------------------

def make_id(url):
    return hashlib.sha256(
        url.encode("utf-8")
    ).hexdigest()


# --------------------------------
# GET WEBSITE PAGE
# --------------------------------

def get_page(url):
    try:
        response = requests.get(
            url,
            headers=HEADERS,
            timeout=25
        )

        response.raise_for_status()

        return response.text

    except Exception as error:
        logging.warning(
            "Page error %s: %s",
            url,
            error
        )

        return None


# --------------------------------
# DISCOVER RSS FEEDS
# --------------------------------

def discover_feeds(home_url, html):
    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    feeds = []

    for link in soup.find_all("link"):
        feed_type = link.get("type", "").lower()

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


# --------------------------------
# GET FULL ARTICLE CONTENT
# --------------------------------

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
        "iframe"
    ]):
        tag.decompose()

    paragraphs = []

    for paragraph in soup.find_all("p"):
        text = paragraph.get_text(
            " ",
            strip=True
        )

        if len(text) > 40:
            paragraphs.append(text)

    return "\n\n".join(paragraphs[:15])


# --------------------------------
# SAVE NEWS IN FIRESTORE
# --------------------------------

def save_news(db, source, title, content, url):

    if not title or not url:
        return False

    title = title.strip()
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

    # Detect title and content language separately.
    title_language = detect_language(title)
    content_language = detect_language(content)

    logging.info(
        "Translating: %s",
        title
    )

    # Translate headlines.
    title_ta = translate_text(
        title, title_language, "ta"
    )

    title_en = translate_text(
        title, title_language, "en"
    )

    title_si = translate_text(
        title, title_language, "si"
    )

    # Translate article content.
    content_ta = translate_text(
        content, content_language, "ta"
    )

    content_en = translate_text(
        content, content_language, "en"
    )

    content_si = translate_text(
        content, content_language, "si"
    )

    news_data = {
        "title_ta": title_ta,
        "title_en": title_en,
        "title_si": title_si,

        "content_ta": content_ta,
        "content_en": content_en,
        "content_si": content_si,

        "category": "breaking",
        "province": "All Provinces",

        "source_name": source,
        "source_url": url,

        "active": True,

        "timestamp": firestore.SERVER_TIMESTAMP
    }

    reference.set(news_data)

    logging.info(
        "Saved in 3 languages: %s",
        title
    )

    return True


# --------------------------------
# COLLECT RSS NEWS
# --------------------------------

def collect_rss(db, source_name, feed_url):

    try:
        response = requests.get(
            feed_url,
            headers=HEADERS,
            timeout=25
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

        for entry in feed.entries[:20]:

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


# --------------------------------
# COLLECT HTML NEWS
# --------------------------------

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
        .replace("www.", "")
    )

    saved = 0
    checked = set()

    for a in soup.find_all(
        "a",
        href=True
    ):

        title = a.get_text(
            " ",
            strip=True
        )

        article_url = urljoin(
            home_url,
            a["href"]
        )

        article_url = urldefrag(
            article_url
        )[0]

        if len(title) < 15 or len(title) > 250:
            continue

        parsed = urlparse(article_url)

        article_domain = (
            parsed.netloc.replace("www.", "")
        )

        if article_domain != base_domain:
            continue

        if article_url in checked:
            continue

        checked.add(article_url)

        path = parsed.path.lower()

        if not path or path == "/":
            continue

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

        if not content:
            continue

        if save_news(
            db,
            source_name,
            title,
            content,
            article_url
        ):
            saved += 1

        if saved >= 15:
            break

    logging.info(
        "HTML collection %s: %s new news",
        source_name,
        saved
    )

    return saved


# --------------------------------
# COLLECT EACH NEWS WEBSITE
# --------------------------------

def collect_source(
    db,
    source_name,
    home_url
):

    logging.info(
        "Checking source: %s",
        source_name
    )

    html = get_page(home_url)

    total = 0

    if html:

        feeds = discover_feeds(
            home_url,
            html
        )

        for feed_url in feeds:

            total += collect_rss(
                db,
                source_name,
                feed_url
            )

        # If RSS finds no new news,
        # try collecting from HTML.
        if total == 0:

            total += collect_html_news(
                db,
                source_name,
                home_url,
                html
            )

    else:

        logging.warning(
            "Cannot access source: %s",
            source_name
        )

    return total


# --------------------------------
# MAIN
# --------------------------------

def main():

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

            logging.error(
                "Source failed %s: %s",
                source_name,
                error
            )

    logging.info(
        "Collection completed. New news: %s",
        total
    )


if __name__ == "__main__":
    main()
