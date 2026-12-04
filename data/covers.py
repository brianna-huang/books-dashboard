import logging
import re
import time
from difflib import SequenceMatcher

import requests
import streamlit as st

from config import GOOGLE_BOOKS_API_KEY

GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"
logging.basicConfig(level=logging.WARNING)  # no-op if a handler already exists
logger = logging.getLogger(__name__)


@st.cache_data(ttl=3600, show_spinner=False)
def _search_google_books(query):
    """Low-level call to the Google Books API.

    Returns (items, error). Splitting these apart matters: a `None` result used to
    mean either "no book matched" or "the HTTP request itself failed" (timeout,
    blocked network, rate limit, bad response)- and there was no way to tell which
    from the UI. Now the caller gets the real error string when something goes wrong.

    Retries once on 429 (rate limited), since Google's unauthenticated quota is
    shared across every anonymous caller and can produce occasional transient
    429s even under light use. If GOOGLE_BOOKS_API_KEY is set, requests use that
    key's own quota instead of the shared anonymous pool, which is the real fix.
    """
    params = {"q": query, "maxResults": 10, "country": "US"}
    if GOOGLE_BOOKS_API_KEY:
        params["key"] = GOOGLE_BOOKS_API_KEY

    last_error = None
    for attempt in range(2):  # initial try + 1 retry
        try:
            resp = requests.get(
                GOOGLE_BOOKS_URL,
                params=params,
                headers={"User-Agent": "Mozilla/5.0 (compatible; BooksDashboard/1.0)"},
                timeout=10,
            )
            if resp.status_code == 429:
                last_error = "429 Too Many Requests"
                retry_after = float(resp.headers.get("Retry-After", 1.5))
                if attempt == 0:
                    time.sleep(min(retry_after, 3))
                    continue
                return None, last_error
            resp.raise_for_status()
            return resp.json().get("items"), None
        except requests.exceptions.RequestException as e:
            last_error = str(e)
            break
 
    return None, last_error


MAX_COVER_SCORE = 10


def _same_author(ours, theirs):
    """Compare surnames loosely so "JRR Tolkein" still matches "J. R. R. Tolkien"."""
    ours, theirs = _normalize(ours).split(), _normalize(theirs).split()
    if not ours or not theirs:
        return False
    return SequenceMatcher(None, ours[-1], theirs[-1]).ratio() >= 0.8 or "".join(ours) == "".join(theirs)


def _normalize(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def get_cover_url(title, author):
    """Look up a book cover thumbnail via the Google Books API. Returns None if not found."""
    logger.warning("get_cover_url called | title=%r | author=%r", title, author)

    if not title:
        return None
    if not isinstance(author, str):
        author = ""

    stripped_title = title.split("(")[0].strip()
    wanted_titles = {_normalize(title), _normalize(stripped_title)}

    def _cover(item):
        image_links = item.get("volumeInfo", {}).get("imageLinks", {})
        url = image_links.get("thumbnail") or image_links.get("smallThumbnail")
        return url.replace("http://", "https://") if url else None

    # Build query attempts in order of specificity: full title+author, then a
    # de-parenthesized title (e.g. "(Xenogenesis Book 1)" often hurts matching),
    # then title-only in case author formatting doesn't match Google's records.
    by_author = f' inauthor:"{author}"' if author else ""
    queries = [f'intitle:"{title}"{by_author}']
    if stripped_title and stripped_title != title:
        queries.append(f'intitle:"{stripped_title}"{by_author}')
    queries.append(f'intitle:"{stripped_title or title}"')

    # Google's top hit is often a sequel ("Legendary: A Caraval Novel"), box
    # set, translation, or a different author's book with the same title, so
    # score every result instead of trusting the first one.
    best_cover, best_score = None, 0
    for query in queries:
        items, error = _search_google_books(query)
        if error:
            # If we're being rate limited, further fallback queries will just
            # fail the same way. Stop burning through the limit and bail out.
            if "429" in error:
                break
            continue
        for item in items or []:
            cover = _cover(item)
            info = item.get("volumeInfo", {})
            authors = info.get("authors") or []
            if not cover or (author and not any(_same_author(author, a) for a in authors)):
                continue
            # "Title: Subtitle" counts as a near match so graphic novels and
            # special editions can't beat an exact title.
            full_title = (info.get("title") or "").split("(")[0]
            title_score = 3 if _normalize(full_title) in wanted_titles else 2 * (
                _normalize(full_title.split(":")[0]) in wanted_titles
            )
            has_isbn = any(i.get("type", "").startswith("ISBN") for i in info.get("industryIdentifiers", []))
            score = (
                4 * bool(authors)
                + title_score
                + (info.get("language") == "en")
                + has_isbn
                + 1  # any cover beats none
            )
            if score > best_score:
                best_cover, best_score = cover, score
            if score == MAX_COVER_SCORE:
                return cover

    return best_cover
