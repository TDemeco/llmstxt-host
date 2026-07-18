import pytest

from api.config import Settings

FULL = dict(
    llm_api_key="k",
    llm_describe_model="describe-m",
    llm_synthesize_model="synth-m",
    llm_describe_input_micros_per_million=1,
    llm_describe_output_micros_per_million=1,
    llm_synthesize_input_micros_per_million=1,
    llm_synthesize_output_micros_per_million=1,
)


def test_llm_configured_true_when_everything_present():
    assert Settings(**FULL).llm_configured is True


@pytest.mark.parametrize(
    "override",
    [
        {"llm_api_key": ""},
        {"llm_describe_model": ""},
        {"llm_synthesize_model": ""},
        {"llm_describe_input_micros_per_million": 0},
        {"llm_describe_output_micros_per_million": 0},
        {"llm_synthesize_input_micros_per_million": 0},
        {"llm_synthesize_output_micros_per_million": 0},
    ],
)
def test_llm_configured_false_when_any_piece_missing(override):
    assert Settings(**{**FULL, **override}).llm_configured is False
