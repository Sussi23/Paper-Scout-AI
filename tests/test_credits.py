"""OpenAlex credit guard: ledger, costs, reserve skip, cache hits, full-text ordering, /api/usage. Offline only."""
from __future__ import annotations

import datetime as dt
import json

import httpx
from fastapi.testclient import TestClient

from backend.agent.pipeline import fulltext_priority
from backend.agent.schemas import RelevanceLabel, ScreenedEntry
from backend.main import create_app
from backend.tools import credits as credits_mod
from backend.tools.credits import CREDIT_COSTS, CreditLedger, classify
from backend.tools.fulltext import DailyCounter, FulltextCache, FulltextClient, fetch_texts
from backend.tools.search import OpenAlexClient
from scripts.openalex_credits import rate_limit_summary
from tests.conftest import FAKE_GEMINI_KEY, FAKE_OPENALEX_KEY, make_result, make_selected
from tests.test_fulltext_cards import TEI, paper

WORK = {"id": "https://openalex.org/W1", "title": "T", "publication_year": 2020}


def test_classify_matches_openalex_pricing():
    assert classify("/works", {"search": "x"}) == "search"
    assert classify("/works", {"filter": "ids.openalex:W1"}) == "list"
    assert classify("/works/W1", {"select": "id"}) == "singleton"
    assert CREDIT_COSTS == {"singleton": 0, "list": 1, "search": 10, "content": 100}


def test_openalex_client_charges_successful_requests():
    ledger = CreditLedger()

    def handler(request):
        if request.url.path == "/works/W1":
            return httpx.Response(200, json={"id": "W1", "related_works": ["https://openalex.org/W2"]})
        return httpx.Response(200, json={"results": [WORK]})

    client = OpenAlexClient(FAKE_OPENALEX_KEY, transport=httpx.MockTransport(handler), ledger=ledger, sleep=lambda s: None)
    client.search_works("q", year_from=None, year_to=None, limit=5)  # search: 10
    client.related_works("W1", limit=5)  # singleton 0 + list 1
    client.citing_works("W1", limit=5)  # list 1
    usage = ledger.usage(10000, 4000)
    assert usage["spent"] == 12
    assert usage["by_kind"] == {"search": {"requests": 1, "credits": 10}, "singleton": {"requests": 1, "credits": 0},
                                "list": {"requests": 2, "credits": 2}}


def test_searches_are_never_blocked_by_the_reserve():
    ledger = CreditLedger()
    ledger.spend("content", 9990)  # far below the reserve already
    client = OpenAlexClient(FAKE_OPENALEX_KEY, ledger=ledger, sleep=lambda s: None,
                            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"results": [WORK]})))
    assert len(client.search_works("q", year_from=None, year_to=None, limit=5)) == 1
    assert ledger.spent_today() == 10000


def test_fulltext_download_charges_100_only_on_success():
    ledger = CreditLedger()
    ok = FulltextClient(FAKE_OPENALEX_KEY, ledger=ledger, transport=httpx.MockTransport(lambda r: httpx.Response(200, content=TEI.encode())))
    ok.fetch_tei("W1")
    missing = FulltextClient(FAKE_OPENALEX_KEY, ledger=ledger, transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    try:
        missing.fetch_tei("W2")
    except Exception:
        pass
    assert ledger.spent_today() == 100


def _fetch(papers, ledger, **kw):
    calls = []

    def handler(request):
        calls.append(request.url.path.split("/")[-1].split(".")[0])
        return httpx.Response(200, content=TEI.encode())

    client = FulltextClient(FAKE_OPENALEX_KEY, ledger=ledger, transport=httpx.MockTransport(handler))
    args = dict(enabled=True, client=client, max_per_run=5, daily_limit=50, chars_per_paper=12000,
                cache=kw.pop("cache", FulltextCache()), daily=DailyCounter(), ledger=ledger,
                daily_credits=10000, reserve_credits=4000)
    args.update(kw)
    texts, stats = fetch_texts(papers, **args)
    return texts, stats, calls


def test_reserve_skips_downloads_with_reason_credit_reserve():
    ledger = CreditLedger()
    ledger.spend("search", 5800)  # 4200 left: exactly 2 downloads fit above the 4000 reserve
    papers = [paper(f"W{n}", has_fulltext=True) for n in range(1, 5)]
    texts, stats, calls = _fetch(papers, ledger)
    assert calls == ["W1", "W2"] and ledger.spent_today() == 6000
    assert texts["W3"].reason == texts["W4"].reason == "credit_reserve" and texts["W3"].source == "abstract"
    assert stats.fetched == 2 and stats.reasons == {"credit_reserve": 2}


def test_cache_hits_cost_nothing_even_below_the_reserve():
    ledger, cache = CreditLedger(), FulltextCache()
    _fetch([paper("W1", has_fulltext=True)], ledger, cache=cache)
    ledger.spend("search", 6000)  # now below the reserve for new downloads
    texts, stats, calls = _fetch([paper("W1", has_fulltext=True)], ledger, cache=cache)
    assert calls == [] and stats.cached == 1 and texts["W1"].source == "fulltext"
    assert ledger.spent_today() == 6100  # only the first download was charged


def test_downloads_follow_priority_order():
    ledger = CreditLedger()
    papers = [paper(f"W{n}", has_fulltext=True) for n in range(1, 5)]
    texts, stats, calls = _fetch(papers, ledger, max_per_run=2, priority=["W3", "W1"])
    assert calls == ["W3", "W1"]
    assert texts["W2"].reason == texts["W4"].reason == "run_limit"


def test_fulltext_priority_label_confidence_discovery():
    def sel(pid, label, conf):
        s = make_selected(pid, pid, label=label)
        return s.model_copy(update={"confidence": conf})

    selected = [sel("W1", RelevanceLabel.POSSIBLY_RELEVANT, "high"), sel("W2", RelevanceLabel.RELEVANT, "low"),
                sel("W3", RelevanceLabel.RELEVANT, "high"), sel("W4", RelevanceLabel.RELEVANT, "high")]
    discovery = ["W4", "W1", "W3", "W2"]  # W4 was found before W3
    result = make_result(selected, screened=[ScreenedEntry(metadata=make_selected(p).metadata) for p in discovery])
    assert fulltext_priority(result) == ["W4", "W3", "W2", "W1"]


def test_ledger_resets_at_midnight_utc():
    now = [dt.datetime(2026, 12, 6, 23, 59, tzinfo=dt.timezone.utc)]
    ledger = CreditLedger(clock=lambda: now[0])
    ledger.spend("content")
    assert ledger.usage(10000, 4000)["resets_at"] == "2026-12-07T00:00:00+00:00"
    now[0] += dt.timedelta(minutes=2)
    assert ledger.spent_today() == 0


def test_usage_endpoint_shows_credits_without_key(settings):
    credits_mod.shared_ledger().spend("search")
    client = TestClient(create_app(settings))
    resp = client.get("/api/usage")
    body = resp.json()
    assert body["openalex_credits"]["spent"] == 10 and body["openalex_credits"]["reserve_credits"] == 4000
    assert body["openalex_credits"]["available_for_fulltext"] == 5990
    assert body["fulltext"] == {"enabled": False, "downloads_today": 0, "daily_limit": 50, "max_per_run": 30}
    for secret in (FAKE_OPENALEX_KEY, FAKE_GEMINI_KEY):
        assert secret not in resp.text and secret[:4] not in resp.text and secret[-4:] not in resp.text
    assert "api_key" not in resp.text


def test_rate_limit_script_drops_the_key_field():
    payload = {"api_key": FAKE_OPENALEX_KEY[:3] + "..." + FAKE_OPENALEX_KEY[-3:],
               "rate_limit": {"credits_used": 64, "credits_limit": 10000, "nested": {"api_key": "x"}}}
    seen = {}

    def handler(request):
        seen["auth_in_header"] = request.headers.get("authorization") == f"Bearer {FAKE_OPENALEX_KEY}"
        seen["key_in_url"] = FAKE_OPENALEX_KEY in str(request.url)
        return httpx.Response(200, json=payload)

    data = rate_limit_summary(FAKE_OPENALEX_KEY, transport=httpx.MockTransport(handler))
    text = json.dumps(data)
    assert "api_key" not in text and FAKE_OPENALEX_KEY[:3] not in text and FAKE_OPENALEX_KEY[-3:] not in text
    assert data["rate_limit"]["credits_used"] == 64
    assert seen == {"auth_in_header": True, "key_in_url": False}
