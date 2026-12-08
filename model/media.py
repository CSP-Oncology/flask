""" In the Media: outside coverage of Sesh and its people (news articles, videos, papers, interviews)

Nothing here is scraped from social sites. sync_media() asks free, public search feeds for the
keywords and people in __init__.py (MEDIA_KEYWORDS, MEDIA_PUBMED_AUTHORS) and upserts what they find:
  - Google News RSS        articles and interviews, no key needed
  - PubMed (NCBI E-utils)  research papers, no key needed
  - YouTube Data API v3    videos, only when YOUTUBE_API_KEY is set (it is free, with a daily quota)
Admins can also add any link by hand (an interview, podcast, LinkedIn post...) on the admin Media page.

Keyword searches catch unrelated stories too ("Sesh" is a common word), so a found item goes live by
itself only when it names a trusted term (MEDIA_TRUSTED_TERMS); the rest wait as "pending" for an admin.
An admin's Approve or Hide is never undone by a later sync.
"""
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from sqlalchemy import inspect, text

from __init__ import app, db


KINDS = {
    'article': 'Article',
    'interview': 'Interview',
    'video': 'Video',
    'podcast': 'Podcast',
    'paper': 'Research',
    'post': 'Post',
}
STATUSES = ('approved', 'pending', 'hidden')


class MediaItem(db.Model):
    """
    MediaItem Model: one piece of outside coverage.

    Attributes:
        id (Column): Primary key.
        _source (Column): Where it came from: google_news, youtube, pubmed or manual.
        _source_id (Column): Its id there (or a hash of its link), used to upsert on each sync.
        _kind (Column): article, interview, video, podcast, paper or post (KINDS).
        _title, _summary (Column): As the source gives them.
        _publisher (Column): The outlet, channel or journal.
        _url (Column): The original, opened by "Read on ..." / "Watch on ...".
        _image_url (Column): A thumbnail or the outlet's logo.
        _embed_url (Column): A player that shows it on the page (YouTube/Vimeo videos, Spotify/Apple
            podcasts, LinkedIn/Instagram posts), else empty.
        _content (Column): Longer text read on the page (a paper's abstract), else empty.
        _frame_url (Column): The original page when its site lets other sites show it in a frame, else empty.
        _published (Column): "YYYY-MM-DD", for ordering and display.
        _keyword (Column): The search that found it.
        _status (Column): approved (shown), pending (waits for an admin) or hidden.
    """
    __tablename__ = 'media_items'

    id = db.Column(db.Integer, primary_key=True)
    _source = db.Column(db.String(32), nullable=False)
    _source_id = db.Column(db.String(128), unique=True, nullable=False)
    _kind = db.Column(db.String(16), nullable=False, default='article')
    _title = db.Column(db.String(512), nullable=False)
    _summary = db.Column(db.Text, nullable=True)
    _publisher = db.Column(db.String(255), nullable=True)
    _url = db.Column(db.String(1024), nullable=False)
    _image_url = db.Column(db.String(1024), nullable=True)
    _embed_url = db.Column(db.String(512), nullable=True)
    _content = db.Column(db.Text, nullable=True)
    _frame_url = db.Column(db.String(1024), nullable=True)
    _published = db.Column(db.String(10), nullable=True)
    _keyword = db.Column(db.String(255), nullable=True)
    _status = db.Column(db.String(16), nullable=False, default='pending')
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def people(self):
        """ The people from MEDIA_PEOPLE this item is about """
        text = ' '.join([self._title or '', self._summary or '', self._keyword or ''])
        return [name for name, patterns in app.config['MEDIA_PEOPLE'].items()
                if any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)]

    def read(self):
        return {
            "id": self.id,
            "kind": self._kind,
            "kind_label": KINDS.get(self._kind, 'Media'),
            "title": self._title,
            "summary": self._summary or "",
            "publisher": self._publisher or "",
            "url": self._url,
            "image_url": self._image_url or "",
            "embed_url": self._embed_url or "",
            "content": self._content or "",
            "frame_url": self._frame_url or "",
            "date": self._published or "",
            "source": self._source,
            "people": self.people(),
        }

    def read_admin(self):
        return {**self.read(), "status": self._status, "keyword": self._keyword or ""}


# ---- Helpers ----

def _get(url, accept='*/*'):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; OncologySeshAPI/1.0)", "Accept": accept})
    with urllib.request.urlopen(req, timeout=20) as response:
        return response.read().decode('utf-8', errors='replace')


def _http_url(url):
    """ The link if it is http(s), else '' (keeps javascript: and other schemes off the page) """
    url = (url or '').strip()
    return url if urllib.parse.urlparse(url).scheme in ('http', 'https') else ''


def _text(value):
    """ Plain text from a snippet that may hold HTML tags or entities """
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', value or ''))).strip()


def _day(value):
    """ Any date the sources use -> "YYYY-MM-DD" (or "" if unreadable) """
    value = (value or '').strip()
    if not value:
        return ''
    try:
        return parsedate_to_datetime(value).strftime('%Y-%m-%d')  # RSS: "Thu, 03 Dec 2026 08:00:00 GMT"
    except (TypeError, ValueError):
        pass
    match = re.match(r'(\d{4})[-/](\d{1,2})(?:[-/](\d{1,2}))?', value)  # ISO, or PubMed's "2024/11/18 00:00"
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3) or 1):02d}"
    return ''


def _logo(site_url):
    """ An outlet's icon, for stories that come without a picture """
    domain = urllib.parse.urlparse(site_url or '').netloc
    return f'https://www.google.com/s2/favicons?domain={domain}&sz=128' if domain else ''


def _hash(text):
    return hashlib.sha1(text.encode('utf-8')).hexdigest()


def trusted(*texts):
    """ True when any text names a trusted term, so the item can go live without an admin """
    blob = ' '.join(t or '' for t in texts).lower()
    return any(term.lower() in blob for term in app.config['MEDIA_TRUSTED_TERMS'])


def kind_of(title, default='article'):
    if re.search(r'\binterview|\bq ?& ?a\b|in conversation|fireside|conversation with', title, re.IGNORECASE):
        return 'interview'
    if re.search(r'\bpodcast|\bepisode\b', title, re.IGNORECASE):
        return 'podcast'
    return default


YOUTUBE_ID = re.compile(r'(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/)|youtu\.be/)([\w-]{11})')


def youtube_embed(video_id):
    return f'https://www.youtube-nocookie.com/embed/{video_id}'


# Links whose site offers a player or post viewer for other sites: (pattern, player address, kind)
EMBEDS = [
    (YOUTUBE_ID, 'https://www.youtube-nocookie.com/embed/{}', 'video'),
    (re.compile(r'vimeo\.com/(?:video/)?(\d+)'), 'https://player.vimeo.com/video/{}', 'video'),
    (re.compile(r'open\.spotify\.com/(?:embed/)?((?:episode|show)/\w+)'), 'https://open.spotify.com/embed/{}', 'podcast'),
    (re.compile(r'podcasts\.apple\.com/([^#]+)'), 'https://embed.podcasts.apple.com/{}', 'podcast'),
    (re.compile(r'linkedin\.com/(?:posts/[^?#]*?activity-|feed/update/urn:li:activity:)(\d+)'),
     'https://www.linkedin.com/embed/feed/update/urn:li:activity:{}', 'post'),
    (re.compile(r'instagram\.com/(?:p|reel)/([\w-]+)'), 'https://www.instagram.com/p/{}/embed', 'post'),
]


def embed_for(url):
    """ (player address, kind) for a link a site offers a player for, else ('', '') """
    for pattern, player, kind in EMBEDS:
        match = pattern.search(url or '')
        if match:
            return player.format(match.group(1)), kind
    return '', ''


def _fetch_page(url):
    """ (html, address after redirects, whether its site lets other sites show it in a frame) """
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; OncologySeshAPI/1.0)", "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=20) as response:
        headers = response.headers
        ancestors = re.search(r'frame-ancestors([^;]*)', headers.get('Content-Security-Policy', ''), re.IGNORECASE)
        framable = not headers.get('X-Frame-Options') and (not ancestors or '*' in ancestors.group(1).split())
        return response.read().decode('utf-8', errors='replace'), response.geturl(), framable


# ---- Sources: each returns a list of dicts in MediaItem's shape ----

def google_news(keyword):
    url = 'https://news.google.com/rss/search?' + urllib.parse.urlencode(
        {'q': keyword, 'hl': 'en-US', 'gl': 'US', 'ceid': 'US:en'})
    root = ET.fromstring(_get(url, 'application/rss+xml'))
    found = []
    for item in root.iter('item'):
        link = _http_url(item.findtext('link'))
        title = _text(item.findtext('title'))
        if not link or not title:
            continue
        source = item.find('source')
        publisher = _text(source.text) if source is not None else ''
        site = source.get('url', '') if source is not None else ''
        if publisher and title.endswith(f' - {publisher}'):
            title = title[: -len(publisher) - 3]  # Google adds " - Publisher" to every headline
        summary = _text(item.findtext('description'))
        if summary.startswith(title):
            summary = summary[len(title):].strip(' -')  # usually just the headline and outlet again
        if summary == publisher:
            summary = ''
        found.append({
            'source': 'google_news', 'source_id': 'gn-' + _hash(item.findtext('guid') or link),
            'kind': kind_of(title), 'title': title, 'summary': summary, 'publisher': publisher,
            'url': link, 'image_url': _logo(site), 'embed_url': '', 'published': _day(item.findtext('pubDate')),
            'keyword': keyword, 'trusted': trusted(title, summary),
        })
    return found


def youtube(keyword):
    key = app.config['YOUTUBE_API_KEY']
    if not key:
        return []
    url = 'https://www.googleapis.com/youtube/v3/search?' + urllib.parse.urlencode(
        {'part': 'snippet', 'q': keyword, 'type': 'video', 'maxResults': 10, 'order': 'date', 'key': key})
    found = []
    for item in json.loads(_get(url, 'application/json')).get('items', []):
        video_id = item.get('id', {}).get('videoId')
        snippet = item.get('snippet', {})
        if not video_id:
            continue
        title, summary = _text(snippet.get('title')), _text(snippet.get('description'))
        thumbs = snippet.get('thumbnails', {})
        thumb = (thumbs.get('high') or thumbs.get('medium') or thumbs.get('default') or {}).get('url', '')
        found.append({
            'source': 'youtube', 'source_id': f'yt-{video_id}', 'kind': kind_of(title, 'video'),
            'title': title, 'summary': summary, 'publisher': _text(snippet.get('channelTitle')),
            'url': f'https://www.youtube.com/watch?v={video_id}', 'image_url': _http_url(thumb),
            'embed_url': youtube_embed(video_id), 'published': _day(snippet.get('publishedAt')),
            'keyword': keyword, 'trusted': trusted(title, summary),
        })
    return found


def pubmed(author_query):
    base = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/'
    ids = json.loads(_get(base + 'esearch.fcgi?' + urllib.parse.urlencode(
        {'db': 'pubmed', 'term': author_query, 'retmode': 'json', 'retmax': 50, 'sort': 'pub_date'})))
    ids = ids.get('esearchresult', {}).get('idlist', [])
    if not ids:
        return []
    result = json.loads(_get(base + 'esummary.fcgi?' + urllib.parse.urlencode(
        {'db': 'pubmed', 'id': ','.join(ids), 'retmode': 'json'}))).get('result', {})
    abstracts = {}
    try:  # the abstracts, read on the page; a paper without one still shows
        root = ET.fromstring(_get(base + 'efetch.fcgi?' + urllib.parse.urlencode(
            {'db': 'pubmed', 'id': ','.join(ids), 'retmode': 'xml'})))
        for article in root.iter('PubmedArticle'):
            parts = []
            for part in article.iter('AbstractText'):
                text = _text(''.join(part.itertext()))
                label = (part.get('Label') or '').capitalize()
                parts.append(f'{label}: {text}' if label and label.lower() not in ('unlabelled', 'abstract') else text)
            abstracts[article.findtext('.//PMID')] = '\n\n'.join(p for p in parts if p)
    except (urllib.error.URLError, TimeoutError, ET.ParseError):
        pass
    found = []
    for pmid in result.get('uids', []):
        paper = result[pmid]
        authors = [a.get('name', '') for a in paper.get('authors', [])]
        shown = ', '.join(authors[:6]) + (', et al' if len(authors) > 6 else '')
        journal = paper.get('fulljournalname') or paper.get('source') or 'PubMed'
        found.append({
            'source': 'pubmed', 'source_id': f'pm-{pmid}', 'kind': 'paper',
            'title': _text(paper.get('title')).rstrip('.'), 'summary': f"{shown}.",  # the journal and date already show on the card
            'publisher': journal, 'url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/', 'image_url': '',
            'embed_url': '', 'published': _day(paper.get('sortpubdate') or paper.get('pubdate')),
            'content': abstracts.get(pmid, ''),
            'keyword': author_query, 'trusted': True,  # an author search, not a word match
        })
    return found


def from_link(url, kind='', title='', summary='', published=''):
    """
    An item for a link an admin pastes: the page's own title, description and picture
    (its Open Graph tags; YouTube's oEmbed for videos). What the admin typed wins.
    Raises ValueError for a link that isn't http(s).
    """
    url = _http_url(url)
    if not url:
        raise ValueError('Paste a full link starting with http:// or https://')
    meta = {}
    video = YOUTUBE_ID.search(url)
    embed, embed_kind = embed_for(url)
    frame_url = ''
    try:
        if video:
            info = json.loads(_get('https://www.youtube.com/oembed?' + urllib.parse.urlencode({'url': url, 'format': 'json'})))
            meta = {'title': info.get('title'), 'site_name': info.get('author_name'), 'image': info.get('thumbnail_url')}
        else:
            page, final_url, framable = _fetch_page(url)
            if framable and not embed and final_url.startswith('https://'):
                frame_url = final_url  # the page itself can be shown on the News page
            for tag in re.findall(r'<meta\s[^>]*>', page, re.IGNORECASE):
                name = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)', tag, re.IGNORECASE)
                content = re.search(r'content\s*=\s*["\']([^"\']*)', tag, re.IGNORECASE)
                if name and content:
                    key = name.group(1).lower().split(':')[-1]
                    meta.setdefault(key, html.unescape(content.group(1)))
            if not meta.get('title'):
                found = re.search(r'<title[^>]*>(.*?)</title>', page, re.IGNORECASE | re.DOTALL)
                meta['title'] = _text(found.group(1)) if found else ''
    except (urllib.error.URLError, TimeoutError, ValueError):
        pass  # some sites (LinkedIn, Instagram) refuse; the admin's own title is used
    title = (title or _text(meta.get('title'))).strip()
    if not title:
        raise ValueError("That page didn't give a title; type one in")
    kind = kind if kind in KINDS else (embed_kind or kind_of(title))
    return {
        'source': 'manual', 'source_id': 'url-' + _hash(url), 'kind': kind, 'title': title,
        'summary': (summary or _text(meta.get('description'))).strip(),
        'publisher': _text(meta.get('site_name')) or urllib.parse.urlparse(url).netloc.removeprefix('www.'),
        'url': url, 'image_url': _http_url(meta.get('image')) or _logo(url),
        'embed_url': embed, 'frame_url': frame_url,
        'published': _day(published) or _day(meta.get('published_time')) or datetime.now(timezone.utc).strftime('%Y-%m-%d'),
        'keyword': 'added by hand', 'trusted': True,
    }


# ---- Saving ----

def save(found, status=None):
    """
    Upsert found items. New ones are approved if trusted, else pending; an existing item keeps
    the status an admin gave it (status= overrides, for links an admin adds). Returns the items.
    """
    items = []
    for data in found:
        item = MediaItem.query.filter_by(_source_id=data['source_id']).first()
        if item is None:
            item = MediaItem(_source_id=data['source_id'][:128],
                             _status=status or ('approved' if data['trusted'] else 'pending'))
            db.session.add(item)
        elif status:
            item._status = status
        item._source = data['source']
        item._kind = data['kind']
        item._title = data['title'][:512]
        item._summary = data['summary']
        item._publisher = (data['publisher'] or '')[:255]
        item._url = data['url'][:1024]
        item._image_url = (data['image_url'] or '')[:1024]
        item._embed_url = (data['embed_url'] or '')[:512]
        item._content = data.get('content') or ''
        item._frame_url = (data.get('frame_url') or '')[:1024]
        item._published = data['published'] or item._published
        item._keyword = (item._keyword or data['keyword'])[:255]
        item.updated_at = datetime.now(timezone.utc)
        items.append(item)
    db.session.commit()
    return items


_sync_lock = threading.Lock()
sync_status = {"last_synced": None, "last_attempt": 0.0, "last_youtube": 0.0, "errors": [], "found": 0}
YOUTUBE_EVERY = 6 * 3600  # each YouTube search costs 100 of the free 10,000 daily units


def sync_media():
    """ Search every source for every keyword and save what is new. One source failing doesn't stop the rest. """
    if not _sync_lock.acquire(blocking=False):
        return sync_status  # a sync is already running
    try:
        with app.app_context():
            sync_status["last_attempt"] = time.time()
            searches = [(google_news, k) for k in app.config['MEDIA_KEYWORDS']]
            searches += [(pubmed, a) for a in app.config['MEDIA_PUBMED_AUTHORS']]
            if app.config['YOUTUBE_API_KEY'] and time.time() - sync_status["last_youtube"] >= YOUTUBE_EVERY:
                searches += [(youtube, k) for k in app.config['MEDIA_KEYWORDS']]
                sync_status["last_youtube"] = time.time()
            found, errors = {}, []
            for search, term in searches:
                try:
                    for data in search(term):
                        found.setdefault(data['source_id'], data)  # the first search to find it names its keyword
                except (urllib.error.URLError, TimeoutError, ValueError, KeyError, ET.ParseError) as error:
                    errors.append(f"{search.__name__} {term}: {error}")
            save(found.values())
            for error in errors:
                app.logger.warning(f"Media sync: {error}")
            sync_status.update(last_synced=datetime.now(timezone.utc).isoformat(), errors=errors, found=len(found))
            return sync_status
    finally:
        _sync_lock.release()


def sync_if_stale():
    """ Called on reads: refresh in the background when older than MEDIA_REFRESH_SECONDS, so the read stays fast """
    if time.time() - sync_status["last_attempt"] >= app.config['MEDIA_REFRESH_SECONDS'] and not _sync_lock.locked():
        sync_status["last_attempt"] = time.time()
        threading.Thread(target=sync_media, daemon=True).start()


def initMedia():
    """ Create the media table, then fill it in the background (startup doesn't wait on outside sites) """
    with app.app_context():
        db.create_all()
        # Media tables made before abstracts and page previews
        have = [c['name'] for c in inspect(db.engine).get_columns('media_items')]
        with db.engine.begin() as conn:
            for name, kind in (('_content', 'TEXT'), ('_frame_url', 'VARCHAR(1024)')):
                if name not in have:
                    conn.execute(text(f'ALTER TABLE media_items ADD COLUMN {name} {kind}'))
        seed_media()
    sync_if_stale()


def seed_media():
    """
    Add the curated coverage in media_seed.json (links admins added by hand, and papers found before)
    when the database doesn't have them yet, so a new server shows them without waiting on a search.
    Items already there keep whatever status an admin gave them.
    """
    path = os.path.join(os.path.dirname(__file__), 'media_seed.json')
    if not os.path.exists(path):
        return
    with open(path, encoding='utf-8') as file:
        seeds = json.load(file)
    have = {source_id for (source_id,) in db.session.query(MediaItem._source_id).all()}
    for seed in seeds:
        if seed['source_id'] in have:
            continue
        db.session.add(MediaItem(**{f'_{key}': value for key, value in seed.items()}, _status='approved'))
    db.session.commit()
