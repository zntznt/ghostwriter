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

class Estimate(unittest.TestCase):
    def test_an_estimate_is_the_plain_solve(self):
        e = core.estimate({"item": "electronic-circuit", "rate": "5"})
        steps, inputs = production.solve("electronic-circuit", 5)
        self.assertEqual([(s["item"], s["rows"], s["params"]) for s in e["steps"]],
                         [(s.item, s.rows, s.params) for s in steps])
        self.assertEqual(e["inputs"], inputs)
        self.assertEqual(e["power"], production.power_lines(steps))
        self.assertEqual(e["range"], {"min": production.MIN_RATE, "max": None})

    def test_rates_under_the_floor_are_refused(self):
        for rate in (0, -1, production.MIN_RATE / 2):
            with self.subTest(rate), self.assertRaisesRegex(ValueError, "rate is at least"):
                core.estimate({"item": "electronic-circuit", "rate": rate})
        production.solve("electronic-circuit", production.MIN_RATE)  # the floor itself plans

    def test_unknown_settings_are_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown setting speed"):
            core.estimate({"item": "electronic-circuit", "rate": 1, "speed": 2})

    def test_a_step_changes_just_past_its_breakpoint_and_not_before(self):
        rate = 5
        for settings in ({"item": "electronic-circuit"}, {"item": "plastic-bar", "oil": 1}):
            e = core.estimate({**settings, "rate": rate})
            kw = {k: v for k, v in settings.items() if k != "item"}
            marks = [(b, s) for b, s in zip(e["breakpoints"], e["steps"]) if b["machines_at"] is not None]
            for b, s in marks:
                with self.subTest(settings=settings, item=b["item"]):
                    self.assertGreater(b["machines_at"], rate)
                    if b["rows_at"] is not None:
                        self.assertGreaterEqual(b["rows_at"], b["machines_at"])
                    before = {x.item: x for x in production.solve(settings["item"], b["machines_at"] * 0.999, **kw)[0]}
                    after = {x.item: x for x in production.solve(settings["item"], b["machines_at"] * 1.001, **kw)[0]}
                    self.assertEqual((before[s["item"]].rows, before[s["item"]].params), (s["rows"], s["params"]))
                    self.assertNotEqual((after[s["item"]].rows, after[s["item"]].params), (s["rows"], s["params"]))
            self.assertEqual(e["next"]["rate"], min(b["machines_at"] for b, _ in marks))
        self.assertIn(None, [b["rows_at"] for b in core.estimate({"item": "plastic-bar", "rate": rate, "oil": 1})["breakpoints"]])

    def test_bad_inputs_are_value_errors(self):
        for params in ({"rate": 1}, {"item": "electronic-circuit"}, {"item": ["electronic-circuit"], "rate": 1},
                       {"item": "electronic-circuit", "rate": None}, {"item": "electronic-circuit", "rate": True},
                       {"item": "electronic-circuit", "rate": "fast"}, {"item": "electronic-circuit", "rate": [5]},
                       {"item": "electronic-circuit", "rate": float("inf")},
                       {"item": "electronic-circuit", "rate": float("nan")},
                       {"item": "electronic-circuit", "rate": "nan"},
                       {"item": "electronic-circuit", "rate": 10**400},
                       {"item": "electronic-circuit", "rate": "1" + "0" * 400}):
            with self.subTest(params), self.assertRaises(ValueError):
                core.estimate(params)
        with self.assertRaisesRegex(ValueError, "rate is at least"):
            production.solve("electronic-circuit", float("nan"))
        core.estimate({"item": "iron-gear-wheel", "rate": 1e300})  # no maximum

    def test_full_rows_rate_at_least_the_built_ones(self):
        steps, _ = production.solve("plastic-bar", 5, oil=1)
        for s in steps:
            self.assertTrue(s.full is None if s.generator == "fluid_block" else s.full >= s.rate, s)

    def test_items_lists_what_can_be_planned(self):
        names = core.items()
        self.assertIsInstance(names, tuple)  # cached: not a list a caller could change
        for name in ("electronic-circuit", "iron-plate", "petroleum-gas", "utility-science-pack"):
            self.assertIn(name, names)
        for name in ("iron-ore", "wood", "crude-oil"):
            self.assertNotIn(name, names)
