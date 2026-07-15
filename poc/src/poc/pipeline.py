"""Generate and check flows.

Change detection is deterministic and runs before any LLM call. When the
crawled inventory and generation hashes match stored state, the check spends
zero tokens, publishes nothing, and only refreshes bookkeeping. Versions can
only arise from real input changes, never from model nondeterminism. Promotion
is a single transaction. Only the description cache is written mid-flight, so
retries reuse results we already paid for.
"""
import datetime as dt
import json
import time
import uuid
from dataclasses import asdict, dataclass, field

import sqlalchemy as sa

from llmstxt_core.assemble import render, sanitize_inline
from llmstxt_core.extract import PageExtract
from llmstxt_core.linter import validate_generated_output
from llmstxt_core.llm import LLMClient, LLMError
from llmstxt_core.models import ManifestEntry, RenderManifest, Section

from . import db
from .config import PIPELINE_VERSION, Settings, site_key
from .crawl import discover_and_fetch
from .prompts import (
    DESCRIBE_SCHEMA,
    DESCRIBE_SYSTEM,
    SYNTH_SCHEMA,
    SYNTH_SYSTEM,
    describe_user,
    synth_user,
)

GENERATOR_VERSION = 1
BATCH = 10


class PipelineFailure(RuntimeError):
    """A run that stopped before publishing. Carries the partial report when one
    exists so the caller can surface counters instead of a bare traceback."""

    def __init__(self, reason: str, report: "RunReport | None" = None):
        super().__init__(reason)
        self.reason = reason
        self.report = report


@dataclass
class RunReport:
    run_id: str
    trigger: str
    host: str = ""
    discovery: str = ""
    discovered: int = 0
    fetched: int = 0
    kept_pages: int = 0
    new_pages: int = 0
    removed_pages: int = 0
    gen_changed: int = 0
    content_only_changed: int = 0
    describe_cache_hits: int = 0
    describe_batches: int = 0
    describe_batches_failed: int = 0
    synthesize_ran: bool = False
    synthesize_degraded: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    wall_ms: int = 0
    unchanged: bool = False
    version: int | None = None
    thin_pages: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)


async def _log_call(eng, report: RunReport, tier: str, model: str, ok: bool, usage) -> None:
    async with eng.begin() as conn:
        await conn.execute(db.llm_calls.insert().values(
            run_id=report.run_id, host=report.host, tier=tier, model=model, ok=ok,
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            latency_ms=usage.latency_ms if usage else 0,
        ))
    if usage:
        report.input_tokens += usage.input_tokens
        report.output_tokens += usage.output_tokens


async def _describe(settings: Settings, eng, pages: list[PageExtract],
                    report: RunReport) -> dict[str, tuple[str, str]]:
    """Returns url mapped to (description, source). Cache first, LLM for the rest."""
    out: dict[str, tuple[str, str]] = {}
    need: list[PageExtract] = []
    async with eng.connect() as conn:
        for p in pages:
            if p.meta_description and len(p.meta_description) > 40:
                out[p.url] = (p.meta_description, "extracted")
                continue
            row = (await conn.execute(
                sa.select(db.description_cache.c.description).where(
                    db.description_cache.c.url == p.url,
                    db.description_cache.c.generation_input_hash == p.generation_input_hash,
                    db.description_cache.c.pipeline_version == PIPELINE_VERSION,
                    db.description_cache.c.model == settings.describe_model,
                )
            )).first()
            if row:
                out[p.url] = (row[0], "llm")
                report.describe_cache_hits += 1
            else:
                need.append(p)
    if not need:
        return out
    client = LLMClient(settings.llm_base_url, settings.llm_api_key)
    try:
        for i in range(0, len(need), BATCH):
            batch = need[i : i + BATCH]
            report.describe_batches += 1
            try:
                data, usage = await client.complete_json(
                    settings.describe_model, DESCRIBE_SYSTEM, describe_user(batch), DESCRIBE_SCHEMA,
                    reasoning_effort=settings.describe_reasoning,
                )
            except LLMError as exc:
                report.describe_batches_failed += 1
                report.errors.append(f"describe batch failed: {exc}")
                await _log_call(eng, report, "describe", settings.describe_model, False, None)
                for p in batch:
                    out[p.url] = (p.title or p.url, "extracted")
                continue
            await _log_call(eng, report, "describe", settings.describe_model, True, usage)
            # A blank description is no description: it must not be attributed to
            # the model or cached, or a retry would serve the title fallback as
            # if the model had written it.
            by_url = {
                d["url"]: d["description"]
                for d in data["descriptions"] if d["description"].strip()
            }
            async with eng.begin() as conn:
                for p in batch:
                    written = by_url.get(p.url)
                    out[p.url] = (written or p.title or p.url, "llm" if written else "extracted")
                    if written:
                        await conn.execute(db.description_cache.insert().values(
                            url=p.url, generation_input_hash=p.generation_input_hash,
                            pipeline_version=PIPELINE_VERSION,
                            model=settings.describe_model, description=written,
                        ))
    finally:
        await client.aclose()
    return out


async def _synthesize(settings: Settings, eng, host: str, pages: list[PageExtract],
                      descriptions: dict[str, tuple[str, str]],
                      report: RunReport) -> RenderManifest:
    report.synthesize_ran = True
    client = LLMClient(settings.llm_base_url, settings.llm_api_key)
    inventory = {p.url for p in pages}
    titles = {p.url: (p.title or p.url) for p in pages}
    try:
        data, usage = await client.complete_json(
            settings.synthesize_model, SYNTH_SYSTEM,
            synth_user(host, pages, descriptions), SYNTH_SCHEMA,
            reasoning_effort=settings.synthesize_reasoning,
        )
        await _log_call(eng, report, "synthesize", settings.synthesize_model, True, usage)
        sections: list[Section] = []
        by_name: dict[str, Section] = {}
        placed: set[str] = set()
        for s in data["sections"]:
            name = sanitize_inline(s["name"])
            if not name:
                # A blank section name cannot render; its pages fall through to
                # the leftovers and land in Optional below.
                continue
            entries = []
            for url in s["urls"]:
                # Only a string can be a crawl URL. A nested object or list would
                # blow up the membership test, so drop it before we get there.
                if isinstance(url, str) and url in inventory and url not in placed:
                    placed.add(url)
                    entries.append(ManifestEntry(
                        url=url, name=titles[url], note=descriptions[url][0],
                    ))
            if not entries:
                continue
            # Fold sections the model repeated under one name, keeping the first
            # occurrence's slot. The key is the rendered name, so two spellings
            # that collapse to the same heading still merge.
            if name in by_name:
                by_name[name].entries.extend(entries)
            else:
                section = Section(name, entries)
                by_name[name] = section
                sections.append(section)
        # Deterministic normalization. The model may scatter or misplace Optional
        # sections, so we repair rather than fail the strict gate: exactly one
        # Optional section, always last, leftovers in crawl order.
        optional_entries = [e for s in sections if s.name == "Optional" for e in s.entries]
        sections = [s for s in sections if s.name != "Optional"]
        optional_entries += [
            ManifestEntry(p.url, titles[p.url], descriptions[p.url][0])
            for p in pages if p.url not in placed
        ]
        if optional_entries:
            for e in optional_entries:
                e.optional = True
            sections.append(Section("Optional", optional_entries))
        # A blank site name or summary would fail the strict gate after we have
        # already paid for the tokens, so substitute deterministic stand-ins.
        site_name = data["site_name"].strip() or host
        summary = data["summary"].strip() or f"Pages from {host}."
        return RenderManifest(site_name, summary, sections)
    except LLMError as exc:
        report.synthesize_degraded = True
        report.errors.append(f"synthesize failed: {exc}")
        await _log_call(eng, report, "synthesize", settings.synthesize_model, False, None)
        entries = [ManifestEntry(p.url, titles[p.url], descriptions[p.url][0]) for p in pages]
        return RenderManifest(host, f"Pages from {host}.", [Section("Pages", entries)])
    finally:
        await client.aclose()


async def _run(settings: Settings, root_url: str, trigger: str,
               force: bool = False) -> RunReport:
    """force is a diagnostic switch. It bypasses the unchanged short-circuit so
    cache-hit and degradation experiments can reach the LLM stages. Production
    checks stay hash-gated."""
    report = RunReport(run_id=uuid.uuid4().hex[:12], trigger=trigger)
    started = time.monotonic()
    eng = db.engine(settings.database_url)
    crawl = await discover_and_fetch(root_url, settings.page_cap)
    report.discovery = crawl.discovery
    report.discovered = crawl.discovered
    report.fetched = crawl.fetched
    report.errors += crawl.errors
    if crawl.robots_denied:
        raise PipelineFailure("robots_disallowed", report)
    if not crawl.pages:
        # A dead root is a different failure from a live site with no HTML.
        raise PipelineFailure("unreachable" if crawl.root_error else "no_html", report)
    report.host = site_key(crawl.pages[0].url)
    report.kept_pages = len(crawl.pages)
    report.thin_pages = [p.url for p in crawl.pages if p.extraction_density < 0.05]

    async with eng.connect() as conn:
        site_row = (await conn.execute(
            sa.select(db.sites.c.id).where(db.sites.c.host == report.host)
        )).first()
        stored: dict = {}
        current = None
        if site_row:
            stored = {r.url: r for r in (await conn.execute(
                sa.select(db.pages.c.url, db.pages.c.generation_input_hash,
                          db.pages.c.content_hash)
                .where(db.pages.c.site_id == site_row.id)
            )).fetchall()}
            current = (await conn.execute(
                sa.select(db.versions.c.number, db.versions.c.rendered_text)
                .where(db.versions.c.site_id == site_row.id)
                .order_by(db.versions.c.number.desc()).limit(1)
            )).first()

    crawled = {p.url for p in crawl.pages}
    report.new_pages = len(crawled - stored.keys())
    report.removed_pages = len(stored.keys() - crawled)
    report.gen_changed = sum(
        1 for p in crawl.pages
        if p.url in stored and stored[p.url].generation_input_hash != p.generation_input_hash
    )
    report.content_only_changed = sum(
        1 for p in crawl.pages
        if p.url in stored
        and stored[p.url].generation_input_hash == p.generation_input_hash
        and stored[p.url].content_hash != p.content_hash
    )

    now = dt.datetime.now(dt.timezone.utc)
    if (not force and current is not None and not report.new_pages
            and not report.removed_pages and not report.gen_changed):
        # Deterministic unchanged path: zero LLM spend, no version, bookkeeping only.
        async with eng.begin() as conn:
            for p in crawl.pages:
                await conn.execute(sa.update(db.pages).where(
                    db.pages.c.site_id == site_row.id, db.pages.c.url == p.url,
                ).values(last_seen_at=now, content_hash=p.content_hash))
        report.unchanged = True
        report.version = current.number
        report.wall_ms = int((time.monotonic() - started) * 1000)
        return report

    descriptions = await _describe(settings, eng, crawl.pages, report)
    manifest = await _synthesize(settings, eng, report.host, crawl.pages, descriptions, report)
    text = render(manifest)
    lint = validate_generated_output(text)
    if lint.errors or lint.warnings:
        # We never emit the tolerated idioms ourselves, so a warning here is as
        # much a render defect as an error.
        raise PipelineFailure(f"render_invalid: {lint.errors + lint.warnings}", report)

    manifest_json = {
        "site_name": manifest.site_name, "summary": manifest.summary,
        "sections": [
            {"name": s.name, "entries": [
                {"url": e.url, "name": e.name, "note": e.note, "optional": e.optional}
                for e in s.entries]}
            for s in manifest.sections],
    }
    async with eng.begin() as conn:  # atomic promotion, even when the text is unchanged
        if site_row:
            site_id = site_row.id
        else:
            site_id = (await conn.execute(
                db.sites.insert().values(host=report.host, root_url=root_url)
                .returning(db.sites.c.id)
            )).scalar()
        await conn.execute(sa.delete(db.pages).where(db.pages.c.site_id == site_id))
        for p in crawl.pages:
            desc, source = descriptions[p.url]
            await conn.execute(db.pages.insert().values(
                site_id=site_id, url=p.url, title=p.title,
                meta_description=p.meta_description, headings=p.headings,
                truncated_text=p.truncated_text, content_hash=p.content_hash,
                generation_input_hash=p.generation_input_hash,
                description=desc, description_source=source, last_seen_at=now,
            ))
        if current is not None and current.rendered_text == text:
            report.unchanged = True
            report.version = current.number
        else:
            number = (current.number + 1) if current else 1
            drift = report.new_pages or report.removed_pages or report.gen_changed
            if number == 1:
                change_summary = "initial"
            elif force and not drift:
                # A forced rerun with no input drift really did republish the
                # same inputs. Say so rather than claiming three zeroes.
                change_summary = "forced regeneration"
            else:
                change_summary = (
                    f"{report.new_pages} new, {report.removed_pages} removed, "
                    f"{report.gen_changed} changed"
                )
            await conn.execute(db.versions.insert().values(
                site_id=site_id, number=number, rendered_text=text,
                render_manifest=manifest_json, trigger=trigger,
                generator_version=GENERATOR_VERSION,
                change_summary=change_summary,
            ))
            report.version = number
    report.wall_ms = int((time.monotonic() - started) * 1000)
    return report


async def generate(settings: Settings, url: str, force: bool = False) -> RunReport:
    return await _run(settings, url, "initial", force=force)


async def check(settings: Settings, host: str, force: bool = False) -> RunReport:
    eng = db.engine(settings.database_url)
    async with eng.connect() as conn:
        root = (await conn.execute(
            sa.select(db.sites.c.root_url).where(db.sites.c.host == host)
        )).scalar()
    if root is None:
        raise PipelineFailure(f"unknown_site {host}")
    return await _run(settings, root, "check", force=force)
