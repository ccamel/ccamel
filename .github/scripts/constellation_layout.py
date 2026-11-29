"""Construct the typed ecosystem, then select and lay out a readable projection."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
from math import hypot, sqrt

import networkx as nx
import numpy as np

from constellation_data import Edge, RefreshError, SCOPE_NODE

NODE_BUDGET = 76
EDGE_BUDGET = 122
WEIGHTS = {
    "contributes": 2.6, "pull": 2.35, "fork": 2.3, "review": 1.85,
    "topic": 1.5, "star": 1.4, "owns": 1.15, "featured": 1.0, "push": .9, "follow": .65,
}
ROUTINE = re.compile(r"^@(dependabot(?:-preview)?|renovate(?:-bot)?|github-actions|.*-dependency-bot|pre-commit-ci|snyk-bot)(?:\[bot\])?$")
GENERIC_TOPICS = frozenset({
    "ai", "app", "awesome", "cli", "code", "demo", "example", "github", "hacktoberfest", "help-wanted", "html",
    "javascript", "library", "open-source", "playground", "project", "python", "rust", "tool", "typescript", "web",
})


@dataclass(frozen=True)
class Ecosystem:
    names: dict[str, str]
    edges: tuple[Edge, ...]
    featured: frozenset[str]
    bots: frozenset[str]
    owned: frozenset[str]
    network: nx.Graph
    colors: dict[str, int]
    shared_stars: frozenset[str]


@dataclass(frozen=True)
class Projection:
    names: dict[str, str]
    edges: tuple[Edge, ...]
    featured: frozenset[str]
    bots: frozenset[str]  # The routine maintenance subset, not all artificial identities.
    colors: dict[str, int]
    stats: dict[str, int]


def topic_edges(topics):
    inverted = defaultdict(list)
    for repo, tags in sorted(topics.items()):
        for tag in sorted(set(tags) - GENERIC_TOPICS):
            inverted[tag].append(repo)
    shared = defaultdict(list)
    # Common tags generate cliques, not convincing affinities. Keep exact
    # rare terms or pairs of moderately frequent ones, never language guesses.
    for tag, repos in sorted(inverted.items()):
        if 2 <= len(repos) <= 42:
            for pair in combinations(repos, 2):
                shared[pair].append((len(repos), tag))
    for (left, right), matches in sorted(shared.items()):
        matches.sort()
        if len(matches) > 1 or matches[0][0] <= 12:
            yield Edge(left, right, "topic", ", ".join(tag for _, tag in matches[:3]))


def activity_weight(edge, routine, shared_stars):
    weight = WEIGHTS[edge.kind]
    if edge.source in routine or edge.target in routine:
        weight *= .28
    if edge.kind == "star" and edge.target in shared_stars:
        weight *= 1.5
    return weight


def topology(names, edges, routine, shared_stars):
    network = nx.Graph()
    network.add_nodes_from(sorted(names))
    for edge in edges:
        weight = activity_weight(edge, routine, shared_stars)
        if network.has_edge(edge.source, edge.target):
            # Distinct observations corroborate a tie without overpowering it.
            old = network[edge.source][edge.target]["weight"]
            weight = max(weight, old) + min(weight, old) * .25
        network.add_edge(edge.source, edge.target, weight=weight)
    return network


def partition(network):
    local = network.copy()
    local.remove_node(SCOPE_NODE)
    # Scope qualifies discovery but its thousands of single-hop ties are
    # not evidence that all their endpoints constitute one community.
    degrees = dict(local.degree())
    for u, v, data in local.edges(data=True):
        data["weight"] /= (max(degrees[u], 1) * max(degrees[v], 1)) ** .20
    if not local.number_of_edges():
        return {}
    groups = nx.community.louvain_communities(local, weight="weight", seed=0)
    groups = sorted(tuple(sorted(group)) for group in groups if len(group) > 1)
    return {node: index for index, group in enumerate(groups) for node in group}


def construct(discovery):
    names = dict(sorted(discovery.names.items()))
    edges = tuple(sorted(set(discovery.edges) | set(topic_edges(discovery.topics))))
    routine = frozenset(node for node in discovery.bots if ROUTINE.fullmatch(node))
    scope_stars = {edge.target for edge in edges if edge.kind == "star" and edge.source == SCOPE_NODE}
    shared_stars = frozenset(edge.target for edge in edges if edge.kind == "star" and edge.source != SCOPE_NODE and edge.target in scope_stars)
    network = topology(names, edges, routine, shared_stars)
    return Ecosystem(names, edges, discovery.featured, routine, discovery.owned, network, partition(network), shared_stars)


def candidate_scores(graph):
    base = {node: 0.0 for node in graph.names}
    works = set(graph.owned | graph.featured)
    works.update(e.target for e in graph.edges if e.source == SCOPE_NODE and e.kind in {"contributes", "pull", "push"})
    for repo in works:
        base[repo] = 3.4
    for repo in graph.shared_stars:
        base[repo] = max(base[repo], 1.6)
    follow_in = {e.source for e in graph.edges if e.kind == "follow" and e.target == SCOPE_NODE}
    follow_out = {e.target for e in graph.edges if e.kind == "follow" and e.source == SCOPE_NODE}
    people = defaultdict(set)
    forks = set()
    for edge in graph.edges:
        u, v = edge.source, edge.target
        if u in graph.bots:
            continue
        if edge.kind in {"owns", "contributes", "pull"} and v in works and u != SCOPE_NODE:
            people[u].add(v)
        if edge.kind == "fork" and (v in works or u in graph.owned):
            base[u] = max(base[u], 2.9)
            base[v] = max(base[v], 2.9)
            forks.add(u)
        if edge.kind == "topic" and (u in works or v in works):
            peer = v if u in works else u
            base[peer] = max(base[peer], 1.8)
        if edge.kind == "review" and SCOPE_NODE in (u, v):
            person = v if u == SCOPE_NODE else u
            base[person] = max(base[person], 2.35)
    for child in forks:
        owner = "@" + child.split("/")[0]
        if owner != SCOPE_NODE:
            people[owner].add(child)
    for person, ties in people.items():
        base[person] = max(base[person], 2.45 + min(len(ties), 3) * .35)
    for person in follow_in | follow_out:
        if base[person] > 0:
            base[person] += .85 if person in follow_in & follow_out else .31
    for bot in graph.bots:
        base[bot] = min(base[bot], .65)
    return base


def observations_to_keep(graph, picked, base):
    """Reserve complete evidence paths, not a one-ended sample of dense stars."""
    forced = set()
    pr_exchanges = reciprocal_edges(graph)
    if pr_exchanges:
        groups = defaultdict(list)
        for edge in pr_exchanges:
            owner = "@" + edge.target.split("/")[0]
            groups[tuple(sorted((edge.source, owner)))].append(edge)
        relevant = [pair for pair in groups if SCOPE_NODE in pair and not graph.bots.intersection(pair)]
        if relevant:
            pair = min(relevant, key=lambda pair: (-sum(e.target in picked for e in groups[pair]), pair))
            outbound = sorted(e for e in groups[pair] if e.source == SCOPE_NODE)
            inbound = sorted(e for e in groups[pair] if e.source != SCOPE_NODE)
            chosen = [min(side, key=lambda e: (e.target not in picked, e)) for side in (outbound, inbound)]
            forced.update(chosen)
            picked.update(node for edge in chosen for node in (edge.source, edge.target))

    follows = {(e.source, e.target) for e in graph.edges if e.kind == "follow"}
    fork_roots = set()
    forks = [e for e in graph.edges if e.kind == "fork" and e.target in picked]
    for _ in range(5):
        choices = [(fork, "@" + fork.source.split("/")[0]) for fork in forks if fork.target not in fork_roots]
        if not choices:
            break
        fork, owner = max(choices, key=lambda item: (
            (SCOPE_NODE, item[1]) in follows or (item[1], SCOPE_NODE) in follows,
            item[1] in picked, min(base[item[1]], 5),
            item[0].target in graph.featured, item[0],
        ))
        fork_roots.add(fork.target)
        forced.add(fork)
        picked.update((fork.source, owner))

    scope_stars = {e.target: e for e in graph.edges if e.kind == "star" and e.source == SCOPE_NODE}
    co_stars = [
        e for e in graph.edges if e.kind == "star" and e.source != SCOPE_NODE
        and e.source not in graph.bots and e.target in scope_stars
    ]
    used_peers, used_works = set(), set()
    for _ in range(7):
        choices = [e for e in co_stars if e.target not in used_works]
        if not choices:
            break
        star = max(choices, key=lambda e: (
            e.source not in used_peers, e.source in picked, min(base[e.source], 5),
            graph.colors.get(e.source) != graph.colors.get(e.target), e,
        ))
        used_peers.add(star.source)
        used_works.add(star.target)
        forced.update((star, scope_stars[star.target]))
        picked.update((star.source, star.target))
    return forced


def select_nodes(graph):
    base = candidate_scores(graph)
    picked = set(graph.featured) | {SCOPE_NODE}
    forced = observations_to_keep(graph, picked, base)
    coverage = Counter(graph.colors.get(node) for node in picked)
    actors = sum(node.startswith("@") for node in picked)
    for _ in range(max(0, NODE_BUDGET - len(picked))):
        best = None
        for node, weight in base.items():
            if node in picked or weight <= 0:
                continue
            neighbors = graph.network[node]
            linked = set(neighbors) & picked
            if not linked:
                continue
            community = graph.colors.get(node)
            anchors = linked - {SCOPE_NODE}
            distinct = {graph.colors.get(n) for n in anchors} - {None}
            strongest = max((neighbors[n]["weight"] for n in anchors), default=0)
            # Prefer a bridge with repeated independent anchors over a leaf
            # with the same raw degree; spread representation across communities.
            score = weight + min(strongest, 2.6) * .66 + min(len(anchors), 4) * .24 + min(len(distinct), 3) * .34
            score -= min(coverage[community], 9) * .19
            if node.startswith("@") and actors < len(picked) * .40:
                score += 1.0
            elif node.startswith("@") and actors > len(picked) * .54:
                score -= .55
            candidate = (score, node)
            if best is None or candidate > best:
                best = candidate
        if best is None:
            break
        node = best[1]
        picked.add(node)
        coverage[graph.colors.get(node)] += 1
        actors += node.startswith("@")
    return picked, forced


def edge_priority(graph, edge):
    weight = activity_weight(edge, graph.bots, graph.shared_stars)
    a, b = edge.source, edge.target
    if SCOPE_NODE in (a, b):
        weight *= .62
    elif graph.colors.get(a) != graph.colors.get(b):
        weight *= 1.35
    if edge.kind == "featured" and edge.target in graph.owned:
        weight *= .3  # The outline already marks featured ownership visually.
    if edge.kind == "star" and edge.target in graph.shared_stars:
        weight += .75
    return weight


def select_edges(graph, nodes, forced):
    available = sorted(
        (edge for edge in graph.edges if edge.source in nodes and edge.target in nodes),
        key=lambda edge: (-edge_priority(graph, edge), edge),
    )
    connected = nx.utils.UnionFind(nodes)
    edges = set(forced)
    for edge in forced:
        connected.union(edge.source, edge.target)
    for edge in available:
        if connected[edge.source] != connected[edge.target]:
            edges.add(edge)
            connected.union(edge.source, edge.target)
    if len(set(connected[node] for node in nodes)) != 1:
        raise RefreshError("Constellations projection is disconnected")
    by_kind = defaultdict(list)
    limits = {"star": 21, "follow": 16, "topic": 14, "featured": 4}
    counts = Counter(edge.kind for edge in edges)
    by_pair = Counter(tuple(sorted((e.source, e.target))) for e in edges)
    for edge in available:
        by_kind[edge.kind].append(edge)

    def add(edge):
        pair = tuple(sorted((edge.source, edge.target)))
        if edge in edges or by_pair[pair] >= 2 or len(edges) >= EDGE_BUDGET:
            return
        if edge.kind in limits and counts[edge.kind] >= limits[edge.kind]:
            return
        edges.add(edge)
        by_pair[pair] += 1
        counts[edge.kind] += 1

    # Reserve direct examples of distinct evidence, then fill with high-value
    # edges. Preserve affinity triangles instead of showing a peer in isolation.
    for kind in ("fork", "follow", "star", "topic", "review", "pull", "contributes", "owns", "push"):
        for edge in by_kind[kind][:3]:
            add(edge)
    for edge in available:
        if edge.kind == "featured" and edge.target in graph.owned:
            continue
        add(edge)
    # Draw both directions of a mutual follow or neither extra direction;
    # one rendered path is sufficient to encode the two observed edges.
    follows = {(e.source, e.target): e for e in by_kind["follow"]}
    for edge in sorted(edges):
        if edge.kind == "follow" and (reverse := follows.get((edge.target, edge.source))):
            edges.add(reverse)
    return tuple(sorted(edges))


def project(graph):
    nodes, forced = select_nodes(graph)
    edges = select_edges(graph, nodes, forced)
    visible = Counter(edge.kind for edge in edges)
    full = Counter(edge.kind for edge in graph.edges)
    graph_identities = sum(node.startswith("@") for node in graph.names)
    visible_identities = sum(node.startswith("@") for node in nodes)
    colors = {node: graph.colors[node] for node in sorted(nodes & graph.colors.keys())}
    stats = {
        "graph_identities": graph_identities, "graph_repositories": len(graph.names) - graph_identities,
        "graph_edges": len(graph.edges), "graph_maintenance_identities": len(graph.bots),
        "visible_identities": visible_identities, "visible_repositories": len(nodes) - visible_identities,
        "visible_edges": len(edges), "visible_featured": len(nodes & graph.featured),
        "visible_communities": sum(count > 1 for count in Counter(colors.values()).values()),
        "visible_maintenance_identities": len(nodes & graph.bots),
        "visible_cross_community_edges": sum(
            e.source in colors and e.target in colors and colors[e.source] != colors[e.target] for e in edges
        ),
    }
    stats.update((f"graph_{kind}", count) for kind, count in full.items())
    stats.update((f"visible_{kind}", count) for kind, count in visible.items())
    return Projection({node: graph.names[node] for node in sorted(nodes)}, edges, graph.featured, graph.bots & nodes, colors, stats)


def seed_xy(node):
    digest = sha256(node.encode()).digest()
    return [int.from_bytes(digest[start:start + 4], "big") / 2**31 - 1 for start in (0, 4)]


def separate(points, landmarks, width, height):
    # Soft minimum glyph separation after fitting the README aspect ratio.
    # This does not constrain group positions or pin any identity.
    for _ in range(18):
        for i, a in enumerate(points):
            for j in range(i + 1, len(points)):
                b = points[j]
                dx, dy = b - a
                distance = hypot(dx, dy)
                minimum = 17 + 11 * (landmarks[i] + landmarks[j])
                if .0001 < distance < minimum:
                    step = (minimum - distance) * .46 / distance
                    delta = np.array((dx * step, dy * step))
                    a -= delta
                    b += delta
        points[:, 0] = np.clip(points[:, 0], 22, width - 22)
        points[:, 1] = np.clip(points[:, 1], 18, height - 18)


def layout(view, width, plot_height):
    nodes = sorted(view.names)
    shared = frozenset(edge.target for edge in view.edges if edge.kind == "star" and edge.source != SCOPE_NODE)
    network = topology(nodes, view.edges, view.bots, shared)
    for u, v, data in network.edges(data=True):
        if SCOPE_NODE in (u, v):
            data["weight"] *= .17
        elif view.colors.get(u) == view.colors.get(v) and u in view.colors:
            data["weight"] *= 1.5
    prior = {node: seed_xy(node) for node in nodes}
    solved = nx.spring_layout(network, pos=prior, k=1.32 / sqrt(len(nodes)), iterations=210, seed=0, method="force")
    points = np.array([solved[node] for node in nodes])
    points -= points.mean(axis=0)
    _, _, rotation = np.linalg.svd(points, full_matrices=False)
    points = points @ rotation.T
    # PCA's arbitrary sign must not flip between equivalent refreshes.
    reference = np.array([prior[node] for node in nodes])
    for axis in (0, 1):
        if (points[:, axis] @ reference[:, axis]) < 0:
            points[:, axis] *= -1
    points -= points.min(axis=0)
    points /= np.maximum(points.max(axis=0), 1e-9)
    points *= [width - 76, plot_height - 58]
    points += [38, 29]
    separate(points, [int(node in view.featured) for node in nodes], width, plot_height)
    return {node: (round(float(x), 1), round(float(y), 1)) for node, (x, y) in zip(nodes, points)}


def reciprocal_edges(view):
    contributions = defaultdict(set)
    for edge in view.edges:
        if edge.kind == "pull":
            owner = "@" + edge.target.split("/")[0]
            if edge.source != owner:
                contributions[edge.source, owner].add(edge)
    return {edge for (source, owner), edges in contributions.items() if (owner, source) in contributions for edge in edges}
