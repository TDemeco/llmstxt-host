from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://llmstxt:llmstxt@localhost:5434/llmstxt"
    check_interval_s: int = Field(default=86400, gt=0)
    max_tracked_sites: int = Field(default=10000, gt=0)
    max_pending_jobs: int = Field(default=100, gt=0)
    rate_limit_per_hour: int = Field(default=30, gt=0)
    rate_limit_max_keys: int = Field(default=10000, gt=0)
    check_cooldown_s: int = Field(default=900, gt=0)
    probe_deadline_s: float = Field(default=10.0, gt=0)
    probe_concurrency: int = Field(default=10, gt=0)
    page_cap: int = Field(default=100, gt=0)
    progress_stale_after_s: int = Field(default=600, gt=0)

    # When set, both the submit probe and the crawl read their bytes from a
    # recorded corpus in this directory instead of the live network. Empty by
    # default, so dev and prod always fetch the real internet. A walkthrough
    # stack points it at a small fixture so the demo plays out the same way
    # every time.
    fetcher_replay_dir: str = ""

    # Model enhancement. Every secret and rate defaults to empty or zero, so a
    # stack with no configuration runs the deterministic pipeline and never
    # contacts a provider. The live deployment fills these in after the model
    # evaluation picks concrete identifiers and a spend ceiling.
    llm_provider_name: str = "openrouter"
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_api_key: str = ""
    llm_describe_model: str = ""
    llm_describe_reasoning_effort: str | None = None
    llm_describe_response_mode: Literal["structured", "prompt_json"] = "structured"
    llm_synthesize_model: str = ""
    llm_synthesize_reasoning_effort: str | None = None
    llm_synthesize_response_mode: Literal["structured", "prompt_json"] = "structured"
    llm_describe_text_chars: int = Field(default=6000, gt=0)
    llm_describe_batch_size: int = Field(default=10, gt=0, le=10)
    llm_describe_output_tokens: int = Field(default=1200, gt=0)
    # Synthesis output has to echo every placed URL back into ordered sections
    # and carry the model's own reasoning, so its size grows with the number of
    # eligible pages. A large docs site needs roughly ten thousand output
    # tokens, and 4096 truncated those runs into the deterministic fallback. The
    # token reserve for each job scales its synthesis slice with this value on
    # its own, and a small site leaves the extra room unused.
    llm_synthesize_output_tokens: int = Field(default=16000, gt=0)
    llm_generation_token_budget: int = Field(default=120000, gt=0)
    llm_daily_budget_micros: int = Field(default=0, ge=0)
    llm_describe_input_micros_per_million: int = Field(default=0, ge=0)
    llm_describe_output_micros_per_million: int = Field(default=0, ge=0)
    llm_synthesize_input_micros_per_million: int = Field(default=0, ge=0)
    llm_synthesize_output_micros_per_million: int = Field(default=0, ge=0)
    # How long a site may serve its last enhanced file while the model keeps
    # failing. Once this many hours pass since the outage began, the closeout
    # stops waiting and publishes the deterministic fallback.
    llm_update_pending_max_hours: int = Field(default=72, gt=0)

    @property
    def sqlalchemy_database_url(self) -> str:
        # SQLAlchemy picks its driver from the URL scheme. The plain form
        # stays in the environment because psycopg and procrastinate want it.
        return self.database_url.replace("postgresql://", "postgresql+psycopg://", 1)

    @property
    def llm_configured(self) -> bool:
        # Provider traffic needs a key, both model identifiers, and a positive
        # rate for every tier and direction. Without a rate there is no safe
        # spend estimate when the provider reports no cost, so a missing rate
        # disables model calls rather than risking unbounded spend.
        return bool(
            self.llm_api_key
            and self.llm_describe_model
            and self.llm_synthesize_model
            and self.llm_describe_input_micros_per_million > 0
            and self.llm_describe_output_micros_per_million > 0
            and self.llm_synthesize_input_micros_per_million > 0
            and self.llm_synthesize_output_micros_per_million > 0
        )
