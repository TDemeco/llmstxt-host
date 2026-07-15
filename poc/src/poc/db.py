import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

metadata = sa.MetaData()

sites = sa.Table(
    "sites", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("host", sa.Text, unique=True, nullable=False),
    sa.Column("root_url", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
)

pages = sa.Table(
    "pages", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("site_id", sa.ForeignKey("sites.id"), nullable=False),
    sa.Column("url", sa.Text, nullable=False),
    sa.Column("title", sa.Text),
    sa.Column("meta_description", sa.Text),
    sa.Column("headings", sa.JSON),
    sa.Column("truncated_text", sa.Text),
    sa.Column("content_hash", sa.Text),
    sa.Column("generation_input_hash", sa.Text),
    sa.Column("description", sa.Text),
    sa.Column("description_source", sa.Text),
    sa.Column("section", sa.Text),
    sa.Column("last_seen_at", sa.DateTime(timezone=True)),
    sa.UniqueConstraint("site_id", "url"),
)

versions = sa.Table(
    "versions", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("site_id", sa.ForeignKey("sites.id"), nullable=False),
    sa.Column("number", sa.Integer, nullable=False),
    sa.Column("rendered_text", sa.Text, nullable=False),
    sa.Column("render_manifest", sa.JSON, nullable=False),
    sa.Column("change_summary", sa.Text),
    sa.Column("trigger", sa.Text, nullable=False),
    sa.Column("generator_version", sa.Integer, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    sa.UniqueConstraint("site_id", "number"),
)

description_cache = sa.Table(
    "description_cache", metadata,
    sa.Column("url", sa.Text, primary_key=True),
    sa.Column("generation_input_hash", sa.Text, primary_key=True),
    sa.Column("pipeline_version", sa.Integer, primary_key=True),
    sa.Column("model", sa.Text, primary_key=True),
    sa.Column("description", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
)

llm_calls = sa.Table(
    "llm_calls", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("run_id", sa.Text, nullable=False),
    sa.Column("host", sa.Text),
    sa.Column("tier", sa.Text, nullable=False),
    sa.Column("model", sa.Text, nullable=False),
    sa.Column("ok", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("input_tokens", sa.Integer),
    sa.Column("output_tokens", sa.Integer),
    sa.Column("latency_ms", sa.Integer),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
)


def engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url.replace("postgresql://", "postgresql+psycopg://"))


async def create_all(eng: AsyncEngine) -> None:
    async with eng.begin() as conn:
        await conn.run_sync(metadata.create_all)
