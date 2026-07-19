import json

import pytest
from pydantic import ValidationError

from llmstxt_core.classify import classify
from llmstxt_core.describe import (
    DescribeInput,
    DescribeItem,
    build_describe_request,
    describe_response_schema,
    parse_descriptions,
    select_describe_inputs,
)
from test_classify import page as _classify_page
from test_classify import result_of

ROOT = "https://s.test/"
DOCS = "https://s.test/docs"
GUIDE = "https://s.test/guide"


def page(url, description="A clear unique description with more than enough detail to keep it.", **kw):
    # The classify factory names the field meta, describe reads the same field
    # under its product name, so bridge the two here.
    return _classify_page(url, meta=description, **kw)


def good_filler(count):
    # Pages with strong unique descriptions so they never need model work and
    # the crawl carries a healthy set of survivors around the pages under test.
    return [
        page(f"https://s.test/f/{i}", description=f"Unique filler description number {i} with real detail.")
        for i in range(count)
    ]


def needy_crawl():
    # DOCS and GUIDE carry descriptions too sparse to pass the quality gate, so
    # both need a model description. Everything else is good.
    return result_of(
        page(ROOT),
        page(DOCS, description="Too sparse."),
        page(GUIDE, description="Also sparse."),
        *good_filler(8),
    )


def test_inputs_include_only_pages_that_need_describe():
    classified = classify(needy_crawl())
    inputs = select_describe_inputs(needy_crawl(), classified, text_chars=6000)
    assert [item.url for item in inputs] == [DOCS, GUIDE]


def test_dropped_pages_are_never_described():
    crawl = result_of(
        page(ROOT),
        page("https://s.test/cart", description="Sparse."),  # hard drop
        page(DOCS, description="Sparse too."),
        *good_filler(8),
    )
    classified = classify(crawl)
    urls = {item.url for item in select_describe_inputs(crawl, classified, text_chars=6000)}
    assert "https://s.test/cart" not in urls


def test_input_truncates_text_at_a_sentence_boundary():
    body = "This sentence describes the page content in plain words. " * 40
    crawl = result_of(page(DOCS, description="Sparse.", text=body.strip()), *good_filler(9))
    classified = classify(crawl)
    inputs = {item.url: item for item in select_describe_inputs(crawl, classified, text_chars=100)}
    assert DOCS in inputs
    text = inputs[DOCS].text
    assert len(text) <= 100
    assert text.endswith(".")


def test_describe_item_forbids_extra_fields():
    with pytest.raises(ValidationError):
        DescribeItem.model_validate(
            {"url": DOCS, "description": "A" * 60, "unexpected": True}
        )


def test_wire_schema_advertises_advisory_length_bounds():
    # The model no longer rejects out of range strings. The wire schema still
    # advertises the bounds so the provider aims for the right size, and the
    # parser enforces them on the collapsed value.
    schema = describe_response_schema(10)
    description = schema["$defs"]["DescribeItem"]["properties"]["description"]
    assert description["minLength"] == 40
    assert description["maxLength"] == 200


def test_parse_rejects_padded_description_that_collapses_short():
    # Forty raw characters clear the old floor, but they are one word plus thirty
    # six spaces. The collapsed value is four characters, so the item is invalid.
    padded = "word" + " " * 36
    assert len(padded) == 40
    parsed = parse_descriptions(
        json.dumps(
            {
                "descriptions": [
                    {"url": DOCS, "description": padded},
                    {"url": GUIDE, "description": "A valid single line describing the guide page with real detail."},
                ]
            }
        ),
        expected_urls=(DOCS, GUIDE),
    )
    assert DOCS in parsed.invalid_urls
    assert DOCS not in parsed.valid
    assert GUIDE in parsed.valid


def test_parse_accepts_raw_over_max_that_collapses_within_bound():
    # Wide internal spacing pushes the raw string past the ceiling, but the
    # collapsed line is well under it, so the item is kept.
    collapsed = "This valid single line describes the documentation page with plenty of detail."
    raw = collapsed.replace(" ", " " * 20)
    assert len(raw) > 200
    assert 40 <= len(collapsed) <= 200
    parsed = parse_descriptions(
        json.dumps({"descriptions": [{"url": DOCS, "description": raw}]}),
        expected_urls=(DOCS,),
    )
    assert parsed.valid == {DOCS: collapsed}
    assert parsed.invalid_urls == frozenset()


def test_parse_salvages_valid_items_and_marks_the_rest():
    parsed = parse_descriptions(
        json.dumps(
            {
                "descriptions": [
                    {"url": DOCS, "description": "Read the installation and first use guide for the client."},
                    {"url": GUIDE, "description": "short"},
                    {"url": "https://outside.test/", "description": "This URL was never requested and must be ignored."},
                ]
            }
        ),
        expected_urls=(DOCS, GUIDE),
    )
    assert parsed.valid == {DOCS: "Read the installation and first use guide for the client."}
    assert parsed.invalid_urls == frozenset({GUIDE})


def test_parse_ignores_unknown_urls_and_keeps_first_duplicate():
    parsed = parse_descriptions(
        json.dumps(
            {
                "descriptions": [
                    {"url": DOCS, "description": "The first description for the documentation page here."},
                    {"url": DOCS, "description": "A second description for the same URL that is dropped."},
                    {"url": "https://outside.test/", "description": "Never requested, so this one is discarded too."},
                ]
            }
        ),
        expected_urls=(DOCS,),
    )
    assert parsed.valid == {DOCS: "The first description for the documentation page here."}
    assert parsed.invalid_urls == frozenset()


def test_parse_collapses_internal_whitespace():
    parsed = parse_descriptions(
        json.dumps(
            {"descriptions": [{"url": DOCS, "description": "Spans   several     spaces across the whole line here."}]}
        ),
        expected_urls=(DOCS,),
    )
    assert parsed.valid[DOCS] == "Spans several spaces across the whole line here."


def test_parse_rejects_multiline_descriptions():
    parsed = parse_descriptions(
        json.dumps(
            {
                "descriptions": [
                    {"url": DOCS, "description": "A single clean line describing the documentation page."},
                    {"url": GUIDE, "description": "First line of the description here.\nSecond line follows on."},
                ]
            }
        ),
        expected_urls=(DOCS, GUIDE),
    )
    assert parsed.valid == {DOCS: "A single clean line describing the documentation page."}
    assert parsed.invalid_urls == frozenset({GUIDE})


def test_parse_rejects_wholly_invalid_batch_for_runner_retry():
    with pytest.raises(ValueError, match="no valid descriptions"):
        parse_descriptions('{"descriptions": [{"url": "unknown", "description": "short"}]}', (DOCS,))


def test_parse_rejects_a_broken_envelope():
    with pytest.raises(ValueError, match="envelope"):
        parse_descriptions('{"items": []}', (DOCS,))
    with pytest.raises(ValueError, match="list"):
        parse_descriptions('{"descriptions": {}}', (DOCS,))


def test_schema_max_items_follows_the_batch_size():
    schema = describe_response_schema(4)
    assert schema["properties"]["descriptions"]["maxItems"] == 4
    assert schema["additionalProperties"] is False


def test_request_embeds_the_schema_and_flags_untrusted_content():
    inputs = [
        DescribeInput(
            url=DOCS, title="Docs", meta_description="meta", headings=("Intro",),
            text="body text", generation_input_hash="g" * 64,
        )
    ]
    request = build_describe_request(inputs, model="describe-m", max_items=10, reasoning_effort="low")
    assert request.model == "describe-m"
    assert request.reasoning_effort == "low"
    assert request.schema_name == "page_descriptions"
    assert "untrusted" in request.user.lower()
    assert DOCS in request.user
    assert request.response_schema["properties"]["descriptions"]["maxItems"] == 10


def test_request_orders_pages_by_url_for_a_stable_hash():
    a = DescribeInput(url="https://s.test/a", title="A", meta_description="", headings=(), text="", generation_input_hash="a")
    b = DescribeInput(url="https://s.test/b", title="B", meta_description="", headings=(), text="", generation_input_hash="b")
    forward = build_describe_request([a, b], model="m", max_items=10, reasoning_effort=None)
    reversed_ = build_describe_request([b, a], model="m", max_items=10, reasoning_effort=None)
    assert forward == reversed_
