"""Required visualization for the librarian L1 (C082-04).

Renders one consultation session (the R07-minimal JSONL session log)
as a single self-contained HTML file: a candidate-narrowing chart
(inline SVG, no external resources) plus the question/answer trace
table and the result state. Deterministic: the same session log
always produces byte-identical HTML (no wall-clock values are added).
Stdlib only; no network access.
"""
from __future__ import annotations

import html
import json
from pathlib import Path


def load_session(path):
    events = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


def narrowing_points(events):
    """(label, candidate_count) series from seed/answer/result events."""
    points = []
    for e in events:
        if e.get("event") == "seed":
            points.append(("seed", e.get("candidate_count", 0)))
        elif e.get("event") == "answer":
            points.append(("answer %s" % e.get("question_id", "?"),
                           e.get("candidate_count", 0)))
        elif e.get("event") == "result":
            points.append(("result", e.get("candidate_count", 0)))
    return points


def _chart_svg(points, width=640, height=180):
    if not points:
        return "<p>no narrowing data</p>"
    peak = max(c for _, c in points) or 1
    step = width / max(len(points), 1)
    bar_w = max(step * 0.6, 4)
    bars = []
    for i, (label, count) in enumerate(points):
        h = (height - 30) * count / peak
        x = i * step + (step - bar_w) / 2
        y = height - 20 - h
        bars.append(
            '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="#4a6fa5"/>'
            '<text x="%.1f" y="%.1f" font-size="10" text-anchor="middle">%d</text>'
            '<text x="%.1f" y="%d" font-size="9" text-anchor="middle">%s</text>'
            % (x, y, bar_w, h, x + bar_w / 2, y - 4, count,
               x + bar_w / 2, height - 5, html.escape(label)))
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
            'role="img" aria-label="candidate narrowing chart">%s</svg>'
            % (width, height, "".join(bars)))


def render_session_html(events):
    session_id = next((e.get("session_id") for e in events
                       if e.get("session_id")), "unknown")
    result_state = next((e.get("result_state") for e in reversed(events)
                         if e.get("event") == "result"), "unknown")
    rows = []
    for e in events:
        if e.get("event") == "question":
            rows.append("<tr><td>question %s</td><td>%s = %s</td><td>%s</td></tr>"
                        % (e.get("question_id", "?"),
                           html.escape(str(e.get("axis", ""))),
                           html.escape(str(e.get("value", ""))),
                           html.escape(str(e.get("rule_id", "")))))
        elif e.get("event") == "answer":
            rows.append("<tr><td>answer %s</td><td>%s</td><td>candidates: %s</td></tr>"
                        % (e.get("question_id", "?"),
                           html.escape(str(e.get("answer", ""))),
                           e.get("candidate_count", "?")))
    return ("<!DOCTYPE html>\n<html lang=\"ja\"><head><meta charset=\"utf-8\">"
            "<title>Librarian session visualization</title></head><body>"
            "<h1>司書セッション可視化</h1>"
            "<p>session: %s</p><p>result: %s</p>"
            "<h2>候補の絞り込み</h2>%s"
            "<h2>質問と回答の過程</h2><table>%s</table>"
            "</body></html>\n"
            % (html.escape(str(session_id)), html.escape(str(result_state)),
               _chart_svg(narrowing_points(events)), "".join(rows)))


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Visualize a librarian session log")
    ap.add_argument("session_log")
    ap.add_argument("-o", "--out", required=True)
    args = ap.parse_args(argv)
    out = render_session_html(load_session(args.session_log))
    Path(args.out).write_text(out, encoding="utf-8")
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
