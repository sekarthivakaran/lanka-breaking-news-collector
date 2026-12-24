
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
# TAMIL NEWS SOURCES ONLY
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
# TAMIL LANGUAGE DETECTION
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
# CHECK WHETHER TITLE IS TRUNCATED
# ==================================================

def is_truncated_title(title):

    if not title:
        return True

    title = title.strip()

    return bool(
        re.search(
            r"(?:\.{2,}|…|&#8230;|&hellip;)$",
            title,
            re.IGNORECASE
        )
    )


# ==================================================
# REMOVE TRAILING ELLIPSIS
# ==================================================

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

        if status == 403:

            logging.warning(
                "Access denied (403). Skipping URL: %s",
                url
            )

        else:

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

    # If the original title is already complete,
    # still check the article page for a better title.
    html = get_page(url)

    if not html:

        return remove_trailing_ellipsis(
            fallback_title
        )

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    candidates = []

    # 1. Open Graph title
    og_title = soup.find(
        "meta",
        property="og:title"
    )

    if og_title:

        candidates.append(
            og_title.get("content", "")
        )

    # 2. Twitter title
    twitter_title = soup.find(
        "meta",
        attrs={"name": "twitter:title"}
    )

    if twitter_title:

        candidates.append(
            twitter_title.get("content", "")
        )

    # 3. Main article heading
    for heading in soup.find_all(
        ["h1", "h2"],
        limit=5
    ):

        candidates.append(
            heading.get_text(" ", strip=True)
        )

    # 4. HTML title
    if soup.title:

        candidates.append(
            soup.title.get_text(" ", strip=True)
        )

    valid_candidates = []

    for candidate in candidates:

        candidate = clean_text(candidate)

        if not candidate:
            continue

        if not has_tamil(candidate):
            continue

        candidate = remove_trailing_ellipsis(
            candidate
        )

        if len(candidate) < 5:
            continue

        # Avoid very long page descriptions.
        if len(candidate) > 300:
            continue

        valid_candidates.append(candidate)

    # Prefer the longest complete Tamil title.
    complete_candidates = [
        candidate
        for candidate in valid_candidates
        if not is_truncated_title(candidate)
    ]

    if complete_candidates:

        best_title = max(
            complete_candidates,
            key=len
        )

        logging.info(
            "Full article title found: %s",
            best_title
        )

        return best_title

    # Fall back to original title.
    fallback_title = remove_trailing_ellipsis(
        fallback_title
    )

    if fallback_title:

        return fallback_title

    return ""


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
        or soup.body
        or soup
    )

    paragraphs = []
    seen = set()

    for paragraph in article_area.find_all("p"):

        paragraph_text = clean_text(
            paragraph.get_text(" ", strip=True)
        )

        if (
            len(paragraph_text) > 40
            and paragraph_text not in seen
        ):

            paragraphs.append(paragraph_text)
            seen.add(paragraph_text)

    content = "\n\n".join(
        paragraphs[:10]
    )

    if len(content) < 80:

        description = soup.find(
            "meta",
            attrs={"name": "description"}
        )

        if description:

            content = description.get(
                "content",
                ""
            ).strip()

    return content


# ==================================================
# SAVE TAMIL NEWS IN FIRESTORE
# ==================================================
def remove_source_prefix_from_old_titles(db):

    logging.info("Starting old news title cleanup...")

    docs = db.collection("news").stream()

    updated = 0

    for doc in docs:

        data = doc.to_dict() or {}

        title = clean_text(data.get("title_ta", ""))
        source = clean_text(data.get("source_name", ""))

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
                "Cleaned old title: %s",
                new_title
            )

    logging.info(
        "Old title cleanup completed. Updated: %s",
        updated
    )

def save_news(db, source, title, content, url):

    if not title or not url:
        return False

    title = clean_text(title)

    # Remove source name from the beginning of headline.
    source_clean = clean_text(source)

    if source_clean:
        title = re.sub(
            r"^" + re.escape(source_clean) + r"\s*[-–—:|]\s*",
            "",
            title,
            flags=re.IGNORECASE
        ).strip()

    content = (content or "").strip()

    if len(title) < 5:
        return False

    # Reject non-Tamil headlines.
    if not has_tamil(title):

        logging.info(
            "Skipped non-Tamil headline: %s",
            title
        )

        return False

    # Content must contain Tamil.
    if not content or not has_tamil(content):

        content = title
    document_id = make_id(url)

    reference = (
        db.collection("news")
        .document(document_id)
    )

    existing_snapshot = reference.get()

    if existing_snapshot.exists:

        existing_data = (
            existing_snapshot.to_dict() or {}
        )

        existing_title = clean_text(
            existing_data.get("title_ta", "")
        )

        updates = {}

        # Preserve existing timestamp.
        if not existing_data.get("timestamp"):

            updates["timestamp"] = (
                firestore.SERVER_TIMESTAMP
            )

        # Remove old Sinhala fields.
        if "title_si" in existing_data:

            updates["title_si"] = (
                firestore.DELETE_FIELD
            )

        if "content_si" in existing_data:

            updates["content_si"] = (
                firestore.DELETE_FIELD
            )

        # Update title if old Firebase title was truncated.
        if (
            existing_title
            and is_truncated_title(existing_title)
            and not is_truncated_title(title)
            and len(title) > len(existing_title)
        ):

            updates["title_ta"] = title

            logging.info(
                "Updating truncated headline: %s",
                title
            )

        # Repair missing Tamil title.
        elif not existing_title:

            updates["title_ta"] = title

        # Update missing content.
        if not existing_data.get("content_ta"):

            updates["content_ta"] = content

        if updates:

            reference.update(updates)

            logging.info(
                "Existing news updated: %s",
                title
            )

            return False

        logging.info(
            "Already exists: %s",
            existing_title or title
        )

        return False

    news_data = {
        "title_ta": title,
        "content_ta": content,

        "title_si": firestore.DELETE_FIELD,
        "content_si": firestore.DELETE_FIELD,

        "category": "breaking",
        "province": "All Provinces",
        "source_name": source,
        "source_url": url,
        "active": True,
        "translation_status": "tamil_only",
        "timestamp": firestore.SERVER_TIMESTAMP
    }

    reference.set(
        news_data,
        merge=True
    )

    logging.info(
        "Saved Tamil news: %s",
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

        if response.status_code == 403:

            logging.warning(
                "RSS access denied (403): %s",
                feed_url
            )

            return 0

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

            original_title = clean_text(
                entry.get("title", "")
            )

            link = entry.get(
                "link",
                ""
            ).strip()

            if not original_title or not link:
                continue

            # Try to retrieve the complete headline.
            title = get_full_article_title(
                link,
                original_title
            )

            if not title or not has_tamil(title):

                logging.info(
                    "Skipped non-Tamil RSS headline: %s",
                    title
                )

                continue

            summary = clean_text(
                entry.get("summary", "")
            )

            content = get_article_content(link)

            if not content or not has_tamil(content):
                content = summary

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

    except requests.exceptions.HTTPError as error:

        status = (
            error.response.status_code
            if error.response is not None
            else "Unknown"
        )

        logging.warning(
            "RSS HTTP error %s: %s",
            status,
            feed_url
        )

        return 0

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

    base_do = (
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

        original_title = clean_text(
            a.get_text(" ", strip=True)
        )

        if (
            len(original_title) < 15
            or len(original_title) > 200
        ):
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

        article_do = (
            parsed.netloc
            .lower()
            .replace("www.", "")
        )

        if article_do != base_do:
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

        # Get complete headline from article page.
        title = get_full_article_title(
            article_url,
            original_title
        )

        if not title or not has_tamil(title):
            continue

        content = get_article_content(
            article_url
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

    total = 0

    logging.info(
        "Trying website: %s",
        home_url
    )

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
# REMOVE OLD SINHALA NEWS
# ==================================================

def remove_old_sinhala_news(db):

    deleted = 0
    batch = db.batch()
    count = 0

    logging.info(
        "Starting old Sinhala news cleanup..."
    )

    for doc in db.collection("news").stream():

        data = doc.to_dict() or {}

        title = str(
            data.get("title_ta") or ""
        )

        content = str(
            data.get("content_ta") or ""
        )

        title_si = str(
            data.get("title_si") or ""
        )

        content_si = str(
            data.get("content_si") or ""
        )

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

        # Delete Sinhala or non-Tamil documents.
        if has_sinhala or not has_tamil(title):

            batch.delete(doc.reference)

            deleted += 1
            count += 1

            logging.info(
                "Deleting old non-Tamil news: %s",
                title[:80]
            )

        if count >= 400:

            batch.commit()

            batch = db.batch()
            count = 0

    if count > 0:

        batch.commit()

    logging.info(
        "Old Sinhala/non-Tamil news deleted: %s",
        deleted
    )


# ==================================================
# MAIN
# ==================================================

def main():

    db = initialize_firebase()

    # Run Sinhala cleanup once only.
    # After successful cleanup, comment out this line.
    remove_old_sinhala_news(db)

    # Remove Yarlosai and other source names
    # from old Firebase news headlines.
    remove_source_prefix_from_old_titles(db)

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
        "TAMIL NEWS COLLECTION COMPLETED"
    )

    logging.info(
        "New Tamil news: %s",
        total
    )

    logging.info(
        "================================"
    )


if __name__ == "__main__":
    main()
