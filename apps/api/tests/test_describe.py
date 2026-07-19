import json

import pytest
from pydantic import ValidationError

from llmstxt_core.classify import classify
from llmstxt_core.describe import (
    DescribeInput,
    DescribeItem,
    _ends_sentence,
    build_describe_request,
    describe_response_schema,
    parse_descriptions,
    select_describe_inputs,
    sentence_note,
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


# --- sentence_note ---


def test_sentence_note_keeps_whole_sentences_under_cap():
    text = "First sentence here. Second one is longer and pushes over the limit."
    assert sentence_note(text, 40) == "First sentence here."


def test_sentence_note_handles_question_and_bang():
    assert sentence_note("Ready? Then go now and do more.", 12) == "Ready?"
    assert sentence_note("Go! Then keep going past the cap.", 8) == "Go!"


def test_sentence_note_omits_when_no_sentence_fits():
    # A single sentence longer than the cap yields no note rather than a bad cut.
    assert sentence_note("One very long sentence with no early terminator at all here.", 20) == ""


def test_sentence_note_returns_short_text_unchanged():
    assert sentence_note("Short and whole.", 200) == "Short and whole."


def test_sentence_note_keeps_short_unterminated_verbatim():
    # A good short description with no trailing period ships as is, not dropped.
    assert sentence_note("The React framework for the web", 200) == "The React framework for the web"


def test_sentence_note_keeps_a_boundary_length_description_verbatim():
    # A model description is capped at 200 characters upstream, so one at 199 with
    # no terminator must ship whole rather than be dropped for lacking a sentence
    # end. The short branch returns it before the sentence scan runs.
    desc = "d" * 199
    assert sentence_note(desc, 200) == desc


def test_sentence_note_collapses_whitespace_before_measuring():
    # Wide internal spacing does not push a short description over the cap: it is
    # collapsed first, then measured, so the note ships whole.
    assert sentence_note("Short     and     whole", 20) == "Short and whole"


def test_sentence_note_extracts_the_full_sentence_past_an_abbreviation():
    # The period in "Inc." is followed by a lowercase word, so the scan reads it
    # as inside the sentence and keeps going to the real end, returning the whole
    # first sentence rather than the fragment "Acme Inc." cut at the abbreviation.
    text = (
        "Acme Inc. builds durable widgets for busy teams. "
        "It has shipped reliable hardware to thousands of customers across dozens of "
        "countries every year for more than two decades without missing a delivery deadline."
    )
    assert sentence_note(text, 200) == "Acme Inc. builds durable widgets for busy teams."


def test_sentence_note_cuts_at_an_uppercase_next_sentence():
    # A period followed by a capital letter is a genuine boundary, so the note is
    # trimmed back to that whole first sentence.
    text = "First sentence here. " + "Y" * 250 + "."
    assert sentence_note(text, 200) == "First sentence here."


def test_sentence_note_reads_past_a_dotted_abbreviation_before_a_capital():
    # "U.S." carries an inner period, so the period before "Government" is a
    # dotted form and not a boundary even though a capital follows. The scan
    # keeps going to the real end rather than stopping at "The U.S.".
    text = (
        "The U.S. Government runs many programs across the country. "
        "Those programs reach into nearly every part of daily life for hundreds of "
        "millions of residents and cost enormous sums to run each year without pause."
    )
    assert sentence_note(text, 200) == "The U.S. Government runs many programs across the country."


def test_sentence_note_reads_past_a_title_abbreviation_before_a_capital():
    # "Dr." is a known title abbreviation, so the period before "Smith" is not a
    # boundary even with a capital after it. The whole first sentence survives
    # rather than the fragment "Dr.".
    text = (
        "Dr. Smith leads the research team at the lab. "
        "The team studies difficult problems in physics and chemistry and publishes "
        "many detailed papers every single year for a wide global audience of curious readers."
    )
    assert sentence_note(text, 200) == "Dr. Smith leads the research team at the lab."


def test_sentence_note_cuts_at_a_real_boundary_between_words():
    # A plain word before the period and a capital after it is a real sentence
    # end, so a long follow on sentence is trimmed away.
    text = (
        "First sentence here. "
        "The second one runs on much longer and keeps going well past the two hundred "
        "character cap so that only the whole first clause is what survives the trim "
        "back to the boundary here on this very day."
    )
    assert sentence_note(text, 200) == "First sentence here."


def test_sentence_note_keeps_a_sentence_before_a_quoted_next_sentence():
    # The next sentence opens with a quote, not a capital letter. That period is
    # still a real boundary, so the whole first sentence survives rather than the
    # note collapsing to empty.
    overflow = (
        "and there is a great deal more explanatory text that keeps going well past "
        "two hundred characters so the whole collapsed input clearly overflows. "
    )
    text = 'Our product leads the whole market today. "Best in class," say reviewers ' + overflow
    assert sentence_note(text, 200) == "Our product leads the whole market today."


def test_sentence_note_keeps_a_sentence_ending_in_a_number():
    # "Python 3." ends in a digit. The token read must include the number so the
    # period reads as a real sentence end, keeping the whole first sentence.
    overflow = (
        "and there is a great deal more explanatory text that keeps going well past "
        "two hundred characters so the whole collapsed input clearly overflows. "
    )
    text = "This tool supports Python 3. It runs on every major platform " + overflow
    assert sentence_note(text, 200) == "This tool supports Python 3."


def test_sentence_note_keeps_a_sentence_ending_in_the_word_no():
    # "no" is a real word, not an abbreviation, so a period after it ends the
    # sentence. The whole first sentence survives.
    overflow = (
        "and there is a great deal more explanatory text that keeps going well past "
        "two hundred characters so the whole collapsed input clearly overflows. "
    )
    text = "When asked if it is hard the answer is simply no. We then explain " + overflow
    assert sentence_note(text, 200) == "When asked if it is hard the answer is simply no."


def test_ends_sentence_distinguishes_boundaries_from_abbreviations():
    # A question mark or a plain word before a period ends a sentence. An
    # abbreviation, an initial, or a dotted form does not.
    assert _ends_sentence("Go now? Then start.", 6) is True
    assert _ends_sentence("End of the line. Next", 15) is True
    assert _ends_sentence("Meet Dr. Smith", 7) is False
    assert _ends_sentence("From J. Doe", 6) is False
    assert _ends_sentence("The U.S. Census", 7) is False


# --- oversized description routing ---

LONG = "https://s.test/long"


def _routing_crawl(meta):
    return result_of(page(ROOT), page(LONG, description=meta), *good_filler(9))


def test_oversized_description_routes_to_model():
    # A survivor whose meta description runs past the ship limit needs the model,
    # even though it clears the deterministic quality gate.
    crawl = _routing_crawl("A" * 250)
    classified = classify(crawl)
    assert classified.decisions[LONG].disposition in ("keep", "optional")
    # The gate must accept this description, so routing here is about length, not quality.
    assert classified.decisions[LONG].description_ok is True
    inputs = select_describe_inputs(crawl, classified, text_chars=1500)
    assert any(item.url == LONG for item in inputs)


def test_good_short_description_skips_model():
    crawl = _routing_crawl("A clean short summary sentence that is well under the cap.")
    classified = classify(crawl)
    assert classified.decisions[LONG].disposition in ("keep", "optional")
    inputs = select_describe_inputs(crawl, classified, text_chars=1500)
    assert not any(item.url == LONG for item in inputs)
