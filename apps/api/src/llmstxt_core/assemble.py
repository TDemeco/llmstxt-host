"""Render a manifest to llms.txt markdown.

Names and notes come from crawled titles and model output, both untrusted, so
we sanitize so no string can escape the link-list structure. Rendering is
deterministic: identical manifests produce byte-identical output.

An H2 is emitted only for a section that has at least one entry, which is the
same contract the strict linter enforces: no header ever ships without a link
under it.
"""
import urllib.parse

from .models import RenderManifest

# Backslash escapes and angle brackets are the two CommonMark constructs that
# survive plain replacement of the bracket set: a trailing backslash would
# escape the closing bracket, and angle brackets form a nested autolink. Map
# both to inert characters alongside the bracket set itself.
# Terminal escapes (the C0 and C1 controls) and the Unicode bidi controls pass
# through markdown untouched, where they can run escape sequences or reorder
# rendered text, so they map to None and are deleted. Tab, LF, and CR stay
# whitespace and collapse below.
_DELETED = (
    [c for c in range(0x20) if c not in (0x09, 0x0A, 0x0D)]
    + [0x7F]
    + list(range(0x80, 0xA0))
    + list(range(0x202A, 0x202F))
    + list(range(0x2066, 0x206A))
)

_STRIP: dict[int, str | None] = {
    ord("["): "(",
    ord("]"): ")",
    ord("<"): "(",
    ord(">"): ")",
    ord("\\"): "/",
    ord("\n"): " ",
    ord("\r"): " ",
    **dict.fromkeys(_DELETED),
}


def sanitize_inline(s: str) -> str:
    return " ".join(s.translate(_STRIP).split())


def _encode_url(url: str) -> str:
    # Markdown link destinations end at the first whitespace or paren, so any
    # such character has to be percent-encoded. quote leaves already-encoded
    # sequences intact (% is safe) and encodes parens because they are not.
    return urllib.parse.quote(url, safe=":/?#[]@!$&'*+,;=%~-._")


def render(manifest: RenderManifest) -> str:
    out = [f"# {sanitize_inline(manifest.site_name)}", ""]
    out += [f"> {sanitize_inline(manifest.summary)}", ""]
    for section in manifest.sections:
        if not section.entries:
            continue
        out += [f"## {sanitize_inline(section.name)}", ""]
        for e in section.entries:
            name = sanitize_inline(e.name) or sanitize_inline(e.url)
            line = f"- [{name}]({_encode_url(e.url)})"
            if e.note:
                note = sanitize_inline(e.note)
                if note:
                    line += f": {note}"
            out.append(line)
        out.append("")
    return "\n".join(out).rstrip() + "\n"
