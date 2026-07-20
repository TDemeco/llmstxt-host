import importlib.util
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg.types.json import Jsonb
from support import TEST_DB_URL, reset_to_bare_schema

from llmstxt_core.manifest_diff import diff_manifests

PREVIOUS_REVISION = "a4ed1a393c7f"
NEW_REVISION = "6fcbc3ba4080"
API_ROOT = Path(__file__).parents[1]
MIGRATION_PATH = (
    API_ROOT / "migrations" / "versions" / f"{NEW_REVISION}_version_change_summary.py"
)

Entry = tuple[str, str, str | None, bool]
Section = tuple[str, Sequence[Entry]]


def _manifest(
    *sections: Section,
    site_name: str = "Example",
    summary: str = "Example pages.",
) -> dict[str, Any]:
    return {
        "site_name": site_name,
        "summary": summary,
        "sections": [
            {
                "name": section_name,
                "entries": [
                    {"url": url, "name": name, "note": note, "optional": optional}
                    for url, name, note, optional in entries
                ],
            }
            for section_name, entries in sections
        ],
    }


A: Entry = ("https://example.com/a", "A", None, False)
B: Entry = ("https://example.com/b", "B", None, False)
C_OLD: Entry = ("https://example.com/c", "Old C", "Old note", False)
C_NEW: Entry = ("https://example.com/c", "New C", "New note", False)
D: Entry = ("https://example.com/d", "D", None, False)
E: Entry = ("https://example.com/e", "E", None, False)
RECOVERY: Entry = ("https://example.com/recovered", "Recovered", None, False)

CATEGORY_OLD = _manifest(
    ("Rename old", [A]),
    ("Legacy", [B]),
    ("Docs", [C_OLD, D]),
    summary="Old summary",
    site_name="Old name",
)
CATEGORY_NEW = _manifest(
    ("Rename new", [A]),
    ("Docs", [C_NEW, E]),
    ("Optional", [D]),
    summary="New summary",
    site_name="New name",
)
CATEGORY_EXPECTED = {
    "schema": 1,
    "entries_added": {"count": 1, "urls": [E[0]]},
    "entries_removed": {"count": 1, "urls": [B[0]]},
    "entries_renamed": {"count": 1, "urls": [C_NEW[0]]},
    "notes_changed": {"count": 1, "urls": [C_NEW[0]]},
    "optional_flips": {"count": 1, "urls": [D[0]]},
    "entries_moved": {"count": 2, "urls": [C_NEW[0], D[0]]},
    "sections_added": ["Optional"],
    "sections_removed": ["Legacy"],
    "sections_renamed": [["Rename old", "Rename new"]],
    "summary_reworded": True,
    "site_name_changed": True,
}

CAP_ENTRIES = [
    (f"https://example.com/new-{index:02d}", f"New {index}", None, False)
    for index in reversed(range(21))
]
CAP_MANIFEST = _manifest(
    ("Rename new", [A]),
    ("Docs", [C_NEW, E, *CAP_ENTRIES]),
    ("Optional", [D]),
    summary="New summary",
    site_name="New name",
)
CAP_EXPECTED = {
    "schema": 1,
    "entries_added": {
        "count": 21,
        "urls": sorted(entry[0] for entry in CAP_ENTRIES)[:20],
    },
}
RECOVERY_MANIFEST = _manifest(
    ("Rename new", [A]),
    ("Docs", [C_NEW, E, *CAP_ENTRIES, RECOVERY]),
    ("Optional", [D]),
    summary="New summary",
    site_name="New name",
)
RECOVERY_EXPECTED = {
    "schema": 1,
    "entries_added": {"count": 1, "urls": [RECOVERY[0]]},
}
SECOND_SITE_MANIFEST = _manifest(("Guides", [B]), site_name="Second site")
MALFORMED_MANIFEST = {"sections": {}}
EXPECTED_SUMMARIES = {
    ("alpha.example", 5): None,
    ("alpha.example", 8): CATEGORY_EXPECTED,
    ("alpha.example", 13): CAP_EXPECTED,
    ("alpha.example", 21): {"schema": 1, "deployment_change": True},
    ("alpha.example", 34): {"schema": 1, "enhancement": "improved"},
    ("alpha.example", 55): {"schema": 1, "enhancement": "reverted"},
    ("alpha.example", 89): None,
    ("alpha.example", 144): None,
    ("alpha.example", 233): RECOVERY_EXPECTED,
    ("beta.example", 10): None,
}
EXPECTED_NULL_ROWS = {
    key for key, summary in EXPECTED_SUMMARIES.items() if summary is None
}


def _load_migration() -> ModuleType:
    module_name = f"test_migration_{NEW_REVISION}"
    spec = importlib.util.spec_from_file_location(module_name, MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def previous_revision(monkeypatch) -> Config:
    reset_to_bare_schema()
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    config = Config(str(API_ROOT / "alembic.ini"))
    command.upgrade(config, PREVIOUS_REVISION)
    return config


def _insert_site(conn: psycopg.Connection[Any], host: str) -> int:
    row = conn.execute(
        "insert into sites (host, root_url, next_check_at, created_at) "
        "values (%s, %s, now(), now()) returning id",
        (host, f"https://{host}/"),
    ).fetchone()
    assert row is not None
    return row[0]


def _insert_version(
    conn: psycopg.Connection[Any],
    site_id: int,
    number: int,
    manifest: dict[str, Any],
    *,
    generator_version: str = "gen-1",
    pipeline_version: str = "pipe-1",
    enhancement_state: str = "none",
) -> None:
    conn.execute(
        "insert into versions "
        "(site_id, number, rendered_text, render_manifest, trigger, generator_version, "
        "pipeline_version, enhancement_state, created_at) "
        "values (%s, %s, %s, %s, 'scheduled', %s, %s, %s, now())",
        (
            site_id,
            number,
            f"# version {number}",
            Jsonb(manifest),
            generator_version,
            pipeline_version,
            enhancement_state,
        ),
    )


def _seed_histories() -> None:
    with psycopg.connect(TEST_DB_URL) as conn:
        first_site = _insert_site(conn, "alpha.example")
        for number, manifest, generator, pipeline, enhancement in (
            (5, CATEGORY_OLD, "gen-1", "pipe-1", "none"),
            (8, CATEGORY_NEW, "gen-1", "pipe-1", "none"),
            (13, CAP_MANIFEST, "gen-1", "pipe-1", "none"),
            (21, CAP_MANIFEST, "gen-2", "pipe-2", "none"),
            (34, CAP_MANIFEST, "gen-2", "pipe-2", "full"),
            (55, CAP_MANIFEST, "gen-2", "pipe-2", "none"),
            (89, MALFORMED_MANIFEST, "gen-2", "pipe-2", "none"),
            (144, CAP_MANIFEST, "gen-2", "pipe-2", "none"),
            (233, RECOVERY_MANIFEST, "gen-2", "pipe-2", "none"),
        ):
            _insert_version(
                conn,
                first_site,
                number,
                manifest,
                generator_version=generator,
                pipeline_version=pipeline,
                enhancement_state=enhancement,
            )

        second_site = _insert_site(conn, "beta.example")
        _insert_version(conn, second_site, 10, SECOND_SITE_MANIFEST)
        conn.commit()


def _stored_results() -> tuple[
    dict[tuple[str, int], dict[str, Any] | None], set[tuple[str, int]]
]:
    with psycopg.connect(TEST_DB_URL) as conn:
        rows = conn.execute(
            "select sites.host, versions.number, versions.change_summary, "
            "versions.change_summary is null "
            "from versions join sites on sites.id = versions.site_id "
            "order by sites.host, versions.number, versions.id"
        ).fetchall()

    summaries = {(host, number): summary for host, number, summary, _ in rows}
    null_rows = {(host, number) for host, number, _, is_null in rows if is_null}
    return summaries, null_rows


def test_backfill_uses_adjacent_stored_rows_and_contains_pair_failures(previous_revision):
    _seed_histories()

    command.upgrade(previous_revision, NEW_REVISION)

    assert _stored_results() == (EXPECTED_SUMMARIES, EXPECTED_NULL_ROWS)


def test_downgrade_and_upgrade_rebuild_the_same_summaries(previous_revision):
    _seed_histories()
    command.upgrade(previous_revision, NEW_REVISION)
    assert _stored_results() == (EXPECTED_SUMMARIES, EXPECTED_NULL_ROWS)

    command.downgrade(previous_revision, PREVIOUS_REVISION)
    with psycopg.connect(TEST_DB_URL) as conn:
        column = conn.execute(
            "select column_name from information_schema.columns "
            "where table_name = 'versions' and column_name = 'change_summary'"
        ).fetchone()
    assert column is None

    command.upgrade(previous_revision, NEW_REVISION)
    assert _stored_results() == (EXPECTED_SUMMARIES, EXPECTED_NULL_ROWS)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (CATEGORY_OLD, CATEGORY_NEW),
        (CATEGORY_NEW, CAP_MANIFEST),
        (
            _manifest(("Docs", [(A[0], "\x1b", None, False)])),
            _manifest(("Docs", [(A[0], A[0], None, False)])),
        ),
        (
            _manifest(("Docs", [(A[0], A[1], "\x1b", False)])),
            _manifest(("Docs", [A])),
        ),
        (
            _manifest(("\x1bOptional", [A])),
            _manifest(("Optional", [A])),
        ),
        (CAP_MANIFEST, RECOVERY_MANIFEST),
        (_manifest(("Docs", [A])), SECOND_SITE_MANIFEST),
        ({}, {"sections": [{"name": "Docs"}]}),
    ],
)
def test_frozen_differ_matches_live_differ(old, new):
    migration = _load_migration()

    frozen = migration._frozen_diff_manifests(old, new)
    live = diff_manifests(old, new)
    assert frozen == live
    assert list(frozen) == list(live)


def test_frozen_and_live_differs_reject_wrong_list_types():
    migration = _load_migration()

    with pytest.raises(TypeError):
        diff_manifests(MALFORMED_MANIFEST, {})
    with pytest.raises(TypeError):
        migration._frozen_diff_manifests(MALFORMED_MANIFEST, {})
