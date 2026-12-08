"""Pure functions that compare a server-rendered capture with a client-rendered one.

Nothing here touches a browser, the network or the file system, so every rule
that decides a score is unit tested directly.

Definitions (also documented in docs/how-it-works.md):

content match
    The share of the words visible after JavaScript ran that are already
    visible without JavaScript. Words are compared as a multiset, so a word
    that appears five times on the rendered page must appear five times in
    the server-rendered page to count fully. Text inside <script>, <style>
    and <template> never counts because only visible text (innerText) is
    compared.

metadata match
    For each SEO field present in either version (title, meta description,
    robots, canonical, og:title, og:description, og:image, twitter:title,
    twitter:description) the field must be identical in both versions.

structured data match
    The share of JSON-LD blocks in the rendered page that are also present,
    with the same content, in the server-rendered page.

link match
    The share of distinct link targets (<a href>) in the rendered page that
    are already present in the server-rendered page.

score
    0.6 * content + 0.2 * metadata + 0.1 * structured data + 0.1 * links.
    A component with nothing to compare (for example no JSON-LD on either
    side) counts as 100 because nothing is missing.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional

# Thresholds on the content match used for the verdict.
SERVER_RENDERED_THRESHOLD = 90.0
PARTIAL_THRESHOLD = 50.0

# Few words make the content match noisy; results below this get a warning.
LOW_TEXT_WORDS = 20

WEIGHTS = {"content": 0.6, "metadata": 0.2, "structured_data": 0.1, "links": 0.1}

SEO_FIELDS = (
    "title",
    "description",
    "robots",
    "canonical",
    "og:title",
    "og:description",
    "og:image",
    "twitter:title",
    "twitter:description",
)

_WORD_RE = re.compile(r"\w+", re.UNICODE)


def tokenize(text: Optional[str]) -> List[str]:
    """Split visible text into lower-case word tokens."""
    if not text:
        return []
    return _WORD_RE.findall(text.lower())


def content_match(server_text: Optional[str], client_text: Optional[str]) -> float:
    """Percentage (0-100) of the client-rendered words present in the server-rendered text.

    Returns 100.0 when the client-rendered page has no visible words at all,
    because nothing the user sees is missing from the server response.
    """
    client = Counter(tokenize(client_text))
    total = sum(client.values())
    if total == 0:
        return 100.0
    server = Counter(tokenize(server_text))
    covered = sum(min(count, server[word]) for word, count in client.items())
    return round(100.0 * covered / total, 2)


def missing_words(server_text: Optional[str], client_text: Optional[str], limit: int = 20) -> List[str]:
    """Words that appear on the rendered page more often than in the server response.

    Ordered by how often they are missing, then alphabetically; at most ``limit``.
    """
    server = Counter(tokenize(server_text))
    missing = {w: c - server[w] for w, c in Counter(tokenize(client_text)).items() if c > server[w]}
    ordered = sorted(missing.items(), key=lambda item: (-item[1], item[0]))
    return [word for word, _ in ordered[:limit]]


def word_count(text: Optional[str]) -> int:
    return len(tokenize(text))


def seo_fields(title: Optional[str], meta: Dict[str, str], canonical: Optional[str]) -> Dict[str, str]:
    """Collect the SEO fields of one capture into a flat dictionary."""
    meta = {k.lower(): (v or "").strip() for k, v in (meta or {}).items()}
    fields: Dict[str, str] = {}
    if title and title.strip():
        fields["title"] = " ".join(title.split())
    for key in SEO_FIELDS:
        if key in ("title", "canonical"):
            continue
        value = meta.get(key)
        if value:
            fields[key] = " ".join(value.split())
    if canonical:
        fields["canonical"] = canonical.strip()
    return fields


@dataclass
class FieldDifference:
    field: str
    server: Optional[str]
    client: Optional[str]

    def describe(self) -> str:
        if self.server is None:
            return f"{self.field} is only set by JavaScript ({self.client!r})"
        if self.client is None:
            return f"{self.field} is removed by JavaScript (server sent {self.server!r})"
        return f"JavaScript changes {self.field} from {self.server!r} to {self.client!r}"


def metadata_match(server_fields: Dict[str, str], client_fields: Dict[str, str]):
    """Return (percentage, differences) for the SEO fields of both captures."""
    keys = sorted(set(server_fields) | set(client_fields), key=SEO_FIELDS.index)
    if not keys:
        return 100.0, []
    differences = [
        FieldDifference(k, server_fields.get(k), client_fields.get(k))
        for k in keys
        if server_fields.get(k) != client_fields.get(k)
    ]
    matched = len(keys) - len(differences)
    return round(100.0 * matched / len(keys), 2), differences


def _normalize_json_ld(raw: str) -> Optional[str]:
    try:
        return json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None


def parse_json_ld(blocks: Iterable[str]) -> List[object]:
    """Parse JSON-LD script contents, skipping blocks that are not valid JSON."""
    parsed = []
    for raw in blocks or []:
        try:
            parsed.append(json.loads(raw))
        except (TypeError, ValueError):
            continue
    return parsed


def structured_data_match(server_blocks: Iterable[str], client_blocks: Iterable[str]) -> float:
    """Percentage of the client's JSON-LD blocks that the server already sends."""
    client = Counter(filter(None, (_normalize_json_ld(b) for b in client_blocks or [])))
    total = sum(client.values())
    if total == 0:
        return 100.0
    server = Counter(filter(None, (_normalize_json_ld(b) for b in server_blocks or [])))
    covered = sum(min(count, server[block]) for block, count in client.items())
    return round(100.0 * covered / total, 2)


def _normalize_link(href: str) -> Optional[str]:
    href = (href or "").strip()
    if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:")):
        return None
    return href.split("#", 1)[0] or None


def link_match(server_links: Iterable[str], client_links: Iterable[str]) -> float:
    """Percentage of distinct client link targets already present in the server HTML."""
    client = {n for n in (_normalize_link(h) for h in client_links or []) if n}
    if not client:
        return 100.0
    server = {n for n in (_normalize_link(h) for h in server_links or []) if n}
    return round(100.0 * len(client & server) / len(client), 2)


def verdict(content: float) -> str:
    """Rendering verdict derived from the content match."""
    if content >= SERVER_RENDERED_THRESHOLD:
        return "server-rendered"
    if content >= PARTIAL_THRESHOLD:
        return "partially server-rendered"
    return "client-rendered"


@dataclass
class Comparison:
    content_match: float
    metadata_match: float
    structured_data_match: float
    link_match: float
    score: float
    verdict: str
    server_words: int
    client_words: int
    metadata_differences: List[FieldDifference] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def is_ssr_enabled(self) -> bool:
        return self.verdict != "client-rendered"

    def breakdown(self) -> Dict[str, Dict[str, float]]:
        values = {
            "content": self.content_match,
            "metadata": self.metadata_match,
            "structured_data": self.structured_data_match,
            "links": self.link_match,
        }
        return {
            name: {"value": values[name], "weight": weight,
                   "points": round(values[name] * weight, 2)}
            for name, weight in WEIGHTS.items()
        }


def compare(server: Dict, client: Dict) -> Comparison:
    """Compare two captures.

    Each capture is a dictionary with the keys ``text``, ``title``, ``meta``
    (name/property -> content), ``canonical``, ``json_ld`` (list of raw
    strings) and ``links`` (list of absolute URLs).
    """
    content = content_match(server.get("text"), client.get("text"))
    server_fields = seo_fields(server.get("title"), server.get("meta") or {}, server.get("canonical"))
    client_fields = seo_fields(client.get("title"), client.get("meta") or {}, client.get("canonical"))
    metadata, differences = metadata_match(server_fields, client_fields)
    structured = structured_data_match(server.get("json_ld") or [], client.get("json_ld") or [])
    links = link_match(server.get("links") or [], client.get("links") or [])

    score = (
        content * WEIGHTS["content"]
        + metadata * WEIGHTS["metadata"]
        + structured * WEIGHTS["structured_data"]
        + links * WEIGHTS["links"]
    )

    server_words = word_count(server.get("text"))
    client_words = word_count(client.get("text"))
    warnings = [d.describe() for d in differences]
    if client_words < LOW_TEXT_WORDS:
        warnings.append(
            f"The rendered page has only {client_words} visible words, so the content match is not very meaningful."
        )
    if structured < 100.0:
        warnings.append("Some JSON-LD structured data is only added by JavaScript.")
    if links < 100.0:
        warnings.append(f"{100.0 - links:.0f}% of the links on the rendered page are only added by JavaScript.")

    return Comparison(
        content_match=content,
        metadata_match=metadata,
        structured_data_match=structured,
        link_match=links,
        score=round(min(max(score, 0.0), 100.0), 1),
        verdict=verdict(content),
        server_words=server_words,
        client_words=client_words,
        metadata_differences=differences,
        warnings=warnings,
    )
