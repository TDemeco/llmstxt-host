from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

from llmstxt_core.assemble import _encode_url, sanitize_inline

URL_SAMPLE_LIMIT = 20


@dataclass(frozen=True)
class _Occurrence:
    label: str
    note: str
    optional: bool
    section: str
    section_index: int
    entry_index: int


@dataclass(frozen=True)
class _Section:
    name: str
    urls: frozenset[str]


@dataclass(frozen=True)
class _Manifest:
    site_name: str
    summary: str
    sections: tuple[_Section, ...]
    occurrences: dict[str, list[_Occurrence]]


def _normalize(data: dict[str, Any]) -> _Manifest:
    occurrences: dict[str, list[_Occurrence]] = defaultdict(list)
    sections: list[_Section] = []
    raw_sections = data.get("sections", [])
    if not isinstance(raw_sections, list):
        raise TypeError("sections must be a list")

    for raw_section in raw_sections:
        entries = raw_section.get("entries", [])
        if not isinstance(entries, list):
            raise TypeError("entries must be a list")
        if not entries:
            continue

        section_name = sanitize_inline(raw_section.get("name", ""))
        section_index = len(sections)
        section_urls: set[str] = set()
        optional = section_name == "Optional"

        for entry_index, entry in enumerate(entries):
            raw_url = entry.get("url", "")
            url = _encode_url(raw_url)
            section_urls.add(url)
            label = sanitize_inline(entry.get("name", "")) or sanitize_inline(raw_url)
            occurrences[url].append(
                _Occurrence(
                    label=label,
                    note=sanitize_inline(entry.get("note") or ""),
                    optional=optional,
                    section=section_name,
                    section_index=section_index,
                    entry_index=entry_index,
                )
            )

        sections.append(_Section(name=section_name, urls=frozenset(section_urls)))

    return _Manifest(
        site_name=sanitize_inline(data.get("site_name", "")),
        summary=sanitize_inline(data.get("summary", "")),
        sections=tuple(sections),
        occurrences=dict(occurrences),
    )


def _compare_sections(
    old: tuple[_Section, ...], new: tuple[_Section, ...]
) -> tuple[list[str], list[str], list[list[str]], set[tuple[int, int]]]:
    new_by_name: dict[str, deque[int]] = defaultdict(deque)
    for index, section in enumerate(new):
        new_by_name[section.name].append(index)

    matched_old: set[int] = set()
    matched_new: set[int] = set()
    for old_index, section in enumerate(old):
        candidates = new_by_name[section.name]
        if candidates:
            matched_old.add(old_index)
            matched_new.add(candidates.popleft())

    old_by_urls: dict[frozenset[str], list[int]] = defaultdict(list)
    new_by_urls: dict[frozenset[str], list[int]] = defaultdict(list)
    for old_index, section in enumerate(old):
        if old_index not in matched_old:
            old_by_urls[section.urls].append(old_index)
    for new_index, section in enumerate(new):
        if new_index not in matched_new:
            new_by_urls[section.urls].append(new_index)

    renamed_indexes: set[tuple[int, int]] = set()
    renames: list[list[str]] = []
    for urls, old_indexes in old_by_urls.items():
        new_indexes = new_by_urls[urls]
        old_indexes.sort(key=lambda index: (old[index].name, index))
        new_indexes.sort(key=lambda index: (new[index].name, index))
        for old_index, new_index in zip(old_indexes, new_indexes, strict=False):
            matched_old.add(old_index)
            matched_new.add(new_index)
            renamed_indexes.add((old_index, new_index))
            renames.append([old[old_index].name, new[new_index].name])

    added = sorted(section.name for index, section in enumerate(new) if index not in matched_new)
    removed = sorted(section.name for index, section in enumerate(old) if index not in matched_old)
    return added, removed, sorted(renames), renamed_indexes


def _counted(urls: list[str]) -> dict[str, Any]:
    return {"count": len(urls), "urls": sorted(urls)[:URL_SAMPLE_LIMIT]}


def diff_manifests(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    old_manifest = _normalize(old)
    new_manifest = _normalize(new)
    sections_added, sections_removed, sections_renamed, renamed_indexes = _compare_sections(
        old_manifest.sections, new_manifest.sections
    )

    entries_added: list[str] = []
    entries_removed: list[str] = []
    entries_renamed: list[str] = []
    notes_changed: list[str] = []
    entries_moved: list[str] = []
    optional_flips: list[str] = []

    all_urls = old_manifest.occurrences.keys() | new_manifest.occurrences.keys()
    for url in all_urls:
        old_occurrences = old_manifest.occurrences.get(url, [])
        new_occurrences = new_manifest.occurrences.get(url, [])
        paired_count = min(len(old_occurrences), len(new_occurrences))

        entries_removed.extend([url] * (len(old_occurrences) - paired_count))
        entries_added.extend([url] * (len(new_occurrences) - paired_count))

        for old_occurrence, new_occurrence in zip(
            old_occurrences, new_occurrences, strict=False
        ):
            if old_occurrence.label != new_occurrence.label:
                entries_renamed.append(url)
            if old_occurrence.note != new_occurrence.note:
                notes_changed.append(url)

            moved = (
                old_occurrence.section != new_occurrence.section
                or old_occurrence.section_index != new_occurrence.section_index
                or old_occurrence.entry_index != new_occurrence.entry_index
            )
            renamed_section = (
                old_occurrence.section_index,
                new_occurrence.section_index,
            ) in renamed_indexes
            if moved and not renamed_section:
                entries_moved.append(url)

            if old_occurrence.optional != new_occurrence.optional:
                optional_flips.append(url)

    result: dict[str, Any] = {"schema": 1}
    for key, urls in (
        ("entries_added", entries_added),
        ("entries_removed", entries_removed),
        ("entries_renamed", entries_renamed),
        ("notes_changed", notes_changed),
        ("optional_flips", optional_flips),
        ("entries_moved", entries_moved),
    ):
        if urls:
            result[key] = _counted(urls)

    if sections_added:
        result["sections_added"] = sections_added
    if sections_removed:
        result["sections_removed"] = sections_removed
    if sections_renamed:
        result["sections_renamed"] = sections_renamed
    if old_manifest.summary != new_manifest.summary:
        result["summary_reworded"] = True
    if old_manifest.site_name != new_manifest.site_name:
        result["site_name_changed"] = True

    return result
