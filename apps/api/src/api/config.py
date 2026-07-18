from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://llmstxt:llmstxt@localhost:5434/llmstxt"
    check_interval_s: int = Field(default=86400, gt=0)
    max_tracked_sites: int = Field(default=10000, gt=0)
    max_pending_jobs: int = Field(default=100, gt=0)
    probe_deadline_s: float = Field(default=10.0, gt=0)
    probe_concurrency: int = Field(default=10, gt=0)
    page_cap: int = Field(default=100, gt=0)

    @property
    def sqlalchemy_database_url(self) -> str:
        # SQLAlchemy picks its driver from the URL scheme. The plain form
        # stays in the environment because psycopg and procrastinate want it.
        return self.database_url.replace("postgresql://", "postgresql+psycopg://", 1)
