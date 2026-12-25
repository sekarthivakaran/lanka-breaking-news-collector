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

    # Yarlosai website introduction/footer
    yarlosai_markers = [
        "இயல், இசை, நாடகம்",
        "நான்காம் தமிழான கணினித் தமிழ்",
        "இணைய ஊடகமாகப் பரிணமித்திருக்கிறது",
        "பரிணமித்திருக்கிறது யாழ்ஓசை",
        "யாழ்ஓசை"
    ]

    if any(
        marker in value
        for marker in yarlosai_markers
    ):
        return True

    # Jaffna Zone branding and promotional text
    jaffna_markers = [
        "jaffna breaking news",
        "jaffna zone",
        "breaking news 24x7",
        "jaffna breaking news 24x7"
    ]

    if any(
        marker in lower
        for marker in jaffna_markers
    ):
        return True

    # Common website footer / promotional text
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

    if any(
        marker in lower
        for marker in common_markers
    ):
        return True

    # Tamilwin: trailing location lists
    # Example: Jaffna, Scarborough, Canada,
    # Germany, United Kingdom etc.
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

        # Only remove paragraphs that look like
        # a location directory, not ordinary news.
        if matches >= 3 and comma_count >= 3:
            return True

    return False


# ==================================================
# CLEAN ARTICLE CONTENT
# ==================================================

def clean_article_content(content, source=""):

    if not content:
        return ""

    # Split paragraphs
    paragraphs = re.split(
        r"\n+",
        content
    )

    cleaned = []

    for paragraph in paragraphs:

        paragraph = clean_text(paragraph)

        if not paragraph:
            continue

        # Remove source footer paragraphs
        if is_unwanted_footer(
            paragraph,
            source
        ):
            logging.info(
                "Removed unwanted footer from %s",
                source
            )
            break

        # Remove very short website labels
        if paragraph.lower() in [
            "jaffna breaking news 24x7",
            "jaffna zone",
            "yarlosai"
        ]:
            continue

        cleaned.append(paragraph)

    result = "\n\n".join(cleaned).strip()

    # Remove unwanted branding appearing at
    # the end of the complete content.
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

    # Remove unwanted HTML sections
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

    # Remove common advertisement / widget blocks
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

        if is_unwanted_footer(
            paragraph_text,
            source
        ):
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

    # Use meta description only if no proper content exists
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
# REMOVE SOURCE PREFIX FROM OLD TITLES
# ==================================================

def remove_source_prefix_from_old_titles(db):

    logging.info("Starting old title cleanup...")

    for doc in db.collection("news").stream():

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



# ==================================================
# CLEAN OLD FIREBASE NEWS CONTENT
# ==================================================

def clean_old_news_content(db):

    logging.info("Starting old news content cleanup...")

    updated = 0
    batch = db.batch()
    batch_count = 0

    try:
        query = (
            db.collection("news")
            .order_by("__name__")
            .limit(100)
        )

        docs = query.stream()

        for doc in docs:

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

                batch.update(
                    doc.reference,
                    {"content_ta": cleaned}
                )

                updated += 1
                batch_count += 1

                logging.info(
                    "Cleaned old news: %s",
                    data.get("title_ta", "")[:80]
                )

                if batch_count >= 400:
                    batch.commit()
                    batch = db.batch()
                    batch_count = 0

        if batch_count > 0:
            batch.commit()

        logging.info(
            "Old content cleanup completed. Updated: %s",
            updated
        )

    except Exception as e:
        logging.error(
            "Old news cleanup failed: %s",
            e
        )


# ==================================================
# SAVE NEWS IN FIRESTORE
# ==================================================

def save_news(db, source, title, content, url):

    if not title or not url:
        return False

    title = clean_text(title)

    source_clean = clean_text(source)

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

    existing_snapshot = reference.get()

    if existing_snapshot.exists:

        existing_data = (
            existing_snapshot.to_dict() or {}
        )

        existing_title = clean_text(
            existing_data.get("title_ta", "")
        )

        old_content = existing_data.get(
            "content_ta",
            ""
        )

        updates = {}

        if not existing_data.get("timestamp"):
            updates["timestamp"] = (
                firestore.SERVER_TIMESTAMP
            )

        if "title_si" in existing_data:
            updates["title_si"] = firestore.DELETE_FIELD

        if "content_si" in existing_data:
            updates["content_si"] = firestore.DELETE_FIELD

        if (
            existing_title
            and is_truncated_title(existing_title)
            and not is_truncated_title(title)
            and len(title) > len(existing_title)
        ):
            updates["title_ta"] = title

        elif not existing_title:
            updates["title_ta"] = title

        # Clean and update existing article content
        # This repairs old footer text too.
        cleaned_old_content = clean_article_content(
            old_content,
            source
        )

        if cleaned_old_content != str(old_content or "").strip():

            updates["content_ta"] = cleaned_old_content

        elif not old_content and content:

            updates["content_ta"] = content

        if updates:

            reference.update(updates)

            logging.info(
                "Existing news cleaned/updated: %s",
                title
            )

        else:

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

            batch.delete(doc.reference)

            deleted += 1
            count += 1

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

    # Run only if you still need Sinhala cleanup.
    # After successful cleanup, keep this commented.
    # remove_old_sinhala_news(db)

    # Clean old Firebase news content
    # clean_old_news_content(db)

    # Remove source names from old headlines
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

    logging.info("================================")
    logging.info("TAMIL NEWS COLLECTION COMPLETED")
    logging.info("New Tamil news: %s", total)
    logging.info("================================")


if __name__ == "__main__":
    main()
