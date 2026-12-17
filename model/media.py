""" In the Media: outside coverage of Sesh and its people (news articles, videos, papers, interviews)

Nothing here is scraped from social sites. sync_media() asks free, public search feeds for the
keywords and people in __init__.py (the MEDIA_ settings) and upserts what they find:
  - Google News RSS        articles and interviews, no key needed
  - PubMed (NCBI E-utils)  research papers, no key needed
  - Crossref               conference abstracts and papers PubMed doesn't have, no key needed
  - NIH RePORTER           federal grants to Sesh, no key needed
  - Apple Podcasts search  podcast episodes, no key needed
  - YouTube channel feeds  the newest videos of channels that cover San Diego startups, no key needed
  - RSS feeds              posts of blogs and newsletters that cover Sesh, no key needed
  - YouTube Data API v3    videos on any channel, only when YOUTUBE_API_KEY is set (it is free, with a daily quota)
Admins can also add any link by hand (an interview, podcast, LinkedIn post...) on the admin Media page;
that page is scraped with requests + BeautifulSoup through scraper.py (robots.txt checked, polite delay)
for its own title, summary and picture.

Keyword searches catch unrelated stories too ("Sesh" is a common word), so a found item goes live by
itself only when it is clearly about Sesh (see trusted()); the rest wait as "pending" for an admin.
An admin's Approve or Hide is never undone by a later sync.
model/refresh.py runs the search when the server starts and then every MEDIA_REFRESH_SECONDS.
"""
import hashlib
import html
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from sqlalchemy import inspect, text

from __init__ import app, db
from model.refresh import only_one, read_status, write_status
from scraper import fetch, fetch_soup, page_meta, page_picture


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
        _source (Column): Where it came from: google_news, youtube, pubmed, crossref, nih, podcast, feed or manual.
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
        _keyword (Column): The search that found it, and the people its full text names.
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
        return _people(text)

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
    """
    True when the texts are clearly about Sesh, so the item can go live without an admin: they name a
    trusted term, or a shared name ("Sesh", "Matt Creager") along with a word from Sesh's field
    """
    blob = ' '.join(t or '' for t in texts)
    for term in app.config['MEDIA_TRUSTED_TERMS']:    # Names only Sesh uses
        if term.lower() in blob.lower():
            return True
    return mentions(blob) and bool(re.search(app.config['MEDIA_CONTEXT'], blob, re.IGNORECASE))


def mentions(text):
    """ True when the text has one of the names, whoever it turns out to be (capital S: "sesh" is slang) """
    return any(re.search(name, text or '') for name in [r'Andrew (?:L\.? )?Sinkoe', *app.config['MEDIA_SHARED_NAMES']])


def _people(text):
    """ The names in MEDIA_PEOPLE a text mentions """
    return [name for name, patterns in app.config['MEDIA_PEOPLE'].items()
            if any(re.search(pattern, text or '', re.IGNORECASE) for pattern in patterns)]


def people_in(text):
    """ Kept with an item's keyword, for names in the full text that its short summary leaves out """
    names = _people(text)
    return f"({', '.join(names)})" if names else ''


def excerpt(text, length=220):
    """ The part of a longer text that mentions Sesh or its people, from the start of that sentence """
    sentences = re.split(r'(?<=[.!?])\s+', text or '')
    start = next((i for i, sentence in enumerate(sentences) if mentions(sentence)), 0)
    short = re.sub(r'^Read more\s*→\s*', '', ' '.join(sentences[start:]))  # a link left over from the post before
    return short if len(short) <= length else short[:length].rsplit(' ', 1)[0].rstrip(',;:') + '…'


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
    """ (BeautifulSoup tree, address after redirects, whether its site lets other sites show it in a frame) """
    soup, final_url, response = fetch_soup(url)
    headers = response.headers
    ancestors = re.search(r'frame-ancestors([^;]*)', headers.get('Content-Security-Policy', ''), re.IGNORECASE)
    framable = not headers.get('X-Frame-Options') and (not ancestors or '*' in ancestors.group(1).split())
    return soup, final_url, framable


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


def crossref(author):
    """ Papers and conference abstracts by exactly this author; a shared name counts only with Sesh as the affiliation """
    given, family = author.split(' ', 1)
    rows = json.loads(_get('https://api.crossref.org/works?' + urllib.parse.urlencode(
        {'query.author': author, 'rows': 40, 'select': 'DOI,title,author,published,container-title,abstract'})))
    found = []
    for paper in rows.get('message', {}).get('items', []):
        title = _text((paper.get('title') or [''])[0])
        authors = paper.get('author', [])
        match = next((a for a in authors if a.get('family') == family and (a.get('given') or '').split(' ')[0] == given), None)
        if not title or match is None:
            continue
        affiliations = ' '.join(a.get('name', '') for a in match.get('affiliation', []))
        if not trusted(author) and not re.search(r'\bSesh\b', affiliations):
            continue
        names = [f"{a.get('family', '')} {''.join(g[0] for g in (a.get('given') or '').split())}".strip() for a in authors]
        shown = ', '.join(names[:6]) + (', et al' if len(names) > 6 else '')
        day = ((paper.get('published') or {}).get('date-parts') or [[]])[0]
        found.append({
            'source': 'crossref', 'source_id': f"doi-{paper['DOI'].lower()}", 'kind': 'paper',
            'title': re.sub(r'^(?:Abstract )?\d+:?\s+', '', title).rstrip('.'), 'summary': f'{shown}.',
            'publisher': _text((paper.get('container-title') or ['Conference abstract'])[0]),
            'url': f"https://doi.org/{paper['DOI']}", 'image_url': '', 'embed_url': '',
            'published': _day('-'.join(str(part) for part in day)),
            'content': re.sub(r'^Abstract\s+', '', _text(paper.get('abstract'))), 'keyword': author, 'trusted': True,
        })
    return found


def podcasts(term):
    """ Podcast episodes clearly about Sesh; the rest are left out, since every Adam Lowe has been on a podcast """
    results = json.loads(_get('https://itunes.apple.com/search?' + urllib.parse.urlencode(
        {'term': term, 'media': 'podcast', 'entity': 'podcastEpisode', 'limit': 25}))).get('results', [])
    found = []
    for episode in results:
        title, about = _text(episode.get('trackName')), _text(episode.get('description'))
        url = _http_url(episode.get('trackViewUrl')).replace('&uo=4', '')
        if not title or not url or not trusted(title, about):
            continue
        found.append({
            'source': 'podcast', 'source_id': f"pod-{episode['trackId']}", 'kind': 'podcast', 'title': title,
            'summary': excerpt(about), 'publisher': _text(episode.get('collectionName')), 'url': url,
            'image_url': _http_url(episode.get('artworkUrl600')), 'embed_url': embed_for(url)[0],
            'published': _day(episode.get('releaseDate')), 'keyword': f'podcast search {people_in(about)}'.strip(), 'trusted': True,
        })
    return found


def youtube_channel(channel_id):
    """ A channel's newest videos (its own feed, 15 at a time) that name Sesh or its people """
    tags = {'a': 'http://www.w3.org/2005/Atom', 'yt': 'http://www.youtube.com/xml/schemas/2015', 'm': 'http://search.yahoo.com/mrss/'}
    root = ET.fromstring(_get('https://www.youtube.com/feeds/videos.xml?' + urllib.parse.urlencode({'channel_id': channel_id})))
    channel = _text(root.findtext('a:title', '', tags))
    found = []
    for video in root.findall('a:entry', tags):
        video_id = video.findtext('yt:videoId', '', tags)
        title, about = _text(video.findtext('a:title', '', tags)), _text(video.findtext('.//m:description', '', tags))
        if not video_id or not mentions(f'{title} {about}'):
            continue
        found.append({
            'source': 'youtube', 'source_id': f'yt-{video_id}', 'kind': 'video', 'title': title,
            'summary': excerpt(about), 'publisher': channel, 'url': f'https://www.youtube.com/watch?v={video_id}',
            'image_url': f'https://i.ytimg.com/vi/{video_id}/hqdefault.jpg', 'embed_url': youtube_embed(video_id),
            'published': _day(video.findtext('a:published', '', tags)), 'keyword': f'channel: {channel} {people_in(about)}'.strip(),
            'trusted': trusted(title, about),
        })
    return found


def feed(address):
    """ Posts in a blog's or newsletter's RSS feed that name Sesh or its people """
    root = ET.fromstring(_get(address, 'application/rss+xml'))
    publisher = re.sub(r'^Search Results for .* [–-] ', '', _text(root.findtext('channel/title')))
    found = []
    for post in root.iter('item'):
        title, url = _text(post.findtext('title')), _http_url(post.findtext('link'))
        body = _text(post.findtext('{http://purl.org/rss/1.0/modules/content/}encoded')) or _text(post.findtext('description'))
        if not title or not url or not mentions(f'{title} {body}'):
            continue
        picture = post.find('enclosure')
        picture = picture.get('url', '') if picture is not None and picture.get('type', '').startswith('image') else ''
        found.append({
            'source': 'feed', 'source_id': 'url-' + _hash(url), 'kind': kind_of(title), 'title': title,
            'summary': excerpt(body), 'publisher': publisher, 'url': url, 'image_url': _http_url(picture) or _logo(url),
            'embed_url': '', 'published': _day(post.findtext('pubDate')), 'keyword': f'blog feed {people_in(body)}'.strip(),
            'trusted': trusted(title, body),
        })
    return found


def nih_grants(name):
    """ Federal grants to an organization, from NIH RePORTER """
    request = urllib.request.Request('https://api.reporter.nih.gov/v2/projects/search', headers={'Content-Type': 'application/json'},
                                     data=json.dumps({'criteria': {'org_names_exact_match': [name]}, 'limit': 50}).encode())
    with urllib.request.urlopen(request, timeout=20) as response:
        grants = json.load(response).get('results', [])
    found = []
    for grant in grants:
        leaders = ', '.join(' '.join((p.get('full_name') or '').split()) for p in grant.get('principal_investigators') or [])
        amount = f"${grant['award_amount']:,} " if grant.get('award_amount') else ''
        found.append({
            'source': 'nih', 'source_id': f"nih-{grant['appl_id']}", 'kind': 'paper', 'title': _text(grant.get('project_title')),
            'summary': f"{amount}NIH grant to Sesh, led by {leaders}.", 'publisher': 'NIH RePORTER',
            'url': f"https://reporter.nih.gov/project-details/{grant['appl_id']}", 'image_url': '', 'embed_url': '',
            'published': _day(grant.get('award_notice_date')), 'content': _text(grant.get('abstract_text')),
            'keyword': f'NIH grants: {name}', 'trusted': True,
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
            soup, final_url, framable = _fetch_page(url)
            if framable and not embed and final_url.startswith('https://'):
                frame_url = final_url  # the page itself can be shown on the News page
            meta = page_meta(soup)  # its og:title, og:description, og:image... parsed by BeautifulSoup
    except (OSError, ValueError):
        pass  # some sites (LinkedIn, Instagram) refuse, or robots.txt says no; the admin's own title is used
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


# ---- Pictures: every item's own picture, never a stock image or an outlet's logo ----
# Searches mostly give an outlet's icon, or no picture at all. add_pictures() scrapes each item's own page
# (scraper.py: robots.txt first, polite delay) for its picture; for a paper, the first figure of its open-access
# copy on PubMed Central. A picture that several different stories share is a stock image (Connect's
# "Press Release" banner) and is left out. Items with none keep the team portrait or designed tile (news.js).

def _real_picture(url):
    return bool(url) and 'google.com/s2/favicons' not in url


def paper_figure(item):
    """ Figure 1 of a paper's free full text on PubMed Central, found by its PubMed id or DOI; else '' """
    pmid = re.search(r'pubmed\.ncbi\.nlm\.nih\.gov/(\d+)', item._url or '')
    doi = re.search(r'doi\.org/(10\.\S+)', item._url or '')
    if not pmid and not doi:
        return ''
    query = f'EXT_ID:{pmid.group(1)} AND SRC:MED' if pmid else f'DOI:"{doi.group(1)}"'
    found = fetch('https://www.ebi.ac.uk/europepmc/webservices/rest/search?' + urllib.parse.urlencode(
        {'query': query, 'format': 'json', 'resultType': 'lite'}), accept='application/json').json()
    pmcid = next((r.get('pmcid') for r in found.get('resultList', {}).get('result', []) if r.get('pmcid')), '')
    if not pmcid:
        return ''  # not free to read, so no figure to show
    soup, _, _ = fetch_soup(f'https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/')
    for figure in soup.find_all('figure'):
        for img in figure.find_all('img'):
            src = img.get('src') or img.get('data-src') or ''
            if '/pmc/blobs/' in src:
                return src
    return ''


PICTURE_RETRY = 7 * 24 * 3600  # a page without a picture is looked at again a week later


def add_pictures():
    """ Give every item without a real picture its own one, if its page has one. Returns how many got one. """
    status = read_status('pictures', {"tried": {}})
    now = time.time()
    items = [item for item in MediaItem.query.filter(MediaItem._status != 'hidden').all()
             if not _real_picture(item._image_url) and not item._embed_url
             and now - status["tried"].get(item._source_id, 0) > PICTURE_RETRY
             and 'news.google.com' not in (item._url or '')]  # Google's links only redirect in a browser
    found = {}
    for item in items:
        status["tried"][item._source_id] = now
        try:
            if item._kind == 'paper':
                picture = paper_figure(item)
            else:
                soup, final_url, _ = fetch_soup(item._url)
                picture = page_picture(soup, final_url)
        except (OSError, ValueError, KeyError) as error:
            app.logger.info(f"No picture for {item._url}: {error}")
            continue
        if picture:
            found[item] = picture
    # The same picture on different stories is the site's stock image, not theirs
    taken = {}
    for item in MediaItem.query.all():
        if _real_picture(item._image_url):
            taken.setdefault(item._image_url, set()).add(item._url)
    for item, picture in found.items():
        taken.setdefault(picture, set()).add(item._url)
    added = 0
    for item, picture in found.items():
        if len(taken[picture]) == 1 and len(picture) <= 1024:
            item._image_url = picture
            added += 1
    db.session.commit()
    write_status('pictures', status)
    return added


# ---- Saving ----

def save(found, status=None):
    """
    Upsert found items. New ones are approved if trusted, else pending; an existing item keeps
    the status an admin gave it (status= overrides, for links an admin adds), except that one still
    pending goes live once it is trusted. The same story from a second source is left out, and a
    link an admin added by hand isn't changed by a search. Returns the items.
    """
    items = []
    known = {_same(item._title): item for item in MediaItem.query.filter(MediaItem._status != 'pending').all()}
    for data in found:
        item = MediaItem.query.filter_by(_source_id=data['source_id']).first()
        twin = known.get(_same(data['title']))
        if item is None and not status and twin is not None and twin._source != data['source']:
            continue
        if item is not None and item._source == 'manual' and data['source'] != 'manual':
            continue
        if item is None:
            item = MediaItem(_source_id=data['source_id'][:128],
                             _status=status or ('approved' if data['trusted'] else 'pending'))
            db.session.add(item)
            item.is_new = True  # not a column: lets sync_media() say how many were new
        elif status:
            item._status = status
        elif item._status == 'pending' and data['trusted']:
            item._status = 'approved'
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
        item._keyword = (data['keyword'] if data['source'] == 'feed' else item._keyword or data['keyword'])[:255]
        item.updated_at = datetime.now(timezone.utc)
        items.append(item)
        if item._status != 'pending':
            known.setdefault(_same(item._title), item)
    db.session.commit()
    return items


def _same(title):
    """ A title without case or punctuation, to notice one story found in two places """
    return re.sub(r'[\W_]+', '', title or '').lower()


def sync_status():
    """ How the last search went """
    return read_status('media', {"last_synced": None, "last_youtube": 0.0, "errors": [], "found": 0})


YOUTUBE_EVERY = 6 * 3600  # each YouTube search costs 100 of the free 10,000 daily units


def sync_media():
    """ Search every source for every keyword and save what is new. One source failing doesn't stop the rest. """
    with only_one('media', wait=False) as ours, app.app_context():
        status = sync_status()
        if not ours:
            return status  # a sync is already running
        searches = [(google_news, k) for k in app.config['MEDIA_KEYWORDS']]
        searches += [(pubmed, a) for a in app.config['MEDIA_PUBMED_AUTHORS']]
        searches += [(crossref, a) for a in app.config['MEDIA_CROSSREF_AUTHORS']]
        searches += [(nih_grants, name) for name in app.config['MEDIA_NIH_ORGANIZATIONS']]
        searches += [(podcasts, t) for t in app.config['MEDIA_PODCASTS']]
        searches += [(youtube_channel, c) for c in app.config['MEDIA_YOUTUBE_CHANNELS']]
        searches += [(feed, f) for f in app.config['MEDIA_FEEDS']]
        if app.config['YOUTUBE_API_KEY'] and time.time() - status["last_youtube"] >= YOUTUBE_EVERY:
            searches += [(youtube, k) for k in app.config['MEDIA_KEYWORDS']]
            status["last_youtube"] = time.time()
        found, errors = {}, []
        for search, term in searches:
            try:
                for data in search(term):
                    found.setdefault(data['source_id'], data)  # the first search to find it names its keyword
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, ET.ParseError) as error:
                errors.append(f"{search.__name__} {term}: {error}")
            time.sleep(1)  # these are free services with rate limits
        saved = save(found.values())  # no duplicates: one row per source id, and one story found twice is kept once
        status["pictures"] = add_pictures()  # each new item's own picture, from its page
        for error in errors:
            app.logger.warning(f"Media sync: {error}")
        status.update(last_synced=datetime.now(timezone.utc).isoformat(), errors=errors, found=len(found), added=sum(getattr(item, 'is_new', False) for item in saved))
        write_status('media', status)
        return status


def initMedia():
    """ Create the media table with the curated coverage; model/refresh.py searches for more """
    with app.app_context():
        db.create_all()
        # Media tables made before abstracts and page previews
        have = [c['name'] for c in inspect(db.engine).get_columns('media_items')]
        with db.engine.begin() as conn:
            for name, kind in (('_content', 'TEXT'), ('_frame_url', 'VARCHAR(1024)')):
                if name not in have:
                    conn.execute(text(f'ALTER TABLE media_items ADD COLUMN {name} {kind}'))
        with only_one('seed'):  # several workers start at once
            seed_media()


def seed_media():
    """
    Add the curated coverage in media_seed.json (links admins added by hand, and papers found before)
    when the database doesn't have them yet, so a new server shows them without waiting on a search.
    Items already there keep whatever status an admin gave them; a link or the people
    corrected in the file are corrected here too.
    """
    path = os.path.join(os.path.dirname(__file__), 'media_seed.json')
    if not os.path.exists(path):
        return
    with open(path, encoding='utf-8') as file:
        seeds = json.load(file)
    have = {item._source_id: item for item in MediaItem.query.all()}
    for seed in seeds:
        item = have.get(seed['source_id'])
        if item is not None:
            if seed['source'] in ('manual', 'youtube') and (item._url, item._keyword) != (seed['url'], seed['keyword']):
                for key, value in seed.items():
                    setattr(item, f'_{key}', value)
            continue
        db.session.add(MediaItem(**{f'_{key}': value for key, value in seed.items()}, _status='approved'))
    db.session.commit()
