"""Collect public RSS and update badges without browser-side proxy services."""
import concurrent.futures
import email.utils
import html
import hashlib
import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'data/widget-feeds.json'
MAX_BYTES = 5_000_000
NOTICE_URLS = {
    'bear': 'https://www.town.biratori.hokkaido.jp/soshikikarasagasu/chominka/seikatsukankyokakari/1/1/2/323.html',
    'okuyami': 'https://zenkoku-okuyami.com/obituary/hokkaido/biratoricho/',
}
OKUYAMI_BACKUP = 'https://zenkoku-okuyami.com/obituary/hokkaido/biratoricho/'
OKUYAMI_LEGACY = 'https://okuyami-media.com/category/hokkaido-region/hokkaido-pref/%e5%b9%b3%e5%8f%96%e7%94%ba/'
GOGUYNET_FEED = 'https://tomakomai.goguynet.jp/feed/'
VALORANT_FEED = 'https://valorantnews.jp/feed'
VALORANT_FEED_ROUTES = ('https://valorantnews.jp/feed/', 'https://valorantnews.jp/?feed=rss2')
NEWS_BACKUP_HOSTS = {'biratori-shokokai.com', 'hi-mag.jp', 'meshitabi-hokkaido.com'}
LIVE_VIDEO_SOURCES = {
    'btn-v1': 'https://www.htb.co.jp/',
    'btn-local': 'https://www.youtube.com/results',
    'btn-custom-video': 'https://www.stv.jp/tv/dosanko_eve/index.html',
}
GOOGLE_NEWS_LOCK = threading.Lock()
google_news_last_request = 0.0


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def plain(value):
    parser = TextParser()
    parser.feed(value)
    return re.sub(r'\s+', ' ', ''.join(parser.parts)).strip()


def local_name(tag):
    return tag.rsplit('}', 1)[-1]


def date_string(value):
    if not value:
        return ''
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        try:
            date = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return ''
    if date.tzinfo is None:
        return ''  # Do not guess a publisher's timezone.
    return date.astimezone(timezone.utc).isoformat()


def parse_feed(body, source):
    root = ET.fromstring(body)
    if local_name(root.tag).lower() not in ('rss', 'rdf', 'feed'):
        raise ValueError('not_rss')
    items = []
    seen = set()
    for node in root.iter():
        if local_name(node.tag) not in ('item', 'entry'):
            continue
        def text(*names):
            for name in names:
                for child in node:
                    if local_name(child.tag) == name:
                        return ''.join(child.itertext()).strip()
            return ''
        title = plain(text('title'))
        link = text('link')
        if not link:
            link = next((c.get('href', '') for c in node if local_name(c.tag) == 'link' and c.get('rel', 'alternate') == 'alternate'), '')
        if not link:
            continue
        link = urllib.parse.urljoin(source, html.unescape(link))
        if not title or urllib.parse.urlsplit(link).scheme not in ('https', 'http') or link in seen:
            continue
        seen.add(link)
        items.append({
            'title': title, 'link': link,
            'pubDate': date_string(text('pubDate', 'date', 'published', 'updated')),
            'categories': [plain(''.join(c.itertext()) or c.get('term', '')) for c in node if local_name(c.tag) in ('category', 'subject')],
        })
    if not items and any(local_name(n.tag) in ('item', 'entry') for n in root.iter()):
        raise ValueError('invalid_items')
    return items[:100]


def configured_feeds(document):
    match = re.search(r'const urls = \{([\s\S]*?)\n\};', document)
    if not match:
        raise ValueError('news_sources_missing')
    urls = list(dict.fromkeys(re.findall(r'"(https?[^"\n]+)"', match[1])))
    # These sources already have dedicated HTML collectors in the same workflow.
    return [url for url in urls if urllib.parse.urlsplit(url).hostname not in ('sasaru.media', 'www.walkerplus.com')
            and urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('q') != ['site:domingo.ne.jp']]


def fetch_bytes_once(url):
    encoded = urllib.parse.quote(url, safe=':/?&=%@')
    request = urllib.request.Request(encoded, headers={'User-Agent': 'BiratoriWidget/1.0 (public RSS reader)', 'Accept': 'application/rss+xml, application/xml, text/html;q=0.8, */*;q=0.5'})
    timeout = 45 if urllib.parse.urlsplit(url).hostname in ('valorantnews.jp', 'tomakomai.goguynet.jp') else 25
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError('response_too_large')
        return data


def fetch_bytes(url):
    global google_news_last_request
    for attempt in range(3):
        try:
            if urllib.parse.urlsplit(url).hostname == 'news.google.com':
                # Avoid bursting all four topic searches at Google's RSS endpoint.
                with GOOGLE_NEWS_LOCK:
                    time.sleep(max(0, 1 - (time.monotonic() - google_news_last_request)))
                    google_news_last_request = time.monotonic()
                    return fetch_bytes_once(url)
            return fetch_bytes_once(url)
        except (OSError, http.client.HTTPException) as error:
            transient = (error.code in (408, 429, 500, 502, 503, 504)
                         if isinstance(error, urllib.error.HTTPError)
                         else isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead)))
            if not transient or attempt == 2:
                raise
            delay = 2 ** attempt
            if isinstance(error, urllib.error.HTTPError):
                retry_after = error.headers.get('Retry-After', '') if error.headers else ''
                if retry_after.isdigit():
                    delay = min(30, max(delay, int(retry_after)))
            time.sleep(delay)


def failure_reason(error):
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, (TimeoutError, socket.timeout)):
        return 'timeout'
    if isinstance(error, urllib.error.HTTPError):
        return 'HTTP ' + str(error.code)
    if isinstance(error, (TimeoutError, socket.timeout)):
        return 'timeout'
    if isinstance(error, http.client.IncompleteRead):
        return 'incomplete_response'
    if isinstance(error, ET.ParseError):
        return 'invalid_rss'
    if isinstance(error, ValueError):
        return str(error) if str(error) in ('not_rss', 'invalid_items', 'maintenance', 'response_too_large', 'update_date_missing', 'entry_title_missing') else 'invalid_response'
    return 'network_error'


def google_news_backup(host, checked_at, fetch=fetch_bytes):
    url = 'https://news.google.com/rss/search?' + urllib.parse.urlencode({
        'q': 'site:' + host + ' when:14d', 'hl': 'ja', 'gl': 'JP', 'ceid': 'JP:ja'})
    body = fetch(url)
    root = ET.fromstring(body)
    # Check the publisher supplied by the RSS, not just a matching word in a title.
    allowed = {node.findtext('link') for node in root.findall('.//item')
               if node.find('source') is not None
               and urllib.parse.urlsplit(node.find('source').get('url', '')).hostname == host}
    now = datetime.fromisoformat(checked_at)
    items = []
    for item in parse_feed(body, url):
        link = urllib.parse.urlsplit(item['link'])
        date = date_string(item['pubDate'])
        if item['link'] not in allowed or link.hostname != 'news.google.com' or not link.path.startswith('/rss/articles/') or not date:
            continue
        age = (now - datetime.fromisoformat(date)).total_seconds()
        if not 0 <= age <= 14 * 86400 or not item['title'].startswith('【苫小牧市'):
            continue
        item['title'] = re.sub(r'\s+-\s+地域ニュースサイト号外NET$', '', item['title'])
        items.append(item)
    if not items:
        raise ValueError('backup_articles_missing')
    return items, url



def alternate_news_backup(host, checked_at, fetch=fetch_bytes):
    # 検索結果を使う場合は配信元ドメイン・リンク・日時を検証し、
    # キャッシュ済み記事を新規記事として扱わない。
    url = 'https://news.google.com/rss/search?' + urllib.parse.urlencode({
        'q': 'site:' + host, 'hl': 'ja', 'gl': 'JP', 'ceid': 'JP:ja'})
    body = fetch(url)
    root = ET.fromstring(body)
    allowed = set()
    for node in root.findall('.//item'):
        source = node.find('source')
        source_host = urllib.parse.urlsplit(source.get('url', '')).hostname if source is not None else ''
        if (source_host or '').removeprefix('www.') == host:
            allowed.add(node.findtext('link'))
    now = datetime.fromisoformat(checked_at)
    items = []
    for item in parse_feed(body, url):
        link = urllib.parse.urlsplit(item['link'])
        date = date_string(item['pubDate'])
        if item['link'] not in allowed or link.hostname != 'news.google.com' or not link.path.startswith('/rss/articles/') or not date:
            continue
        age = (now - datetime.fromisoformat(date)).total_seconds()
        if 0 <= age <= 90 * 86400:
            items.append(item)
    if not items:
        raise ValueError('backup_articles_missing')
    return items, url


def collect_feed(url, previous, checked_at, fetch=fetch_bytes):
    try:
        # Use the canonical URL without paying for a redirect on every check.
        primary_url = VALORANT_FEED_ROUTES[0] if url.rstrip('/') == VALORANT_FEED else url
        body = fetch(primary_url)
        if 'メンテナンス' in body[:2000].decode('utf-8', errors='replace'):
            raise ValueError('maintenance')
        items = parse_feed(body, url)
        if url.rstrip('/') == VALORANT_FEED and not items:
            raise ValueError('invalid_items')
        return {'status': 'ok', 'generatedAt': checked_at, 'checkedAt': checked_at, 'items': items}
    except (OSError, ValueError, ET.ParseError, http.client.HTTPException) as error:
        if url.rstrip('/') == VALORANT_FEED:
            # Retry once through WordPress's equivalent RSS endpoint. Validate
            # it before replacing cached articles; never mark stale data fresh.
            try:
                items = parse_feed(fetch(VALORANT_FEED_ROUTES[1]), url)
                if not items:
                    raise ValueError('invalid_items')
                return {'status': 'ok', 'generatedAt': checked_at, 'checkedAt': checked_at,
                        'items': items, 'sourceUrl': VALORANT_FEED_ROUTES[1]}
            except (OSError, ValueError, ET.ParseError, http.client.HTTPException):
                pass
        if url == GOGUYNET_FEED:
            try:
                alternate_url = 'https://tomakomai.goguynet.jp/?feed=rss2'
                items = parse_feed(fetch(alternate_url), alternate_url)
                if not items:
                    raise ValueError('invalid_items')
                return {'status': 'ok', 'generatedAt': checked_at, 'checkedAt': checked_at,
                        'items': items, 'sourceUrl': alternate_url}
            except (OSError, ValueError, ET.ParseError, http.client.HTTPException):
                pass
            try:
                items, backup_url = google_news_backup('tomakomai.goguynet.jp', checked_at, fetch)
                return {'status': 'ok', 'generatedAt': checked_at, 'checkedAt': checked_at, 'items': items,
                        'fallback': True, 'source': '号外NET苫小牧（Googleニュース経由・直近14日）',
                        'sourceUrl': backup_url, 'primaryError': failure_reason(error)}
            except (OSError, ValueError, ET.ParseError, http.client.HTTPException):
                pass
        host = (urllib.parse.urlsplit(url).hostname or '').removeprefix('www.')
        if host in NEWS_BACKUP_HOSTS:
            # WordPress の別RSS経路を試し、失敗時は検索経由の限定バックアップへ。
            alternate_url = 'https://' + urllib.parse.urlsplit(url).hostname + '/?feed=rss2'
            try:
                items = parse_feed(fetch(alternate_url), alternate_url)
                if not items:
                    raise ValueError('invalid_items')
                return {'status': 'ok', 'generatedAt': checked_at, 'checkedAt': checked_at,
                        'items': items, 'sourceUrl': alternate_url}
            except (OSError, ValueError, ET.ParseError, http.client.HTTPException):
                pass
            try:
                items, backup_url = alternate_news_backup(host, checked_at, fetch)
                return {'status': 'ok', 'generatedAt': checked_at, 'checkedAt': checked_at,
                        'items': items, 'fallback': True,
                        'source': host + '（Googleニュース経由・直近90日）',
                        'sourceUrl': backup_url, 'primaryError': failure_reason(error)}
            except (OSError, ValueError, ET.ParseError, http.client.HTTPException):
                pass
        # Keep the last successful timestamp; a failed check must not look fresh.
        return {'status': 'error', 'generatedAt': previous.get('generatedAt'), 'checkedAt': checked_at,
                'error': failure_reason(error), 'items': previous.get('items', [])}


def parse_okuyami_backup(body):
    title = re.search(r'<h1\b[^>]*>([\s\S]*?)</h1>', body, re.I)
    if not title or '平取町の本日のお悔やみ' not in plain(title[1]):
        raise ValueError('wrong_municipality')
    # Fingerprint only obituary entries. The daily check date and ads must not
    # create a new-information badge. Store no names or funeral details.
    cards = re.findall(r'<article\b[^>]*class=["\'][^"\']*\bobituary-item\b[^"\']*["\'][^>]*>([\s\S]*?)</article>', body, re.I)
    entries = sorted(set(plain(card) for card in cards))
    if not entries and '本日の掲載はありません' not in plain(body):
        raise ValueError('entry_title_missing')
    return 'zenkoku-okuyami:' + hashlib.sha256('\n'.join(entries).encode()).hexdigest()


def collect_notice(kind, previous, checked_at, fetch=fetch_bytes):
    try:
        body = fetch(NOTICE_URLS[kind]).decode('utf-8', errors='replace')
        if kind == 'bear':
            match = re.search(r'更新日[：:]\s*(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日', plain(body))
            if not match:
                raise ValueError('update_date_missing')
            latest = datetime(*map(int, match.groups())).strftime('%Y-%m-%d')
        else:
            latest = parse_okuyami_backup(body)
            return {'status': 'ok', 'latest': latest, 'generatedAt': checked_at, 'checkedAt': checked_at,
                    'source': '全国お悔やみ欄（平取町）', 'sourceUrl': NOTICE_URLS[kind]}
        return {'status': 'ok', 'latest': latest, 'generatedAt': checked_at, 'checkedAt': checked_at}
    except (OSError, ValueError, http.client.HTTPException) as error:
        if kind == 'okuyami':
            try:
                body = fetch(OKUYAMI_LEGACY).decode('utf-8', errors='replace')
                match = re.search(r'<h[1-6]\b[^>]*class=["\'][^"\']*\bentry-title\b[^"\']*["\'][^>]*>([\s\S]*?)</h[1-6]>', body, re.I)
                latest = plain(match[1]) if match else ''
                if not latest:
                    raise ValueError('entry_title_missing')
                return {'status': 'ok', 'latest': latest, 'generatedAt': checked_at, 'checkedAt': checked_at,
                        'fallback': True, 'source': 'お悔やみメディア（平取町）', 'sourceUrl': OKUYAMI_LEGACY,
                        'primaryError': failure_reason(error)}
            except (OSError, ValueError, http.client.HTTPException):
                pass
        return {**previous, 'status': 'error', 'checkedAt': checked_at, 'error': failure_reason(error)}


def youtube_video_id(document):
    # Accept links published by the broadcaster, not arbitrary script values.
    matches = re.findall(r'https?://(?:www\.)?(?:youtube\.com/(?:live/|embed/|watch\?v=)|youtu\.be/)([\w-]{11})(?=[?&"\'\s<]|$)', html.unescape(document))
    if not matches:
        raise ValueError('live_video_missing')
    return matches[0]


LOCAL_PLACES = ('平取町','びらとり','平取','二風谷','日高町','門別','富川','むかわ町','鵡川','穂別','新冠','新ひだか町','静内','厚真町','沙流川')
LOCAL_SEARCH = 'https://www.youtube.com/results?hl=en&gl=JP&sp=EgQIAxAB&search_query='


def council_video(title):
    return re.search('議会|本会議|一般質問|予算特別委員会|決算特別委員会', ''.join(title.split()))


def local_hits(page, now):
    # Use the oldest possible time in each rounded age bucket.
    marker = re.search(r'ytInitialData\s*=\s*', page)
    if not marker:
        raise ValueError('missing_search_data')
    data, _ = json.JSONDecoder().raw_decode(page[marker.end():])
    def walk(node):
        if isinstance(node, list):
            for part in node:
                yield from walk(part)
        elif isinstance(node, dict):
            if 'videoRenderer' in node:
                yield node['videoRenderer']
            elif 'lockupViewModel' in node:
                model = node['lockupViewModel']
                meta = model.get('metadata',{}).get('lockupMetadataViewModel',{})
                title = meta.get('title',{}).get('content','')
                text = json.dumps(meta.get('metadata',{}),ensure_ascii=False)
                age = re.search(r'\d+(?: (?:second|minute|hour|day)s?|[smhd]) ago',text)
                if age:
                    yield {'videoId':model.get('contentId',''), 'title':{'runs':[{'text':title}]},
                           'publishedTimeText':{'simpleText':age[0]}}
            else:
                for part in node.values():
                    yield from walk(part)
    for video in walk(data.get('contents')):
        ident = video.get('videoId','')
        title = ''.join(r.get('text','') for r in video.get('title',{}).get('runs',[]))
        age = video.get('publishedTimeText',{}).get('simpleText','')
        match = re.fullmatch(r'(?:Streamed |Premiered )?(\d+)(?: (second|minute|hour|day)s?|([smhd])) ago', age)
        if not match or not re.fullmatch(r'[a-zA-Z0-9_-]{11}',ident):
            continue
        if council_video(title):
            continue
        if not any(p in title for p in LOCAL_PLACES) or re.search('和歌山|埼玉県|高麗川|紀伊|日高市|小平取|豊岡市|兵庫県|富川市|韓国|福島県|岡山県|高知県', title):
            continue
        seconds = (int(match[1])+1)*{'s':1,'m':60,'h':3600,'d':86400}[(match[2] or match[3])[0]]
        if seconds <= 604800:
            yield dict(id=ident, title=title, expiresAt=int(now.timestamp()+604800-seconds)*1000)


def local_videos(previous, checked_at, fetch):
    now = datetime.fromisoformat(checked_at)
    if fetch is fetch_bytes:
        fetch = fetch_bytes_once
    found = {}
    for query in ['平取町','北海道 日高町','新冠町','むかわ町','新ひだか町','静内','門別競馬','厚真町']:
        try:
            page = fetch(LOCAL_SEARCH+urllib.parse.quote(query)).decode()
            for item in local_hits(page, now):
                found[item['id']] = item
        except (OSError, ValueError, http.client.HTTPException) as error:
            print('Local search:', type(error).__name__, str(error)[:80])
        if len(found)>=18:
            break
    old = {v['id']:v for v in previous.get('items',[]) if v['expiresAt']>now.timestamp()*1000 and not council_video(v['title'])}
    def verify(item):
        try:
            url = 'https://www.youtube.com/oembed?format=json&url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3D'+item['id']
            info = json.loads(fetch(url))
            if '/embed/'+item['id'] in info.get('html',''):
                return item
            old.pop(item['id'],None)
        except urllib.error.HTTPError as error:
            if error.code in (401,403,404):
                old.pop(item['id'],None)
            print('Local embed:', error.code)
        except (OSError, ValueError, http.client.HTTPException):
            pass
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for item in pool.map(verify, list(found.values())[:18]):
            if item:
                old[item['id']] = item
    print('Local videos: candidates',len(found),'available',len(old))
    return {'checkedAt':checked_at,'items':list(old.values())}


def collect_live_video(key, previous, checked_at, fetch=fetch_bytes):
    if key == 'btn-local':
        return local_videos(previous, checked_at, fetch)
    source = LIVE_VIDEO_SOURCES[key]
    try:
        page = fetch(source).decode('utf-8', errors='replace')
        if key == 'btn-v1':
            # HTB's official home page labels the live-news thumbnail.
            # YouTube watch pages can refuse automated data-center requests;
            # that must not be mistaken for the broadcaster ending its stream.
            thumbnail = next((tag for tag in re.findall(r'<img\b[^>]*>', page, re.I)
                              if re.search(r'alt=["\'][^"\']*北海道ニュース24[^"\']*["\']', tag)), '')
            match = re.search(r'https://img\.youtube\.com/vi/([\w-]{11})/', thumbnail)
            if not match:
                raise ValueError('live_video_missing')
            video_id = match[1]
        else:
            live_section = re.search(r'<h3\b[^>]*>[\s\S]*?【LIVE】どさんこワイド179[\s\S]*?</h3>([\s\S]{0,2000})', page)
            if not live_section:
                raise ValueError('live_video_missing')
            video_id = youtube_video_id(live_section[1])
        return {'status': 'ok', 'videoId': video_id, 'generatedAt': checked_at,
                'checkedAt': checked_at, 'sourceUrl': source, 'verification': 'official_live_listing'}
    except (OSError, ValueError, http.client.HTTPException) as error:
        return {**previous, 'status': 'error', 'checkedAt': checked_at,
                'error': str(error) if isinstance(error, ValueError) else failure_reason(error), 'sourceUrl': source}


def main():
    urls = configured_feeds((ROOT / 'index.html').read_text())
    previous = json.loads(OUTPUT.read_text()) if OUTPUT.exists() else {}
    now = datetime.now(timezone.utc).isoformat()
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures = {url: pool.submit(collect_feed, url, previous.get('feeds', {}).get(url, {}), now) for url in urls}
        notices = {key: pool.submit(collect_notice, key, previous.get('notices', {}).get(key, {}), now) for key in NOTICE_URLS}
        videos = {key: pool.submit(collect_live_video, key, previous.get('videos', {}).get(key, {}), now) for key in LIVE_VIDEO_SOURCES}
        feeds = {url: task.result() for url, task in futures.items()}
        notices = {key: task.result() for key, task in notices.items()}
        videos = {key: task.result() for key, task in videos.items()}
    payload = {'version': 1, 'generatedAt': now, 'feeds': feeds, 'notices': notices, 'videos': videos}
    OUTPUT.parent.mkdir(exist_ok=True)
    temporary = OUTPUT.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(OUTPUT)
    for url, record in feeds.items():
        print(f"{record['status']}: {url}: {len(record['items'])} items" + (f" ({record['error']})" if record.get('error') else '')
              + (f" (backup: {record['source']}; primary: {record['primaryError']})" if record.get('fallback') else ''))
    for key, record in notices.items():
        print(f"{record['status']}: {key}" + (f" ({record['error']})" if record.get('error') else '')
              + (f" (backup: {record['source']}; primary: {record['primaryError']})" if record.get('fallback') else ''))
    failures = sum(record['status'] != 'ok' for record in feeds.values())
    for key, record in videos.items():
        print(f"{record['status']}: video {key}: {record.get('videoId', 'unavailable')}" + (f" ({record['error']})" if record.get('error') else ''))
    print(f'RSS sources: {len(feeds) - failures}/{len(feeds)} successful. Failed sources are reported in the widget.')
    if failures == len(feeds):
        raise SystemExit(1)


if __name__ == '__main__':
    main()

