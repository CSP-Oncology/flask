""" Ethical web scraping with requests and BeautifulSoup (the CSP Web Scraping lesson's backend/scraper.py)

Every web page this backend reads goes through here, so the same rules apply everywhere:
  1. Permission   robots.txt is read first (cached per site); a page it disallows is never fetched.
  2. Honesty      every request says who we are with one User-Agent.
  3. Politeness   at least POLITE_DELAY seconds between requests to the same site, and a timeout.
  4. Safety       only http(s) links are followed or kept (no javascript:, mailto: or data:).
  5. Errors       raise_for_status() stops on 403, 404, 500... so a bad page is never saved.
Only public pages are read: nothing behind a login, no personal data. Sites that offer an official
feed or API (Google News RSS, PubMed, YouTube...) are read through that instead (model/media.py).

model/news.py uses it for Sesh's News page; model/media.py for a page's title, summary and picture.
"""
import re
import threading
import time
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup


USER_AGENT = "OncologySeshAPI/1.0 (CSP student project; educational web scraper)"
HEADERS = {"User-Agent": USER_AGENT}
TIMEOUT = 15        # seconds to wait for a server before giving up
POLITE_DELAY = 1.0  # seconds between two requests to the same site
ROBOTS_TTL = 3600   # read a site's robots.txt again after an hour

_robots = {}        # site -> (time read, parser)
_last_request = {}  # site -> time of our last request there
_lock = threading.Lock()


class Disallowed(OSError):
    """ The site's robots.txt asks scrapers not to read this page """


def _is_http_url(url):
    parsed = urlparse(url or '')
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _site(url):
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _wait_politely(site):
    """ Sleep until POLITE_DELAY has passed since our last request to this site """
    with _lock:
        wait = _last_request.get(site, 0) + POLITE_DELAY - time.time()
        _last_request[site] = time.time() + max(wait, 0)
    if wait > 0:
        time.sleep(wait)


def robots_allows(url):
    """
    Whether the site's robots.txt lets our User-Agent read this page.
    Same rules as Python's robotparser: no robots.txt (404) allows everything, a site that
    refuses robots.txt itself (401 / 403) allows nothing, and a site we can't reach is skipped.
    """
    site = _site(url)
    cached = _robots.get(site)
    if cached is None or time.time() - cached[0] > ROBOTS_TTL:
        parser = RobotFileParser(f"{site}/robots.txt")
        _wait_politely(site)
        try:
            response = requests.get(parser.url, headers=HEADERS, timeout=TIMEOUT)
            if response.status_code in (401, 403):
                parser.disallow_all = True
            elif response.status_code >= 400:
                parser.allow_all = True
            else:
                parser.parse(response.text.splitlines())
        except requests.RequestException:
            parser.allow_all = True  # unreachable now; fetching the page itself will fail and say why
        _robots[site] = cached = (time.time(), parser)
    return cached[1].can_fetch(USER_AGENT, url)


def fetch(url, accept="text/html"):
    """
    GET a public page, after checking robots.txt and waiting politely.
    Returns the requests Response; raises Disallowed, or requests' errors (both are OSErrors).
    """
    if not _is_http_url(url):
        raise ValueError(f"not a web address: {url!r}")
    if not robots_allows(url):
        raise Disallowed(f"robots.txt of {_site(url)} disallows {url}")
    _wait_politely(_site(url))
    response = requests.get(url, headers={**HEADERS, "Accept": accept}, timeout=TIMEOUT)
    response.raise_for_status()
    return response


def fetch_soup(url):
    """ (BeautifulSoup parse tree of the page, its address after redirects, the Response) """
    response = fetch(url)
    return BeautifulSoup(response.text, "html.parser"), response.url, response


def scrape_public_items(page_url, tag_name="h2", css_class=None):
    """
    The lesson's scraper: every <tag_name class=css_class> on a public page that holds a link,
    as {title, url}, with relative links made absolute and anything but http(s) left out.
    """
    soup, final_url, _ = fetch_soup(page_url)
    elements = soup.find_all(tag_name, class_=css_class) if css_class else soup.find_all(tag_name)
    items = []
    for element in elements:
        title = element.get_text(" ", strip=True)
        link = element if element.name == "a" else element.find("a")
        href = link["href"].strip() if link and link.has_attr("href") else ""
        full_url = urljoin(final_url, href) if href else ""
        if title and _is_http_url(full_url):
            items.append({"title": title, "url": full_url})
    return items


def script_sources(soup, page_url):
    """ The full addresses of a page's <script src="..."> files """
    return [urljoin(page_url, tag["src"]) for tag in soup.find_all("script", src=True)
            if _is_http_url(urljoin(page_url, tag["src"]))]


# A picture whose address says it is the site's logo or icon, or a stand-in, isn't the story's own
NOT_A_PHOTO = re.compile(r'favicon|logo|[/_.-]icons?[/_.-]|sprite|placeholder|default|blank|avatar|badge|banner-ad|\.svg(\?|$)', re.IGNORECASE)


def page_picture(soup, page_url):
    """
    The page's own picture: its og:image / twitter:image, else the first large picture in the
    article itself. Logos, icons and stand-ins are skipped; '' when the page has none of its own.
    """
    meta = page_meta(soup)
    for candidate in (meta.get('image'), meta.get('image:src')):
        url = urljoin(page_url, candidate or '')
        if candidate and _is_http_url(url) and not NOT_A_PHOTO.search(url):
            return url
    body = soup.find('article') or soup.find('main') or soup.body
    for img in (body.find_all('img') if body else []):
        url = urljoin(page_url, img.get('data-src') or img.get('src') or '')
        width = img.get('width') or ''
        small = width.isdigit() and int(width) < 300
        if _is_http_url(url) and not small and not NOT_A_PHOTO.search(url):
            return url
    return ''


def page_meta(soup):
    """
    A page's own description of itself: its Open Graph / Twitter / standard <meta> tags
    (title, description, image, site_name, published_time), and its <title> if it has no og:title.
    """
    meta = {}
    for tag in soup.find_all("meta"):
        name = tag.get("property") or tag.get("name") or ""
        content = tag.get("content")
        if name and content is not None:
            meta.setdefault(name.lower().split(":")[-1], content.strip())
    if not meta.get("title") and soup.title and soup.title.string:
        meta["title"] = soup.title.string.strip()
    return meta
