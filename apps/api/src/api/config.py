from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://llmstxt:llmstxt@localhost:5434/llmstxt"

    @property
    def sqlalchemy_database_url(self) -> str:
        # SQLAlchemy picks its driver from the URL scheme. The plain form
        # stays in the environment because psycopg and procrastinate want it.
        return self.database_url.replace("postgresql://", "postgresql+psycopg://", 1)
