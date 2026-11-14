"""Google Local Services Ads (LSA) result page parser + fetcher.

The LSA list page (google.com/localservices/prolist?q=<service> <location>&src=1) embeds the provider cards as JSON
in AF_initDataCallback 'ds:1'. Each card: d[0][0][i]; the business core sits at card[21].
No login, no API key. Works from US IPs (Apify datacenter); EU IPs get an empty list.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

import httpx

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36'
CONSENT = {'SOCS': 'CAISHAgBEhJnd3NfMjAyNDA5MTAtMF9SQzIaAmVuIAEaBgiA_Le3Bg', 'CONSENT': 'YES+'}
PAGE = 20
BADGES = {0: None, 1: 'Google Guaranteed', 2: 'Google Screened', 3: 'License verified by Google', 4: 'Google Verified'}


def redact_secrets(s: str) -> str:
    if not s:
        return s
    s = re.sub(r'apify_proxy_[A-Za-z0-9]+', 'apify_proxy_[REDACTED]', str(s))
    return re.sub(r'(https?://[^:\s/@]+):([^@\s/]+)@', r'\1:[REDACTED]@', s)


class BlockedError(Exception):
    pass


def _g(x: Any, *path: int) -> Any:
    for i in path:
        if not isinstance(x, list) or i >= len(x):
            return None
        x = x[i]
    return x


def list_url(query: str, offset: int = 0, hl: str = 'en-US', gl: str = 'us') -> str:
    u = 'https://www.google.com/localservices/prolist?' + urllib.parse.urlencode({'q': query, 'hl': hl, 'gl': gl, 'src': 1})
    return u + (f'&lci={offset}' if offset else '')


def _ds1(html: str) -> Any:
    m = re.search(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(.*?), sideChannel", html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


def _html_badges(html: str) -> dict[str, tuple[str, str]]:
    """business name -> (data-business-badge, data-business-badge-icon) from the card markup."""
    out: dict[str, tuple[str, str]] = {}
    for m in re.finditer(r'data-business-name="([^"]*)" data-business-badge="(\d*)" data-business-badge-icon="(\d*)"', html):
        import html as _h
        out.setdefault(_h.unescape(m.group(1)), (m.group(2), m.group(3)))
    return out


def _hours(core: list) -> tuple[list[dict[str, str]], str | None]:
    week = []
    for day in _g(core, 4, 0) or []:
        name = _g(day, 0)
        txt = _g(day, 3, 0, 0)
        if isinstance(name, str):
            week.append({'day': name, 'hours': txt if isinstance(txt, str) else None})
    now = _g(core, 4, 1, 8, 0) or _g(core, 4, 1, 4, 0)
    return week, now if isinstance(now, str) else None


def parse_card(card: list, badges: dict[str, tuple[str, str]] | None = None) -> dict[str, Any] | None:
    core = _g(card, 21)
    name = _g(core, 1, 0) or _g(card, 10, 5, 1)
    if not isinstance(name, str):
        return None
    ids = _g(core, 0, 0) or []
    hist = _g(core, 3, 1)
    week, now = _hours(core)
    profile = _g(card, 10, 5, 0)
    phone = _g(core, 12, 19, 3, 0) or _g(card, 10, 7, 0)
    hl = _g(core, 12, 24)
    b_code, b_icon = (badges or {}).get(name, ('', ''))
    b_int = int(b_code) if str(b_code).isdigit() else None
    return {
        'position': _g(core, 12, 15),
        'name': name,
        'category': _g(core, 9),
        'serviceArea': _g(core, 10),
        'rating': _g(core, 3, 0),
        'reviewCount': _g(core, 3, 2),
        'ratingHistogram': ({'1': hist[0], '2': hist[1], '3': hist[2], '4': hist[3], '5': hist[4]}
                            if isinstance(hist, list) and len(hist) == 5 else None),
        'yearsInBusiness': _g(core, 15, 0),
        'inBusinessSince': _g(core, 15, 1),
        'phone': phone if isinstance(phone, str) and phone.startswith('+') else None,
        'highlights': [h.strip() for h in hl.split('·')] if isinstance(hl, str) else [],
        'badge': BADGES.get(b_int) if b_int is not None else None,
        'badgeCode': b_int,
        'isSponsored': True,
        'openNow': now,
        'hours': week,
        'profileUrl': profile if isinstance(profile, str) else None,
        'photoUrl': _g(card, 22, 1, 0),
        'lsaCid': _g(ids, 0), 'lsaBid': _g(ids, 1), 'lsaPid': _g(ids, 2),
        'country': _g(core, 12, 19, 1),
    }


def parse_page(html: str) -> tuple[list[dict[str, Any]], bool]:
    """Returns (providers, recognized). recognized=False means the page shape was not understood."""
    d = _ds1(html)
    cards = _g(d, 0, 0)
    if not isinstance(cards, list):
        return [], d is not None
    badges = _html_badges(html)
    out = [p for p in (parse_card(c, badges) for c in cards) if p]
    return out, True


class LsaClient:
    def __init__(self, proxy_url_fn=None, hl: str = 'en-US', gl: str = 'us') -> None:
        self.proxy_url_fn, self.hl, self.gl = proxy_url_fn, hl, gl
        self.requests = 0
        self.bytes = 0

    async def page(self, query: str, offset: int = 0, tries: int = 3) -> tuple[list[dict[str, Any]], str]:
        url = list_url(query, offset, self.hl, self.gl)
        last: Exception | None = None
        for _ in range(tries):
            proxy = await self.proxy_url_fn() if self.proxy_url_fn else None
            try:
                async with httpx.AsyncClient(proxy=proxy, headers={'User-Agent': UA, 'Accept-Language': 'en-US,en;q=0.9'},
                                             cookies=CONSENT, timeout=45, follow_redirects=True) as c:
                    r = await c.get(url)
                self.requests += 1
                self.bytes += len(r.content)
                if r.status_code == 429 or '/sorry/' in str(r.url) or 'unusual traffic' in r.text[:20000]:
                    raise BlockedError(f'Google rate-limited the request (HTTP {r.status_code})')
                if r.status_code >= 400:
                    raise BlockedError(f'HTTP {r.status_code}')
                providers, ok = parse_page(r.text)
                if not ok:
                    raise BlockedError('Unrecognized page (Google layout change or consent wall)')
                return providers, url
            except (httpx.HTTPError, BlockedError) as e:
                last = e
        raise BlockedError(redact_secrets(f'{type(last).__name__}: {last}'))
