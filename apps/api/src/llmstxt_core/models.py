from dataclasses import dataclass, field


@dataclass
class ManifestEntry:
    url: str
    name: str
    note: str | None = None
    optional: bool = False


@dataclass
class Section:
    name: str
    entries: list[ManifestEntry] = field(default_factory=list)


@dataclass
class RenderManifest:
    site_name: str
    summary: str
    sections: list[Section] = field(default_factory=list)
