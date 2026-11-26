import contextlib
import io
import unittest
from unittest import mock

from generators import production, smelting_column
from tools import bp, core
from tools.codec import encode
from validator.validate import Report


class FakeServer:
    version = "2.1.23"

    def __init__(self, factorio=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Core(unittest.TestCase):
    def test_gen_gives_what_bp_gen_prints(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            bp.main(["gen", "smelting_column", "furnace=electric-furnace"])
        self.assertEqual(out.getvalue(), encode(core.gen("smelting_column", {"furnace": "electric-furnace"}).data) + "\n")

    def test_gen_carries_the_generators_tests(self):
        g = core.gen("smelting_column", {"furnace": "electric-furnace"})
        circuit, (flows, ids) = g.tested[None]
        self.assertIsNone(circuit)
        self.assertEqual(flows, smelting_column.flow_tests(furnace="electric-furnace"))
        self.assertEqual(g.items[0][0], "")

    def test_a_books_distinct_rows_are_each_tested_once(self):
        g = core.gen("production", {"item": "iron-gear-wheel", "rate": 1})
        rows = {(n, tuple(sorted(p.items()))) for n, p in production.parts(item="iron-gear-wheel", rate=1)}
        self.assertEqual(len(g.tested) - 1, len(rows))

    def test_gen_raises_the_generators_reason(self):
        with self.assertRaisesRegex(ValueError, "no layout fits"):
            core.gen("fluid_row", {"recipe": "processing-unit", "machine": "assembling-machine-3"})

    def test_validate_reports_and_the_cli_prints_the_same_lines(self):
        # Server and the blueprint check stubbed: one passing item, no tests.
        with mock.patch.object(core, "Server", FakeServer), \
                mock.patch.object(core, "validate_blueprint", lambda s, d: Report("2.1.23")):
            self.assertEqual(list(core.validate([("a", {}, None, None)])),
                             [{"version": "2.1.23"}, {"label": "a", "ok": True, "tests": [], "lines": []}])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertTrue(bp._validate([("a", {}, None, None)], None))
        self.assertEqual(err.getvalue(), "validating in Factorio 2.1.23\na: pass\n")

    def test_cast_matches_the_cli(self):
        self.assertEqual([core.cast(v) for v in ("5", "0.5", "", "x", 3)], [5, 0.5, "", "x", 3])

    def test_gen_casts_string_params(self):
        self.assertEqual(core.gen("production", {"item": "iron-gear-wheel", "rate": "1", "oil": ""}).data,
                         core.gen("production", {"item": "iron-gear-wheel", "rate": 1}).data)
