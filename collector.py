import os
import json
import hashlib
import logging
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import requests
import feedparser
import firebase_admin
from firebase_admin import credentials, firestore
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO)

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
    "User-Agent": "Mozilla/5.0 (compatible; LankaBreakingNewsCollector/1.0)"
}
def detect_language(text):
    if any("\u0B80" <= char <= "\u0BFF" for char in text):
        return "ta"

    if any("\u0D80" <= char <= "\u0DFF" for char in text):
        return "si"

    return "en"


def translate_text(text, source_lang, target_lang):
    if not text or source_lang == target_lang:
        return text

    try:
        response = requests.get(
            "https://api.mymemory.translated.net/get",
            params={
                "q": text[:450],
                "langpair": f"{source_lang}|{target_lang}"
            },
            headers=HEADERS,
            timeout=20
        )

        response.raise_for_status()
        data = response.json()

        translated = data.get("responseData", {}).get(
            "translatedText", ""
        )

        if translated and data.get("responseStatus") == 200:
            return translated

    except Exception as error:
        logging.warning("Translation error: %s", error)

    return text

def initialize_firebase():
    if not firebase_admin._apps:
        key = os.environ["FIREBASE_SERVICE_ACCOUNT"]
        service_account = json.loads(key)

        cred = credentials.Certificate(service_account)
        firebase_admin.initialize_app(cred)

    return firestore.client()


def make_id(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def get_page(url):
    try:
        response = requests.get(
            url,
            headers=HEADERS,
            timeout=20
        )
        response.raise_for_status()
        return response.text
    except Exception as error:
        logging.warning("Page error %s: %s", url, error)
        return None


def discover_feeds(home_url, html):
    soup = BeautifulSoup(html, "html.parser")
    feeds = []

    for link in soup.find_all("link"):
        feed_type = link.get("type", "").lower()

        if "rss" in feed_type or "atom" in feed_type:
            href = link.get("href")

            if href:
                feeds.append(urljoin(home_url, href))

    parsed = urlparse(home_url)
    base = f"{parsed.scheme}://{parsed.netloc}"

    feeds.extend([
        urljoin(base, "/feed/"),
        urljoin(base, "/rss"),
        urljoin(base, "/feed")
    ])

    return list(dict.fromkeys(feeds))


def get_article_content(url):
    html = get_page(url)

    if not html:
        return ""

    soup = BeautifulSoup(html, "html.parser")

    for tag in soup([
        "script", "style", "nav", "header",
        "footer", "aside", "form"
    ]):
        tag.decompose()

    paragraphs = []

    for paragraph in soup.find_all("p"):
        text = paragraph.get_text(" ", strip=True)

        if len(text) > 40:
            paragraphs.append(text)

    return "\n\n".join(paragraphs[:15])


def save_news(db, source, title, content, url):
    if not title or not url:
        return False

    title = title.strip()
    content = content.strip()

    if len(title) < 5:
        return False

    document_id = make_id(url)
    reference = db.collection("news").document(document_id)

    if reference.get().exists:
        return False

    if not content:
        content = title

    # Detect original language
    source_lang = detect_language(title)

    # Translate headline
    title_ta = translate_text(title, source_lang, "ta")
    title_en = translate_text(title, source_lang, "en")
    title_si = translate_text(title, source_lang, "si")

    # Translate news content
    content_ta = translate_text(content, source_lang, "ta")
    content_en = translate_text(content, source_lang, "en")
    content_si = translate_text(content, source_lang, "si")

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

    logging.info("Saved in 3 languages: %s", title)
    return True


def collect_rss(db, source_name, feed_url):
    try:
        response = requests.get(
            feed_url,
            headers=HEADERS,
            timeout=20
        )
        response.raise_for_status()

        feed = feedparser.parse(response.content)

        count = 0

        for entry in feed.entries[:20]:
            title = entry.get("title", "").strip()
            link = entry.get("link", "").strip()

            if not title or not link:
                continue

            summary = BeautifulSoup(
                entry.get("summary", ""),
                "html.parser"
            ).get_text(" ", strip=True)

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

        return count

    except Exception as error:
        logging.warning(
            "RSS error %s: %s",
            feed_url,
            error
        )
        return 0
        
        def collect_html_news(db, source_name, home_url, html):
    soup = BeautifulSoup(html, "html.parser")
    base_domain = urlparse(home_url).netloc.replace("www.", "")
    saved = 0
    checked = set()

    for a in soup.find_all("a", href=True):
        title = a.get_text(" ", strip=True)
        article_url = urljoin(home_url, a["href"]).split("#")[0]

        if len(title) < 15 or len(title) > 250:
            continue

        parsed = urlparse(article_url)
        article_domain = parsed.netloc.replace("www.", "")

        if article_domain != base_domain:
            continue

        if article_url in checked:
            continue

        checked.add(article_url)

        path = parsed.path.lower()

        if not path or path == "/":
            continue

        if any(x in path for x in [
            "/category/", "/tag/", "/author/",
            "/page/", "/feed", "/rss",
            "/search", "/contact", "/about"
        ]):
            continue

        if path.endswith((
            ".jpg", ".jpeg", ".png", ".webp",
            ".pdf", ".mp4", ".mp3", ".xml"
        )):
            continue

        content = get_article_content(article_url)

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
def collect_source(db, source_name, home_url):
    logging.info("Checking source: %s", source_name)

    html = get_page(home_url)
    total = 0

    if html:
        feeds = discover_feeds(home_url, html)

        for feed_url in feeds:
            total += collect_rss(
                db,
                source_name,
                feed_url
            )

        if total == 0:
            total += collect_html_news(
                db,
                source_name,
                home_url,
                html
            )
    else:
        logging.warning("Cannot access source: %s", source_name)

    return total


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

    logging.info("Collection completed. New news: %s", total)


if __name__ == "__main__":
    main()
