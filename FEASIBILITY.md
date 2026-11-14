# Google Local Services Ads Scraper — feasibility (2026-10-26, Berlin)

## Verdict: FEASIBLE (no proxy, ~$0.0002 platform cost per search)

## Method
- Endpoint: `https://www.google.com/localservices/prolist?q=<service> <location>&hl=en-US&gl=us&src=1`
  plus consent cookies (`SOCS`, `CONSENT=YES+`). The `ssta=1&src=2&lci=0` variant returns **410**.
- Data: JSON in `AF_initDataCallback({key:'ds:1', data:...})`; cards at `d[0][0][i]`, core at `card[21]`
  (name, rating, reviews, histogram, hours, category, service area, phone, highlights, years/since),
  profile URL `card[10][5][0]`, photo `card[22][1][0]`. Parser: `src/lsa.py`; tests: `tests/test_parse.py`.
- Probing ran on the Apify platform (US datacenter) via a temporary probe main; bodies saved to KV and
  downloaded with safe_apify.get_bytes. No proxy credentials were handled locally (Auto-review blocked
  that path once; not retried).

## Probe runs
| Run | What | Result | Cost |
|---|---|---|---|
| 4KNbMvzoMzjjbgwe2 | plumber Austin / 78701, lawyer Miami, roofer Dallas, dentist Chicago, no proxy | 200, ~1.5–1.7 MB, 20 providers each | $0.0008 |
| pgMUatQfq1soLDGtV | `lci=20` pagination, GOOGLE_SERP /search, RESIDENTIAL prolist | lci=20 → 18/20 same pros reordered; SERP 757 KB, 0 "Sponsored"; RESIDENTIAL errored (blank msg) | $0.0004 |
| box (Berlin IP) | same URL | redirect to consent; with cookies → empty list ("Try using different filters") | $0 |

## Findings / limits
- ~20 providers per service+location; pagination adds nothing new → coverage = more ZIPs.
- ZIP queries work ("plumber 78701" → Austin pros) even though Google geolocates the IP to Virginia.
- **Badge:** `data-business-badge` = 0 on every card tested; "Google Guaranteed"/"Screened" text absent.
  Google seems to have dropped the visible badge in the list. Output keeps `badge` (null) + `badgeCode`.
- **No website field** in LSA data → added website enrichment (below).
- US-centric; EU IPs get empty lists. GOOGLE_SERP proxy rejected (prolist is not a SERP).
- Order rotates slightly per request (ad auction).

## Cost model
- Platform: ~3.6 s at 256 MB per 1-search run ≈ $0.0001–0.0002. PPE $0.01 start + $0.004/provider → >95% margin.

## Website enrichment (build 0.1.6)
- `src/website.py` `WebsiteFinder`: search `name city` then `name (ddd) ddd-dddd` on Yahoo HTML (fallback Bing, DDG lite),
  take top 3 non-directory domains, GET homepage, accept if LSA phone on page → `phone`, else name words on page +
  domain prefix → `nameOnPage`, else strict name-in-domain → `name`; otherwise null. Never raises; 60 s per pro.
- Engine probes (platform, no proxy): Yahoo own site in top 3 for 13/15 pros; Bing generic results; DDG 202 rate-limit;
  Brave 429; Mojeek 403. Yahoo 500s cookie-less → shared client warmed on search.yahoo.com, retries 3× on 5xx.
  Box (Berlin) cannot reach Yahoo; all tests on platform. Probe Actor `lsa-website-probe` (private) ≈ $0.0024 total.
- Smoke 0.1.6: MJaznx6HKWecLhdgq plumber 78701 ×5 → 5/5 websites, $0.0002, 10 s; sRp4oU2Ms8AnjJHA2 roofer+electrician
  Dallas/Phoenix ×3 → 9/12, $0.0007, 36 s.
- Cost cap: `maxWebsiteLookups` default 200, hard max 1000; ~4 requests/pro, no proxy → platform ≈ $0.00005/pro.
  Charged only via existing `provider` event (no new PPE event).
