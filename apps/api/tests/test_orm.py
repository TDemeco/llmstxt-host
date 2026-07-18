import psycopg
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from support import PSYCOPG_TEST_DB_URL, TEST_DB_URL, reset_to_bare_schema

from api.migrate import main
from api.orm import Check, Page, Site, Version, utcnow

TABLES = ("sites", "pages", "versions", "checks")


@pytest.fixture
def engine(monkeypatch):
    # The ORM suite drives sync sessions, so it builds its own sync engine over
    # the same bare schema the async suites use.
    reset_to_bare_schema()
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    main()
    eng = create_engine(PSYCOPG_TEST_DB_URL)
    yield eng
    eng.dispose()


def make_page(site_id, url="https://example.com/a"):
    return Page(
        site_id=site_id,
        url=url,
        title="A",
        meta_description="",
        heading_outline=["h1"],
        truncated_text="body",
        content_hash="c",
        generation_input_hash="g",
        description="desc",
        bucket="core",
        disposition="keep",
    )


def make_version(site_id, number=1):
    return Version(
        site_id=site_id,
        number=number,
        rendered_text="# llms",
        render_manifest={"pages": 1},
        trigger="manual",
        generator_version="1",
    )


def make_check(site_id, version_id=None):
    return Check(
        site_id=site_id,
        started_at=utcnow(),
        trigger="manual",
        outcome="published",
        version_id=version_id,
    )


def test_migration_creates_all_four_tables(engine):
    with psycopg.connect(TEST_DB_URL) as conn:
        for table in TABLES:
            row = conn.execute(f"select to_regclass('public.{table}')").fetchone()
            assert row[0] is not None, f"{table} missing after migrate"


def test_version_number_unique_per_site(engine):
    with Session(engine) as session:
        site = Site(host="a.example", root_url="https://a.example/")
        session.add(site)
        session.flush()
        session.add(make_version(site.id, number=1))
        session.commit()
        session.add(make_version(site.id, number=1))
        with pytest.raises(IntegrityError):
            session.commit()


def test_page_url_unique_per_site(engine):
    with Session(engine) as session:
        site = Site(host="b.example", root_url="https://b.example/")
        session.add(site)
        session.flush()
        session.add(make_page(site.id, url="https://b.example/x"))
        session.commit()
        session.add(make_page(site.id, url="https://b.example/x"))
        with pytest.raises(IntegrityError):
            session.commit()


def test_deleting_site_cascades_to_children(engine):
    with Session(engine) as session:
        site = Site(host="c.example", root_url="https://c.example/")
        session.add(site)
        session.flush()
        version = make_version(site.id)
        session.add_all([make_page(site.id), version])
        session.flush()
        session.add(make_check(site.id, version_id=version.id))
        session.commit()
        site_id = site.id

    with Session(engine) as session:
        session.delete(session.get(Site, site_id))
        session.commit()

    with Session(engine) as session:
        for model in (Page, Version, Check):
            count = session.scalar(
                select(func.count()).select_from(model).where(model.site_id == site_id)
            )
            assert count == 0, f"{model.__name__} rows survived the site delete"


def test_zero_interval_is_rejected(engine):
    with Session(engine) as session:
        session.add(
            Site(host="d.example", root_url="https://d.example/", check_interval_s=0)
        )
        with pytest.raises(IntegrityError):
            session.commit()
