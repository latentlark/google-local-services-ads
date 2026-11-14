import pathlib
from src.website import candidates, is_directory, name_in_domain, parse_bing, parse_ddg, phone_digits, page_has_phone

F = pathlib.Path(__file__).parent / 'fixtures_web'


def test_bing_and_ddg_pick_own_site():
    assert candidates(parse_bing((F / 'bing_radiant.html').read_text()))[0] == 'radiantplumbing.com'
    assert candidates(parse_ddg((F / 'ddg_radiant.html').read_text()))[0] == 'radiantplumbing.com'


def test_directory_boundaries():
    assert is_directory('yelp.com') and is_directory('m.facebook.com') and is_directory('bbb.org')
    assert not is_directory('radiantplumbing.com') and not is_directory('abacusplumbing.net')


def test_name_match_is_strict():
    assert name_in_domain('Radiant Plumbing, Air Conditioning, & Electrical', 'radiantplumbing.com')
    assert not name_in_domain('Fox Service Company', 'fox.com')
    assert not name_in_domain('Fox Service Company', 'foxnews.com')


def test_phone():
    d = phone_digits('+15129671551')
    assert d == '5129671551' and page_has_phone('Call (512) 967-1551 today', d)


def test_lookalike_domains_rejected():
    assert not name_in_domain('Abacus Plumbing, Air Conditioning, & Electrical', 'abacus.ai')
    assert not name_in_domain('Radiant Plumbing, Air Conditioning, & Electrical', 'radiantviewer.com')
    assert not name_in_domain('Beyond Wow Plumbing & Drains', 'andbeyond.com')
    assert name_in_domain('Roto-Rooter Plumbing & Water Cleanup', 'rotorooter.com')


def test_name_on_page():
    from src.website import page_has_name
    html = '<html><title>Stan&#039;s Heating, Air &amp; Plumbing | Austin</title><body>Call us</body></html>'
    assert page_has_name(html, "Stan's Heating, Air, Plumbing & Electrical", 'stansac.com')
    assert not page_has_name(html, "Stan's Heating, Air, Plumbing & Electrical", 'heatingpros.com')


def test_search_uses_browser_tls_fingerprint():
    import asyncio
    from src import website as W
    assert W._CffiSession is not None, 'curl_cffi missing: Yahoo/DDG answer 500/202 to the python TLS fingerprint'

    async def go():
        f = W.WebsiteFinder()
        f._warmed = 99  # no network: only check the client type
        f._sc = None
        W_get = f._get
        async def fake_get(c, url):
            return None
        f._get = fake_get
        orig = W._CffiSession.get
        async def fake_warm(self, url, **kw):
            raise RuntimeError('offline')
        W._CffiSession.get = fake_warm
        try:
            c = await f._search_client()
            assert isinstance(c, W._CffiSession)
            urls, src = await f.search(None, 'x')
            assert (urls, src) == ([], None)
            assert set(k.split(':')[0] for k in f.engine_status) == {'yahoo', 'duckduckgo', 'ddglite', 'bing'}
        finally:
            W._CffiSession.get = orig
            await f.close()
    asyncio.run(go())
