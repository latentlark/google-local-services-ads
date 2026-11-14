import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from src.lsa import parse_page
from src.main import build_query

FIX = pathlib.Path(__file__).with_name('fixture_plumber_austin.html')


def test_parse_fixture():
    ps, ok = parse_page(FIX.read_text())
    assert ok and len(ps) == 20
    p = ps[0]
    assert p['position'] == 1 and p['name'] and p['category'] == 'Plumbers'
    assert p['rating'] and p['reviewCount'] > 0 and p['yearsInBusiness'] > 0
    assert p['phone'].startswith('+1') and p['profileUrl'].startswith('https://www.google.com/localservices/profile')
    assert all(x['isSponsored'] for x in ps)


def test_empty_page():
    assert parse_page('<html></html>') == ([], False)


def test_query():
    assert build_query('plumber', '78701') == 'plumber 78701'
    assert build_query('roofer', 'Dallas, TX') == 'roofer in Dallas, TX'
