"""Validation for llms.txt files.

Two layers with different strictness. The published format at llmstxt.org
only requires the H1 (blockquote, free prose, and H2 link lists are all
optional). We keep a stricter format for consistency.
"""
import re
from dataclasses import dataclass, field

# Permissive RE: Any non-empty destination, absolute or relative, is valid markdown
# and plausibly present in real third-party files.
LINK_RE = re.compile(r"^- \[[^\]]+\]\(([^)\s]+)\)(: .+)?$", re.IGNORECASE)
# Stricter RE: our renderer always emits absolute http(s) destinations. IGNORECASE
# so an uppercase scheme like HTTPS:// (still valid per RFC 3986) isn't rejected.
STRICT_LINK_RE = re.compile(r"^- \[[^\]]+\]\((https?://[^)\s]+)\)(: .+)?$", re.IGNORECASE)
# A link followed by a " - " note instead of the grammar's ": ". Spacing around
# the dash is loose in the wild, so tolerate runs of whitespace on either side.
DASH_NOTE_RE = re.compile(r"^- \[[^\]]+\]\([^)\s]+\)\s+-\s+\S.*$", re.IGNORECASE)
# Terminal controls (C0 except tab/LF/CR, DEL, C1) and Unicode bidi controls:
# invisible on the page but able to run escape sequences or reorder rendered
# text, so the strict layer refuses them.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f\u202a-\u202e\u2066-\u2069]")


@dataclass
class LintReport:
    """Errors gate. Warnings flag documented deviations that still parse."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def validate_spec(text: str) -> LintReport:
    """Permissive, validates only llmstxt.org spec compliance"""
    report = LintReport()
    lines = text.lstrip("\ufeff").splitlines()
    content = [ln for ln in lines if ln.strip()]
    if not content:
        report.errors.append("Empty file")
        return report
    if not content[0].startswith("# "):
        report.errors.append("First content line must be the H1 title")
    if sum(1 for ln in lines if ln.startswith("# ")) > 1:
        report.errors.append("More than one H1")
    in_list_section = False
    for ln in lines:
        if ln.startswith("## "):
            in_list_section = True
            continue
        if in_list_section and ln.startswith("- ") and not LINK_RE.match(ln):
            if DASH_NOTE_RE.match(ln):
                report.warnings.append(f"Link entry uses ' - ' note separator instead of ': ': {ln!r}")
            elif "](" not in ln:
                report.warnings.append(f"List item without a hyperlink: {ln!r}")
            else:
                report.warnings.append(f"List item not in entry form: {ln!r}")
    return report


def validate_generated_output(text: str) -> LintReport:
    """Strict, validates our canonical shape compliance (H1, blockquote, H2 sections, and link entries)"""
    report = validate_spec(text)
    errors = report.errors
    lines = text.splitlines()
    content = [ln for ln in lines if ln.strip()]
    if content and not content[0][2:].strip():
        errors.append("H1 title text is empty")
    if len(content) < 2 or not content[1].startswith("> "):
        errors.append("blockquote summary must immediately follow the H1")
    elif not content[1][2:].strip():
        errors.append("blockquote summary text is empty")
    if not any(ln.startswith("## ") for ln in lines):
        errors.append("At least one H2 section required")
    seen_h2 = False
    for ln in content[2:]:
        if ln.startswith("## "):
            seen_h2 = True
            continue
        if not seen_h2:
            if not ln.startswith("> "):
                errors.append(f"Free prose before first section: {ln!r}")
                break
            continue
        # Inside a section only link entries and blank lines are emitted, and
        # malformed "- " entries are reported by the STRICT_LINK_RE pass below
        if not ln.startswith("- "):
            errors.append(f"Non-entry line in section: {ln!r}")
            break
    # Our renderer only emits a section when it has entries, so a header with no
    # "- " line under it means a broken render. Walk the sections and flag any
    # that reach the next header or the end of the file empty.
    current_section: str | None = None
    section_has_entry = False
    for ln in content:
        if ln.startswith("## "):
            if current_section is not None and not section_has_entry:
                errors.append(f"Section has no entries: {current_section!r}")
            current_section = ln[3:].strip()
            section_has_entry = False
        elif ln.startswith("- "):
            section_has_entry = True
    if current_section is not None and not section_has_entry:
        errors.append(f"Section has no entries: {current_section!r}")
    h2_names = [ln[3:].strip() for ln in lines if ln.startswith("## ")]
    if "" in h2_names:
        errors.append("Section name is empty")
    if "Optional" in h2_names and h2_names[-1] != "Optional":
        errors.append('"Optional" section must be the last section')
    if len(h2_names) != len(set(h2_names)):
        errors.append("Duplicate section names")
    for ln in lines:
        if ln.startswith("- ") and not STRICT_LINK_RE.match(ln):
            errors.append(f"Malformed link entry: {ln!r}")
    match = _CONTROL_RE.search(text)
    if match:
        errors.append(f"Control or bidi character U+{ord(match.group()):04X} in output")
    return report
