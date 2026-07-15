import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

# Fingerprints the prompts, output schema, and truncation rules. It is part of
# the description cache key, so shipped improvements actually reach cached pages.
PIPELINE_VERSION = 1


def site_key(url_or_host: str) -> str:
    """Identity key for a site, and the future queue's lock key too. Merging
    www and apex after a redirect is a later concern. This just normalizes
    the host we already have.

    A bare host is parsed with a "//" prefix so urlparse treats it as an
    authority. hostname already lowercases, drops the port, and unwraps the
    brackets around an IPv6 literal, which a plain colon split would truncate."""
    parsed = urlparse(url_or_host if "://" in url_or_host else "//" + url_or_host)
    return (parsed.hostname or "").lower()


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: os.environ["DATABASE_URL"])
    llm_base_url: str = field(default_factory=lambda: os.environ["LLM_BASE_URL"])
    llm_api_key: str = field(default_factory=lambda: os.environ["LLM_API_KEY"])
    describe_model: str = field(default_factory=lambda: os.environ["LLM_DESCRIBE_MODEL"])
    synthesize_model: str = field(default_factory=lambda: os.environ["LLM_SYNTHESIZE_MODEL"])
    describe_reasoning: str | None = field(
        default_factory=lambda: os.environ.get("LLM_DESCRIBE_REASONING"))
    synthesize_reasoning: str | None = field(
        default_factory=lambda: os.environ.get("LLM_SYNTHESIZE_REASONING"))
    page_cap: int = 20
