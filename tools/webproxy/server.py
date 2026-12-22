#!/usr/bin/env python3
"""
WebProxy - a browser the AI searches with.

One real Chromium, kept warm and kept logged in, answering HTTP for Juggler's
WebSearch tool. Search engines see a browser that returns, not a script that
arrives once: the same profile, the same cookies, the same fingerprint.

Why this exists next to an API key:

  * No key, no per-search cost.
  * The engines that block scrapers block a script, not a browser. A persistent
    profile with history and cookies is what a script cannot imitate.
  * A site the user logged into once stays logged in, so a search can read the
    results a logged-out visitor cannot.

What it is not: a way around rate limits. The limit is per address and per
pace, and this keeps one address. It answers one search at a time, at a
human pace, which is the only reliable way to stay under it.

HTTP, all GET, all JSON:

    /health                 liveness
    /search?q=&engine=&n=   results, [{title, url, snippet}]
    /fetch?url=             one page as readable text
    /engines                which engines exist, and any login they need
    /login/<engine>         start or continue a login, returning a QR when the
                            site asks for one; poll it until done
    /logout/<engine>        forget a site's login by clearing its cookies
    /ui                     the status page

Bound to 127.0.0.1 unless told otherwise: this process can reach any URL with
the user's cookies, so it belongs on the user's machine and nowhere else.
"""

import argparse
import base64
import io
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger(__name__)

# ── Settings ────────────────────────────────────────────────────────────────

DEFAULT_PORT = 8765
DEFAULT_HOST = '127.0.0.1'

# How long one page may take before it is given up on. A search engine that
# has not answered in this long is not going to.
PAGE_TIMEOUT_MS = 25000

# How long a search waits its turn behind others. Human pace is the point; a
# caller that stacks up more than this is told to come back.
QUEUE_WAIT_S = 90

# The most text a /fetch returns, and the most results a /search returns.
MAX_TEXT_CHARS = 8000
MAX_RESULTS = 20

# Between two searches against the same engine, so a run of searches reads as a
# person thinking rather than a loop. Only applied when the previous search was
# on the same engine within this window.
MIN_ENGINE_GAP_S = 1.5

# ── Where the browser lives ─────────────────────────────────────────────────

# Playwright keeps its browsers in a directory of its own. Pointed here, that
# directory sits beside the service (or in the user's profile), which is what
# lets a "full" build ship its browser and a slim one fetch it without an
# administrator's install. Set before Playwright is imported anywhere.
def _browser_root():
    """
    Where the browser is kept: a bundled one if the build shipped it, else the
    user's own copy.

    A "full" build puts ms-playwright beside the executable, which works with
    no download at all. A slim build has nothing there, so the first run
    fetches one into the profile — without administrator rights, since nothing
    is written outside the user's own directory.
    """
    override = os.environ.get('WEBPROXY_BROWSERS')
    if override:
        return override
    if getattr(sys, 'frozen', False):
        base = os.path.dirname(sys.executable)
        # PyInstaller's one-directory layout keeps added data under _internal/;
        # a plain run keeps it beside the executable.
        for folder in (base, os.path.join(base, '_internal')):
            beside = os.path.join(folder, 'ms-playwright')
            if os.path.isdir(beside):
                return beside
    return os.path.join(os.path.expanduser('~'), '.webproxy', 'ms-playwright')


BROWSER_ROOT = _browser_root()
os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', BROWSER_ROOT)


# ── Engines ─────────────────────────────────────────────────────────────────

# Each engine: how to search it, and which selectors find its result blocks.
# The selectors are deliberately several per field: these pages change, and a
# search that quietly returns nothing is worse than one that says it failed.
ENGINES = {
    'google': {
        'name': 'Google',
        'url': 'https://www.google.com/search?q={query}&hl={lang}',
        'login': 'https://accounts.google.com/',
        'needs_login': False,
        # A result is a block with an h3 link. div[data-hveid] also matches
        # Google's AI overview and its panels, which carry no destination.
        'results': 'div.MjjYud, div.g',
        'title': 'h3',
        'link': 'a[href]',
        'snippet': 'div.VwiC3b, div[data-sncf], span.aCOpRe',
    },
    'bing': {
        'name': 'Bing',
        # The worldwide host answers a Chinese IP with an empty results page;
        # the China host answers it properly.
        'url': 'https://cn.bing.com/search?q={query}&setlang={lang}',
        'login': 'https://login.live.com/',
        'needs_login': False,
        'results': 'li.b_algo',
        'title': 'h2 a',
        'link': 'h2 a',
        'snippet': 'p.b_paractl, div.b_caption p, p.b_lineclamp',
    },
    'baidu': {
        'name': '百度',
        'url': 'https://www.baidu.com/s?wd={query}',
        'login': 'https://passport.baidu.com/',
        'needs_login': False,
        'results': 'div.result, div.c-container',
        'title': 'h3.t, h3.c-title',
        'link': 'h3 a, a.c-title-text',
        # Baidu moved its summaries into hashed class names (cosc-card-content
        # and friends) with no stable hook; the article's own text is usually
        # the first long block after the title, so the fallback reads that.
        'snippet': ('div.c-abstract, span.content-right_8Zs40, div.c-span-last span, '
                    'div.cosc-card-content, div.cos-space-item, div[class*="content-right_"]'),
    },
    'duckduckgo': {
        'name': 'DuckDuckGo',
        'url': 'https://duckduckgo.com/?q={query}&kl={region}',
        'login': 'https://duckduckgo.com/',
        'needs_login': False,
        'results': 'article[data-testid="result"], div.result',
        'title': 'a[data-testid="result-title-a"] span, h2 a span',
        'link': 'a[data-testid="result-title-a"], h2 a',
        'snippet': 'div[data-result="snippet"] span, a.result__snippet',
    },
    'zhihu': {
        'name': '知乎',
        'url': 'https://www.zhihu.com/search?type=content&q={query}',
        'login': 'https://www.zhihu.com/signin',
        'needs_login': True,
        'results': 'div.SearchResult-Card, div.List-item',
        'title': 'h2, .ContentItem-title',
        'link': 'h2 a, .ContentItem-title a',
        'snippet': '.RichText, .SearchResult-excerpt',
    },
    'weibo': {
        'name': '微博',
        'url': 'https://s.weibo.com/weibo?q={query}',
        'login': 'https://weibo.com/login.php',
        'needs_login': True,
        'results': 'div.card-wrap, div[action-type="feed_list_item"]',
        'title': 'p.txt a, .content .txt',
        'link': 'p.txt a',
        'snippet': 'p.txt, .content',
    },
}

# Which engine a query with no preference uses, and the language/region a
# search is asked in. Chinese queries are better served by a Chinese engine
# only when the model says so: picking by script guesses wrong on technical
# terms, which are usually searched best in English.
DEFAULT_ENGINE = 'bing'
DEFAULT_LANG = 'zh-CN'
DEFAULT_REGION = 'cn-zh'

# Elements that are noise in a fetched page: navigation, ads, cookie banners,
# and the chrome of a site rather than its content.
REMOVE_SELECTORS = [
    'script', 'style', 'nav', 'header', 'footer', 'aside',
    'iframe', 'noscript', '.ad', '.ads', '.advertisement',
    '[class*="banner"]', '[class*="popup"]', '[class*="modal"]',
    '[class*="cookie"]', '[id*="cookie"]', '[class*="subscribe"]',
    'button', 'input', 'select', 'form',
]

# A realistic UA is read off the browser itself (see BrowserService), so it can
# never disagree with the version actually running. These are the pieces that
# do not come from the browser.
UA_PLATFORM = 'Windows NT 10.0; Win64; x64'

# ── The browser's own identity ──────────────────────────────────────────────


def _chromium_version_from_pw(pw):
    """
    The Chromium version Playwright drives, asked of the binary itself.

    The executable's path carries only Playwright's build number, not the
    version, so it is run with --version once at startup. A missing answer is
    not an error: the profile still works, and the UA falls back to a plain
    Chrome one.
    """
    try:
        # The headless shell Playwright reports has no banner, so the full
        # browser is named explicitly; its path carries only Playwright's build
        # number, not the version, hence --version.
        executable = _full_chromium_binary(pw)
        # Bytes, decoded as UTF-8: this binary's banner is not cp936 on a
        # Chinese Windows, and text=True would try to read it as one.
        out = subprocess.run(
            [executable, '--version'],
            capture_output=True, timeout=20,
        ).stdout.decode('utf-8', 'replace')
        match = re.search(r'(\d+)\.(\d+)\.(\d+)\.(\d+)', out)
        if match:
            return match.group(0)
        match = re.search(r'(\d+)\.(\d+)\.(\d+)', out)
        if match:
            return match.group(0) + '.0'
    except Exception:  # noqa: BLE001 - a version is a nicety, never a failure
        pass
    return None


def _full_chromium_binary(pw):
    """
    The full Chromium Playwright downloaded, not the headless shell.

    Playwright reports the headless shell as the executable (it is what
    launch(headless=True) starts), and that build answers --version with
    nothing. The full browser sits beside it, in the same cache root.
    """
    reported = pw.chromium.executable_path or ''
    if os.path.exists(reported):
        try:
            out = subprocess.run([reported, '--version'], capture_output=True, timeout=20)
            if out.stdout.strip():
                return reported
        except Exception:  # noqa: BLE001 - fall through to the search below
            pass
    # ~/.cache/ms-playwright/chromium-<build>/chrome-<platform>/chrome
    root = os.path.dirname(os.path.dirname(reported)) if reported else ''
    for name in ('chrome.exe', 'chrome', 'Chromium', 'chromium'):
        candidate = os.path.join(root, name)
        if os.path.exists(candidate):
            return candidate
    # The cache root may hold the full build beside the headless one.
    cache = os.path.dirname(root) if root else ''
    if cache:
        for entry in sorted(os.listdir(cache), reverse=True):
            if not entry.startswith('chromium-'):
                continue
            for sub in ('chrome-win64', 'chrome-win', 'chrome-linux', 'chrome-mac'):
                for name in ('chrome.exe', 'chrome'):
                    candidate = os.path.join(cache, entry, sub, name)
                    if os.path.exists(candidate):
                        return candidate
    return reported


def _realistic_user_agent(version):
    """
    A Chrome UA for the Chromium actually running, without the headless tell.

    Chromium's own headless UA carries `HeadlessChrome/…`, which is itself the
    clearest sign a request came from automation. The version stays the real
    one — a UA that claims a version the engine does not have is a second tell
    — and only the marker is replaced.
    """
    chrome = version or '131.0.0.0'
    return (
        f'Mozilla/5.0 ({UA_PLATFORM}) AppleWebKit/537.36 '
        f'(KHTML, like Gecko) Chrome/{chrome} Safari/537.36'
    )


# ── Browser service ─────────────────────────────────────────────────────────


def _driver_runs(driver_dir):
    """Whether the bundled driver starts at all, and what it says."""
    node = os.path.join(driver_dir, 'node.exe' if os.name == 'nt' else 'node')
    cli = os.path.join(driver_dir, 'package', 'cli.js')
    if not (os.path.exists(node) and os.path.exists(cli)):
        return {'node': os.path.exists(node), 'cli': os.path.exists(cli), 'error': 'missing'}
    try:
        process = subprocess.run([node, cli, '--version'], capture_output=True, timeout=60)
        return {
            'node': True,
            'cli': True,
            'rc': process.returncode,
            'out': (process.stdout or b'').decode('utf-8', 'replace').strip()[:200],
            'err': (process.stderr or b'').decode('utf-8', 'replace').strip()[-300:],
        }
    except Exception as exc:  # noqa: BLE001 - the diagnostic reports, never raises
        return {'node': True, 'cli': True, 'error': str(exc)}


def _browser_present(pw):
    """
    Whether the browser this Playwright release wants is on disk.

    Asked before launching, because Playwright's own answer to a missing
    browser is a page of install instructions printed to a console the service
    does not have.
    """
    try:
        return os.path.exists(pw.chromium.executable_path or '')
    except Exception:  # noqa: BLE001 - an unreadable answer is "not there"
        return False


class BrowserError(Exception):
    """A request the service could not carry out, with a sentence for the caller."""


class BrowserService:
    """
    One Chromium, one thread, one queue.

    Playwright's synchronous API may not be used from two threads, and a
    browser cannot usefully run two searches at once anyway — the engine would
    rate-limit both. So requests queue here and are run in order on the browser
    thread, and HTTP stays concurrent around that.

    The profile is persistent: cookies, logins and local storage outlive the
    process, which is what makes a returning visitor look like one.
    """

    def __init__(self, profile_dir, headful=False):
        self.profile_dir = profile_dir
        self.headful = headful
        self._jobs = queue.Queue()
        self._thread = None
        self._ready = threading.Event()
        self._start_error = None
        self._pw = None
        self._context = None
        self._running = True
        self._last_search_at = {}
        self._ua = None
        self._version = None

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        """Start the browser thread and wait for the browser to come up."""
        self._thread = threading.Thread(target=self._run, name='browser', daemon=True)
        self._thread.start()
        self._ready.wait(timeout=60)
        if self._start_error:
            raise BrowserError(self._start_error)

    def stop(self):
        self._running = False
        self._jobs.put(None)
        if self._thread:
            self._thread.join(timeout=15)

    def _run(self):
        try:
            self._open()
        except Exception as exc:  # noqa: BLE001 - reported to the first caller
            self._start_error = f'could not start the browser: {exc}'
            logger.error(self._start_error)
            self._ready.set()
            return
        self._ready.set()
        while self._running:
            job = self._jobs.get()
            if job is None:
                break
            fn, result, done = job
            try:
                result['value'] = fn(self)
            except Exception as exc:  # noqa: BLE001 - carried back to the caller
                result['error'] = exc
                logger.error('request failed: %s', exc)
            finally:
                done.set()
        self._close()

    def _open(self):
        from playwright.sync_api import sync_playwright

        headful = self.headful
        if not self._pw:
            self._pw = sync_playwright().start()
        if not _browser_present(self._pw):
            raise BrowserError(
                'no browser is installed for WebProxy. '
                'Open http://127.0.0.1:8765/ui and press Install browser, '
                'or run browser_setup.py.'
            )

        logger.info('starting the browser (profile: %s)', self.profile_dir)
        os.makedirs(self.profile_dir, exist_ok=True)
        # Headless, so this runs at login without a window, but the full
        # browser rather than Playwright's headless shell: the shell is
        # fingerprinted, and Bing answers it with a different query's results.
        self._context = self._pw.chromium.launch_persistent_context(
            self.profile_dir,
            executable_path=_full_chromium_binary(self._pw),
            headless=not headful,
            args=[
                '--no-sandbox',
                '--disable-dev-shm-usage',
                '--disable-blink-features=AutomationControlled',
                # Keep a consistent window and a normal-looking renderer.
                '--window-size=1280,900',
                '--lang=zh-CN',
            ],
            locale=DEFAULT_LANG,
            viewport={'width': 1280, 'height': 900},
            # A UA that disagrees with the browser's own version is the
            # clearest sign of automation, and a headless build announces
            # itself as HeadlessChrome. Build the UA from the version actually
            # running, with the headless marker removed, so it says what
            # Chromium on this platform says.
            user_agent=_realistic_user_agent(_chromium_version_from_pw(self._pw)),
        )
        self._context.set_default_timeout(PAGE_TIMEOUT_MS)
        try:
            self._version = self._context.browser.version if self._context.browser else None
        except Exception:  # noqa: BLE001 - optional, only for display
            self._version = None
        if not self._version:
            self._version = _chromium_version_from_pw(self._pw)
        self._ua = None
        if self._context.pages:
            try:
                self._ua = self._context.pages[0].evaluate('navigator.userAgent')
            except Exception:  # noqa: BLE001 - about:blank may not be readable yet
                self._ua = None
        logger.info('browser ready (Chromium %s)', self._version or 'unknown')

    def _close(self):
        try:
            if self._context:
                self._context.close()
        except Exception:  # noqa: BLE001 - shutting down
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001 - shutting down
            pass
        logger.info('browser closed')

    # -- dispatch ----------------------------------------------------------

    def call(self, fn, wait_s=QUEUE_WAIT_S):
        """Run fn(service) on the browser thread and return its value."""
        if self._start_error:
            raise BrowserError(self._start_error)
        result = {}
        done = threading.Event()
        self._jobs.put((fn, result, done))
        if not done.wait(timeout=wait_s):
            raise BrowserError(
                f'the browser is busy with earlier requests; gave up after {wait_s}s'
            )
        if 'error' in result:
            error = result['error']
            if isinstance(error, BrowserError):
                raise error
            raise BrowserError(str(error))
        return result.get('value')

    def new_page(self):
        """A page in the persistent context, closed by the caller."""
        # One page per request, from the shared context: cookies and logins are
        # the context's, so the page has them, and closing it puts nothing else
        # away.
        page = self._context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)
        return page

    # -- search ------------------------------------------------------------

    def search(self, query, engine, count):
        engine = (engine or '').strip().lower() or DEFAULT_ENGINE
        if engine not in ENGINES:
            raise BrowserError(
                f'unknown engine "{engine}"; choices are {", ".join(sorted(ENGINES))}'
            )
        return self.call(lambda service: service._search_on_thread(query, engine, count))

    def _search_on_thread(self, query, engine, count):
        spec = ENGINES[engine]

        # Pace searches against the same engine. Not a defence against a
        # determined limiter, but a loop of them is what trips one.
        last = self._last_search_at.get(engine, 0)
        gap = time.time() - last
        if gap < MIN_ENGINE_GAP_S:
            time.sleep(MIN_ENGINE_GAP_S - gap)

        url = spec['url'].format(
            query=quote_plus(query),
            lang=DEFAULT_LANG,
            region=DEFAULT_REGION,
        )
        page = self.new_page()
        _current_page.value = page
        try:
            page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT_MS)
            _settle(page)

            # A challenge page has no results and does not look like "no
            # results": say so, so the caller can rest this engine rather than
            # retry into the same wall.
            title = (page.title() or '').lower()
            body = _page_text(page)[:6000].lower()
            if any(marker in body for marker in (
                'unusual traffic', 'verify you are human', 'captcha',
                '人机验证', '安全验证', '请完成以下挑战', '确认这项搜索由真人进行',
            )):
                raise BrowserError(
                    f'{spec["name"]} asked for a human check; it is rate-limiting this connection'
                )
            if 'ddos-guard' in body or ('cloudflare' in title and 'challenge' in title):
                raise BrowserError(f'{spec["name"]} served a bot challenge')

            # A site that wants a login shows its search box and asks the
            # visitor to sign in; saying so is more useful than "no results".
            if spec.get('needs_login') and not self._has_login(engine):
                if any(marker in body for marker in ('登录', 'sign in', '登录后')):
                    raise BrowserError(
                        f'{spec["name"]} needs a login for search results; '
                        f'scan its QR on the status page (/ui) once'
                    )

            # Wait for the result blocks themselves, not just for the document
            # to stop changing: a search page renders its shell first, and
            # reading between the two is what produced "no result blocks" on a
            # page that has ten of them a moment later.
            # Read every block's words and links first, then resolve the
            # redirects. Resolving one navigates the page, which invalidates
            # the element handles the loop would still be holding.
            blocks = []
            try:
                page.wait_for_selector(spec['results'], timeout=6000, state='attached')
            except Exception:  # noqa: BLE001 - an empty page is a real answer
                pass
            for item in page.query_selector_all(spec['results']):
                try:
                    title_el = item.query_selector(spec['title'])
                    link_el = item.query_selector(spec['link'])
                    snip_el = item.query_selector(spec['snippet'])
                    # textContent, not innerText: a block the page has not
                    # revealed yet (Bing keeps results visibility:hidden) has
                    # no innerText at all, but its words are already there.
                    blocks.append({
                        'title': _element_text(title_el),
                        'href': link_el.get_attribute('href') if link_el else '',
                        'snippet': _element_text(snip_el) or _block_snippet(item),
                    })
                except Exception:  # noqa: BLE001 - one bad block is not the page
                    continue

            results = []
            seen = set()
            for block in blocks:
                if not block['title'] or not block['href']:
                    continue
                href = self._absolute_href(page, block['href'], engine)
                href = self._unwrap_search_link(href, engine)
                if not href or not href.startswith('http'):
                    continue
                if href in seen or self._is_engine_link(href, engine):
                    continue
                seen.add(href)
                snippet = ' '.join(block['snippet'].split())
                if snippet.startswith(block['title']):
                    snippet = snippet[len(block['title']):].strip()
                results.append({
                    'title': block['title'],
                    'url': href,
                    'snippet': snippet,
                })
                if len(results) >= count:
                    break

            self._last_search_at[engine] = time.time()
            if not results:
                # Distinguish a genuinely empty page from one we failed to
                # read: the latter is a bug to fix, the former an answer.
                text = _page_text(page)[:800].lower()
                if any(marker in text for marker in (
                    'no results', '没有找到', '未找到', '没有与此相关的结果',
                    '找不到和您查询的', 'did not match any documents',
                )):
                    return {'engine': engine, 'query': query, 'count': 0, 'results': []}
                raise BrowserError(
                    f'{spec["name"]} returned a page with no result blocks; '
                    'the selectors may be out of date'
                )
            return {
                'engine': engine,
                'query': query,
                'count': len(results),
                'results': results,
                'needs_login': bool(spec.get('needs_login')) and not self._has_login(engine),
            }
        finally:
            _current_page.value = None
            try:
                page.close()
            except Exception:  # noqa: BLE001 - already gone
                pass

    def _unwrap_search_link(self, href, engine):
        """
        The destination behind an engine's redirect wrapper, when cheap.

        Baidu serves every hit as baidu.com/link?url=… and Google as
        google.com/goto?url=…, both useless to a caller that wants to read the
        page. The target is resolved by following the wrapper once, from the
        page already open: the redirect is the engine's own, so it is cheap and
        the browser sends the cookies a direct request would not.
        """
        try:
            parsed = urlparse(href)
        except Exception:  # noqa: BLE001 - an unparseable URL is returned as is
            return href
        wrapped = (
            (engine == 'baidu' and parsed.netloc.endswith('baidu.com') and parsed.path == '/link')
            or (engine == 'google' and parsed.path in ('/goto', '/url'))
        )
        if not wrapped:
            return href
        direct = (parse_qs(parsed.query).get('url') or [''])[0]
        if direct.startswith('http'):
            return direct
        # Google's target is not in the URL at all: it is resolved server-side
        # per session, so only following the link finds it. Done in the browser
        # that holds the search's cookies, on the page already open.
        resolved = _follow_redirect_in_page(engine, href)
        if resolved:
            return resolved
        return href

    def _has_login(self, engine):
        try:
            return len(self._context.cookies(ENGINES[engine]['login'])) > 0
        except Exception:  # noqa: BLE001 - no cookie is the safe answer
            return False

    @staticmethod
    def _absolute_href(page, href, engine):
        """Resolve the redirect links engines use into the destination."""
        if href.startswith('/'):
            base = {
                'bing': 'https://cn.bing.com',
                'baidu': 'https://www.baidu.com',
                'google': 'https://www.google.com',
                'duckduckgo': 'https://duckduckgo.com',
                'zhihu': 'https://www.zhihu.com',
                'weibo': 'https://s.weibo.com',
            }.get(engine, '')
            return base + href if base else href
        # Bing wraps results in /ck/a?…; the real target is in the u= parameter.
        if 'bing.com/ck/a' in href:
            match = re.search(r'[?&]u=a1([^&]+)', href)
            if match:
                try:
                    raw = match.group(1)
                    raw = raw.replace('-', '+').replace('_', '/')
                    raw += '=' * (-len(raw) % 4)
                    return base64.urlsafe_b64decode(raw).decode('utf-8', 'replace')
                except Exception:  # noqa: BLE001 - fall back to the wrapper
                    pass
        return href

    @staticmethod
    def _is_engine_link(href, engine):
        # Only the engine's own result pages count as "not a result". Its
        # redirect wrapper is not one: Baidu serves every hit as
        # baidu.com/link?url=…, and dropping those drops the whole page.
        own = {
            'google': ('google.com/search',),
            'bing': ('bing.com/search',),
            'baidu': ('baidu.com/s?',),
            'duckduckgo': ('duckduckgo.com/?', 'duckduckgo.com/html/'),
            'zhihu': ('zhihu.com/search?',),
            'weibo': ('s.weibo.com/weibo?',),
        }.get(engine, ())
        return any(part in href for part in own)

    # -- fetch -------------------------------------------------------------

    def fetch(self, url):
        parsed = urlparse(url or '')
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise BrowserError('url must be an absolute http or https URL')
        return self.call(lambda service: service._fetch_on_thread(url))

    def _fetch_on_thread(self, url):
        requested = urlparse(url)
        page = self.new_page()
        try:
            page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT_MS)
            page.wait_for_timeout(800)
            final_url = page.url
            title = page.title()
            # A page that bounced to the site's front door has nothing to
            # read: say so, rather than returning the home page as the article.
            if _is_front_page(requested, final_url):
                same_site = urlparse(final_url).netloc.split(':')[0].removeprefix('www.') ==                     urlparse(url).netloc.split(':')[0].removeprefix('www.')
                note = " (the site's front page)" if same_site else ""
                raise BrowserError(f"{url} was redirected to {final_url}{note}; there is no article to read")
            for selector in REMOVE_SELECTORS:
                try:
                    page.eval_on_selector_all(selector, 'els => els.forEach(el => el.remove())')
                except Exception:  # noqa: BLE001 - a missing selector removes nothing
                    pass
            links = page.eval_on_selector_all('a[href]', '''
                els => els
                    .map(a => ({ text: a.innerText.trim().slice(0, 100), url: a.href }))
                    .filter(l => l.url.startsWith('http') && l.text.length > 0)
                    .filter((l, i, arr) => arr.findIndex(x => x.url === l.url) === i)
                    .slice(0, 50)
            ''')
            # The article's own block, if the page marks one; otherwise the
            # densest run of prose in the document, which is what a reader
            # would call the article.
            text = _article_text(page)
            lines = [line.strip() for line in (text or '').splitlines()]
            seen = set()
            clean = []
            for line in lines:
                if not line or line in seen:
                    continue
                seen.add(line)
                clean.append(line)
            text = '\n'.join(clean)
            truncated = len(text) > MAX_TEXT_CHARS
            if truncated:
                text = text[:MAX_TEXT_CHARS] + '\n\n[... 内容已截断 ...]'
            return {
                'url': final_url,
                'title': title,
                'text': text,
                'links': links,
                'truncated': truncated,
                'char_count': len(text),
            }
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001 - already gone
                pass

    # -- login -------------------------------------------------------------

    def login_status(self, engine):
        """Whether the persistent profile already carries this engine's login."""
        engine = (engine or '').strip().lower()
        if engine not in ENGINES:
            raise BrowserError(f'unknown engine "{engine}"')
        return self.call(lambda service: service._login_status_on_thread(engine))

    def _login_status_on_thread(self, engine):
        spec = ENGINES[engine]
        cookies = self._context.cookies(spec['login'])
        # A login is a session cookie that outlives a visit. Naming the exact
        # cookie per site would rot; any non-trivial cookie set from the site's
        # own login domain is the same signal a person would read off a browser.
        return {
            'engine': engine,
            'name': spec['name'],
            'needs_login': spec['needs_login'],
            'logged_in': len(cookies) > 0,
            'cookies': len(cookies),
        }

    def start_login(self, engine):
        """Open the login page and return a QR image when the page shows one."""
        engine = (engine or '').strip().lower()
        if engine not in ENGINES:
            raise BrowserError(f'unknown engine "{engine}"')
        return self.call(lambda service: service._start_login_on_thread(engine))

    def _start_login_on_thread(self, engine):
        spec = ENGINES[engine]
        # The login page is opened as a real window in the same profile, so the
        # user can finish it themselves when it needs a password or a scan. It
        # is headless, so the page is driven here: this finds the QR the site
        # renders, and returns it for the caller to show.
        page = self._context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)
        page.goto(spec['login'], wait_until='domcontentloaded', timeout=PAGE_TIMEOUT_MS)
        page.wait_for_timeout(1500)
        image = _find_qr(page)
        # The page is deliberately left open while the user scans; a login that
        # succeeds writes the profile's cookies, which every later request has.
        return {
            'engine': engine,
            'name': spec['name'],
            'url': spec['login'],
            'qr': image,
            'instructions': (
                '扫描这个二维码完成登录。登录成功后直接关闭浏览器窗口即可，之后所有搜索都会使用这个登录状态。'
                if image else
                '这个站点没有显示二维码，请在打开的页面中完成登录；登录状态会保存下来。'
            ),
        }

    def logout(self, engine):
        engine = (engine or '').strip().lower()
        if engine not in ENGINES:
            raise BrowserError(f'unknown engine "{engine}"')
        return self.call(lambda service: service._logout_on_thread(engine))

    def _logout_on_thread(self, engine):
        spec = ENGINES[engine]
        before = len(self._context.cookies(spec['login']))
        self._context.clear_cookies(domain=_host_of(spec['login']))
        after = len(self._context.cookies(spec['login']))
        return {'engine': engine, 'cleared': before - after}

    # -- introspection -----------------------------------------------------

    def install_browser(self):
        """
        Fetch the browser this Playwright wants, and keep the service usable.

        Runs setup-browser.py beside the service (packaged with it). It is
        deliberately synchronous: the caller is a person watching a progress
        line, and a half-installed browser is worse than a slow answer.
        """
        # Imported and called in-process: a packaged build runs one executable,
        # so sys.executable is itself and cannot be handed a script.
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import importlib

        setup = importlib.import_module('browser_setup')
        importlib.reload(setup)
        try:
            found = setup.setup(Path(BROWSER_ROOT), force=False)
        except setup.SetupError as exc:
            raise BrowserError(str(exc).strip()) from exc
        # The browser exists now. The driver that reported it missing is
        # thrown away and a fresh one started, because a Playwright whose
        # browser lookup failed closes its own connection to the node driver.
        self._start_error = None
        self._version = None
        try:
            self._close()
        except Exception:  # noqa: BLE001 - nothing was open
            pass
        self._pw = None
        self._start()
        return {'installed': True, 'browser': str(found)}

    def _start(self):
        """Start the browser thread again after a successful install."""
        self._ready.clear()
        self._context = None
        self._running = True
        self._thread = threading.Thread(target=self._run, name='browser', daemon=True)
        self._thread.start()
        self._ready.wait(timeout=60)
        if self._start_error:
            raise BrowserError(self._start_error)

    def diagnostics(self):
        """What a support report needs: which browser, which driver, what failed."""
        import playwright

        return {
            'frozen': bool(getattr(sys, 'frozen', False)),
            'executable': sys.executable,
            'playwright': playwright.__file__,
            'driver': os.path.join(os.path.dirname(playwright.__file__), 'driver'),
            'browser_root': BROWSER_ROOT,
            'start_error': self._start_error,
            'driver_runs': _driver_runs(os.path.join(os.path.dirname(playwright.__file__), 'driver')),
        }

    def describe(self):
        return {
            'version': self._version,
            'user_agent': self._ua,
            'profile': self.profile_dir,
            'browsers': BROWSER_ROOT,
            'browser_ready': self._context is not None and self._start_error is None,
            'start_error': self._start_error,
        }


# The page a search is being read from, for the redirects that only resolve in
# the browser that made the search. Set by the browser thread for one search.
_current_page = threading.local()


def _follow_redirect_in_page(engine, href):
    """
    Where an engine's redirect goes, asked of the page that holds the search.

    Google's /goto links carry an opaque token resolved per session, so an
    HTTP request cannot follow them; navigating the search's own page can, and
    the cookies are already there. The page is put back on the results
    afterwards so the next result is read from the list, not from whatever was
    loaded in between.
    """
    page = getattr(_current_page, 'value', None)
    if page is None:
        return None
    base = {'google': 'https://www.google.com'}.get(engine, '')
    url = href if href.startswith('http') else base + href
    if not url:
        return None
    before = page.url
    resolved = None
    try:
        # Navigate away and read where it ended. A redirect may still be in
        # flight at domcontentloaded, so the URL is read after a moment too.
        page.goto(url, wait_until='domcontentloaded', timeout=8000)
        page.wait_for_timeout(600)
        resolved = page.url
    except Exception:  # noqa: BLE001 - the wrapper is better than nothing
        resolved = None
    finally:
        # The results list must be the page again before the next result is
        # read from it; the browser thread means nothing else is using it.
        try:
            if before:
                page.goto(before, wait_until='domcontentloaded', timeout=10000)
        except Exception:  # noqa: BLE001 - best effort
            pass
    if not resolved or not resolved.startswith('http') or 'google.com/goto' in resolved:
        return None
    return resolved


def _resolve_redirect(url, engine, timeout_ms=8000):
    """
    Where an engine's redirect URL actually goes, asked of a throwaway request.

    A HEAD is enough for both Baidu and Google, and it never loads the target
    page. The answer is the final URL, which is what a caller can read.
    """
    import urllib.error
    import urllib.request

    try:
        request = urllib.request.Request(url, method='HEAD', headers={
            'User-Agent': _realistic_user_agent(None),
            'Accept': 'text/html,application/xhtml+xml',
        })
        with urllib.request.urlopen(request, timeout=timeout_ms / 1000) as response:
            final = response.geturl()
        # A HEAD that was not followed (some engines answer 200 on the wrapper
        # itself) leaves the wrapper; only a different URL is an answer.
        return final if final and final != url else None
    except urllib.error.HTTPError as exc:
        final = exc.geturl()
        return final if final and final != url else None
    except Exception:  # noqa: BLE001 - the wrapper is better than nothing
        return None


def _settle(page, quiet_ms=400, limit_ms=6000):
    """
    Let a results page finish arriving.

    domcontentloaded fires before a search page has rendered its hits, and a
    fixed sleep is either too long or too short. This waits until the document
    has stopped changing, or gives up and reads what is there.
    """
    waited = 0
    last = None
    stable = 0
    while waited < limit_ms:
        try:
            current = (page.evaluate('document.body ? document.body.innerText.length : 0'), page.url)
        except Exception:  # noqa: BLE001 - mid-navigation; try again
            page.wait_for_timeout(quiet_ms)
            waited += quiet_ms
            continue
        if current == last:
            stable += 1
            if stable >= 2:
                return
        else:
            stable = 0
            last = current
        page.wait_for_timeout(quiet_ms)
        waited += quiet_ms


def _article_text(page):
    """
    The page's article, with the site's furniture left behind.

    Most pages mark the article (`<article>`, `[role=main]`, a class saying
    so), and then that element is the answer. Many do not, and `body.innerText`
    is all navigation: menus, footer, related links. So when no marked block
    holds enough prose, this scores the document's blocks by how much of their
    text is in sentences rather than link labels, and returns the best run.
    """
    text = page.evaluate(r"""
        (() => {
            // Score a block by how much of it reads as prose: sentences,
            // paragraph breaks, few link labels. Navigations and comment
            // widgets score low, articles score high.
            const score = (el) => {
                const text = el.innerText || '';
                if (text.length < 300) return 0;
                let linkChars = 0;
                for (const a of el.querySelectorAll('a')) linkChars += (a.innerText || '').length;
                const linkShare = Math.min(1, linkChars / Math.max(1, text.length));
                const paragraphs = text.split(/\n\s*\n/).filter(p => p.trim().length > 60).length;
                const sentences = (text.match(/[。！？.!?]/g) || []).length;
                // A block that is one line of 3,000 characters is a gadget,
                // not an article: paragraph structure is what distinguishes
                // prose from a wall of text.
                const structure = Math.min(1, (paragraphs + Math.min(20, sentences)) / 12);
                return text.length * (1 - linkShare) * structure;
            };
            let best = null, bestScore = 0;
            for (const el of document.querySelectorAll('article, main, [role="main"], div, section')) {
                const s = score(el);
                if (s > bestScore) { bestScore = s; best = el; }
            }
            return best ? best.innerText : '';
        })()
    """)
    if not isinstance(text, str):
        text = ''
    if not text:
        text = page.inner_text('body') or ''
    return text


def _block_snippet(item):
    """
    A result block's own summary, when no known selector found one.

    Retail search pages change their class names often (Baidu's are hashed),
    but the block always contains its title and then a short line of text. This
    takes the longest piece of text in the block that is neither the title nor
    a crowd of link labels.
    """
    try:
        raw = item.evaluate("""
            el => {
                const title = (el.querySelector('h3') || {}).innerText || '';
                const pieces = [...el.querySelectorAll('div, p, span')]
                    .map(x => (x.innerText || '').trim())
                    .filter(t => t.length > 20 && t.length < 400 && t !== title.trim());
                pieces.sort((a, b) => b.length - a.length);
                return pieces[0] || '';
            }
        """)
    except Exception:  # noqa: BLE001 - the block went away
        return ''
    return ' '.join((raw or '').split())


def _is_front_page(requested, final):
    """Whether a fetch was bounced from a page to its site's front door."""
    before = requested if hasattr(requested, 'netloc') else urlparse(requested)
    after = final if hasattr(final, 'netloc') else urlparse(final)
    if before.netloc != after.netloc:
        return False
    return after.path.strip('/') == '' and before.path.strip('/') != ''


def _element_text(element):
    """One element's words, whether or not the page has revealed it yet."""
    if element is None:
        return ''
    try:
        text = element.text_content() or ''
    except Exception:  # noqa: BLE001 - the element went away
        return ''
    return ' '.join(text.split())


def _page_text(page, limit=20000):
    """The page's visible text, tolerant of a navigation in progress."""
    try:
        return page.inner_text('body') or ''
    except Exception:  # noqa: BLE001 - navigation raced the read
        try:
            return page.evaluate('document.body ? document.body.innerText : ""') or ''
        except Exception:  # noqa: BLE001 - nothing readable yet
            return ''


def _host_of(url):
    return urlparse(url).hostname or ''


def _find_qr(page):
    """
    The login page's QR image, as a data: URL, or None.

    Sites render a QR either as an <img>, a <canvas>, or an <svg>. All three
    are taken, preferring one that is roughly square and big enough to be a
    QR rather than an avatar.
    """
    try:
        return page.evaluate('''
            () => {
                const square = (r) => r.width > 80 && Math.abs(r.width - r.height) < r.width * 0.3;
                const imgs = [...document.querySelectorAll('img, canvas, svg')]
                    .map(el => ({ el, r: el.getBoundingClientRect() }))
                    .filter(({ r }) => square(r));
                for (const { el } of imgs) {
                    if (el.tagName === 'IMG' && el.src && el.src.startsWith('data:image')) return el.src;
                    if (el.tagName === 'IMG' && el.naturalWidth > 80) {
                        const c = document.createElement('canvas');
                        c.width = el.naturalWidth; c.height = el.naturalHeight;
                        c.getContext('2d').drawImage(el, 0, 0);
                        try { return c.toDataURL('image/png'); } catch (e) {}
                    }
                    if (el.tagName === 'CANVAS') {
                        try { return el.toDataURL('image/png'); } catch (e) {}
                    }
                    if (el.tagName === 'svg') {
                        const xml = new XMLSerializer().serializeToString(el);
                        return 'data:image/svg+xml;base64,' + btoa(unescape(encodeURIComponent(xml)));
                    }
                }
                return null;
            }
        ''')
    except Exception:  # noqa: BLE001 - no QR is a normal answer
        return None


# ── HTTP ────────────────────────────────────────────────────────────────────


class Handler(BaseHTTPRequestHandler):
    server_version = 'WebProxy/2.0'
    service: BrowserService = None  # set by main()

    def log_message(self, fmt, *args):
        logger.info('%s %s', self.address_string(), fmt % args)

    # -- helpers -----------------------------------------------------------

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        # No CORS header: this is called from the server side by Juggler, and a
        # page in a browser must not be able to drive it. A wildcard here would
        # let any site on the machine's network use the user's logins.
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html, status=200):
        body = html.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def error(self, message, status=400):
        self.send_json({'status': 'error', 'message': str(message)}, status)

    def query(self, params, key, default=''):
        values = params.get(key)
        return unquote(values[0]) if values else default

    # -- routes ------------------------------------------------------------

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        path = parsed.path
        started = time.time()

        try:
            if path == '/':
                self.send_json({
                    'name': 'WebProxy',
                    'version': '2.0',
                    'endpoints': {
                        '/health': 'GET',
                        '/search': 'GET ?q= [&engine=] [&n=]',
                        '/fetch': 'GET ?url=',
                        '/engines': 'GET',
                        '/login/<engine>': 'GET',
                        '/logout/<engine>': 'GET',
                        '/ui': 'GET',
                    },
                })
            elif path == '/health':
                self.send_json({'status': 'ok', 'time': time.time(),
                                **self.service.describe()})
            elif path == '/engines':
                self.send_json({'default': DEFAULT_ENGINE, 'engines': [
                    {
                        'id': key,
                        'name': spec['name'],
                        'needs_login': spec['needs_login'],
                        'logged_in': self.service.login_status(key)['logged_in'],
                    } for key, spec in ENGINES.items()
                ]})
            elif path == '/search':
                q = self.query(params, 'q')
                if not q:
                    return self.error('缺少参数 q')
                engine = self.query(params, 'engine')
                try:
                    n = int(self.query(params, 'n', '10'))
                except ValueError:
                    return self.error('参数 n 必须是数字')
                result = self.service.search(q, engine, max(1, min(n, MAX_RESULTS)))
                result['elapsed'] = round(time.time() - started, 2)
                self.send_json(result)
            elif path == '/fetch':
                url = self.query(params, 'url')
                if not url:
                    return self.error('缺少参数 url')
                result = self.service.fetch(url)
                result['elapsed'] = round(time.time() - started, 2)
                self.send_json(result)
            elif path.startswith('/login/'):
                engine = path[len('/login/'):].strip('/')
                self.send_json(self.service.start_login(engine))
            elif path.startswith('/logout/'):
                engine = path[len('/logout/'):].strip('/')
                self.send_json(self.service.logout(engine))
            elif path == '/diagnostics':
                self.send_json(self.service.diagnostics())
            elif path == '/install-browser':
                self.send_json(self.service.install_browser())
            elif path == '/ui':
                self.send_html(render_ui())
            else:
                self.error(f'未知路径: {path}', 404)
        except BrowserError as exc:
            self.error(str(exc), 502)
        except Exception as exc:  # noqa: BLE001 - never leak a traceback to a caller
            logger.exception('request failed')
            self.error(f'内部错误: {exc.__class__.__name__}: {exc}', 500)

    def do_POST(self):
        # Nothing here takes a POST: the surface is small on purpose.
        self.error('unsupported method', 405)


# ── The status page ─────────────────────────────────────────────────────────


def render_ui():
    """
    One page, no build step, no framework.

    It is served by the same process it reports on, so it is always right: the
    profile, the browser version, which engines have a login, and a way to
    start one.
    """
    engine_cards = '\n'.join(
        f'''
        <article class="engine" data-engine="{key}">
          <header>
            <h2>{spec["name"]}</h2>
            <span class="badge" data-role="state">—</span>
          </header>
          <p class="muted">{"需要登录" if spec["needs_login"] else "无需登录"}</p>
          <div class="actions">
            <button data-action="login">{"登录" if spec["needs_login"] else "打开站点"}</button>
            <button class="ghost" data-action="logout">清除登录</button>
          </div>
        </article>'''
        for key, spec in ENGINES.items()
    )
    return f'''<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WebProxy</title>
<style>
  :root {{
    --bg: #12130f; --panel: #1b1d17; --line: #2c2f26;
    --text: #e8eadf; --muted: #9aa08a; --accent: #c9f07a; --warn: #f0a35e;
    --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 32px 20px 64px; background: var(--bg); color: var(--text);
    font: 15px/1.55 system-ui, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  }}
  main {{ max-width: 900px; margin: 0 auto; }}
  h1 {{ font-size: 22px; letter-spacing: -.01em; margin: 0 0 4px; }}
  .lede {{ color: var(--muted); margin: 0 0 28px; }}
  .panel {{
    background: var(--panel); border: 1px solid var(--line); border-radius: 14px;
    padding: 18px 20px; margin-bottom: 18px;
  }}
  .panel h2 {{ font-size: 14px; margin: 0 0 12px; color: var(--muted);
    text-transform: uppercase; letter-spacing: .08em; font-weight: 600; }}
  dl {{ display: grid; grid-template-columns: max-content 1fr; gap: 6px 18px; margin: 0; }}
  dt {{ color: var(--muted); }}
  dd {{ margin: 0; font-family: var(--mono); font-size: 13px; word-break: break-all; }}
  .engines {{ display: grid; gap: 12px;
    grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); }}
  .engine {{ border: 1px solid var(--line); border-radius: 12px; padding: 14px 16px; }}
  .engine header {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; }}
  .engine h2 {{ font-size: 16px; margin: 0; color: var(--text); }}
  .badge {{ font-size: 12px; padding: 2px 8px; border-radius: 999px;
    border: 1px solid var(--line); color: var(--muted); }}
  .badge.on {{ color: var(--accent); border-color: var(--accent); }}
  .muted {{ color: var(--muted); font-size: 13px; margin: 6px 0 12px; }}
  .actions {{ display: flex; gap: 8px; flex-wrap: wrap; }}
  button {{
    font: inherit; font-size: 13px; padding: 7px 14px; border-radius: 9px; cursor: pointer;
    background: var(--accent); color: #14160f; border: 1px solid transparent; font-weight: 600;
  }}
  button.ghost {{ background: transparent; color: var(--muted); border-color: var(--line);
    font-weight: 500; }}
  button:hover {{ filter: brightness(1.08); }}
  #qr {{ margin-top: 16px; display: none; }}
  #qr img {{ width: 220px; height: 220px; background: #fff; padding: 10px; border-radius: 12px; }}
  #qr p {{ color: var(--muted); font-size: 13px; max-width: 420px; }}
  .warn {{ color: var(--warn); font-size: 13px; }}
</style>
<main>
  <h1>WebProxy</h1>
  <p class="lede">AI 通过这台电脑上的真实浏览器搜索网页。登录状态保存在本机，IP 变化不影响。</p>

  <section class="panel">
    <h2>运行状态</h2>
    <dl>
      <dt>浏览器</dt><dd id="version">读取中…</dd>
      <dt>User-Agent</dt><dd id="ua">读取中…</dd>
      <dt>配置目录</dt><dd id="profile">读取中…</dd>
      <dt>浏览器目录</dt><dd id="browsers">读取中…</dd>
    </dl>
    <p id="missing" class="warn" hidden>
      还没有安装浏览器。下载约 220 MB，下载完成后会自动启动。
      <button id="install" style="margin-left:10px">安装浏览器</button>
    </p>
    <p id="installing" class="muted" hidden>正在下载浏览器，请稍候…（约 1–3 分钟）</p>
  </section>

  <section class="panel">
    <h2>搜索引擎</h2>
    <div class="engines">{engine_cards}</div>
  </section>

  <section class="panel" id="qr">
    <h2>登录</h2>
    <div id="qr-body"></div>
  </section>

  <p class="warn">此服务只监听本机，不要把它暴露到局域网：它能用你的登录状态访问任何网站。</p>
</main>
<script>
const $ = (s, r = document) => r.querySelector(s);

async function refresh() {{
  const health = await fetch('/health').then(r => r.json());
  $('#version').textContent = health.version ? 'Chromium ' + health.version : '未知';
  $('#ua').textContent = health.user_agent || '未知';
  $('#profile').textContent = health.profile || '';
  $('#browsers').textContent = health.browsers || '';
  const missing = $('#missing');
  missing.hidden = health.browser_ready !== false;
  if (health.start_error) $('#version').textContent = health.start_error;

  const data = await fetch('/engines').then(r => r.json());
  for (const engine of data.engines) {{
    const card = document.querySelector(`.engine[data-engine="${{engine.id}}"]`);
    if (!card) continue;
    const badge = card.querySelector('[data-role="state"]');
    badge.textContent = engine.logged_in ? '已登录' : '未登录';
    badge.classList.toggle('on', engine.logged_in);
  }}
}}

$('#install').addEventListener('click', async () => {{
  $('#install').disabled = true;
  $('#installing').hidden = false;
  try {{
    const result = await fetch('/install-browser').then(r => r.json());
    if (result.status === 'error') throw new Error(result.message);
    $('#installing').textContent = '浏览器已安装，正在启动…';
  }} catch (e) {{
    $('#installing').hidden = true;
    alert('安装失败：' + e.message);
  }} finally {{
    $('#install').disabled = false;
    await refresh();
  }}
}});

document.addEventListener('click', async (event) => {{
  const button = event.target.closest('button[data-action]');
  if (!button) return;
  const card = button.closest('.engine');
  const engine = card.dataset.engine;
  if (button.dataset.action === 'logout') {{
    await fetch('/logout/' + engine);
    await refresh();
    return;
  }}
  const panel = $('#qr');
  const body = $('#qr-body');
  panel.style.display = 'block';
  body.innerHTML = '<p class="muted">正在打开登录页面…</p>';
  try {{
    const info = await fetch('/login/' + engine).then(r => r.json());
    if (info.status === 'error') throw new Error(info.message);
    body.innerHTML = info.qr
      ? `<img alt="登录二维码" src="${{info.qr}}"><p>${{info.instructions}}</p>`
      : `<p>${{info.instructions}}</p><p><a href="${{info.url}}" target="_blank" rel="noreferrer">${{info.url}}</a></p>`;
  }} catch (e) {{
    body.innerHTML = `<p class="warn">${{e.message}}</p>`;
  }}
  await refresh();
}});

refresh();
</script>
</html>'''


# ── Main ────────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(description='WebProxy - a browser the AI searches with')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument(
        '--host', default=DEFAULT_HOST,
        help=f'address to listen on (default {DEFAULT_HOST}; 0.0.0.0 exposes it to the network)',
    )
    parser.add_argument(
        '--profile', default=os.path.join(os.path.expanduser('~'), '.webproxy', 'profile'),
        help='where cookies and logins are kept',
    )
    parser.add_argument(
        '--headful', action='store_true',
        help='show the browser window (needed on a machine where a site insists on it)',
    )
    args = parser.parse_args()

    service = BrowserService(args.profile, headful=args.headful)
    try:
        service.start()
    except BrowserError as exc:
        logger.warning('%s', exc)
        logger.warning('首次请求会重试')

    Handler.service = service
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    # ASCII on purpose: this prints to a Windows console whose code page is
    # not UTF-8, where Chinese in the banner comes out as mojibake.
    logger.info('')
    logger.info('  WebProxy running')
    logger.info('  http://%s:%d', args.host, args.port)
    logger.info('  status page: http://%s:%d/ui', args.host, args.port)
    logger.info('')
    if args.host not in ('127.0.0.1', 'localhost', '::1'):
        logger.warning('  WARNING: listening off this machine; anyone on the network')
        logger.warning('  can use your logins through it')
    logger.info('  Ctrl+C to stop')
    logger.info('')

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info('正在停止…')
    finally:
        server.server_close()
        service.stop()


if __name__ == '__main__':
    main()
