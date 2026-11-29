import os
import sys
import unittest
from contextlib import redirect_stderr
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree

import networkx as nx

import update_constellations as update
from constellation_data import Discovery, Edge, Findings, RefreshError, SCOPE_NODE
from constellation_layout import construct, project

SVG = {"svg": "http://www.w3.org/2000/svg"}


class ConstellationsTest(unittest.TestCase):
    def test_featured_work_and_cross_community_links_need_no_pull_requests(self):
        names = {
            SCOPE_NODE: "ccamel", "@peer": "Peer", "@reader": "Reader", "@collective": "Collective",
            "ccamel/work": "ccamel/work", "collective/book": "Collective/book", "peer/work": "Peer/work",
        }
        edges = (
            Edge(SCOPE_NODE, "ccamel/work", "owns"),
            Edge(SCOPE_NODE, "collective/book", "featured"),
            Edge("@collective", "collective/book", "owns"),
            Edge("@peer", "peer/work", "owns"),
            Edge("peer/work", "ccamel/work", "fork"),
            Edge("@peer", "ccamel/work", "contributes"),
            Edge(SCOPE_NODE, "@peer", "follow"),
            Edge("@peer", SCOPE_NODE, "follow"),
            Edge("@reader", SCOPE_NODE, "follow"),
            Edge("@peer", "collective/book", "star"),
            Edge(SCOPE_NODE, "collective/book", "star"),
        )
        featured = frozenset({"ccamel/work", "collective/book"})

        def diagram(node_names, relations):
            data = Discovery(
                names=node_names, edges=relations, topics={}, featured=featured, bots=frozenset(),
                owned=frozenset({"ccamel/work"}), stats={},
            )
            view = project(construct(data))
            self.assertLessEqual(featured, view.names.keys())
            network = nx.Graph((edge.source, edge.target) for edge in view.edges)
            self.assertEqual(set(network), set(view.names))
            self.assertTrue(nx.is_connected(network))
            return update.render(view, date(2026, 11, 29))

        svg = diagram(names, edges)
        self.assertEqual(svg, diagram(dict(reversed(list(names.items()))), tuple(reversed(edges))))
        root = ElementTree.fromstring(svg)
        self.assertIsNotNone(root.find('.//svg:g[@data-kind="fork"][@data-source="peer/work"]', SVG))
        self.assertIsNotNone(root.find('.//svg:g[@data-kind="follow"][@data-mutual="true"]', SVG))

    def test_unpublishable_repositories_do_not_discover_their_owners(self):
        findings = Findings()
        for visibility, private in (("internal", False), ("private", True), (None, False)):
            record = {
                "full_name": "example/hidden-work", "owner": {"login": "example"},
                "visibility": visibility, "private": private, "topics": ["hidden-topic"],
            }
            self.assertIsNone(findings.repo(record))
        self.assertEqual(findings.names, {SCOPE_NODE: "ccamel"})
        self.assertFalse(findings.edges)
        self.assertFalse(findings.topics)

    def test_failed_discovery_preserves_existing_svg_and_date(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "map.svg"
            prior = b'<svg><desc>Refreshed 2026-11-28 UTC</desc></svg>'
            output.write_bytes(prior)
            with (
                patch.object(sys, "argv", ["update-constellations", "--output", str(output)]),
                patch.object(update, "discover", side_effect=RefreshError("Public repository list: incomplete page")),
                patch.dict(os.environ, {"CONSTELLATIONS_TOKEN": "test-token"}),
                redirect_stderr(StringIO()) as error,
            ):
                self.assertEqual(update.main(), 1)
            self.assertIn("incomplete page", error.getvalue())
            self.assertEqual(output.read_bytes(), prior)
            self.assertEqual(list(Path(directory).iterdir()), [output])
