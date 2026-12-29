"""Website lookup for LSA providers (the LSA list has no website field).

Strategy (no proxy, no paid API, ~2-3 plain HTTP requests per provider):
1. Web search (Yahoo HTML first; DuckDuckGo HTML, DuckDuckGo Lite and Bing as fallbacks) for `<name> <city>`,
   then `<name> <phone>`. Probe 2026-10-26 on Apify US datacenter: Yahoo returned the own site in the top 3 for 13/15
   LSA pros; Bing 3/15. 2026-11-14: Yahoo and DuckDuckGo answer 500/202 to the python TLS fingerprint (httpx) but 200
   to a browser TLS fingerprint, so search requests go through curl_cffi with Chrome impersonation.
2. Take the first organic results whose domain is not a directory / social / review site.
3. Verify the candidate: fetch its homepage and look for the provider's phone number (strong match),
   else accept only if the domain clearly contains the business name (name match).
Anything uncertain -> website stays null (never guessed). Failures never fail the run.
"""
from __future__ import annotations

import asyncio
import base64
import html as _html
import re
import time
import urllib.parse
from typing import Any

import httpx

try:  # browser TLS fingerprint for search engines (Yahoo/DDG refuse the python one)
    from curl_cffi.requests import AsyncSession as _CffiSession
except ImportError:  # pragma: no cover
    _CffiSession = None

from .lsa import UA

SEARCH_HEADERS = {'User-Agent': UA, 'Accept-Language': 'en-US,en;q=0.9',
                  'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'}
CFFI_HEADERS = {'Accept-Language': 'en-US,en;q=0.9'}  # curl_cffi sets a matching Chrome UA + client hints itself
DIRECTORY = (
    'yelp.', 'bbb.org', 'yellowpages.', 'superpages.', 'facebook.', 'instagram.', 'linkedin.', 'twitter.', 'x.com',
    'youtube.', 'tiktok.', 'pinterest.', 'nextdoor.', 'angi.com', 'angieslist.', 'homeadvisor.', 'thumbtack.',
    'houzz.', 'porch.com', 'chamberofcommerce.', 'mapquest.', 'manta.', 'buildzoom.', 'bizapedia.', 'opencorporates.',
    'dnb.com', 'zoominfo.', 'findglocal.', 'birdeye.', 'trustpilot.', 'expertise.com', 'threebestrated.', 'networx.',
    'google.', 'bing.', 'duckduckgo.', 'microsoft.', 'apple.com', 'wikipedia.', 'reddit.', 'quora.', 'indeed.',
    'glassdoor.', 'craigslist.', 'loc8nearme.', 'cylex', 'hotfrog.', 'brownbook.', 'ezlocal.', 'merchantcircle.',
    'citysearch.', 'local.com', 'showmelocal.', 'n49.', 'alignable.', 'yahoo.', 'avvo.', 'justia.', 'findlaw.',
    'lawyers.com', 'martindale.', 'superlawyers.', 'healthgrades.', 'zocdoc.', 'vitals.', 'webmd.', 'austin.com',
    'nerdwallet.', 'forbes.', 'angi.', 'fixr.', 'homeguide.', 'bark.com', 'procore.', 'clutch.co', 'upcity.',
    'yimg.com', 'yahoo.com', 'here.com', 'allbiz.', 'bestpickreports.', 'rooflists.', 'wheree.', '2findlocal.', 'roof.info',
    'projectmapit.', 'bizarchive.', 'prospeo.', 'cybo.', 'united-local.', 'electricianslist.', 'hireelectrical.',
    'citysquares.', 'bestprosintown.', 'austintoprated.', 'thetexasplumbingdirectory.', 'home8.', 'agreatertown.',
    'rooferssearch.', 'owenscorning.', 'certainteed.', 'gaf.com', 'torproject.', 'merriam-webster.', 'cambridge.org',
    'dictionary.', 'britannica.', 'wikihow.', 'yellowbook.', 'whitepages.', 'spokeo.', 'bizjournals.', 'opengovus.',
)
STOP = {'the', 'and', 'inc', 'llc', 'co', 'company', 'services', 'service', 'of', 'a', 'pllc', 'pc', 'ltd', 'corp',
        'air', 'plumbing', 'conditioning', 'electrical', 'heating', 'cooling', 'roofing', 'law', 'firm', 'group',
        'pros', 'pro', 'home', 'repair', 'hvac', 'electric', 'plumber', 'roofers', 'attorneys', 'lawyers', 'dental'}


ENGINE_PAUSE_SECS = 45  # a search engine that failed 8 times in a row is skipped this long
IMPERSONATE = ('safari', 'chrome110', 'chrome')  # tried in this order when result pages come back empty
EMPTY_ROTATE_AFTER = 3  # empty 200 pages in a row on yahoo/bing before trying the next fingerprint


def domain_of(url: str | None) -> str | None:
    try:
        h = urllib.parse.urlparse(url if '//' in str(url) else f'http://{url}').hostname or ''
    except ValueError:
        return None
    h = h.lower()
    return h[4:] if h.startswith('www.') else (h or None)


def is_directory(dom: str | None) -> bool:
    if not dom:
        return True
    ldom = '.' + dom
    return any(('.' + d) in ldom for d in DIRECTORY) or dom.endswith(('.gov', '.edu'))


def phone_digits(p: str | None) -> str | None:
    d = re.sub(r'\D', '', p or '')
    if len(d) == 11 and d.startswith('1'):
        d = d[1:]
    return d if len(d) == 10 else None


def name_tokens(name: str) -> list[str]:
    toks = [t for t in re.findall(r'[a-z0-9]+', name.lower().replace("'", '')) if len(t) >= 3 and t not in STOP]
    return toks


def name_in_domain(name: str, dom: str) -> bool:
    """Strict: the domain label must contain the first two words of the name (e.g. radiantplumbing, rotorooter),
    or equal all distinctive words joined. Anything weaker needs the phone check instead."""
    core = re.sub(r'[^a-z0-9]', '', dom.split('.')[-2] if dom.count('.') >= 1 else dom)
    words = [w for w in re.findall(r'[a-z0-9]+', name.lower().replace("'", '')) if w not in {'the', 'and', 'a', 'of'}]
    if not words or not core:
        return False
    if len(words) >= 2 and len(words[0] + words[1]) >= 7 and (words[0] + words[1]) in core:
        return True
    toks = name_tokens(name)
    return len(toks) >= 2 and core == ''.join(toks)


def _bing_target(href: str) -> str | None:
    href = _html.unescape(href)
    if 'bing.com/ck/a' not in href:
        return href if href.startswith('http') else None
    u = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get('u', [''])[0]
    if u.startswith('a1'):
        s = u[2:]
        try:
            return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4)).decode('utf-8', 'ignore')
        except (ValueError, UnicodeDecodeError):
            return None
    return None


def parse_bing(t: str) -> list[str]:
    out = []
    for b in t.split('<li class="b_algo"')[1:]:
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"', b)
        u = _bing_target(m.group(1)) if m else None
        if not u:
            c = re.search(r'<cite>(.*?)</cite>', b, re.S)
            if c:
                u = _html.unescape(re.sub('<[^>]+>', '', c.group(1))).split(' ›')[0].strip()
        if u:
            out.append(u)
    return out


def parse_generic(t: str) -> list[str]:
    """Result links from Yahoo (/RU=<url>/ redirects) or DuckDuckGo Lite (uddg=) pages, in page order."""
    out = []
    for m in re.finditer(r'href="([^"]+)"', t):
        u = _html.unescape(m.group(1))
        mm = re.search(r'/RU=([^/]+)/', u)
        if mm:
            u = urllib.parse.unquote(mm.group(1))
        elif 'uddg=' in u:
            u = urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get('uddg', [u])[0]
        if u.startswith('http'):
            out.append(u)
    return out


def parse_ddg(t: str) -> list[str]:
    out = []
    for m in re.finditer(r'class="result__a" href="([^"]+)"', t):
        h = _html.unescape(m.group(1))
        q = urllib.parse.parse_qs(urllib.parse.urlparse(h).query).get('uddg')
        u = q[0] if q else (h if h.startswith('http') else None)
        if u and 'duckduckgo.com/y.js' not in u:
            out.append(u)
    return out


def candidates(urls: list[str], limit: int = 3) -> list[str]:
    seen, out = set(), []
    for u in urls:
        d = domain_of(u)
        if is_directory(d) or d in seen:
            continue
        seen.add(d)
        out.append(d)
        if len(out) >= limit:
            break
    return out


def _flat(s: str) -> str:
    return re.sub(r'[^a-z0-9]', '', _html.unescape(s).lower().replace("'", '').replace('&#039;', ''))


def page_has_name(text: str, name: str, dom: str) -> bool:
    """Homepage shows the business name (first two words, e.g. "Stan's Heating") and the domain starts like the name."""
    words = [w for w in re.findall(r'[a-z0-9]+', name.lower().replace("'", '')) if w not in {'the', 'a', 'of'}]
    if len(words) < 2:
        return False
    key = words[0] + words[1]
    core = re.sub(r'[^a-z0-9]', '', dom.split('.')[-2] if '.' in dom else dom)
    if len(key) < 7 or not core.startswith(words[0][:3]):
        return False
    t = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', text[:800000], flags=re.S | re.I)
    return key in _flat(re.sub(r'<[^>]+>', ' ', t))


def page_has_phone(text: str, digits: str) -> bool:
    flat = re.sub(r'\D+', '', text)  # \D+ (not \D): same result, about 5x less CPU on big pages
    return digits in flat


PAGE_CAP = 800_000


class _Page:
    __slots__ = ('status_code', 'url', 'text')

    def __init__(self, status_code: int, url: Any, text: str) -> None:
        self.status_code, self.url, self.text = status_code, url, text


class WebsiteFinder:
    def __init__(self, timeout: float = 12) -> None:  # fail fast on slow sites (was 20 s)
        self.timeout = timeout
        self.requests = 0
        self.strikes: dict[str, int] = {}
        self.paused_until: dict[str, float] = {}
        self._sc: httpx.AsyncClient | None = None  # shared search client: Yahoo answers 500 to cookie-less hits
        self._warm_lock = asyncio.Lock()
        self._warmed = 0
        self.engine_status: dict[str, int] = {}
        # Browser TLS fingerprint for search engines. curl_cffi's default 'chrome' started getting Yahoo pages
        # without results and Bing pages without result blocks (29 Dec 2026); rotate when a 200 page has no results.
        self.impersonate = IMPERSONATE[0]
        self._empty_streak = 0
        self._rotations = 0
        self._pc: httpx.AsyncClient | None = None  # shared client for candidate homepages

    async def _get(self, c: Any, url: str) -> Any:
        try:
            r = await c.get(url)
            self.requests += 1
            return r
        except Exception:  # noqa: BLE001 - httpx or curl_cffi network error
            self.requests += 1
            return None

    async def _get_page(self, url: str) -> '_Page | None':
        """Candidate homepage: shared client (one TLS context for the whole run, not one per lookup) and at most
        PAGE_CAP bytes read, which is all the phone / name checks look at. Keeps 256 MB runs from running out of memory."""
        if self._pc is None:
            self._pc = httpx.AsyncClient(headers={'User-Agent': UA, 'Accept-Language': 'en-US,en;q=0.9'}, timeout=self.timeout,
                                         follow_redirects=True, limits=httpx.Limits(max_connections=24, max_keepalive_connections=8))
        self.requests += 1
        try:
            async with self._pc.stream('GET', url) as r:
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) >= PAGE_CAP:
                        break
                page = _Page(r.status_code, r.url, buf[:PAGE_CAP].decode(r.encoding or 'utf-8', errors='replace'))
        except (httpx.HTTPError, LookupError):
            return None
        if page.status_code in (403, 429, 503) and _CffiSession is not None:
            # Bot walls (Cloudflare etc.) often refuse the python TLS fingerprint but serve a browser one.
            try:
                sc = await self._search_client()
                self.requests += 1
                r2 = await sc.get(url, allow_redirects=True)
                if r2.status_code < 400:
                    return _Page(r2.status_code, r2.url, r2.text[:PAGE_CAP])
            except Exception:  # noqa: BLE001
                pass
        return page

    async def _search_client(self, rewarm: bool = False) -> httpx.AsyncClient:
        async with self._warm_lock:
            if self._sc is None or (rewarm and self._warmed < 4):
                if self._sc is not None:
                    try:
                        await (self._sc.close() if _CffiSession is not None and isinstance(self._sc, _CffiSession) else self._sc.aclose())
                    except Exception:  # noqa: BLE001
                        pass
                if _CffiSession is not None:
                    self._sc = _CffiSession(impersonate=self.impersonate, headers=CFFI_HEADERS, timeout=self.timeout,
                                            allow_redirects=True, max_clients=8)
                else:
                    self._sc = httpx.AsyncClient(headers=SEARCH_HEADERS, timeout=self.timeout, follow_redirects=True)
                try:
                    await self._sc.get('https://search.yahoo.com/')  # sets A1/A3 cookies
                    self.requests += 1
                except Exception:  # noqa: BLE001
                    pass
                self._warmed += 1
            return self._sc

    async def _rotate_fingerprint(self) -> None:
        # Switch to the next browser TLS fingerprint and open a fresh search session.
        async with self._warm_lock:
            self._rotations += 1
            self._empty_streak = 0
            self.impersonate = IMPERSONATE[min(self._rotations, len(IMPERSONATE) - 1)]
            if self._sc is not None:
                try:
                    await self._sc.close()
                except Exception:  # noqa: BLE001
                    pass
                self._sc = None
            self._warmed = 0
        k = 'fingerprint:' + self.impersonate
        self.engine_status[k] = self.engine_status.get(k, 0) + 1

    async def close(self) -> None:
        if self._sc is not None:
            await (self._sc.close() if _CffiSession is not None and isinstance(self._sc, _CffiSession) else self._sc.aclose())
        if self._pc is not None:
            await self._pc.aclose()

    async def search(self, _c: httpx.AsyncClient, q: str) -> tuple[list[str], str | None]:
        c = await self._search_client()
        engines = [
            ('yahoo', 'https://search.yahoo.com/search?' + urllib.parse.urlencode({'p': q, 'ei': 'UTF-8', 'fr': 'yfp-t'}), parse_generic),
            ('duckduckgo', 'https://html.duckduckgo.com/html/?' + urllib.parse.urlencode({'q': q}), parse_ddg),
            ('ddglite', 'https://lite.duckduckgo.com/lite/?' + urllib.parse.urlencode({'q': q}), parse_generic),
            ('bing', 'https://www.bing.com/search?' + urllib.parse.urlencode({'q': q, 'setlang': 'en', 'cc': 'us'}), parse_bing),
        ]
        for name, url, parser in engines:
            if self.strikes.get(name, 0) >= 8:
                # The engine keeps refusing: pause it for a while instead of for the rest of the run
                # (Yahoo often answers 500 in bursts and is the best source when it works).
                if time.monotonic() < self.paused_until.get(name, 0.0):
                    continue
                self.strikes[name] = 5  # probation: 3 more failures pause it again
            for attempt in range(3):
                r = await self._get(c, url)
                sk = f"{name}:{r.status_code if r is not None else 'ERR'}"
                self.engine_status[sk] = self.engine_status.get(sk, 0) + 1
                if r is not None and r.status_code == 200:
                    self.strikes[name] = 0
                    res = [u for u in parser(r.text) if name not in (domain_of(u) or '')]
                    if candidates(res):
                        if name in ('yahoo', 'bing'):
                            self._empty_streak = 0
                        return res, ('duckduckgo' if name == 'ddglite' else name)
                    if name in ('yahoo', 'bing') and _CffiSession is not None:
                        # A 200 page with no usable results can mean the TLS fingerprint is served an empty page.
                        self._empty_streak += 1
                        if self._empty_streak >= EMPTY_ROTATE_AFTER and self._rotations < len(IMPERSONATE) - 1:
                            await self._rotate_fingerprint()
                    break
                self.strikes[name] = self.strikes.get(name, 0) + 1
                if self.strikes[name] >= 8:
                    self.paused_until[name] = time.monotonic() + ENGINE_PAUSE_SECS
                if r is None or r.status_code < 500 or attempt == 2:
                    break
                await asyncio.sleep(1 + 2 * attempt)
                if name == 'yahoo':
                    c = await self._search_client(rewarm=True)
        return [], None

    async def find(self, name: str, phone: str | None, city: str | None) -> dict[str, Any]:
        """Returns website fields. Never raises."""
        res: dict[str, Any] = {'website': None, 'domain': None, 'websiteMatch': None, 'websiteSource': None}
        digits = phone_digits(phone)
        fmt = f'({digits[:3]}) {digits[3:6]}-{digits[6:]}' if digits else ''
        try:
            c = None  # search uses the shared search client, candidates the shared page client
            tried: set[str] = set()
            for q in [f'{name} {city or ""}'.strip()] + ([f'{name} {fmt}'] if fmt else []):
                urls, src = await self.search(c, q)
                doms = [d for d in candidates(urls) if d not in tried]
                tried.update(doms)
                # fetch the (up to 3) candidate homepages in parallel, then decide in search-rank order as before
                resps = await asyncio.gather(*(self._get_page(f'https://{d}/') for d in doms))
                for dom, r in zip(doms, resps):
                    by_name = name_in_domain(name, dom)
                    ok = r is not None and r.status_code < 400
                    final = str(r.url) if ok else f'https://{dom}/'
                    if ok and ('suspendedpage' in final or 'cgi-sys' in final):
                        continue
                    _pu = urllib.parse.urlparse(final)
                    final = f'{_pu.scheme}://{_pu.netloc}/' if _pu.netloc else f'https://{dom}/'
                    if ok and is_directory(domain_of(final)):
                        continue
                    if ok and digits and page_has_phone(r.text[:600000], digits):
                        return {'website': final, 'domain': domain_of(final), 'websiteMatch': 'phone', 'websiteSource': src}
                    if ok and page_has_name(r.text, name, domain_of(final) or dom):
                        return {'website': final, 'domain': domain_of(final), 'websiteMatch': 'nameOnPage', 'websiteSource': src}
                    if by_name:
                        return {'website': final, 'domain': domain_of(final), 'websiteMatch': 'name', 'websiteSource': src}
        except Exception:  # noqa: BLE001 - lookup must never fail the run
            pass
        return res
