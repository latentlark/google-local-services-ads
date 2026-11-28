"""Google Local Services Ads (Google Guaranteed) Scraper.

One Google LSA list request per (service, location) pair; up to ~20 sponsored pros each.
PPE: 'provider' per provider row pushed. Error / empty rows are free. Input problems end SUCCEEDED (soft fail).
"""
from __future__ import annotations

import asyncio
import ctypes
import re
import time
from datetime import datetime, timezone
from typing import Any

from apify import Actor

from . import failsafe
from .lsa import PAGE, BlockedError, LsaClient, list_url, redact_secrets
from .website import WebsiteFinder

try:  # glibc only; returns freed heap pages to the OS so long runs stay well under 256 MB
    _malloc_trim = ctypes.CDLL('libc.so.6').malloc_trim
except (OSError, AttributeError):
    _malloc_trim = None
_last_trim = 0.0


def mem_high(limit: float) -> bool:
    """True when this process uses more than `limit` of the run's memory, after giving freed heap back to the OS."""
    f = failsafe.mem_fraction()
    if f is None or f < limit:
        return False
    if _malloc_trim is not None:
        _malloc_trim(0)
    f = failsafe.mem_fraction()
    return f is not None and f >= limit


def trim_memory() -> None:
    global _last_trim
    now = time.monotonic()
    if _malloc_trim is not None and now - _last_trim > 5:
        _last_trim = now
        _malloc_trim(0)

EV_PROVIDER = 'provider'
MAX_SEARCHES = 200
MAX_LOOKUPS = 1000


SMALL_JOB_SEARCHES = 3      # Store QA prefill size (1 search); paid larger jobs keep no soft deadline
SMALL_JOB_SOFT_DEADLINE = 210  # s; well inside Apify Store QA's 5-minute limit
LOOKUP_STOP_BEFORE_SECS = 90   # near the run timeout: keep providers but skip new website lookups
SEARCH_STOP_BEFORE_SECS = 60   # near the run timeout: start no new searches
HARD_STOP_BEFORE_SECS = 25     # cancel what is left and end SUCCEEDED with the rows already saved
MEM_STOP_LOOKUPS = 0.80        # share of run memory: above it, keep providers but skip new website lookups
MEM_STOP_SEARCHES = 0.88       # above it, start no new searches (an out-of-memory kill would end the run FAILED)
_pushed = {'n': 0}


async def _push(row: dict[str, Any], **kw: Any) -> None:
    await Actor.push_data(row, **kw)
    _pushed['n'] += 1


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _list(v: Any) -> list[str]:
    if isinstance(v, str):
        v = re.split(r'[\n;]', v)
    out: list[str] = []
    for x in v or []:
        x = str(x or '').strip()
        if x and x.lower() not in {o.lower() for o in out}:
            out.append(x)
    return out


def build_query(service: str, location: str) -> str:
    loc = location.strip()
    return f'{service.strip()} {loc}' if re.fullmatch(r'\d{5}(-\d{4})?', loc) else f'{service.strip()} in {loc}'


async def stop(msg: str) -> None:
    """Fixable input problem: end SUCCEEDED with one explanatory row (not charged), so schedules stay green."""
    Actor.log.warning(msg)
    await _push({'rowType': 'error', 'error': msg, 'scrapedAt': now_iso()})
    await Actor.set_status_message(f'Nothing scraped - {msg}'[:900], is_terminal=True)


async def main() -> None:
    async with Actor, failsafe.guard(lambda err: {'rowType': 'error', 'error': f'Unexpected error, nothing more was scraped: {err}', 'scrapedAt': now_iso()}):
        try:
            await _run()
        except Exception as e:  # noqa: BLE001 - safety net: never end FAILED with an empty dataset
            msg = redact_secrets(f'{type(e).__name__}: {e}')[:300]
            Actor.log.exception(f'Unexpected error: {msg}')
            await _push({'rowType': 'error', 'error': f'Unexpected error, nothing more was scraped: {msg}. '
                                                      'Retry, or use a RESIDENTIAL US proxy if Google is blocking.',
                         'scrapedAt': now_iso()})
            await Actor.set_status_message(f'Stopped early - {msg}'[:900], is_terminal=True)
            return
        if not _pushed['n']:
            await _push({'rowType': 'empty', 'error': None, 'scrapedAt': now_iso(),
                         'note': 'No rows were produced (for example, the maximum charge for this run was reached '
                                 'before the first provider, or searches were skipped near the time or memory limit; see the status message). '
                                 'Nothing was charged for this row.'})


async def _run() -> None:
    if True:
        inp: dict[str, Any] = await Actor.get_input() or {}
        services = _list(inp.get('services') or inp.get('service'))
        locations = _list(inp.get('locations') or inp.get('location'))
        if not services:
            await stop('Add at least one service, e.g. "plumber", "roofer" or "personal injury lawyer".')
            return
        if not locations:
            await stop('Add at least one US ZIP code or city, e.g. "78701" or "Austin, TX".')
            return
        pairs = [(s, l) for l in locations for s in services]
        if len(pairs) > MAX_SEARCHES:
            await stop(f'{len(services)} services x {len(locations)} locations = {len(pairs)} searches; the limit is {MAX_SEARCHES} per run. '
                       'Split the list over several runs.')
            return
        max_per = max(1, min(int(inp.get('maxProvidersPerSearch') or PAGE), PAGE))
        max_total = int(inp.get('maxProviders') or 0)
        dedupe = inp.get('dedupe', True) is not False
        include_hours = inp.get('includeHours', False) is True
        conc = max(1, min(int(inp.get('maxConcurrency') or 3), 10))
        find_sites = inp.get('findWebsites', True) is not False
        max_lookups = max(0, min(int(inp.get('maxWebsiteLookups') if inp.get('maxWebsiteLookups') is not None else 200), MAX_LOOKUPS))
        finder = WebsiteFinder()
        mem = Actor.configuration.memory_mbytes if Actor.is_at_home() else None
        # Website lookups go to search engines. 4 in parallel: a test with 6 made Yahoo answer 500 and the
        # Bing fallback found far fewer sites (113/200 vs 181/200). Candidate homepages are fetched in parallel instead.
        look_n = 4
        look_sem = asyncio.Semaphore(look_n)
        timeout_at = Actor.configuration.timeout_at  # ACTOR_TIMEOUT_AT; None locally unless set
        if timeout_at is not None and timeout_at.tzinfo is None:
            timeout_at = timeout_at.replace(tzinfo=timezone.utc)

        def secs_left() -> float:
            return (timeout_at - datetime.now(timezone.utc)).total_seconds() if timeout_at else float('inf')
        # Short runs (for example a 60 s timeout) scale the margins so they still return providers.
        lookup_stop, search_stop, hard_stop = LOOKUP_STOP_BEFORE_SECS, SEARCH_STOP_BEFORE_SECS, HARD_STOP_BEFORE_SECS
        total_left = secs_left()
        if total_left < 300:
            lookup_stop = max(20.0, 0.35 * total_left)
            search_stop = max(15.0, 0.25 * total_left)
            hard_stop = max(15.0, 0.15 * total_left)
        Actor.log.info(f'{len(pairs)} searches, search concurrency {conc}, website lookup concurrency {look_n}'
                       + (f', memory {mem} MB' if mem else '') + (f', {int(secs_left())}s until run timeout.' if timeout_at else '.'))

        pc = inp.get('proxyConfiguration') or {}
        if 'GOOGLE_SERP' in (pc.get('apifyProxyGroups') or []):
            await stop('GOOGLE_SERP proxy only supports Google Search pages, not the Local Services page this Actor uses. '
                       'Use no proxy (default) or RESIDENTIAL with country US.')
            return
        proxy_cfg = None
        if pc.get('useApifyProxy') or pc.get('proxyUrls'):
            try:
                proxy_cfg = await Actor.create_proxy_configuration(actor_proxy_input=pc)
            except Exception as e:  # noqa: BLE001
                await stop(f'Proxy setup failed: {redact_secrets(str(e))[:200]}. Leave the proxy empty (default) and retry.')
                return
        client = LsaClient(proxy_url_fn=(lambda: proxy_cfg.new_url()) if proxy_cfg else None,
                           hl=inp.get('language') or 'en-US', gl=(inp.get('country') or 'us').lower())

        cm = Actor.get_charging_manager()
        sem = asyncio.Semaphore(conc)
        push_lock = asyncio.Lock()
        seen: set[str] = set()
        st = {'charged': 0, 'limit': False, 'dupes': 0, 'failed': 0, 'empty': 0, 'searches': 0, 'reserved': 0,
              'lookups': 0, 'lookupsSaved': 0, 'sites': 0, 'lookupErrors': 0, 'lookupsSkippedTime': 0, 'searchesSkippedTime': 0,
              'lookupsSkippedMemory': 0, 'searchesSkippedMemory': 0}
        per_search: list[dict[str, Any]] = []

        async def do(service: str, location: str) -> None:
            async with sem:
                if st['limit'] or (max_total and st['charged'] >= max_total):
                    return
                if secs_left() <= search_stop:
                    st['searchesSkippedTime'] += 1
                    return
                if mem_high(MEM_STOP_SEARCHES):
                    st['searchesSkippedMemory'] += 1
                    return
                q = build_query(service, location)
                base = {'service': service, 'location': location, 'query': q, 'searchUrl': list_url(q, 0, client.hl, client.gl)}
                try:
                    providers, _ = await client.page(q)
                except BlockedError as e:
                    st['failed'] += 1
                    msg = redact_secrets(str(e))[:300]
                    Actor.log.warning(f'"{q}" failed: {msg}')
                    per_search.append({**base, 'providers': 0, 'error': msg})
                    async with push_lock:
                        await _push({'rowType': 'error', **base, 'error': msg, 'scrapedAt': now_iso()})
                    return
                st['searches'] += 1
                per_search.append({**base, 'providers': len(providers), 'error': None})
                trim_memory()
                if not providers:
                    st['empty'] += 1
                    async with push_lock:
                        await _push({'rowType': 'empty', **base, 'error': None, 'scrapedAt': now_iso(),
                                               'note': 'Google shows no Local Services Ads for this service here. '
                                                       'Try a city instead of a ZIP, a broader service name, or a US location.'})
                    return
                async def one(p: dict[str, Any]) -> dict[str, Any] | None:
                    key = p.get('lsaCid') or f"{p['name'].lower()}|{p.get('phone')}"
                    async with push_lock:  # reserve a slot before the (slower) website lookup
                        if dedupe and key in seen:
                            st['dupes'] += 1
                            return None
                        if st['limit'] or (max_total and st['charged'] + st['reserved'] >= max_total):
                            return None
                        allowed = cm.calculate_max_event_charge_count_within_limit(EV_PROVIDER)
                        if allowed is not None and allowed - st['reserved'] < 1:
                            st['limit'] = True
                            return None
                        seen.add(key)
                        st['reserved'] += 1
                        do_lookup = find_sites and st['lookups'] < max_lookups
                        if do_lookup and secs_left() <= lookup_stop:
                            do_lookup = False
                            st['lookupsSkippedTime'] += 1
                        if do_lookup and mem_high(MEM_STOP_LOOKUPS):
                            do_lookup = False
                            st['lookupsSkippedMemory'] += 1
                        if do_lookup:
                            st['lookups'] += 1
                    site = {'website': None, 'domain': None, 'websiteMatch': None, 'websiteSource': None}
                    if do_lookup:
                        async with look_sem:
                            try:
                                budget = min(60.0, max(3.0, secs_left() - lookup_stop + 30))
                                site = await asyncio.wait_for(finder.find(p['name'], p.get('phone'), p.get('serviceArea') or location), budget)
                            except Exception:  # noqa: BLE001 - lookup never fails the run
                                st['lookupErrors'] += 1
                    row = {'rowType': 'provider', **base, **p, **site, '_looked': do_lookup,
                           'title': p['name'], 'categoryName': p.get('category'), 'city': p.get('serviceArea'),
                           'scrapedAt': now_iso()}
                    if not include_hours:
                        row.pop('hours', None)
                    return row

                rows = await asyncio.gather(*(one(p) for p in providers[:max_per]))
                async with push_lock:  # push in Google's order; only pushed providers are charged
                    for row in rows:
                        if row is None:
                            continue
                        st['reserved'] -= 1
                        if row.pop('_looked', False):
                            st['lookupsSaved'] += 1  # counted on saved rows, so cancelled lookups do not skew the ratio
                            if row.get('website'):
                                st['sites'] += 1
                        await _push(row, charged_event_name=EV_PROVIDER)
                        st['charged'] += 1

        timed_out = False
        try:
            job = asyncio.gather(*(do(s, l) for s, l in pairs))
            if len(pairs) <= SMALL_JOB_SEARCHES:
                try:
                    await asyncio.wait_for(job, SMALL_JOB_SOFT_DEADLINE)
                except asyncio.TimeoutError:
                    timed_out = True
                    Actor.log.warning(f'Soft deadline {SMALL_JOB_SOFT_DEADLINE}s reached; finishing with the rows already saved.')
                    await _push({'rowType': 'error', 'error': 'Google was too slow to answer; the run stopped early with the '
                                 'rows already saved (not charged). Retry, or use a RESIDENTIAL US proxy.', 'scrapedAt': now_iso()})
            elif timeout_at:
                try:
                    await asyncio.wait_for(job, max(1.0, secs_left() - hard_stop))
                except asyncio.TimeoutError:
                    timed_out = True
                    Actor.log.warning('Run time limit is near; finishing with the rows already saved.')
                    await _push({'rowType': 'error', 'error': 'The run reached its time limit; it stopped early with the '
                                 'rows already saved (not charged). Rerun with a longer timeout for the remaining searches.',
                                 'scrapedAt': now_iso()})
            else:
                await job
        finally:
            await finder.close()

        summary = {'searchesTotal': len(pairs), 'searchesOk': st['searches'], 'searchesFailed': st['failed'],
                   'searchesEmpty': st['empty'], 'providers': st['charged'], 'duplicatesSkipped': st['dupes'],
                   'websiteLookups': st['lookups'], 'websitesFound': st['sites'], 'websiteLookupRequests': finder.requests, 'searchEngineResponses': finder.engine_status,
                   'stoppedByChargeLimit': st['limit'], 'stoppedByTimeLimit': timed_out or bool(st['searchesSkippedTime']),
                   'lookupsSkippedTimeLimit': st['lookupsSkippedTime'], 'searchesSkippedTimeLimit': st['searchesSkippedTime'],
                   'lookupsSkippedMemory': st['lookupsSkippedMemory'], 'searchesSkippedMemory': st['searchesSkippedMemory'],
                   'peakMemoryShare': round(failsafe.mem_fraction() or 0, 3),
                   'websiteLookupConcurrency': look_n, 'requests': client.requests, 'responseBytes': client.bytes,
                   'perSearch': per_search, 'finishedAt': now_iso()}
        await Actor.set_value('SUMMARY', summary)
        msg = f"{st['charged']} Local Services Ads providers from {st['searches']}/{len(pairs)} searches."
        if st['lookupsSaved']:
            msg += f" Websites found for {st['sites']}/{st['lookupsSaved']} looked up."
        if st['dupes']:
            msg += f" {st['dupes']} duplicates skipped (free)."
        if st['empty']:
            msg += f" {st['empty']} searches had no LSA providers."
        if st['failed']:
            msg += f" {st['failed']} searches failed (free, see error rows); rerun or try RESIDENTIAL US proxy."
        if st['limit']:
            msg += ' Stopped early: maximum charge for this run reached.'
        if st['lookupsSkippedTime']:
            msg += f" {st['lookupsSkippedTime']} website lookups skipped near the run time limit."
        if st['searchesSkippedTime']:
            msg += f" {st['searchesSkippedTime']} searches skipped near the run time limit (free); rerun with a longer timeout."
        if st['lookupsSkippedMemory']:
            msg += f" {st['lookupsSkippedMemory']} website lookups skipped to stay within run memory; rerun with more memory to get them."
        if st['searchesSkippedMemory']:
            msg += f" {st['searchesSkippedMemory']} searches skipped to stay within run memory (free); rerun with more memory or fewer searches."
        if timed_out:
            msg += ' Stopped early: time limit reached.'
        await Actor.set_status_message(msg, is_terminal=True)
