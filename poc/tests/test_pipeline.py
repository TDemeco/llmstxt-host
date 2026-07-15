import json

import httpx
import pytest
import respx
import sqlalchemy as sa

from conftest import TEST_DB_URL, ensure_test_db
from poc import db, pipeline
from poc.config import Settings

PAGE = (
    "<html><head><title>Page One</title>"
    '<meta name="description" content="{meta}">'
    "</head><body><h2>Topic</h2>{body}</body></html>"
)

# The generation hash covers the truncated text, so a body change only stays
# out of it when it lands past the 5000-char truncation window. A long stable
# prefix fills that window. The tail swaps to move content_hash alone. Varied
# sentences keep trafilatura from de-duplicating the filler.
STABLE_BODY = "".join(
    f"<p>Paragraph {i} explores a distinct facet of the subject in careful prose.</p>"
    for i in range(120)
)
TAIL_A = "".join(f"<p>Closing remark {i} about an unrelated tangent.</p>" for i in range(60))
TAIL_B = "".join(
    f"<p>Different closing note {i} covering another tangent entirely.</p>" for i in range(60)
)


def _settings() -> Settings:
    return Settings(
        database_url=TEST_DB_URL,
        llm_base_url="https://llm.test", llm_api_key="k",
        describe_model="m1", synthesize_model="m2",
    )


def _serve_root(meta: str, body: str):
    respx.get("https://site.test/").mock(return_value=httpx.Response(
        200, text=PAGE.format(meta=meta, body=body),
        headers={"content-type": "text/html"}))


def _mock_site(meta: str, body: str):
    _serve_static(meta, body)
    return _route_llm(lambda request: _llm_ok(SYNTH_JSON))


@pytest.fixture
async def clean_db():
    ensure_test_db()
    settings = _settings()
    eng = db.engine(settings.database_url)
    async with eng.begin() as conn:
        await conn.run_sync(db.metadata.drop_all)
        await conn.run_sync(db.metadata.create_all)
    return settings


LONG_META = "A long enough real meta description for the only page here."


@respx.mock
async def test_generate_unchanged_changed(clean_db):
    settings = clean_db
    llm = _mock_site(LONG_META, STABLE_BODY + TAIL_A)
    r1 = await pipeline.generate(settings, "https://site.test/")
    assert r1.version == 1 and not r1.unchanged
    calls_after_generate = llm.call_count

    # unchanged check: deterministic, zero LLM calls, no new version
    r2 = await pipeline.check(settings, "site.test")
    assert r2.unchanged and r2.version == 1
    assert llm.call_count == calls_after_generate

    # body-only change beyond the description inputs: still no regeneration
    _serve_root(LONG_META, STABLE_BODY + TAIL_B)
    r3 = await pipeline.check(settings, "site.test")
    assert r3.unchanged and r3.content_only_changed == 1
    assert llm.call_count == calls_after_generate

    # meta change hits the generation inputs: regeneration, new version
    _serve_root("A REWRITTEN meta description, long enough too.", STABLE_BODY + TAIL_B)
    r4 = await pipeline.check(settings, "site.test")
    assert r4.version == 2 and not r4.unchanged and r4.gen_changed == 1


WEAK_META = "thin"  # below the 40-char floor, so the describe stage runs
DESCRIBE_JSON = (
    '{"descriptions": [{"url": "https://site.test/",'
    ' "description": "A model-written description for the only page."}]}'
)
SYNTH_JSON = (
    '{"site_name": "Site", "summary": "A test site.",'
    ' "sections": [{"name": "Pages", "urls": ["https://site.test/"]}]}'
)


def _serve_static(meta: str, body: str):
    _serve_root(meta, body)
    respx.get("https://site.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://site.test/sitemap.xml").mock(return_value=httpx.Response(404))


def _route_llm(handler):
    return respx.post("https://llm.test/chat/completions").mock(side_effect=handler)


def _llm_ok(content: str) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


def _model_calls(route, model: str) -> int:
    return sum(1 for c in route.calls if json.loads(c.request.content)["model"] == model)


@respx.mock
async def test_describe_llm_written_then_cache_hit(clean_db):
    settings = clean_db
    _serve_static(WEAK_META, STABLE_BODY + TAIL_A)

    def handler(request):
        model = json.loads(request.content)["model"]
        return _llm_ok(DESCRIBE_JSON if model == "m1" else SYNTH_JSON)

    route = _route_llm(handler)
    r1 = await pipeline.generate(settings, "https://site.test/")
    assert r1.version == 1
    assert r1.describe_batches == 1 and r1.describe_cache_hits == 0
    describe_calls = _model_calls(route, "m1")
    assert describe_calls == 1

    # Forced rerun over the same inputs: the description is served from the
    # cache, so the describe route is never touched again.
    r2 = await pipeline.generate(settings, "https://site.test/", force=True)
    assert r2.describe_cache_hits == 1
    assert _model_calls(route, "m1") == describe_calls


@respx.mock
async def test_describe_batch_failure_falls_back_to_title(clean_db):
    settings = clean_db
    _serve_static(WEAK_META, STABLE_BODY + TAIL_A)

    def handler(request):
        model = json.loads(request.content)["model"]
        if model == "m1":
            return httpx.Response(500)
        return _llm_ok(SYNTH_JSON)

    _route_llm(handler)
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1
    assert r.describe_batches_failed == 1
    assert not r.synthesize_degraded


@respx.mock
async def test_synthesize_failure_falls_back_to_flat_manifest(clean_db):
    settings = clean_db
    # Long meta skips the describe stage, so only the synthesizer is exercised.
    _serve_static(LONG_META, STABLE_BODY + TAIL_A)
    _route_llm(lambda request: httpx.Response(500))
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1
    assert r.synthesize_degraded and not r.unchanged


# Normalization contract tests. Long meta skips describe, so the synthesizer is
# the only LLM stage and each case feeds it a hand-built response.
A = "https://site.test/a"
B = "https://site.test/b"


def _serve_two_page_site():
    respx.get("https://site.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://site.test/sitemap.xml").mock(return_value=httpx.Response(200, text=(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{A}</loc></url><url><loc>{B}</loc></url></urlset>")))
    page = httpx.Response(200, text=PAGE.format(meta=LONG_META, body=STABLE_BODY + TAIL_A),
                          headers={"content-type": "text/html"})
    # The root is fetched for the redirect check but is absent from the sitemap,
    # so it never enters the inventory.
    for url in ("https://site.test/", A, B):
        respx.get(url).mock(return_value=page)


def _route_synth(payload: dict):
    return _route_llm(lambda request: _llm_ok(json.dumps(payload)))


async def _latest_manifest(settings) -> dict:
    eng = db.engine(settings.database_url)
    async with eng.connect() as conn:
        return (await conn.execute(
            sa.select(db.versions.c.render_manifest)
            .order_by(db.versions.c.number.desc()).limit(1))).scalar()


def _urls(section: dict) -> list[str]:
    return [e["url"] for e in section["entries"]]


@respx.mock
async def test_synth_drops_foreign_and_dedupes_urls(clean_db):
    settings = clean_db
    _serve_two_page_site()
    _route_synth({"site_name": "Site", "summary": "A test site.", "sections": [
        {"name": "Main", "urls": [A, A, "https://other.test/x"]},
        {"name": "Optional", "urls": [B]}]})
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1
    m = await _latest_manifest(settings)
    assert [s["name"] for s in m["sections"]] == ["Main", "Optional"]
    assert _urls(m["sections"][0]) == [A]  # foreign URL dropped, duplicate collapsed
    assert _urls(m["sections"][-1]) == [B]  # Optional stays last


@respx.mock
async def test_synth_merges_duplicate_section_names(clean_db):
    settings = clean_db
    _serve_two_page_site()
    _route_synth({"site_name": "Site", "summary": "A test site.", "sections": [
        {"name": "Docs", "urls": [A]},
        {"name": "Docs", "urls": [B]}]})
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1
    m = await _latest_manifest(settings)
    assert [s["name"] for s in m["sections"]] == ["Docs"]
    assert _urls(m["sections"][0]) == [A, B]


@respx.mock
async def test_synth_blank_section_name_routed_to_optional(clean_db):
    settings = clean_db
    _serve_two_page_site()
    _route_synth({"site_name": "Site", "summary": "A test site.", "sections": [
        {"name": "  ", "urls": [A]},
        {"name": "Real", "urls": [B]}]})
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1
    m = await _latest_manifest(settings)
    assert [s["name"] for s in m["sections"]] == ["Real", "Optional"]
    assert _urls(m["sections"][-1]) == [A]  # the blank section's page lands here


@respx.mock
async def test_synth_blank_site_name_and_summary_substituted(clean_db):
    settings = clean_db
    _serve_two_page_site()
    _route_synth({"site_name": "   ", "summary": "", "sections": [
        {"name": "Main", "urls": [A, B]}]})
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1
    m = await _latest_manifest(settings)
    assert m["site_name"] == "site.test"
    assert m["summary"] == "Pages from site.test."


@respx.mock
async def test_synthesize_reasoning_reaches_request(clean_db):
    settings = clean_db
    settings.synthesize_reasoning = "high"
    _serve_two_page_site()
    route = _route_synth({"site_name": "Site", "summary": "A test site.", "sections": [
        {"name": "Main", "urls": [A, B]}]})
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1
    assert json.loads(route.calls[0].request.content)["reasoning_effort"] == "high"


@respx.mock
async def test_synth_non_string_urls_item_survives(clean_db):
    settings = clean_db
    _serve_two_page_site()
    _route_synth({"site_name": "Site", "summary": "A test site.", "sections": [
        {"name": "Main", "urls": [{"nested": "x"}, ["listy"], A]}]})
    r = await pipeline.generate(settings, "https://site.test/")
    assert r.version == 1  # the run reaches a published version, no TypeError
    m = await _latest_manifest(settings)
    assert [s["name"] for s in m["sections"]] == ["Main", "Optional"]
    assert _urls(m["sections"][0]) == [A]
    assert _urls(m["sections"][-1]) == [B]
