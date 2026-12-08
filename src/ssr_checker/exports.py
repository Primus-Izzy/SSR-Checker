"""JSON, CSV and PDF exports of a finished (or partly finished) job."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List
from xml.sax.saxutils import escape

from . import __version__

# A spreadsheet runs a cell that starts with one of these as a formula. Scanned sites control
# some of the text (errors, warnings, redirect targets), so such cells get a leading apostrophe.
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")

CSV_COLUMNS = [
    "url", "final_url", "status", "http_status", "verdict", "score", "content_match", "metadata_match",
    "structured_data_match", "link_match", "server_words", "client_words", "server_load_ms",
    "client_load_ms", "error", "warnings",
]


def summarize(results: List[Dict]) -> Dict:
    scored = [r for r in results if r.get("status") == "ok"]
    verdicts: Dict[str, int] = {}
    for r in scored:
        verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
    return {
        "analyzed": len(results),
        "scored": len(scored),
        "http_errors": sum(1 for r in results if r.get("status") == "http_error"),
        "failed": sum(1 for r in results if r.get("status") == "failed"),
        "average_score": round(sum(r["score"] for r in scored) / len(scored), 1) if scored else None,
        "verdicts": verdicts,
    }


def to_json(job: Dict, results: List[Dict]) -> str:
    payload = {
        "tool": f"ssr-checker {__version__}",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "job": {k: job[k] for k in ("id", "status", "created_at", "started_at", "finished_at", "options", "total", "done")},
        "summary": summarize(results),
        "results": results,
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _cell(value):
    if isinstance(value, str) and value.startswith(FORMULA_START):
        return "'" + value
    return value


def to_csv(results: List[Dict]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS)
    writer.writeheader()
    for r in results:
        server, client = r.get("server") or {}, r.get("client") or {}
        writer.writerow({key: _cell(value) for key, value in {
            "url": r["url"], "final_url": r.get("final_url"), "status": r["status"],
            "http_status": r.get("http_status"), "verdict": r.get("verdict"), "score": r.get("score"),
            "content_match": r.get("content_match"), "metadata_match": r.get("metadata_match"),
            "structured_data_match": r.get("structured_data_match"), "link_match": r.get("link_match"),
            "server_words": server.get("words"), "client_words": client.get("words"),
            "server_load_ms": server.get("load_ms"), "client_load_ms": client.get("load_ms"),
            "error": r.get("error"), "warnings": " | ".join(r.get("warnings") or []),
        }.items()})
    return buffer.getvalue()


def to_pdf(job: Dict, results: List[Dict], shots_dir: Path) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate,
                                    Spacer, Table, TableStyle)

    styles = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=styles["BodyText"], fontSize=8, leading=10)
    cell = ParagraphStyle("cell", parent=styles["BodyText"], fontSize=8, leading=10)
    verdict_colors = {"server-rendered": "#15803d", "partially server-rendered": "#b45309",
                      "client-rendered": "#b91c1c"}

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm,
                            title="SSR Checker report", author="SSR Checker")
    story = [Paragraph("SSR Checker report", styles["Title"]),
             Paragraph(f"Job {escape(job['id'])} - {escape(job['created_at'])} - ssr-checker {__version__}", small),
             Spacer(1, 6 * mm)]

    summary = summarize(results)
    rows = [["URLs analysed", summary["analyzed"]], ["Scored", summary["scored"]],
            ["HTTP errors", summary["http_errors"]], ["Could not be loaded", summary["failed"]],
            ["Average score", summary["average_score"] if summary["average_score"] is not None else "-"]]
    for verdict, count in sorted(summary["verdicts"].items()):
        rows.append([verdict.capitalize(), count])
    table = Table(rows, colWidths=[60 * mm, 30 * mm])
    table.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9),
                               ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey)]))
    story += [table, Spacer(1, 4 * mm),
              Paragraph("Score = 60% content match + 20% metadata + 10% structured data + 10% links. "
                        "The content match is the share of words visible after JavaScript ran that are "
                        "already in the server response.", small), Spacer(1, 6 * mm)]

    overview = [["URL", "Verdict", "Score", "Content", "Meta"]]
    for r in results:
        if r["status"] == "ok":
            overview.append([Paragraph(escape(r["url"]), cell), r["verdict"], r["score"],
                             f"{r['content_match']:g}%", f"{r['metadata_match']:g}%"])
        else:
            overview.append([Paragraph(escape(r["url"]), cell), r["status"].replace("_", " "), "-", "-", "-"])
    overview_table = Table(overview, colWidths=[85 * mm, 40 * mm, 15 * mm, 20 * mm, 20 * mm], repeatRows=1)
    overview_table.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 8),
                                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e5e7eb")),
                                        ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey),
                                        ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(overview_table)

    for r in results:
        story.append(PageBreak())
        story.append(Paragraph(escape(r["url"]), styles["Heading2"]))
        if r["status"] != "ok":
            story.append(Paragraph(escape(r.get("error") or "No result."), styles["BodyText"]))
        else:
            colour = verdict_colors.get(r["verdict"], "#111827")
            story.append(Paragraph(
                f"<font color='{colour}'><b>{escape(r['verdict'])}</b></font> - score {r['score']} / 100", styles["BodyText"]))
            parts = [["Component", "Match", "Weight", "Points"]]
            labels = {"content": "Content", "metadata": "Metadata", "structured_data": "Structured data", "links": "Links"}
            for key, label in labels.items():
                b = r["breakdown"][key]
                parts.append([label, f"{b['value']:g}%", f"{b['weight']:g}", b["points"]])
            t = Table(parts, colWidths=[45 * mm, 25 * mm, 25 * mm, 25 * mm])
            t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 8), ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey),
                                   ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e5e7eb"))]))
            story += [Spacer(1, 3 * mm), t]
            server, client = r["server"], r["client"]
            story.append(Paragraph(
                f"Without JavaScript: {server['words']} words, {server['dom_nodes']} DOM nodes, title "
                f"&quot;{escape(server['title'])}&quot;. With JavaScript: {client['words']} words, "
                f"{client['dom_nodes']} DOM nodes, title &quot;{escape(client['title'])}&quot;.", small))
            if r["missing_words"]:
                story.append(Paragraph("Words only present after JavaScript: " + escape(", ".join(r["missing_words"])), small))
        for warning in r.get("warnings") or []:
            story.append(Paragraph("- " + escape(warning), small))
        shots = r.get("screenshots") or {}
        images = []
        for key, caption in (("server", "Without JavaScript"), ("client", "With JavaScript")):
            name = shots.get(key)
            if name and (shots_dir / name).is_file():
                from PIL import Image as PILImage

                with PILImage.open(shots_dir / name) as im:
                    w, h = im.size
                width = 85 * mm
                height = min(width * h / w, 110 * mm)
                images.append([Paragraph(caption, small), Image(str(shots_dir / name), width=width, height=height, kind="proportional")])
        if images:
            grid = Table([[i[0] for i in images], [i[1] for i in images]])
            grid.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
            story += [Spacer(1, 3 * mm), KeepTogether(grid)]
    doc.build(story)
    return buffer.getvalue()
