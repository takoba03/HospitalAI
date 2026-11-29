from dataclasses import dataclass, field


@dataclass(frozen=True)
class TextRegion:
    start: int
    end: int
    bounds: tuple[float, float, float, float]
    confidence: float | None = None


@dataclass(frozen=True)
class Page:
    number: int
    text: str
    method: str
    label: str | None = None
    regions: tuple[TextRegion, ...] = ()
    evidence: dict = field(default_factory=dict)
    preview: bytes | None = None
