"""Refresh the profile SVG with `nix develop --command just update-constellations`.

Update Constellations also runs this recipe on the default branch. Failed
fetches and verification leave the prior SVG and its UTC refresh date intact.
Use CONSTELLATIONS_TOKEN with public read access; this refresh exceeds the
anonymous GitHub REST quota. Only aggregate graph counts are logged.
"""

import argparse
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from constellation_data import SCOPE_NODE, GitHub, RefreshError, discover
from constellation_layout import construct, layout, project, reciprocal_edges

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = ROOT / "constellations" / "map.svg"
WIDTH, PLOT, HEIGHT = 832, 463, 572
KINDS = {
    "owns": ("owns", "Owns"),
    "contributes": ("contributed commits to", "Commits"),
    "pull": ("authored a merged PR in", "Merged PR"),
    "review": ("reviewed a PR by", "PR review"),
    "star": ("starred", "Star"),
    "follow": ("follows", "Follow"),
    "fork": ("is a fork of", "Fork of"),
    "featured": ("features in the profile", "Featured"),
    "push": ("pushed to", "Push"),
    "topic": ("shares a GitHub topic with", "Shared topic"),
    "exchange": ("authored a merged PR in", "PR exchange"),
}
DIRECTED = {"contributes", "pull", "review", "follow", "fork", "push", "exchange"}
PALETTES = (
    ("#6449a2", "#b6a0ff"), ("#1c726e", "#66cdba"),
    ("#94631f", "#e0bb6b"), ("#9d435e", "#ec96ad"),
    ("#356898", "#87b6f3"), ("#577227", "#aed288"),
    ("#99502a", "#eca578"), ("#516390", "#a4add8"),
)
STYLE = """
  svg {
    color-scheme:light dark; font-family:system-ui,sans-serif;
    --paper:#faf9f6; --ink:#282634; --muted:#4f5160; --rule:#d8d5cd;
    --neutral:#55566c; --owns:#6c7280; --contributes:#52638b; --pull:#4c4274;
    --review:#326969; --star:#956527; --follow:#606e80; --fork:#795373;
    --featured:#98674a; --topic:#6f6681; --exchange:#985746; --push:#5d7252; --halo:.07;
  }
  @media (prefers-color-scheme:dark) {
    svg {
      --paper:#15171f; --ink:#efedf4; --muted:#c1c4d0; --rule:#383b4b;
      --neutral:#b0b7ca; --owns:#9ca3b6; --contributes:#91a6de; --pull:#afa0d7;
      --review:#84bfbd; --star:#cca570; --follow:#9aaac1; --fork:#d0a3c5;
      --featured:#d6a584; --topic:#b7acc8; --exchange:#eba99b; --push:#a4c591; --halo:.13;
    }
  }
  .paper { fill:var(--paper); stroke:var(--rule); }
  .rule { stroke:var(--rule); }
  .halo { opacity:var(--halo); }
  text { fill:var(--ink); }
  .label {
    paint-order:stroke; stroke:var(--paper); stroke-width:3.3; stroke-linejoin:round;
    text-anchor:middle; dominant-baseline:central; font-size:15px; font-weight:530;
  }
  .landmark { font-size:17px; font-weight:660; }
  .leader { stroke:var(--muted); stroke-width:.8; opacity:.56; }
  .identity,.repo { fill:var(--group); stroke:var(--paper); stroke-width:1.6; }
  .neutral { --group:var(--neutral); }
  .focus { fill:var(--paper); stroke:var(--neutral); stroke-width:2.1; }
  .featured-node { stroke:var(--ink); stroke-width:1; }
  .owns { --edge:var(--owns); stroke-width:1.05; }
  .contributes { --edge:var(--contributes); stroke-width:1.45; }
  .pull { --edge:var(--pull); stroke-width:1.3; stroke-dasharray:9 2; }
  .exchange { --edge:var(--exchange); stroke-width:1.8; }
  .review { --edge:var(--review); stroke-width:1.35; stroke-dasharray:4 3; }
  .star { --edge:var(--star); stroke-width:1.7; stroke-dasharray:.75 4; }
  .follow { --edge:var(--follow); stroke-width:1.05; stroke-dasharray:7 3 1 3; }
  .fork { --edge:var(--fork); stroke-width:1.5; stroke-dasharray:2.8 2.3; }
  .featured { --edge:var(--featured); stroke-width:1.7; stroke-dasharray:6 2 1 2 1 2; }
  .push { --edge:var(--push); stroke-width:1.2; stroke-dasharray:11 4; }
  .topic { --edge:var(--topic); stroke-width:1.15; stroke-dasharray:1.3 2.6; }
  .edge { fill:none; stroke:var(--edge); stroke-linecap:round; }
  .arrow { fill:var(--edge); }
  .link { opacity:.63; }
  .scope-link { opacity:.34; }
  .bridge { opacity:.79; }
  .key { opacity:.95; }
  .legend { font-size:16px; fill:var(--muted); }
  .footer { font-size:16px; fill:var(--muted); }
  @media (max-width:480px) {
    .label:not(.landmark):not(.name-key), .leader:not(.landmark):not(.name-key) { display:none; }
    .landmark { font-size:20px; }
    .name-key { font-size:18px; }
    .legend, .footer { font-size:19px; }
  }
"""


def symbol(kind, x, y, group="neutral", featured=False):
    if kind in {"identity", "focus"}:
        radius = "5.9" if kind == "focus" else "4.2"
        return f'<circle class="{kind} {group}" cx="{x}" cy="{y}" r="{radius}"/>'
    radius = 6.2 if featured else 5
    extra = " featured-node" if featured else ""
    return f'<path class="repo {group}{extra}" d="M{x} {y - radius:.1f}l{radius} {radius} -{radius} {radius} -{radius} -{radius}Z"/>'


def toward(origin, target, distance):
    dx, dy = target[0] - origin[0], target[1] - origin[1]
    scale = distance / math.hypot(dx, dy)
    return origin[0] + dx * scale, origin[1] + dy * scale


def arrow(point, toward_start, kind):
    x, y = point
    back = toward(point, toward_start, 5.2)
    nx, ny = (y - back[1]) * 0.46, (back[0] - x) * 0.46
    return (
        f'<path class="arrow {kind}" d="M{x:.1f} {y:.1f}'
        f'L{back[0] + nx:.1f} {back[1] + ny:.1f} {back[0] - nx:.1f} {back[1] - ny:.1f}Z"/>'
    )


def edge_paths(kind, start, end, bend=0, both=False):
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if length < 0.1:
        raise RefreshError("Layout collapsed two connected nodes")
    mid = ((start[0] + end[0]) / 2 - dy / length * bend, (start[1] + end[1]) / 2 + dx / length * bend)
    pad = min(7, length * .22)
    start_tip, end_tip = toward(start, mid, pad), toward(end, mid, pad)
    begin = toward(start_tip, mid, min(3, length * .13)) if both else start_tip
    directed = kind in DIRECTED
    finish = toward(end_tip, mid, min(3, length * .13)) if directed else end_tip
    path = f"M{begin[0]:.1f} {begin[1]:.1f}Q{mid[0]:.1f} {mid[1]:.1f} {finish[0]:.1f} {finish[1]:.1f}"
    ends = (arrow(end_tip, mid, kind) if directed else "") + (arrow(start_tip, mid, kind) if both else "")
    return f'<path class="edge {kind}" d="{path}"/>' + ends


def display_name(names, node):
    return ("@" if node.startswith("@") else "") + names[node]


def draw_edges(view, points):
    exchanges = reciprocal_edges(view)
    names = view.names
    pairs = {}
    follows = {(e.source, e.target) for e in view.edges if e.kind == "follow"}
    for edge in sorted(view.edges):
        u, v = sorted((edge.source, edge.target))
        both = edge.kind == "follow" and (edge.target, edge.source) in follows
        if both and edge.source != u:
            continue
        pairs.setdefault((u, v), []).append((edge, both))
    for (u, v), edges in sorted(pairs.items()):
        for index, (edge, both) in enumerate(edges):
            source, target = edge.source, edge.target
            kind = edge.kind
            left, right = display_name(names, source), display_name(names, target)
            verb = "mutually follows" if both else KINDS[kind][0]
            title = f"{left} {verb} {right}"
            if edge.evidence:
                title += f" ({edge.evidence})"
            cross = view.colors.get(u) != view.colors.get(v)
            classes = "scope-link" if SCOPE_NODE in (u, v) else "bridge" if cross else "link"
            if edge in exchanges:
                kind = "exchange"
                title += " · reciprocal merged PRs"
                classes = "key"
            if both:
                classes = "bridge"
            separation = (index - (len(edges) - 1) / 2) * 14
            bend = separation * (1 if source == u else -1)
            yield (
                f'<g class="{classes}" data-kind="{edge.kind}" data-source="{escape(source)}" data-target="{escape(target)}"'
                + (' data-mutual="true"' if both or edge in exchanges else "")
                + f"><title>{escape(title)}</title>{edge_paths(kind, points[source], points[target], bend, both)}</g>"
            )


def overlaps(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def label_lines(value, landmark):
    if landmark and len(value) > 22:
        # Break at a separator near the middle without changing the GitHub name.
        breaks = [i + 1 for i, char in enumerate(value) if char in "-_/" and 7 <= i < len(value) - 7]
        if breaks:
            cut = min(breaks, key=lambda i: abs(len(value) - 2 * i))
            if max(cut, len(value) - cut) <= 24:
                return value[:cut], value[cut:]
    return (value if len(value) <= 28 else value[:27] + "…",)


def labels(view, points, groups):
    names = view.names
    importance = dict.fromkeys(names, 0)
    for edge in view.edges:
        if SCOPE_NODE not in (edge.source, edge.target):
            bonus = 2 if view.colors.get(edge.source) != view.colors.get(edge.target) else 1
            importance[edge.source] += bonus
            importance[edge.target] += bonus
    slugs = [name.split("/", 1)[1].lower() for key, name in names.items() if not key.startswith("@")]
    landmarks = view.featured | {SCOPE_NODE}
    hints = set(landmarks)
    for group in groups.values():
        works = sorted((n for n in group if not n.startswith("@") and n not in landmarks), key=lambda n: (-importance[n], n))
        actors = sorted((n for n in group if n.startswith("@") and n not in view.bots and n not in landmarks), key=lambda n: (-importance[n], n))
        hints.update(works[:2])
        hints.update(actors[:2])
    key_names = set(sorted(
        (n for n in hints if n.startswith("@") and n not in landmarks),
        key=lambda n: (-importance[n], n),
    )[:4])
    blocked = [(x - 7, y - 7, x + 7, y + 7) for x, y in points.values()]
    for node in sorted(hints, key=lambda n: (n not in landmarks, n not in key_names, -importance[n], n)):
        value = display_name(names, node)
        if not node.startswith("@"):
            slug = value.split("/", 1)[1]
            if node in view.featured or slugs.count(slug.lower()) == 1:
                value = slug
        x, y = points[node]
        landmark = node in landmarks
        size = 20 if landmark else 18 if node in key_names else 15
        lines = label_lines(value, landmark)
        w = size * max(sum(.35 if c in "ilI1.-_j" else .9 if c in "MWmw@" else .59 for c in line) for line in lines)
        line_step = size * 1.05
        h = size + 8 + line_step * (len(lines) - 1)
        shift = min(WIDTH - w / 2 - 12, max(w / 2 + 12, x)) - x
        vertical = 19 + line_step * (len(lines) - 1) / 2
        offsets = [(shift, -vertical), (shift, vertical), (w / 2 + 10, 0), (-w / 2 - 10, 0)]
        offsets.extend((shift + dx, dy) for dy in (-24, 24, -38, 38) for dx in (0, -24, 24))
        if landmark:
            offsets.extend(sorted(
                ((dx, dy) for dx in range(-180, 181, 12) for dy in range(-144, 145, 12)),
                key=lambda point: (math.hypot(*point), point),
            ))
        for dx, dy in offsets:
            cx, cy = x + dx, y + dy
            box = (cx - w / 2 - 2, cy - h / 2, cx + w / 2 + 2, cy + h / 2)
            if box[0] < 7 or box[2] > WIDTH - 7 or box[1] < 5 or box[3] > PLOT - 4:
                continue
            if any(overlaps(box, other) for other in blocked):
                continue
            blocked.append(box)
            style = " landmark" if landmark else " name-key" if node in key_names else ""
            if abs(dx) > w / 2 + 13 or abs(dy) > 26:
                end_x = max(box[0], min(box[2], x))
                end_y = max(box[1], min(box[3], y))
                yield f'<path class="leader{style}" d="M{x} {y}L{end_x:.1f} {end_y:.1f}"/>'
            text = escape(lines[0])
            if len(lines) > 1:
                text = "".join(
                    f'<tspan dominant-baseline="central" x="{cx:.1f}" y="{cy + (index - .5) * line_step:.1f}">{escape(line)}</tspan>'
                    for index, line in enumerate(lines)
                )
            yield f'<text class="label{style}" data-label="{escape(node)}" x="{cx:.1f}" y="{cy:.1f}">{text}</text>'
            break


def community_background(points, groups, palette):
    for index, color in palette.items():
        group = groups[index]
        if len(group) < 3:
            continue
        xs, ys = zip(*(points[node] for node in group))
        x, y = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        rx, ry = (max(xs) - min(xs)) / 2 + 42, (max(ys) - min(ys)) / 2 + 36
        yield f'<ellipse class="halo" cx="{x:.1f}" cy="{y:.1f}" rx="{rx:.1f}" ry="{ry:.1f}" fill="url(#halo-{color})"/>'


def legend(view, date):
    used = {edge.kind for edge in view.edges}
    follows = {(edge.source, edge.target) for edge in view.edges if edge.kind == "follow"}
    has_mutual = any((target, source) in follows for source, target in follows)
    if reciprocal_edges(view):
        used.add("exchange")
    items = [("identity", "Identity"), ("repo", "Repository")]
    items.extend((kind, label) for kind, (_, label) in KINDS.items() if kind in used)
    for index, (kind, label) in enumerate(items):
        x, y = 20 + index % 5 * 162, PLOT + 20 + index // 5 * 25
        if kind in {"identity", "repo"}:
            yield symbol(kind, x + 12, y - 5)
        else:
            yield edge_paths(kind, (x - 5, y - 5), (x + 29, y - 5), both=kind == "follow" and has_mutual)
        yield f'<text class="legend" x="{x + 30}" y="{y}">{label}</text>'
    yield '<text class="footer" x="812" y="559" text-anchor="end">Color: community · Outlined: featured work</text>'
    yield f'<text class="footer" x="20" y="559">Refreshed {date.isoformat()} UTC</text>'


def render(view, date):
    points = layout(view, WIDTH, PLOT)
    groups = {}
    for node, group in sorted(view.colors.items()):
        groups.setdefault(group, []).append(node)
    palette = dict(zip(sorted((i for i, members in groups.items() if len(members) > 1), key=lambda i: (-len(groups[i]), i)), range(len(PALETTES))))
    light = " ".join(f".g{i}{{--group:{color}}}" for i, (color, _) in enumerate(PALETTES))
    dark = " ".join(f".g{i}{{--group:{color}}}" for i, (_, color) in enumerate(PALETTES))
    estimates = f"Visible sample: {len(view.names)} nodes and {len(view.edges)} relationships."
    head = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}" height="{HEIGHT}" role="img" aria-labelledby="title desc">',
        f'<title id="title">Constellations of {escape(SCOPE_NODE)}’s public GitHub activity</title>',
        '<desc id="desc">One network of public GitHub relationships. Circles are identities; diamonds are repositories. '
        'Large diamonds mark works featured in the profile. Colors indicate communities. '
        'A shared GitHub topic describes repositories, not a relationship between the people behind them. '
        f'{estimates} Last successful refresh: {date.isoformat()} UTC.</desc>',
        f'<style>{STYLE}{light} @media (prefers-color-scheme:dark) {{{dark}}}</style>',
        '<defs>',
    ]
    for index in range(len(PALETTES)):
        head.append(f'<radialGradient id="halo-{index}" class="g{index}"><stop stop-color="var(--group)"/><stop offset="1" stop-color="var(--group)" stop-opacity="0"/></radialGradient>')
    parts = [*head, '</defs>', f'<rect class="paper" x=".5" y=".5" width="{WIDTH - 1}" height="{HEIGHT - 1}" rx="12"/>']
    parts.extend(community_background(points, groups, palette))
    parts.extend(draw_edges(view, points))
    parts.extend(labels(view, points, groups))
    for node in sorted(points):
        kind = "focus" if node == SCOPE_NODE else "identity" if node.startswith("@") else "repo"
        color = palette.get(view.colors.get(node))
        group = "neutral" if color is None else f"g{color}"
        name = display_name(view.names, node)
        parts.append(f'<g data-node="{escape(node)}"><title>{escape(name)}</title>{symbol(kind, *points[node], group, node in view.featured)}</g>')
    parts.extend([f'<path class="rule" d="M20 {PLOT}H812"/>', *legend(view, date), '</svg>'])
    return "\n".join(parts) + "\n"


def replace_svg(output, svg):
    fd, name = tempfile.mkstemp(dir=output.parent, prefix=".constellation-", suffix=".svg")
    pending = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(svg)
            os.fchmod(stream.fileno(), 0o644)
        pending.replace(output)
    finally:
        pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    try:
        token = os.environ.get("CONSTELLATIONS_TOKEN")
        if not token:
            raise RefreshError("Set CONSTELLATIONS_TOKEN to run public discovery within GitHub's rate limits")
        template = (ROOT / "README.md.gtpl").read_text(encoding="utf-8")
        discovered = discover(GitHub(token), template)
        view = project(construct(discovered))
        svg = render(view, datetime.now(timezone.utc).date())
        replace_svg(args.output, svg)
    except RefreshError as exc:
        print(f"Constellations refresh failed: {exc}", file=sys.stderr)
        return 1
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        print("Constellations refresh failed: malformed input or unwritable output", file=sys.stderr)
        return 1
    print(json.dumps({"discovery": discovered.stats, "graph_and_projection": view.stats}, sort_keys=True))
    print("Constellations SVG refreshed from public GitHub data.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
