"""Analyse one URL: two loads, comparison, screenshots, JSON-safe result."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from PIL import Image, ImageChops

from . import comparison
from .browser import MAX_SCREENSHOT_HEIGHT, Browser, Capture, CaptureError

EXCERPT_CHARS = 400
MAX_BLOCKED_WARNINGS = 10


def _summary(capture: Capture) -> Dict:
    return {
        "final_url": capture.final_url,
        "http_status": capture.http_status,
        "load_ms": capture.load_ms,
        "words": comparison.word_count(capture.text),
        "dom_nodes": capture.dom_nodes,
        "title": capture.title,
        "description": capture.meta.get("description"),
        "canonical": capture.canonical,
        "h1": capture.h1[:3],
        "links": len(set(capture.links)),
        "images": capture.images,
        "json_ld_blocks": len(capture.json_ld),
        "scripts": len(capture.scripts),
        "text_excerpt": " ".join(capture.text.split())[:EXCERPT_CHARS],
        "settled": capture.settled,
    }


def _save_screenshots(server: Capture, client: Capture, directory: Path, prefix: str) -> Dict[str, Optional[str]]:
    """Write cropped screenshots and a highlight diff; return their file names."""
    directory.mkdir(parents=True, exist_ok=True)
    names: Dict[str, Optional[str]] = {"server": None, "client": None, "diff": None}
    images: Dict[str, Image.Image] = {}
    for key, capture in (("server", server), ("client", client)):
        if not capture.screenshot:
            continue
        image = Image.open(io.BytesIO(capture.screenshot)).convert("RGB")
        if image.height > MAX_SCREENSHOT_HEIGHT:
            image = image.crop((0, 0, image.width, MAX_SCREENSHOT_HEIGHT))
        name = f"{prefix}-{key}.png"
        image.save(directory / name, optimize=True)
        names[key] = name
        images[key] = image
    if len(images) == 2:
        names["diff"] = _save_diff(images["server"], images["client"], directory / f"{prefix}-diff.png")
        if names["diff"]:
            names["diff"] = f"{prefix}-diff.png"
    return names


def _save_diff(server: Image.Image, client: Image.Image, path: Path) -> Optional[str]:
    """Rendered page with every pixel that differs from the server version painted red."""
    width = max(server.width, client.width)
    height = max(server.height, client.height)
    a = Image.new("RGB", (width, height), "white")
    b = Image.new("RGB", (width, height), "white")
    a.paste(server, (0, 0))
    b.paste(client, (0, 0))
    mask = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 24 else 0)
    overlay = b.copy().point(lambda v: int(v * 0.45 + 140))  # fade the page
    red = Image.new("RGB", (width, height), (220, 38, 38))
    overlay.paste(red, mask=mask)
    overlay.save(path, optimize=True)
    return str(path)


def _blocked_warnings(server: Capture, client: Capture) -> List[str]:
    """One warning per blocked request (with the reason), at most MAX_BLOCKED_WARNINGS."""
    reasons: Dict[str, str] = {}
    unrecorded = 0  # blocked after a capture's record was full
    for capture in (server, client):
        for target in capture.blocked_requests:
            reasons.setdefault(target, capture.blocked_reasons.get(target, ""))
        unrecorded += max(0, capture.blocked_count - len(capture.blocked_requests))
    shown = sorted(reasons.items())[:MAX_BLOCKED_WARNINGS]
    warnings = [f"A request to {target} was blocked: {reason}" for target, reason in shown]
    hidden = len(reasons) - len(shown) + unrecorded
    if hidden:
        warnings.append(f"{hidden} more blocked requests are not listed.")
    return warnings


def _base_result(url: str) -> Dict:
    return {
        "url": url,
        "analyzed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": "failed",  # ok | http_error | failed
        "error": None,
        "final_url": None,
        "http_status": None,
        "verdict": None,
        "score": None,
        "is_ssr_enabled": None,
        "content_match": None,
        "metadata_match": None,
        "structured_data_match": None,
        "link_match": None,
        "breakdown": None,
        "metadata_differences": [],
        "missing_words": [],
        "warnings": [],
        "redirects": [],
        "server": None,
        "client": None,
        "screenshots": {"server": None, "client": None, "diff": None},
    }


async def analyze_url(browser: Browser, url: str, shots_dir: Path, prefix: str, *,
                      timeout: float = 30.0, viewport: str = "desktop",
                      settle_quiet_ms: int = 1000, settle_limit_ms: int = 10000,
                      screenshots: bool = True) -> Dict:
    """Load ``url`` without and with JavaScript and compare. Never raises for page problems."""
    result = _base_result(url)
    try:
        server = await browser.capture(url, js_enabled=False, timeout=timeout, viewport=viewport,
                                       screenshot=screenshots)
        client = await browser.capture(url, js_enabled=True, timeout=timeout, viewport=viewport,
                                       settle_quiet_ms=settle_quiet_ms, settle_limit_ms=settle_limit_ms,
                                       screenshot=screenshots)
    except CaptureError as exc:
        result["error"] = str(exc)
        return result
    except Exception as exc:  # browser crash, protocol error
        result["error"] = f"Unexpected error: {exc.__class__.__name__}: {exc}"
        return result

    result["final_url"] = server.final_url
    result["http_status"] = server.http_status
    result["redirects"] = server.redirects
    result["server"] = _summary(server)
    result["client"] = _summary(client)
    result["screenshots"] = _save_screenshots(server, client, shots_dir, prefix)

    warnings = result["warnings"]
    if server.redirects:
        warnings.append("Redirected " + " -> ".join(server.redirects + [server.final_url]) + ".")
    if server.final_url != client.final_url:
        warnings.append(f"JavaScript navigates away: the server version ends at {server.final_url}, "
                        f"the rendered version at {client.final_url}.")
    if client.settled == "limit":
        warnings.append("The page was still changing when the wait limit was reached; "
                        "the rendered content may be incomplete.")
    warnings.extend(_blocked_warnings(server, client))

    status = server.http_status or 0
    if status >= 400 or (client.http_status or 0) >= 400:
        result["status"] = "http_error"
        result["error"] = f"The server answered with HTTP {status}, so there is no page to score."
        return result

    comp = comparison.compare(server.as_comparison_input(), client.as_comparison_input())
    result.update(
        status="ok",
        verdict=comp.verdict,
        score=comp.score,
        is_ssr_enabled=comp.is_ssr_enabled,
        content_match=comp.content_match,
        metadata_match=comp.metadata_match,
        structured_data_match=comp.structured_data_match,
        link_match=comp.link_match,
        breakdown=comp.breakdown(),
        metadata_differences=[
            {"field": d.field, "server": d.server, "client": d.client, "description": d.describe()}
            for d in comp.metadata_differences
        ],
        missing_words=comparison.missing_words(server.text, client.text),
    )
    warnings.extend(comp.warnings)
    return result
