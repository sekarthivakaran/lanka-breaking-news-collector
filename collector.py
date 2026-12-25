
import os
import json
import hashlib
import logging
import re

from urllib.parse import urljoin, urlparse, urldefrag

import requests
import feedparser
import firebase_admin

from firebase_admin import credentials, firestore
from google.api_core.exceptions import (
    AlreadyExists,
    ResourceExhausted
)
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
# TAMIL NEWS SOURCES
# ==================================================

SOURCES = [
    ("Tamilwin", "https://tamilwin.com/local-news"),
    ("IBC Tamil", "https://ibctamil.com/"),
    ("Jaffna Zone", "https://jaffnazone.com/"),
    ("Yarlosai", "https://yarlosai.com/")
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
    "Accept-Language": "ta,en;q=0.9"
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


# ==================================================
# TAMIL DETECTION
# ==================================================

def has_tamil(text):

    if not text:
        return False

    return any(
        "\u0B80" <= char <= "\u0BFF"
        for char in text
    )


# ==================================================
# CLEAN TEXT
# ==================================================

def clean_text(text):

    text = BeautifulSoup(
        text or "",
        "html.parser"
    ).get_text(" ", strip=True)

    return re.sub(
        r"\s+",
        " ",
        text
    ).strip()


# ==================================================
# REMOVE SOURCE FOOTERS / ADVERTISEMENTS
# ==================================================

def is_unwanted_footer(text, source=""):

    value = clean_text(text)
    lower = value.lower()

    if not value:
        return True

    yarlosai_markers = [
        "இயல், இசை, நாடகம்",
        "நான்காம் தமிழான கணினித் தமிழ்",
        "இணைய ஊடகமாகப் பரிணமித்திருக்கிறது",
        "பரிணமித்திருக்கிறது யாழ்ஓசை",
        "யாழ்ஓசை"
    ]

    if any(marker in value for marker in yarlosai_markers):
        return True

    jaffna_markers = [
        "jaffna breaking news",
        "jaffna zone",
        "breaking news 24x7",
        "jaffna breaking news 24x7"
    ]

    if any(marker in lower for marker in jaffna_markers):
        return True

    common_markers = [
        "subscribe to our newsletter",
        "follow us on",
        "download our app",
        "advertisement",
        "sponsored content",
        "related articles",
        "related news",
        "you may also like",
        "read more news",
        "all rights reserved",
        "copyright",
        "privacy policy",
        "terms and conditions",
        "எம்முடன் இணைந்திருங்கள்",
        "எங்களை பின்தொடர",
        "மேலும் செய்திகள்",
        "தொடர்புடைய செய்திகள்",
        "விளம்பரம்"
    ]

    if any(marker in lower for marker in common_markers):
        return True

    if source.lower() == "tamilwin":

        location_markers = [
            "sri lanka",
            "india",
            "canada",
            "germany",
            "france",
            "switzerland",
            "united kingdom",
            "united states",
            "nigeria",
            "scarborough",
            "birmingham",
            "wembley",
            "paris",
            "neuss",
            "freiburg"
        ]

        matches = sum(
            1 for marker in location_markers
            if marker in lower
        )

        comma_count = value.count(",")

        if matches >= 3 and comma_count >= 3:
            return True

    return False


# ==================================================
# CLEAN ARTICLE CONTENT
# ==================================================

def clean_article_content(content, source=""):

    if not content:
        return ""

    paragraphs = re.split(r"\n+", content)

    cleaned = []

    for paragraph in paragraphs:

        paragraph = clean_text(paragraph)

        if not paragraph:
            continue

        if is_unwanted_footer(paragraph, source):

            logging.info(
                "Removed unwanted footer from %s",
                source
            )

            break

        if paragraph.lower() in [
            "jaffna breaking news 24x7",
            "jaffna zone",
            "yarlosai"
        ]:
            continue

        cleaned.append(paragraph)

    result = "\n\n".join(cleaned).strip()

    result = re.sub(
        r"(?:Jaffna\s+Breaking\s+News\s*24x7|Jaffna\s+Zone)\s*$",
        "",
        result,
        flags=re.IGNORECASE
    ).strip()

    return result


# ==================================================
# CHECK TRUNCATED TITLE
# ==================================================

def is_truncated_title(title):

    if not title:
        return True

    return bool(
        re.search(
            r"(?:\.{2,}|…|&#8230;|&hellip;)$",
            title.strip(),
            re.IGNORECASE
        )
    )


def remove_trailing_ellipsis(title):

    return re.sub(
        r"(?:\.{2,}|…|&#8230;|&hellip;)\s*$",
        "",
        title or "",
        flags=re.IGNORECASE
    ).strip()


# ==================================================
# FIREBASE
# ==================================================

def initialize_firebase():

    if not firebase_admin._apps:

        key = os.environ["FIREBASE_SERVICE_ACCOUNT"]

        service_account = json.loads(key)

        cred = credentials.Certificate(service_account)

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
# GET FULL ARTICLE TITLE
# ==================================================

def get_full_article_title(url, fallback_title=""):

    fallback_title = clean_text(fallback_title)

    html = get_page(url)

    if not html:
        return remove_trailing_ellipsis(fallback_title)

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    candidates = []

    og_title = soup.find(
        "meta",
        property="og:title"
    )

    if og_title:
        candidates.append(
            og_title.get("content", "")
        )

    twitter_title = soup.find(
        "meta",
        attrs={"name": "twitter:title"}
    )

    if twitter_title:
        candidates.append(
            twitter_title.get("content", "")
        )

    for heading in soup.find_all(
        ["h1", "h2"],
        limit=5
    ):
        candidates.append(
            heading.get_text(" ", strip=True)
        )

    if soup.title:
        candidates.append(
            soup.title.get_text(" ", strip=True)
        )

    valid = []

    for candidate in candidates:

        candidate = clean_text(candidate)

        if not candidate or not has_tamil(candidate):
            continue

        candidate = remove_trailing_ellipsis(candidate)

        if len(candidate) < 5 or len(candidate) > 300:
            continue

        valid.append(candidate)

    complete = [
        item for item in valid
        if not is_truncated_title(item)
    ]

    if complete:
        return max(complete, key=len)

    return remove_trailing_ellipsis(fallback_title)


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
            "type",
            ""
        ).lower()

        if "rss" in feed_type or "atom" in feed_type:

            href = link.get("href")

            if href:
                feeds.append(
                    urljoin(home_url, href)
                )

    parsed = urlparse(home_url)

    base = f"{parsed.scheme}://{parsed.netloc}"

    feeds.extend([
        urljoin(base, "/feed/"),
        urljoin(base, "/rss"),
        urljoin(base, "/feed")
    ])

    return list(dict.fromkeys(feeds))


# ==================================================
# GET FULL ARTICLE CONTENT
# ==================================================

def get_article_content(url, source=""):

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
        "noscript",
        "button",
        "svg"
    ]):
        tag.decompose()

    for element in soup.find_all(
        class_=re.compile(
            r"advert|social|share|related|sidebar|footer|widget|popular|location",
            re.IGNORECASE
        )
    ):
        element.decompose()

    article_area = (
        soup.find("article")
        or soup.body
        or soup
    )

    paragraphs = []
    seen = set()

    for paragraph in article_area.find_all("p"):

        paragraph_text = clean_text(
            paragraph.get_text(" ", strip=True)
        )

        if not paragraph_text:
            continue

        if len(paragraph_text) < 25:
            continue

        if is_unwanted_footer(paragraph_text, source):

            logging.info(
                "Stopped at footer paragraph: %s",
                source
            )

            break

        if paragraph_text in seen:
            continue

        paragraphs.append(paragraph_text)
        seen.add(paragraph_text)

    content = "\n\n".join(paragraphs[:15])

    content = clean_article_content(
        content,
        source
    )

    if len(content) < 80:

        description = soup.find(
            "meta",
            attrs={"name": "description"}
        )

        if description:

            content = clean_article_content(
                description.get("content", ""),
                source
            )

    return content


# ==================================================
# SAVE NEWS IN FIRESTORE
# ==================================================

def save_news(db, source, title, content, url):

    if not title or not url:
        return False

    title = clean_text(title)

    source_clean = clean_text(source)

    # Remove source prefix from new titles
    if source_clean:

        title = re.sub(
            r"^" + re.escape(source_clean) + r"\s*[-–—:|]\s*",
            "",
            title,
            flags=re.IGNORECASE
        ).strip()

    content = clean_article_content(
        content or "",
        source
    )

    if len(title) < 5:
        return False

    # Tamil-only headline
    if not has_tamil(title):

        logging.info(
            "Skipped non-Tamil headline: %s",
            title
        )

        return False

    if not content or not has_tamil(content):
        content = title

    document_id = make_id(url)

    reference = (
        db.collection("news")
        .document(document_id)
    )

    news_data = {
        "title_ta": title,
        "content_ta": content,
        "category": "breaking",
        "source_name": source,
        "source_url": url,
        "active": True,
        "translation_status": "tamil_only",
        "timestamp": firestore.SERVER_TIMESTAMP
    }

    try:

        # Atomic create:
        # No preliminary reference.get() read.
        # Existing document IDs cannot be overwritten.
        reference.create(news_data)

        logging.info(
            "Saved Tamil news: %s",
            title
        )

        return True

    except AlreadyExists:

        logging.info(
            "Already exists: %s",
            title
        )

        return False

    except ResourceExhausted:

        logging.error(
            "Firestore quota exceeded while saving news."
        )

        raise


# ==================================================
# COLLECT RSS NEWS
# ==================================================

def collect_rss(db, source_name, feed_url):

    try:

        response = SESSION.get(
            feed_url,
            timeout=(5, 15)
        )

        if response.status_code == 403:
            return 0

        response.raise_for_status()

        feed = feedparser.parse(
            response.content
        )

        if not feed.entries:
            return 0

        count = 0

        for entry in feed.entries[:10]:

            original_title = clean_text(
                entry.get("title", "")
            )

            link = entry.get("link", "").strip()

            if not original_title or not link:
                continue

            title = get_full_article_title(
                link,
                original_title
            )

            if not title or not has_tamil(title):
                continue

            summary = clean_text(
                entry.get("summary", "")
            )

            content = get_article_content(
                link,
                source_name
            )

            if not content or not has_tamil(content):

                content = clean_article_content(
                    summary,
                    source_name
                )

            if not content or not has_tamil(content):
                content = title

            if save_news(
                db,
                source_name,
                title,
                content,
                link
            ):
                count += 1

        logging.info(
            "RSS collection %s: %s new Tamil news",
            source_name,
            count
        )

        return count

    except ResourceExhausted:
        raise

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
    examined = 0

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

        original_title = clean_text(
            a.get_text(" ", strip=True)
        )

        if len(original_title) < 15 or len(original_title) > 200:
            continue

        if not has_tamil(original_title):
            continue

        title_lower = original_title.lower()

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

        examined += 1

        # Limit article checks to avoid excessive requests
        if examined > 20:
            break

        title = get_full_article_title(
            article_url,
            original_title
        )

        if not title or not has_tamil(title):
            continue

        content = get_article_content(
            article_url,
            source_name
        )

        if not content or not has_tamil(content):
            content = title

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
        "HTML collection %s: %s new Tamil news",
        source_name,
        saved
    )

    return saved


# ==================================================
# COLLECT EACH SOURCE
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

    total = 0

    html = get_page(home_url)

    if not html:

        logging.warning(
            "Cannot access source: %s",
            source_name
        )

        return 0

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

    if total == 0:

        total += collect_html_news(
            db,
            source_name,
            home_url,
            html
        )

    logging.info(
        "Total collected from %s: %s",
        source_name,
        total
    )

    return total


# ==================================================
# OPTIONAL OLD NEWS CLEANUP
# ==================================================
# These functions are intentionally NOT called by main().
# Run maintenance separately only when needed.
# Do not run a full collection scan every hour.


def remove_source_prefix_from_old_titles(db):

    logging.info("Starting old title cleanup...")

    updated = 0

    try:

        for doc in db.collection("news").limit(100).stream():

            data = doc.to_dict() or {}

            title = clean_text(
                data.get("title_ta", "")
            )

            source = clean_text(
                data.get("source_name", "")
            )

            if not title or not source:
                continue

            pattern = (
                r"^" + re.escape(source) +
                r"\s*[-–—:|]\s*"
            )

            new_title = re.sub(
                pattern,
                "",
                title,
                count=1,
                flags=re.IGNORECASE
            ).strip()

            if new_title and new_title != title:

                doc.reference.update({
                    "title_ta": new_title
                })

                updated += 1

        logging.info(
            "Old title cleanup completed. Updated: %s",
            updated
        )

    except ResourceExhausted:

        logging.error(
            "Quota exceeded during old title cleanup."
        )

        raise


def clean_old_news_content(db):

    logging.info("Starting old content cleanup...")

    updated = 0

    try:

        for doc in db.collection("news").limit(100).stream():

            data = doc.to_dict() or {}

            content = data.get("content_ta", "")
            source = data.get("source_name", "")

            if not content or not isinstance(content, str):
                continue

            cleaned = clean_article_content(
                content,
                source
            )

            if cleaned and cleaned != content.strip():

                doc.reference.update({
                    "content_ta": cleaned
                })

                updated += 1

        logging.info(
            "Old content cleanup completed. Updated: %s",
            updated
        )

    except ResourceExhausted:

        logging.error(
            "Quota exceeded during old content cleanup."
        )

        raise


def remove_old_sinhala_news(db):

    logging.info(
        "Starting old Sinhala news cleanup..."
    )

    deleted = 0

    try:

        for doc in db.collection("news").limit(100).stream():

            data = doc.to_dict() or {}

            title = str(data.get("title_ta") or "")
            content = str(data.get("content_ta") or "")

            title_si = str(data.get("title_si") or "")
            content_si = str(data.get("content_si") or "")

            texts = [
                title,
                content,
                title_si,
                content_si
            ]

            has_sinhala = any(
                "\u0D80" <= char <= "\u0DFF"
                for value in texts
                for char in value
            )

            if has_sinhala or not has_tamil(title):

                doc.reference.delete()

                deleted += 1

        logging.info(
            "Old Sinhala/non-Tamil news deleted: %s",
            deleted
        )

    except ResourceExhausted:

        logging.error(
            "Quota exceeded during Sinhala cleanup."
        )

        raise


# ==================================================
# MAIN
# ==================================================

def main():

    db = initialize_firebase()

    # IMPORTANT:
    # Do not run old-news cleanup every hour.
    # These are intentionally disabled.
    #
    # remove_old_sinhala_news(db)
    # clean_old_news_content(db)
    # remove_source_prefix_from_old_titles(db)

    total = 0

    for source_name, source_url in SOURCES:

        try:

            count = collect_source(
                db,
                source_name,
                source_url
            )

            total += count

        except ResourceExhausted:

            logging.error(
                "Firestore quota exceeded. "
                "Stopping collector to avoid more requests."
            )

            break

        except Exception as error:

            logging.exception(
                "Source failed %s: %s",
                source_name,
                error
            )

    logging.info("================================")
    logging.info("TAMIL NEWS COLLECTION COMPLETED")
    logging.info("New Tamil news: %s", total)
    logging.info("================================")


# ==================================================
# RUN
# ==================================================

if __name__ == "__main__":
    main()
