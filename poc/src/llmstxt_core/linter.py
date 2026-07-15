"""Validation for llms.txt files.

Two layers with different strictness. The published format at llmstxt.org
only requires the H1 (blockquote, free prose, and H2 link lists are all
optional). We keep a stricter format for consistency.
"""
import re

# Permissive RE: Any non-empty destination, absolute or relative, is valid markdown
# and plausibly present in real third-party files.
LINK_RE = re.compile(r"^- \[[^\]]+\]\(([^)\s]+)\)(: .+)?$", re.IGNORECASE)
# Stricter RE: our renderer always emits absolute http(s) destinations. IGNORECASE
# so an uppercase scheme like HTTPS:// (still valid per RFC 3986) isn't rejected.
STRICT_LINK_RE = re.compile(r"^- \[[^\]]+\]\((https?://[^)\s]+)\)(: .+)?$", re.IGNORECASE)


def validate_spec(text: str) -> list[str]:
    """Permissive, validates only llmstxt.org spec compliance"""
    errors: list[str] = []
    lines = text.lstrip("\ufeff").splitlines()
    content = [ln for ln in lines if ln.strip()]
    if not content:
        return ["Empty file"]
    if not content[0].startswith("# "):
        errors.append("First content line must be the H1 title")
    if sum(1 for ln in lines if ln.startswith("# ")) > 1:
        errors.append("More than one H1")
    in_list_section = False
    for ln in lines:
        if ln.startswith("## "):
            in_list_section = True
            continue
        if in_list_section and ln.startswith("- ") and not LINK_RE.match(ln):
            errors.append(f"Malformed link entry: {ln!r}")
    return errors


def validate_generated_output(text: str) -> list[str]:
    """Strict, validates our canonical shape compliance (H1, blockquote, H2 sections, and link entries)"""
    errors = validate_spec(text)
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
    return errors
