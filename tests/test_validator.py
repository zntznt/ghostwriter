"""In-game validation tests. Need a Factorio executable (see tools/factorio.py);
skipped without one. One server for the whole class, ~30 s."""

import dataclasses
import json
import math
import os
import unittest
from pathlib import Path
from unittest import mock

from draftsman.blueprintable import Blueprint
from draftsman.constants import Direction
from draftsman.entity import new_entity

from tests.test_tools import FIXTURES, GAME_21, HANDOFF, generated, make_book
from generators import (assembly_row, cell, crusher_row, factory, fluid_block, fluid_row, gated_requester, platform,
                        production, recycler_row, smelting_column)
from tools.codec import decode, encode
from tools import observe, rates
from tools.factorio import locate
from tools.library import entries
from tools.settings import game_settings, registry
from validator.circuit import Case, Expect, Inject, _ok, _wait_ticks, run_circuit_tests
from validator.flight import SPEED, Flight, _step, run_flight, start_flight
from validator.flow import SPEED as FLOW_SPEED, Flow, run_flow_tests
from validator.tests_file import library_tests
from validator.server import Server
from validator.validate import Report, validate

# Draftsman 4.0.1 derives a 3x4 footprint for the railgun turret from its
# collision box; the 2.1.22 prototype says tile_height = 5 (NOTES.md). This is
# the centre the game uses for tile_position (0, 0).
DRAFTSMAN_FOOTPRINT_BUGS = {"railgun-turret": (1.5, 2.5)}

FIXTURES_21 = GAME_21[0].parent

# Entity numbers of the gated requester, in the generator and the handoff string alike.
GATED_IDS = {"chest": 1, "decider": 2, "requests": 3}


# CI sets GHOSTWRITER_REQUIRE_FACTORIO so a missing server fails instead of skipping.
@unittest.skipUnless(locate() or os.environ.get("GHOSTWRITER_REQUIRE_FACTORIO"),
                     "no Factorio executable (run `python -m validator.fetch`)")
class Validator(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.server.__exit__(None, None, None)

    def test_a_server_whose_port_is_taken_starts_on_another(self):
        # A port found free is released before the game binds it (about 2 s later),
        # so another process can take it in between; the game then quits with
        # "Host address is already in use". Hold the first port it's given.
        import socket
        from unittest import mock

        import validator.server as server_module

        held = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        held.bind(("", 0))
        real, given = server_module._free_port, [held.getsockname()[1]]
        try:
            with mock.patch.object(server_module, "_free_port",
                                   lambda kind: given.pop() if kind == socket.SOCK_DGRAM and given else real(kind)):
                with Server() as other:
                    self.assertTrue(other.version)
                    self.assertNotIn(f":{held.getsockname()[1]}}})", other.log_path.read_text())
        finally:
            held.close()

    def run_validate(self, data):
        return validate(self.server, data)

    def assertPasses(self, data):
        report = self.run_validate(data)
        self.assertTrue(report.ok, report.lines())
        return report

    def assertFailsWith(self, data, text):
        report = self.run_validate(data)
        self.assertFalse(report.ok)
        self.assertTrue(any(text in e for e in report.errors), report.lines())

    # Good inputs pass.

    def test_generator(self):
        self.assertEqual(self.assertPasses(generated()).warnings, [])

    def test_handoff_example(self):
        self.assertPasses(decode(HANDOFF))

    def test_book_with_planners(self):
        self.assertPasses(make_book())

    def test_game_exports_round_trip(self):
        for path in GAME_21:
            with self.subTest(path.stem):
                self.assertPasses(decode(path.read_text()))

    def test_library_validates(self):
        # Everything the site publishes: books and loose top-level files.
        for name, data in entries(Path(__file__).parent.parent / "library"):
            with self.subTest(name):
                self.assertPasses(data)

    def test_library_tests_pass(self):
        # Logic and throughput of every library blueprint with a .tests.toml,
        # before it is published.
        for label, data, tests in library_tests(Path(__file__).parent.parent / "library"):
            with self.subTest(label):
                report = Report(self.server.version)
                if tests.cases:
                    run_circuit_tests(self.server, data, tests.cases, tests.ids, report)
                if tests.flows:
                    run_flow_tests(self.server, data, tests.flows, tests.ids, report)
                self.assertTrue(report.ok, report.lines())

    def test_game_settings_registry_round_trips(self):
        # Every harvested setting, set through game_settings() on its example
        # entity, must survive import, re-export and building in the game.
        reg = registry()
        self.assertEqual(reg["game_version"], self.server.version,
                         "registry is for another game version: run python -m validator.harvest")
        for ptype, entry in reg["types"].items():
            for name in entry["examples"]:
                with self.subTest(name):
                    settings = {path: s["observed"] for path, s in entry["settings"].items()
                                if name in s["entities"]}
                    bp = Blueprint()
                    if name in DRAFTSMAN_FOOTPRINT_BUGS:
                        entity = new_entity(name, position=DRAFTSMAN_FOOTPRINT_BUGS[name])
                    else:
                        entity = new_entity(name, tile_position=(0, 0))
                    game_settings(entity, settings)
                    bp.entities.append(entity)
                    report = validate(self.server, bp.to_dict())
                    self.assertTrue(report.ok, report.lines())
                    # Only an empty else_outputs may be dropped (it is the default).
                    self.assertFalse([w for w in report.warnings if "dropped" in w and "else_outputs" not in w],
                                     report.lines())

    def test_site_is_prepared_for_each_entity(self):
        # Each needs something plain concrete on a default surface lacks; all
        # must now build and match, with no warnings.
        needs = {
            "thruster": "pressure 0, platform foundation, empty space behind",
            "asteroid-collector": "pressure 0, empty space in front",
            "crusher": "gravity 0",
            "offshore-pump": "water in front, ground under it",
            "pumpjack": "crude oil under it",
            "electric-mining-drill": "ore under it",
            "lightning-rod": "the real Fulgora surface",
            "train-on-track": "rails built before the rolling stock",
            "train-stop": "a random backer name is not a difference",
            "construction-robot": "tiles compared as a set, not in order",
        }
        for name, need in needs.items():
            with self.subTest(name, need=need):
                report = self.assertPasses(decode((FIXTURES_21 / f"{name}.txt").read_text()))
                self.assertEqual(report.warnings, [])

    def test_unbuildable_entity_is_a_warning(self):
        # A lone elevated curved rail has no rail supports: not buildable in
        # the real game either, so it is reported, not hidden.
        report = self.assertPasses(decode((FIXTURES_21 / "elevated-curved-rail-a.txt").read_text()))
        self.assertTrue(any("not buildable" in w for w in report.warnings), report.lines())

    def test_all_logistic_modes_migrate(self):
        for mode in (0, 1, 2):
            with self.subTest(mode):
                data = generated()
                data["blueprint"]["entities"][0]["control_behavior"] = {"circuit_mode_of_operation": mode}
                self.assertPasses(data)

    # Broken inputs fail, with the reason.

    def test_misspelled_key(self):
        data = generated()
        cond = data["blueprint"]["entities"][1]["control_behavior"]["decider_conditions"]["conditions"][0]
        cond["first_signal_network"] = cond.pop("first_signal_networks")
        self.assertFailsWith(data, "first_signal_network: dropped")

    def test_invalid_value(self):
        data = generated()
        data["blueprint"]["entities"][0]["control_behavior"] = {"circuit_mode_of_operation": 7}
        self.assertFailsWith(data, "circuit_mode_of_operation: dropped")

    def test_wire_out_of_reach(self):
        data = generated()
        data["blueprint"]["entities"][2]["position"] = {"x": 40.5, "y": 2.5}
        self.assertFailsWith(data, "wire missing in game")

    def test_output_connector_on_chest(self):
        data = generated()
        data["blueprint"]["wires"].append([1, 3, 2, 2])
        self.assertFailsWith(data, "wire missing in game")

    def test_overlap(self):
        data = generated()
        data["blueprint"]["entities"][2]["position"] = {"x": 0.5, "y": 1.5}
        self.assertFailsWith(data, "collides with the rest of the blueprint")

    def test_unknown_entity(self):
        data = generated()
        data["blueprint"]["entities"][2]["name"] = "constant-combinatorr"
        self.assertFailsWith(data, "import_stack returned -1")

    # Circuit behaviour.

    def run_circuit(self, data, cases):
        report = Report(self.server.version)
        run_circuit_tests(self.server, data, cases, GATED_IDS, report)
        return report

    def test_gated_requester_logic(self):
        report = self.run_circuit(generated(), gated_requester.circuit_tests())
        self.assertTrue(report.ok, report.lines())

    def test_handoff_example_logic(self):
        report = self.run_circuit(decode(HANDOFF), gated_requester.circuit_tests())
        self.assertTrue(report.ok, report.lines())

    def test_wrong_expectation_fails(self):
        case = Case("wrong", [Inject("decider", "combinator_input_green", {"iron-plate": 150})],
                    [Expect("chest", requests={"iron-plate": 99})])
        report = self.run_circuit(generated(), [case])
        self.assertTrue(any("expected {'iron-plate': 99}" in e for e in report.errors), report.lines())

    def test_broken_logic_passes_validation_but_fails_circuit(self):
        data = generated()
        data["blueprint"]["entities"][1]["control_behavior"]["decider_conditions"]["conditions"][0]["comparator"] = "<"
        self.assertPasses(data)
        self.assertFalse(self.run_circuit(data, gated_requester.circuit_tests()).ok)


    # Flow: belts and machines running, powered through the blueprint's own poles.

    def run_flow(self, data, flows, ids):
        report = Report(self.server.version)
        run_flow_tests(self.server, data, flows, ids, report)
        return report

    def column(self, **params):
        bp = smelting_column.build(**params)
        return bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}

    def test_smelting_columns_reach_rated_output(self):
        # Burner furnaces fed ore + coal; electric ones ore on both lanes; steel
        # needs its recipe unlocked, which flow tests do for the run only.
        for params in ({}, {"furnace": "electric-furnace", "pole": "small-electric-pole"},
                       {"furnace": "steel-furnace", "recipe": "steel-plate", "furnaces": 4}):
            data, ids = self.column(**params)
            self.assertPasses(data)
            report = self.run_flow(data, smelting_column.flow_tests(**params), ids)
            self.assertTrue(report.ok, (params, report.lines()))
        recipes = self.server.command(
            '/sc local r = game.forces.player.recipes rcon.print(tostring(r["steel-plate"].enabled))')
        self.assertEqual(recipes.strip(), "false")

    def assertDraws(self, gen, **params):
        """The build's average electric draw in its flow test is the plan's estimate within 5%: the
        machines draw for the rate the test holds to 3%, and inserters (a quarter of a plain row's
        draw at most) take their measured energy per item to a few percent."""
        bp = gen.build(**params)
        report = Report(self.server.version)
        [got] = run_flow_tests(self.server, bp.to_dict(), gen.flow_tests(**params),
                               {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}, report)
        self.assertTrue(report.ok, report.lines())
        self.assertAlmostEqual(got.watts / gen.plan(**params).watts(), 1, delta=0.05, msg=got.power)

    def test_a_plain_assembly_row_draws_its_estimate(self):
        self.assertDraws(assembly_row, recipe="electronic-circuit")

    def test_an_assembly_row_with_speed_modules_and_beacons_draws_its_estimate(self):
        self.assertDraws(assembly_row, recipe="automation-science-pack", modules="speed-module-3",
                         beacons="speed-module-3", sides=1, machines=2)

    def test_a_fluid_row_with_modules_draws_its_estimate(self):
        self.assertDraws(fluid_row, recipe="plastic-bar", modules="productivity-module-3")

    def test_an_electromagnetic_plant_row_reaches_its_rate_and_draws_its_estimate(self):
        # Circuits at the plant's own +50% productivity, its bulk inserters at full hands (research).
        self.assertDraws(assembly_row, recipe="electronic-circuit", machine="electromagnetic-plant",
                         belt="turbo-transport-belt", research="inserter-capacity-bonus=7")

    def test_a_researched_turbo_recycler_row_draws_its_estimate(self):
        # Its bulk inserters fill their hands off a turbo belt: the energy an item measured off it, not off yellow.
        self.assertDraws(recycler_row, recipe="iron-gear-wheel-recycling", belt="turbo-transport-belt",
                         research="inserter-capacity-bonus=7")

    def test_an_electromagnetic_fluid_row_reaches_its_rate(self):
        # Processing units: the acid fills the plant's first fluid input, the one facing the pipe.
        # Both sides: inserter columns 10 apart, joined by a pole past the top machine.
        params = {"recipe": "processing-unit", "machine": "electromagnetic-plant", "belt": "turbo-transport-belt",
                  "research": "inserter-capacity-bonus=7"}
        self.assertPasses(fluid_row.build(**params).to_dict())
        self.assertDraws(fluid_row, **params)

    def test_a_two_sided_foundry_row_reaches_its_rate_and_draws_its_estimate(self):
        # Inserter columns 12 apart, past a medium pole's 9-tile reach: twice a one-sided row.
        self.assertDraws(fluid_row, recipe="casting-iron", machine="foundry")

    def test_an_electromagnetic_plant_production_chain_reaches_its_rate(self):
        # Processing units and advanced circuits in plants, each making 50% more than the rows
        # feeding it are sized for; circuits and cable in assemblers, which feed no plant here.
        data, flows = production.chain_tests(item="processing-unit", rate=1, machine="electromagnetic-plant")
        self.assertPasses(data)
        report = self.run_flow(data, flows, {})
        self.assertTrue(report.ok, report.lines())

    def test_an_electric_smelting_column_draws_its_estimate(self):
        self.assertDraws(smelting_column, furnace="electric-furnace")

    def test_beaconed_smelting_columns_reach_rated_output_and_draw_their_estimate(self):
        for params in ({}, {"modules": "productivity-module-3"}):
            with self.subTest(**params):
                self.assertDraws(smelting_column, furnace="electric-furnace", beacons="speed-module-3", **params)

    def test_every_built_furnace_takes_the_beacons_it_is_sized_for(self):
        # The game's own count of the beacons affecting each furnace, as built.
        params = {"furnace": "electric-furnace", "beacons": "speed-module-3"}
        data, _ = self.column(**params)
        self.server.call("flow_setup", json.dumps({"blueprint": encode(data), "speed": FLOW_SPEED}))
        try:
            got = json.loads(self.server.command(
                '/sc local n = {} for _, e in pairs(storage.flow.built) do '
                'if e.valid and e.name == "electric-furnace" then n[#n + 1] = #e.get_beacons() end end '
                'rcon.print(helpers.table_to_json(n))'))
        finally:
            self.server.call("flow_teardown")
        p = smelting_column.plan(**params)
        self.assertEqual(got, [p.beacons_per_furnace] * (p.sides * p.furnaces))

    def test_recycler_rows_reach_their_mean_rates_and_draw_their_estimate(self):
        # Scrap at its 12 results' means, each within 4 sigma of its count (flow_tests); gears
        # recycled as fast as two fast inserters feed them, half a plate back each.
        for params in ({}, {"recipe": "iron-gear-wheel-recycling"}):
            with self.subTest(**params):
                self.assertPasses(recycler_row.build(**params).to_dict())
                self.assertDraws(recycler_row, **params)

    def test_recyclers_past_their_lane_craft_at_what_it_takes_and_draw_their_estimate(self):
        # Roboports (33.75 back, 4.8 crafts/s with speed modules) and bulk inserters (8 back, fed past 30
        # crafts/s): one recycler a side fills its turbo lane, crafting a fraction of its rate.
        for params in ({"recipe": "roboport-recycling", "modules": "speed-module-3"},
                       {"recipe": "bulk-inserter-recycling", "modules": "quality-module-3", "beacons": "speed-module-3"}):
            with self.subTest(**params):
                params |= {"belt": "turbo-transport-belt", "research": "inserter-capacity-bonus=7"}
                self.assertPasses(recycler_row.build(**params).to_dict())
                self.assertDraws(recycler_row, **params)

    def test_crusher_rows_reach_their_mean_results_and_draw_their_estimate(self):
        # Built on a zero-gravity surface, each result within its spread (flow_tests): crushing, three fast
        # inserters taking out all they can, its returned chunk among the results; reprocessing, three chunks
        # off one draw; advanced crushing; crushing on turbo at inserter research 7 (a chunk still one a
        # swing) and +30% research productivity, which makes no bonus chunks.
        for params in ({}, {"recipe": "metallic-asteroid-reprocessing"}, {"recipe": "advanced-oxide-asteroid-crushing"},
                       {"belt": "turbo-transport-belt", "research": "inserter-capacity-bonus=7", "productivity": 0.3}):
            with self.subTest(**params):
                self.assertPasses(crusher_row.build(**params).to_dict())
                self.assertDraws(crusher_row, **params)
        bonus = self.server.command('/sc rcon.print(game.forces.player.recipes["metallic-asteroid-crushing"]'
                                    '.productivity_bonus)')
        self.assertEqual(float(bonus), 0)  # the run's research productivity undone

    def test_beaconed_crusher_rows_reach_their_mean_results_and_draw_their_estimate(self):
        # Three speed beacons a crusher, 480 kW each: crushing on yellow (its lane binds as without them),
        # with productivity modules too; reprocessing, now 3.6 times as fast; and crushing on turbo at
        # inserter research 7, where three bulk inserters fill 89% of the lane.
        for params in ({"beacons": "speed-module-3"},
                       {"modules": "productivity-module-3", "beacons": "speed-module-3"},
                       {"recipe": "metallic-asteroid-reprocessing", "beacons": "speed-module-3"},
                       {"belt": "turbo-transport-belt", "research": "inserter-capacity-bonus=7",
                        "beacons": "speed-module-3"}):
            with self.subTest(**params):
                self.assertPasses(crusher_row.build(**params).to_dict())
                self.assertDraws(crusher_row, **params)

    def test_a_recycler_drops_its_results_on_the_near_lane(self):
        # One side, facing east onto the results belt: everything on its left lane.
        bp = recycler_row.build(sides=1, machines=2)
        ids = {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
        self.server.call("flow_setup", json.dumps({"blueprint": encode(bp.to_dict()), "speed": FLOW_SPEED}))
        try:
            _ok(self.server.call("flow_start", json.dumps({
                "feeds": [{"entity": ids["in_left"], "lane": lane, "item": "scrap"} for lane in ("left", "right")],
                "drains": []})))
            _wait_ticks(self.server, 60 * 60, timeout=60)
            got = json.loads(self.server.command(
                f'/sc local b = storage.flow.built[{ids["product"]}] rcon.print(helpers.table_to_json{{'
                'left = b.get_transport_line(1).get_item_count(), right = b.get_transport_line(2).get_item_count()})'))
        finally:
            self.server.call("flow_teardown")
        self.assertGreater(got["left"], 0, got)
        self.assertEqual(got["right"], 0, got)

    def test_requested_modules_are_installed_on_build(self):
        # A built ghost leaves its modules as an item request for bots; a test has none.
        bp = Blueprint()
        bp.entities.append("assembling-machine-2", tile_position=(0, 0), recipe="iron-gear-wheel")
        bp.entities[0].request_modules("efficiency-module", (0, 1))
        self.server.call("circuit_setup", encode(bp.to_dict()))
        got = json.loads(self.server.command(
            '/sc local s = storage.circuit.surface rcon.print(helpers.table_to_json{'
            'modules = s.find_entities_filtered{name = "assembling-machine-2"}[1].get_module_inventory().get_item_count(), '
            'proxies = #s.find_entities_filtered{name = "item-request-proxy"}})'))
        self.assertEqual(got, {"modules": 2, "proxies": 0})

    def test_assembly_rows_reach_rated_output(self):
        # One per layout feature: two fast inserters, two ingredients on one
        # belt, a second belt through long-handed inserters, poles in gap rows.
        for params in ({}, {"recipe": "electronic-circuit", "machine": "assembling-machine-1"},
                       {"recipe": "inserter", "machine": "assembling-machine-1", "machines": 3},
                       {"recipe": "electronic-circuit"}):
            bp = assembly_row.build(**params)
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            report = self.run_flow(data, assembly_row.flow_tests(**params), ids)
            self.assertTrue(report.ok, (params, report.lines()))

    def test_cells_reach_rated_output(self):
        # Producers handing straight to consumers by inserter: cable into circuits
        # (groups of a producer between two consumers), gears into inserters, and cable into
        # advanced circuits, whose circuits and plastic come on a second belt by long-handed inserter.
        for params in ({}, {"recipe": "inserter", "producer": "iron-gear-wheel"},
                       {"recipe": "advanced-circuit", "producer": "copper-cable", "belts": 2, "sides": 1,
                        "consumers": 1}):
            bp = cell.build(**params)
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            report = self.run_flow(data, cell.flow_tests(**params), ids)
            self.assertTrue(report.ok, (params, report.lines()))

    def test_researched_rows_reach_their_rates(self):
        # At inserter-capacity-bonus 7: a processing-unit machine 3 (refused without research)
        # takes its circuits by one fast inserter, and circuit rows of six machines take their
        # iron by one long-handed inserter each, which falls short without the research.
        research = "inserter-capacity-bonus=7"
        for gen, params in ((fluid_row, {"recipe": "processing-unit", "machine": "assembling-machine-3"}),
                            (assembly_row, {"recipe": "electronic-circuit"})):
            bp = gen.build(**params, research=research)
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            flows = gen.flow_tests(**params, research=research)
            report = self.run_flow(data, flows, ids)
            self.assertTrue(report.ok, (params, report.lines()))
        report = self.run_flow(data, [dataclasses.replace(f, research={}) for f in flows], ids)
        self.assertFalse(report.ok, "the circuit row reached its rate without research")

    def test_production_book_rows_reach_their_rates(self):
        # Smelting columns and assembly rows from the solver, each distinct row
        # flow-tested on its own, and the book as a whole validated.
        params = {"item": "electronic-circuit", "rate": 5, "smelt": 1}
        self.assertPasses(production.build(**params).to_dict())
        seen = set()
        for name, part_params in production.parts(**params):
            key = (name, tuple(sorted(part_params.items())))
            if key in seen:
                continue
            seen.add(key)
            gen = production.GENERATORS[name]
            bp = gen.build(**part_params)
            ids = {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            report = self.run_flow(bp.to_dict(), gen.flow_tests(**part_params), ids)
            self.assertTrue(report.ok, (name, part_params, report.lines()))

    def test_production_chain_reaches_its_rate(self):
        # The whole book as one: each row's products feed the rows that use them.
        data, flows = production.chain_tests(item="electronic-circuit", rate=5)
        self.assertPasses(data)
        report = self.run_flow(data, flows, {})
        self.assertTrue(report.ok, report.lines())

    def test_production_chain_missing_a_row_fails(self):
        # One copper-cable row short: the circuits starve below the target.
        from dataclasses import replace
        from unittest import mock

        solve = production.solve

        def short(*args, **kwargs):
            steps, inputs = solve(*args, **kwargs)
            return [replace(s, rows=s.rows - 1) if s.item == "copper-cable" else s for s in steps], inputs

        with mock.patch.object(production, "solve", short):
            data, flows = production.chain_tests(item="electronic-circuit", rate=5)
        report = self.run_flow(data, flows, {})
        self.assertFalse(report.ok)
        self.assertTrue(any("electronic-circuit" in e for e in report.errors), report.lines())

    def test_factory_reaches_its_rate(self):
        # A whole book on a bus: only inputs fed at the bottom, the product drained at the top.
        for params in ({"item": "electronic-circuit", "rate": 5}, {"item": "advanced-circuit", "rate": 1, "oil": "advanced"}):
            bp = factory.build(**params, layout="bus")
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            report = self.run_flow(data, factory.flow_tests(**params, layout="bus"), ids)
            self.assertTrue(report.ok, (params, report.lines()))

    def test_compact_factory_reaches_its_rate(self):
        # Rows on shelves, products handed straight to the rows above: the same flow test.
        # Circuits: a cell, the cable machines handing cable to the circuit machines by inserter.
        # Plastic: a fluid row on supplied petroleum gas, its coal on one lane of the product's belt.
        # Advanced circuits from crude oil: refining, and cracking through its gate.
        # Logistic science: gears shared by inserters and belts, fused into a cell with each.
        shared = {"item": "logistic-science-pack", "rate": 1}
        steps = {s.item: s for s in factory._compact("compact", shared)[0]["steps"]}
        self.assertEqual({steps[i].params.get("producer") for i in ("inserter", "transport-belt")}, {"iron-gear-wheel"})
        for params in ({"item": "automation-science-pack", "rate": 1}, {"item": "electronic-circuit", "rate": 5},
                       {"item": "plastic-bar", "rate": 5}, {"item": "advanced-circuit", "rate": 1, "oil": "advanced"}, shared):
            bp = factory.build(**params, layout="compact")
            self.assertIn("compact", bp.label)
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            report = self.run_flow(data, factory.flow_tests(**params, layout="compact"), ids)
            self.assertTrue(report.ok, (params, report.lines()))

    def test_casting_factories_reach_their_rates(self):
        # Foundries: red science's gears and copper plates cast from molten metal melted from ore
        # and calcite; plates from lava, the stone it leaves taken away at the top at its rate.
        for params in ({"item": "automation-science-pack", "rate": 1, "casting": "ore"},
                       {"item": "iron-plate", "rate": 3, "casting": "lava"}):
            bp = factory.build(**params)
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            flows = factory.flow_tests(**params)
            stone = -production.solve(**params)[1].get("stone", 0)
            if stone:
                flows = [dataclasses.replace(f, expect={**f.expect, "stone": stone}) for f in flows]
            report = self.run_flow(data, flows, ids)
            self.assertTrue(report.ok, (params, report.lines()))

    def test_a_factory_faster_than_its_target_draws_its_full_speed_estimate(self):
        # Two science machines make 1.8 times the 2/s asked for, and the test feeds and drains all of it.
        params = {"item": "automation-science-pack", "rate": 2, "machine": "assembling-machine-3",
                  "modules": "productivity-module-3", "beacons": "speed-module-3"}
        bp = factory.build(**params)
        steps = factory.kept_steps(**params)
        times = production.headroom(steps)
        report = Report(self.server.version)
        [got] = run_flow_tests(self.server, bp.to_dict(), factory.flow_tests(**params),
                               {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}, report)
        self.assertTrue(report.ok, report.lines())
        self.assertAlmostEqual(got.rate(params["item"]) / (times * params["rate"]), 1, delta=0.05)
        self.assertAlmostEqual(got.watts / sum(production.watts(s, times) for s in steps), 1, delta=0.05, msg=got.power)

    def test_factory_with_a_cut_line_fails(self):
        # Without the first splitter on the copper line, nothing north of it gets copper.
        bp = factory.build(item="electronic-circuit", rate=5, layout="bus")
        data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
        cut = next(e for e in data["blueprint"]["entities"] if e["name"] == "splitter")
        data["blueprint"]["entities"].remove(cut)
        report = self.run_flow(data, factory.flow_tests(item="electronic-circuit", rate=5, layout="bus"), ids)
        self.assertTrue(any("electronic-circuit" in e for e in report.errors), report.lines())

    def test_fluid_rows_reach_rated_output(self):
        # Chemical plants and assemblers turned to the middle pipe, fed by an
        # infinity pipe at its end; a long-handed and a near-lane ingredient.
        for params in ({}, {"recipe": "battery", "machines": 3}, {"recipe": "processing-unit", "machines": 2},
                       {"recipe": "explosives", "machines": 4, "sides": 1}):
            bp = fluid_row.build(**params)
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            report = self.run_flow(data, fluid_row.flow_tests(**params), ids)
            self.assertTrue(report.ok, (params, report.lines()))

    def test_fluid_blocks_reach_rated_output(self):
        # Fluid made is counted from production statistics, items at the belts.
        for params in ({"machines": 2}, {"recipe": "advanced-oil-processing", "machines": 2},
                       {"recipe": "sulfur", "machines": 3}, {"recipe": "sulfuric-acid", "machines": 2}):
            bp = fluid_block.build(**params)
            data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
            self.assertPasses(data)
            report = self.run_flow(data, fluid_block.flow_tests(**params), ids)
            self.assertTrue(report.ok, (params, report.lines()))

    def test_fluids_in_the_wrong_lines_fail(self):
        # Water and petroleum gas swapped: the game fills input boxes in recipe order.
        import dataclasses

        bp = fluid_block.build(recipe="sulfur", machines=2)
        ids = {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
        swap = {"water": "petroleum-gas", "petroleum-gas": "water"}
        flows = [dataclasses.replace(f, fluids=[dataclasses.replace(x, fluid=swap[x.fluid]) for x in f.fluids])
                 for f in fluid_block.flow_tests(recipe="sulfur", machines=2)]
        report = self.run_flow(bp.to_dict(), flows, ids)
        self.assertTrue(any("fluid_ingredient_shortage" in e for e in report.errors), report.lines())

    def test_fluid_row_without_turned_machines_fails(self):
        bp = fluid_row.build(machines=1)
        data, ids = bp.to_dict(), {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
        for e in data["blueprint"]["entities"]:
            if e["name"] == "chemical-plant":
                e.pop("direction", None)  # inputs face north, away from the pipe
        report = self.run_flow(data, fluid_row.flow_tests(machines=1), ids)
        self.assertTrue(any("fluid_ingredient_shortage" in e for e in report.errors), report.lines())

    def test_game_cuts_long_text(self):
        # tools/check.py TEXT_LIMITS: bytes of UTF-8 the game keeps.
        from tools.check import TEXT_LIMITS

        for key, limit in TEXT_LIMITS.items():
            data = generated()
            data["blueprint"][key] = "é" * limit  # twice the limit in bytes
            kept = decode(self.server.call("validate", encode(data))["export"])
            self.assertEqual(len(kept["blueprint"][key].encode()), limit, key)

    def test_inserter_rates_were_measured_on_this_version(self):
        # Rows are sized from tools/inserter_rates.json; re-measure after a game
        # update (python -m validator.measure).
        version = json.loads(rates.INSERTER_RATES.read_text())["game_version"]
        self.assertEqual(version, self.server.version)

    def test_unpowered_column_fails_flow(self):
        # Passes validation (everything builds) but nothing runs without poles.
        data, ids = self.column(furnaces=2)
        data["blueprint"]["entities"] = [e for e in data["blueprint"]["entities"] if "pole" not in e["name"]]
        del data["blueprint"]["wires"]
        self.assertPasses(data)
        report = self.run_flow(data, smelting_column.flow_tests(furnaces=2), ids)
        self.assertTrue(any("no_power" in e for e in report.errors), report.lines())

    def thrusters(self, behind=0):
        """Two thrusters south of the hub on foundation, and `behind` rows of it behind them."""
        bp = Blueprint()
        for x in range(-12, 12):
            for y in range(5, 13 + behind):
                bp.tiles.append("space-platform-foundation", position=(x, y))
        for cx in (-6, 6):
            bp.entities.append("thruster", position=(cx, 10.5))
        return bp.to_dict()

    def test_platform_flies_until_an_asteroid_kills_the_hub(self):
        # Fuelled by script and undefended: it leaves the solar system edge on its
        # own thrust and a huge asteroid soon destroys the hub.
        report = Report(self.server.version)
        flown = run_flight(self.server, self.thrusters(), Flight("undefended", seconds=120, fuel=True), report)
        self.assertEqual((flown.built, flown.entities), (2, 2), report.lines())
        self.assertGreater(flown.km, 500)
        self.assertGreater(flown.speed_max, 1)
        # It survived once in CI (0 of 40 local flights lived past 42 s): show the flight if it does again.
        self.assertFalse(flown.survived, {"log": flown.log, "deaths": flown.deaths, "ended": flown.ended})
        self.assertRegex(flown.ended, r"hub destroyed by huge-\w+-asteroid")
        self.assertTrue(any(k.startswith("space-platform-hub <- ") for k in flown.deaths), flown.deaths)

    def test_a_flow_test_runs_under_its_research(self):
        # inserter-capacity-bonus 2 and 7 each add 1 to a non-bulk inserter's hand
        # (dump): research=7 sets the bonus to 2 while the test runs, and teardown undoes it.
        bonus = "/sc rcon.print(game.forces.player.inserter_stack_size_bonus)"
        bp = Blueprint()
        bp.entities.append("transport-belt", tile_position=(0, 0))
        try:
            setup = self.server.call("flow_setup", json.dumps({"blueprint": encode(bp.to_dict()), "speed": 1,
                                                               "research": {"inserter-capacity-bonus": 7}}))
            self.assertNotIn("error", setup)
            during = self.server.command(bonus).strip()
        finally:
            self.server.call("flow_teardown")
        self.assertEqual(during, "2")
        self.assertEqual(self.server.command(bonus).strip(), "0")

    def test_flight_research_is_set_and_undone(self):
        # Levels researched set the game's own modifiers: railgun damage +0.4 a level,
        # physical projectile damage 1-6 then 7-8 (+1.0, +0.2, +0.2) for bullets.
        def modifiers():
            return json.loads(self.server.command("/sc local f = game.forces.player rcon.print(helpers.table_to_json{"
                                                  "f.get_ammo_damage_modifier('railgun'),"
                                                  "f.get_ammo_damage_modifier('bullet')})"))

        def setup(research):
            return self.server.call("flight_setup", json.dumps({
                "blueprint": encode(self.thrusters()), "from": "solar-system-edge", "to": "shattered-planet",
                "research": research}))

        try:
            self.assertNotIn("error", setup({"railgun-damage": 3, "physical-projectile-damage": 8}))
            self.assertEqual([round(m, 6) for m in modifiers()], [1.2, 1.4])
        finally:
            self.server.call("flight_teardown")
        self.assertEqual(modifiers(), [0, 0])
        self.assertEqual(setup({"railgun-damages": 1})["error"], "no technology series railgun-damages")
        self.assertEqual(setup({"weapon-shooting-speed": 7})["error"], "weapon-shooting-speed has 6 levels")
        self.assertEqual(modifiers(), [0, 0])
        # A refused flight leaves the game running for the tests after it.
        self.assertEqual(self.server.command("/sc rcon.print(tostring(game.tick_paused))").strip(), "false")

    def test_a_flight_turns_round_and_comes_back(self):
        # turn: at that share of the route the schedule goes back to the origin, which turns a
        # platform round within a tick and keeps its speed (NOTES.md); the flight ends when it is
        # back. Nauvis toward Vulcanus, 15,000 km: from 0.3 out to 0.45 and back is 9,000 km.
        data = platform.build(railguns=1, guns=2, thrusters=1).to_dict()
        flight = Flight("round trip", origin="nauvis", destination="vulcanus", start=0.3, turn=0.45, seconds=300,
                        fuel=True, power=True, ammo=platform.AMMO)
        report = Report(self.server.version)
        flown = run_flight(self.server, data, flight, report)
        self.assertEqual(report.errors, [])
        self.assertTrue(flown.survived, flown.ended)
        self.assertGreater(flown.back, flown.turned)
        self.assertGreater(flown.turned, 0)
        self.assertEqual(flown.position, 0.0)  # at the origin
        self.assertAlmostEqual(flown.km, 0.15 * 15000, delta=0.02 * 15000)  # furthest out, as before
        self.assertAlmostEqual(flown.odometer, 0.6 * 15000, delta=0.03 * 15000)
        self.assertEqual(flown.seconds, flown.back)
        self.assertAlmostEqual(flown.at_turn["km"], 0.15 * 15000, delta=0.02 * 15000)  # the two legs apart
        self.assertIsInstance(flown.at_turn["cargo"], dict)

    def test_a_flight_sets_out_from_home_and_comes_home(self):
        # home: it sets out from Nauvis orbit, flies its stops to the route's origin (here none,
        # Nauvis to Vulcanus), turns round on the route (Vulcanus toward Gleba) and comes home the
        # same way. A stop with no wait conditions doesn't stop it, and a schedule finds its own way
        # between stops (NOTES.md). Each place it reaches is a stop with what the hub held then.
        # 30,600 km of medium asteroids: with 2 gun turrets and no research, half the hubs died.
        data = platform.build(railguns=1, guns=6, thrusters=1).to_dict()
        flight = Flight("from home", home="nauvis", origin="vulcanus", destination="gleba", turn=0.02, seconds=900,
                        fuel=True, power=True, ammo=platform.AMMO, supplies={"pipe": 7},
                        research={"physical-projectile-damage": 10, "weapon-shooting-speed": 6})
        report = Report(self.server.version)
        flown = run_flight(self.server, data, flight, report)
        self.assertEqual(report.errors, [])
        self.assertTrue(flown.survived, flown.ended)
        self.assertGreater(flown.back, flown.turned)
        self.assertEqual([s["at"] for s in flown.stops], ["nauvis", "vulcanus", "vulcanus", "nauvis"])
        self.assertEqual(flown.stops[0]["cargo"].get("pipe"), 7)
        self.assertTrue(all("counted" in s for s in flown.stops))  # the flight's counters, at each stop
        legs = flown.legs()
        # A stop records the fuel made on board (none here: fuel by script) and what the thruster held.
        self.assertTrue(all(leg["made"] == {} and set(leg["held"]) == {"thruster-fuel", "thruster-oxidizer"}
                            for leg in legs), legs)
        self.assertEqual([(leg["from"], leg["to"]) for leg in legs],
                         [("nauvis", "vulcanus"), ("vulcanus", "vulcanus"), ("vulcanus", "nauvis")])
        for leg, km in zip(legs, (15000, 2 * 0.02 * 15000, 15000)):
            self.assertAlmostEqual(leg["km"], km, delta=0.02 * km + 50)
        self.assertAlmostEqual(flown.trip_km, 30600, delta=700)
        self.assertAlmostEqual(flown.odometer, 600, delta=50)  # on the route itself, as before

    def test_a_schedule_flies_toward_the_shattered_planet_until_its_wait_is_done(self):
        # The shattered planet is a fly_condition location (dump): its stop is never arrived at; the
        # platform flies toward it until the stop's wait conditions are met and then goes on to the
        # next. With none, they are at once and the stop is skipped. Set just short of the edge.
        data = platform.build(railguns=4, guns=6, thrusters=1).to_dict()
        research = {"physical-projectile-damage": 10, "weapon-shooting-speed": 6, "railgun-damage": 2,
                    "railgun-shooting-speed": 6}
        state = ("/sc local p = storage.flight.platform rcon.print(helpers.table_to_json{conn = p.space_connection "
                 "and p.space_connection.name or '', d = p.distance or -1, current = p.schedule.current})")

        def fly(shattered):
            try:
                start_flight(self.server, data, Flight("fly", origin="aquilo", destination="solar-system-edge",
                                                       fuel=True, power=True, ammo=platform.AMMO, research=research))
                self.server.command("/sc local p = storage.flight.platform p.schedule = {current = 1, records = "
                                    f"{{{{station = 'solar-system-edge'}}, {shattered}, {{station = 'aquilo'}}}}}} "
                                    "p.space_connection = 'aquilo-solar-system-edge' p.distance = 0.999 p.speed = 1")
                seen = []
                for _ in range(8):
                    _step(self.server, 150, timeout=60)
                    seen.append(json.loads(self.server.command(state)))
                return seen
            finally:
                self.server.call("flight_teardown")

        waited = fly("{station = 'shattered-planet', wait_conditions = {{type = 'time', ticks = 600, "
                     "compare_type = 'and'}}}")
        out = [s for s in waited if s["conn"] == "solar-system-edge-shattered-planet"]
        self.assertTrue(out, waited)  # it flew toward the shattered planet
        self.assertEqual(waited[-1]["current"], 3, waited)  # and then on to Aquilo
        self.assertEqual(waited[-1]["conn"], "aquilo-solar-system-edge", waited)
        skipped = fly("{station = 'shattered-planet'}")
        self.assertFalse([s for s in skipped if s["d"] > 1e-4 and s["conn"] == "solar-system-edge-shattered-planet"],
                         skipped)  # never out toward it
        self.assertEqual(skipped[-1]["conn"], "aquilo-solar-system-edge", skipped)

    def test_a_shock_kills_the_middle_railguns_as_it_turns(self):
        # shock: as the flight turns, that many railguns nearest the platform's middle die, as a
        # gap in the line would open where asteroids are thickest; with construction-robotics and
        # spares the hub rebuilds them (NOTES.md). Nauvis toward Vulcanus: few, small asteroids.
        data = platform.build(railguns=4, guns=6, thrusters=1).to_dict()
        flight = Flight("shocked", origin="nauvis", destination="vulcanus", start=0.3, turn=0.45, seconds=300,
                        fuel=True, power=True, ammo=platform.AMMO, shock=2, research={"construction-robotics": 1},
                        supplies={"railgun-turret": 1})
        report = Report(self.server.version)
        flown = run_flight(self.server, data, flight, report)
        self.assertEqual(report.errors, [])
        self.assertTrue(flown.survived, flown.ended)
        self.assertEqual(sum(n for k, n in flown.deaths.items() if k.startswith("railgun-turret <- ")), 2,
                         flown.deaths)
        self.assertEqual(flown.rebuilt.get("railgun-turret"), 1)  # all the hub had
        self.assertEqual(flown.cargo.get("railgun-turret", 0), 0)

    def test_an_item_runs_out_for_good_not_while_a_bay_has_spilled_it(self):
        # A cargo bay that dies spills its slots' items, and they come back when the hub rebuilds
        # it (NOTES.md): ran_out keeps only an item the hub has held none of since, here one taken
        # out by script and one taken out and put back.
        data = platform.build(railguns=1, guns=2, thrusters=1).to_dict()
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "start": 0.3, "fuel": True,
                "power": True, "supplies": {"iron-plate": 10, "copper-plate": 10}, "speed": 100}))
            self.assertNotIn("error", setup)
            hub = "storage.flight.platform.hub.get_inventory(defines.inventory.hub_main)"
            _step(self.server, 120, timeout=60)
            self.server.command(f"/sc {hub}.remove{{name = 'iron-plate', count = 10}} "
                                f"{hub}.remove{{name = 'copper-plate', count = 10}}")
            _step(self.server, 120, timeout=60)
            self.server.command(f"/sc {hub}.insert{{name = 'iron-plate', count = 10}}")
            _step(self.server, 120, timeout=60)
            got = self.server.call("flight_read")
        finally:
            self.server.call("flight_teardown")
        self.assertEqual(sorted(got["ran_out"]), ["copper-plate"])

    def test_a_platform_readied_in_orbit_fills_its_feed_first(self):
        # fill: before leaving, in Nauvis orbit (chunks only, no asteroids), the hub feed fills its
        # belts and turrets while the script holds the hub's feed items at their stock, as a player
        # would top it up; the flight then leaves with the hub holding exactly that stock.
        data = platform.build(railguns=4, guns=6, thrusters=1, ammo_feed=True).to_dict()
        supplies = {"railgun-ammo": 500, "uranium-rounds-magazine": 500}
        hub = ("/sc local inv = storage.flight.platform.hub.get_inventory(defines.inventory.hub_main) "
               "rcon.print(helpers.table_to_json{inv.get_item_count('railgun-ammo'), "
               "inv.get_item_count('uranium-rounds-magazine')})")
        flight = Flight("readied", origin="nauvis", destination="vulcanus", start=0.3, seconds=1, fuel=True,
                        power=True, supplies=supplies, loaded=dict(platform.FED), feed=sorted(supplies), fill=True)
        try:
            setup, filled = start_flight(self.server, data, flight)
            self.assertNotIn("error", setup)
            left = json.loads(self.server.command(hub))
            where = self.server.call("flight_read")
        finally:
            self.server.call("flight_teardown")
        self.assertEqual(left, [500, 500])  # topped up to the stock as the feed drew it
        self.assertGreaterEqual(filled["railgun-ammo"], 40)  # 4 railguns' 10, and the belts
        self.assertGreaterEqual(filled["uranium-rounds-magazine"], 60)  # 6 gun turrets' 10, and the belts
        self.assertEqual(where["ticks"], 0)  # the flight's clock starts as it leaves
        self.assertAlmostEqual(where["position"], 0.3)

    def test_flight_can_start_partway(self):
        # 40% along the 4,000,000 km route, moving on toward the shattered planet.
        args = {"blueprint": encode(self.thrusters()), "from": "solar-system-edge", "to": "shattered-planet",
                "fuel": True, "speed": 100}
        try:
            self.assertAlmostEqual(self.server.call("flight_setup", json.dumps({**args, "start": 0.4}))["distance"],
                                   0.4)
            for _ in range(5):
                _step(self.server, 60, timeout=60)
            got = self.server.call("flight_read")
            self.assertGreater(got["furthest"], 0.4)
            self.assertAlmostEqual(got["km"], (got["furthest"] - 0.4) * 4_000_000, delta=1)
        finally:
            self.server.call("flight_teardown")
        self.assertIn("start must be", self.server.call("flight_setup", json.dumps({**args, "start": 1}))["error"])

    def test_flight_power_source_stands_behind_and_cannot_be_destroyed(self):
        # On the platform it took a free foundation tile among the turrets, where
        # asteroids destroyed it (in every flight 40% out), and a wide platform had
        # none, so setup failed. It stands on empty space behind instead, past the
        # thrusters' exhaust, and it powers the turrets from there.
        data = platform.build(railguns=10, guns=12, thrusters=1).to_dict()
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "solar-system-edge", "to": "shattered-planet", "power": True}))
            self.assertNotIn("error", setup)
            _step(self.server, 60, timeout=60)
            got = json.loads(self.server.command(
                "/sc local fl = storage.flight local s = fl.platform.surface local back = 0 "
                "for _, t in pairs(s.find_tiles_filtered{name = 'space-platform-foundation'}) do "
                "back = math.max(back, t.position.y) end local out = {back = back, helpers = {}} "
                "for _, e in pairs(fl.helpers) do out.helpers[#out.helpers + 1] = {y = e.position.y, "
                "destructible = e.destructible, tile = s.get_tile(e.position).name} end "
                "out.energy = s.find_entities_filtered{name = 'railgun-turret', limit = 1}[1].energy "
                "out.global = s.has_global_electric_network "
                "rcon.print(helpers.table_to_json(out))"))
        finally:
            self.server.call("flight_teardown")
        # A platform's surface has a global electric network of its own: the source
        # powers every entity on it, whatever happens to the poles.
        self.assertIs(got["global"], True)
        self.assertEqual(len(got["helpers"]), 2)  # its pole and the source
        for h in got["helpers"]:
            self.assertFalse(h["destructible"])
            self.assertEqual(h["tile"], "empty-space")
            self.assertGreater(h["y"], got["back"] + 90)
        self.assertGreater(got["energy"], 0)

    def small_flight(self, research, supplies):
        data = platform.build(railguns=1, guns=2, thrusters=1).to_dict()
        setup = self.server.call("flight_setup", json.dumps({
            "blueprint": encode(data), "from": "solar-system-edge", "to": "shattered-planet", "fuel": True,
            "ammo": platform.AMMO, "research": research, "supplies": supplies}))
        self.assertNotIn("error", setup)

    def test_flight_counts_cargo_bays_lost_by_distance_from_the_hub(self):
        # Bays further out may be hit more, and a dead bay cuts off the ones beyond it
        # (NOTES.md), so the flight counts each lost bay by |x|, tiles from the hub's
        # centre. Killed by script: nothing waits on an asteroid or a sampling tick.
        data = platform.build(railguns=4, guns=6, thrusters=1, cargo_bays=8).to_dict()
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "fuel": True,
                "ammo": platform.AMMO}))
            self.assertNotIn("error", setup)
            _step(self.server, 60, timeout=60)
            self.server.command("/sc for _, b in pairs(storage.flight.platform.surface.find_entities_filtered"
                                "{name = 'cargo-bay'}) do if b.position.x == 10 or b.position.x == -6 then b.die() end end")
            got = self.server.call("flight_read")
        finally:
            self.server.call("flight_teardown")
        self.assertEqual(got["bays_lost"], {"6": 2, "10": 2})

    def ghost_on_death(self):
        return self.server.command("/sc rcon.print(tostring(game.forces.player.create_ghost_on_entity_death))").strip()

    def test_flight_rebuilds_from_the_hub_with_construction_robotics(self):
        # construction-robotics is the technology whose effect leaves a ghost when
        # an entity dies; the hub then rebuilds it from its own inventory, in
        # flight. The rebuilt turret is a new entity, and the flight stocks it too.
        gun = ("/sc local s = storage.flight.platform.surface local out = {} for _, g in pairs("
               "s.find_entities_filtered{name = 'gun-turret'}) do out[#out + 1] = {x = g.position.x, "
               "ammo = g.get_inventory(defines.inventory.turret_ammo).get_item_count('uranium-rounds-magazine')} end "
               "rcon.print(helpers.table_to_json(out))")
        try:
            self.small_flight({"construction-robotics": 1}, {"gun-turret": 1})
            self.assertEqual(self.ghost_on_death(), "true")
            _step(self.server, 60, timeout=60)
            before = json.loads(self.server.command(gun))
            self.server.command("/sc storage.flight.platform.surface.find_entities_filtered{name = 'gun-turret'}[1].die()")
            _step(self.server, 600, timeout=60)
            after = json.loads(self.server.command(gun))
            hub = self.server.call("flight_read")["cargo"]
        finally:
            self.server.call("flight_teardown")
        self.assertEqual(sorted(g["x"] for g in after), sorted(g["x"] for g in before))
        self.assertTrue(all(g["ammo"] > 0 for g in after), after)
        self.assertNotIn("gun-turret", [c["name"] for c in hub])  # the spare went into the rebuild
        self.assertEqual(self.ghost_on_death(), "false")  # undone with the research
        try:
            self.small_flight({}, {"gun-turret": 1})
            self.assertEqual(self.ghost_on_death(), "false")
        finally:
            self.server.call("flight_teardown")
        self.assertEqual(self.server.call("flight_setup", json.dumps({
            "blueprint": encode(self.thrusters()), "from": "solar-system-edge", "to": "shattered-planet",
            "research": {"construction-robotics": 2}}))["error"], "construction-robotics has 1 level")

    def test_hub_repairs_with_repair_packs(self):
        # With repair packs in the hub, damaged entities on the platform heal at
        # repair-pack speed 2 times the hub's platform_repair_speed_modifier 0.1:
        # 0.2 a tick, 12 a second, no research needed.
        health = ("/sc rcon.print(storage.flight.platform.surface.find_entities_filtered"
                  "{name = 'railgun-turret'}[1].health)")
        try:
            self.small_flight({}, {"repair-pack": 10})
            self.server.command("/sc storage.flight.platform.surface.find_entities_filtered"
                                "{name = 'railgun-turret'}[1].health = 3000")
            _step(self.server, 600, timeout=60)
            healed = float(self.server.command(health))
            # Construction robots can't help: a roboport needs pressure 10, and a platform has 0.
            roboport = self.server.command("/sc rcon.print(tostring(storage.flight.platform.surface.can_place_entity"
                                           "{name = 'roboport', position = {0, 30}, force = 'player'}))").strip()
        finally:
            self.server.call("flight_teardown")
        self.assertAlmostEqual(healed, 3000 + 10 * 12, delta=12)
        self.assertEqual(roboport, "false")

    def test_cargo_bays_add_hub_slots_while_joined(self):
        # A cargo bay adds 20 hub slots while it is joined to the hub, directly or
        # through other bays. Killing both bays beside the hub on the east cuts off
        # the two beyond them, and what the lost slots held spills onto the platform.
        # With construction-robotics and bays in stock, the hub rebuilds them, and
        # the slots and the spilled foundation come back.
        data = platform.build(railguns=1, guns=2, thrusters=1, cargo_bays=8).to_dict()
        read = ("/sc local p = storage.flight.platform local spilled = 0 for _, e in pairs(p.surface."
                "find_entities_filtered{name = 'item-on-ground'}) do spilled = spilled + e.stack.count end "
                "rcon.print(helpers.table_to_json{slots = #p.hub.get_inventory(defines.inventory.hub_main), "
                "spilled = spilled, foundation = p.hub.get_item_count('space-platform-foundation'), "
                "bays = p.hub.get_item_count('cargo-bay')})")
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "solar-system-edge", "to": "shattered-planet",
                "research": {"construction-robotics": 1}}))
            self.assertEqual((setup["built"], setup["entities"]), (setup["entities"], len(data["blueprint"]["entities"])))
            # Bays first, so they sit in the first slot and not in the ones that go.
            self.server.command("/sc local hub = storage.flight.platform.hub hub.insert{name = 'cargo-bay', count = 2} "
                                "hub.insert{name = 'space-platform-foundation', count = 100000}")
            full = json.loads(self.server.command(read))
            self.server.command("/sc for _, b in pairs(storage.flight.platform.surface.find_entities_filtered"
                                "{name = 'cargo-bay'}) do if b.position.x == 6 then b.die() end end")
            cut = json.loads(self.server.command(read))
            _step(self.server, 600, timeout=60)
            back = json.loads(self.server.command(read))
        finally:
            self.server.call("flight_teardown")
        self.assertEqual(full, {"slots": 59 + 8 * 20, "spilled": 0, "foundation": 218 * 100, "bays": 2})
        self.assertEqual(cut, {"slots": 59 + 4 * 20, "spilled": 80 * 100, "foundation": 138 * 100, "bays": 2})
        self.assertEqual(back, {"slots": 59 + 8 * 20, "spilled": 0, "foundation": 218 * 100, "bays": 0})

    def test_platform_runs_on_its_own_fusion_power(self):
        # power=True with no stand-in source: readied as in orbit, the charged accumulator
        # starts the reactor, which then runs on its own generators' output, keeps its slot
        # topped up from the hub, and powers the railguns. Nauvis toward Vulcanus: few,
        # small asteroids. The generators' output is all burnt cell energy once running.
        data = platform.build(railguns=4, guns=6, thrusters=1, power=True).to_dict()
        [flight] = platform.flight_tests(power=True, supplies={"fusion-power-cell": 10})
        flight = dataclasses.replace(flight, origin="nauvis", destination="vulcanus", seconds=60)
        # Power is sampled every 60 ticks: start 1 tick before a sample, while the reactor
        # is still starting, the phase CI once hit by chance (a start isn't a shortage).
        self.server.command("/sc game.tick_paused = true")
        tick = int(self.server.command("/sc rcon.print(game.tick)").strip())
        if (59 - tick) % 60:
            _step(self.server, (59 - tick) % 60, timeout=60)
        report = Report(self.server.version)
        flown = run_flight(self.server, data, flight, report)
        self.assertEqual((flown.built, flown.entities), (flown.entities, len(data["blueprint"]["entities"])),
                         report.lines())
        self.assertTrue(flown.survived, flown.ended)
        self.assertGreater(flown.generated_j, 0)
        self.assertGreater(flown.generated_j, flown.plant_j)  # it makes more than it uses itself
        self.assertEqual(flown.brownout, 0)  # readied, the reactor is never short of power
        self.assertLess(flown.cargo.get("fusion-power-cell", 0), 10)  # the inserters took cells from the hub
        budget = flown.budget()
        self.assertAlmostEqual(budget["fusion cells/h"], flown.generated_j / 40e9 / 60 * 3600)

    def plant_flight(self, data, supplies, coolant=platform.COOLANT):
        setup = self.server.call("flight_setup", json.dumps({
            "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "fuel": True, "power": False,
            "ammo": platform.AMMO, "research": {"construction-robotics": 1, "cryogenic-plant": 1},
            "supplies": supplies, "charged": True, "coolant": coolant}))
        self.assertNotIn("error", setup)

    def test_a_rebuilt_reactor_gets_cells_and_restarts(self):
        # The hub rebuilds a reactor that dies with its fuel slot empty, and neither fills
        # it nor has the ghost ask for cells (NOTES.md): the far reactor's cells reach it
        # on the belt, under the near one. It restarts on the other reactor's power.
        data = platform.build(railguns=4, guns=6, thrusters=1, power=2).to_dict()
        far = ("storage.flight.platform.surface.find_entities_filtered{name = 'fusion-reactor', position = "
               f"{{{platform.REACTOR[0] - platform.PLANT_STEP}, {platform.REACTOR[1]}}}, radius = 1}}[1]")
        read = ("/sc local r = " + far + " local status = {} for k, v in pairs(defines.entity_status) do "
                "status[v] = k end rcon.print(helpers.table_to_json(r and {status = status[r.status], cells = "
                "r.get_inventory(defines.inventory.fuel).get_item_count('fusion-power-cell')} or {gone = true}))")
        try:
            self.plant_flight(data, {"fusion-reactor": 1, "fusion-power-cell": 20})
            _step(self.server, 300, timeout=60)
            self.server.command("/sc " + far + ".die()")
            _step(self.server, 900, timeout=60)
            got = json.loads(self.server.command(read).strip())
            hub = self.server.call("flight_read")["cargo"]
        finally:
            self.server.call("flight_teardown")
        self.assertIn(got.get("status"), ("working", "full_output"), got)
        self.assertGreater(got["cells"], 0)
        self.assertNotIn("fusion-reactor", [c["name"] for c in hub])  # the spare went into the rebuild

    def test_gun_turret_bullets_with_the_flight_research(self):
        # A bullet hits for its base damage x (1 + bullet damage) x (1 + gun-turret attack);
        # with the flight research both are +180%, so 7.84 x base. Piercing rounds (8,
        # dump) hit a small asteroid (100 health, no physical resistance) for 62.72, and a
        # medium one (10% physical) for 56.448; uranium rounds (24) kill a small one with
        # one bullet. An asteroid placed by script in front of one turret, the platform
        # standing in Nauvis orbit.
        from tools.plan import HIGH_RESEARCH

        data = platform.build(railguns=1, guns=2, thrusters=1).to_dict()
        place = ("/sc local s = storage.flight.platform.surface local t = s.find_entities_filtered"
                 "{name = 'gun-turret'}[1] local inv = t.get_inventory(defines.inventory.turret_ammo) inv.clear() "
                 "inv.insert{name = '%s', count = 10} storage.probe = s.create_entity{name = '%s', "
                 "position = {t.position.x, t.position.y - 10}} rcon.print(storage.probe.health)")
        health = "/sc rcon.print(storage.probe.valid and storage.probe.health or 0)"

        def first_hit(ammo, rock):
            full = float(self.server.command(place % (ammo, rock)))
            for _ in range(60):
                _step(self.server, 1, timeout=30)
                now = float(self.server.command(health))
                if now < full:
                    return round(full - now, 3)
            self.fail(f"{ammo} never hit {rock}")

        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "power": True,
                "research": HIGH_RESEARCH}))
            self.assertNotIn("error", setup)
            hits = {(ammo, rock): first_hit(ammo, rock) for ammo, rock in (
                ("piercing-rounds-magazine", "small-metallic-asteroid"),
                ("piercing-rounds-magazine", "medium-metallic-asteroid"),
                ("uranium-rounds-magazine", "small-metallic-asteroid"))}
        finally:
            self.server.call("flight_teardown")
        self.assertAlmostEqual(hits["piercing-rounds-magazine", "small-metallic-asteroid"], 62.72, places=2)
        self.assertAlmostEqual(hits["piercing-rounds-magazine", "medium-metallic-asteroid"], 56.448, places=2)
        self.assertEqual(hits["uranium-rounds-magazine", "small-metallic-asteroid"], 100)  # all it had

    def test_rockets_and_lasers_with_the_flight_research(self):
        # Explosion and laser damage against asteroids (dump resistances: explosion 50, 30,
        # 10 and 99% from small to huge, laser 20, 90, 95 and 99%). With stronger
        # explosives 10 a rocket (200, dump) hits for 4.8 x 200 = 960 before resistance:
        # 864 on a big asteroid, so 3 kill one (2,000), and 9.6 on a huge one. With laser
        # weapons damage 10 a laser shot (two beam ticks of 10) hits for 6.1 x 20 = 122:
        # 97.6 on a small asteroid, 12.2 on a medium one. Turrets placed by script on the
        # platform in Nauvis orbit, an asteroid placed in front, its first hit read.
        from tools.plan import MIX_RESEARCH

        data = platform.build(railguns=1, guns=2, thrusters=1).to_dict()
        place = ("/sc local s = storage.flight.platform.surface if storage.probe and storage.probe.valid then "
                 "storage.probe.destroy() end for _, e in pairs(s.find_entities_filtered{name = {'rocket-turret', "
                 "'laser-turret'}}) do e.destroy() end local t = s.create_entity{name = '%s', position = {0, -30}, "
                 "force = 'player'} t.insert{name = 'rocket', count = 10} storage.probe = s.create_entity{name = '%s', "
                 "position = {0, -30 - %d}} rcon.print(storage.probe.health)")
        health = "/sc rcon.print(storage.probe.valid and storage.probe.health or 0)"

        def first_hit(turret, rock, distance):
            full = float(self.server.command(place % (turret, rock, distance)))
            for _ in range(240):
                _step(self.server, 1, timeout=30)
                now = float(self.server.command(health))
                if now < full:
                    return round(full - now, 3)
            self.fail(f"{turret} never hit {rock}")

        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "power": True,
                "research": MIX_RESEARCH}))
            self.assertNotIn("error", setup)
            hits = {(turret, rock): first_hit(turret, rock, distance) for turret, rock, distance in (
                ("rocket-turret", "big-metallic-asteroid", 20),  # past its minimum range, 15
                ("rocket-turret", "huge-metallic-asteroid", 20),
                ("laser-turret", "small-metallic-asteroid", 10),
                ("laser-turret", "medium-metallic-asteroid", 10))}
        finally:
            self.server.call("flight_teardown")
        self.assertAlmostEqual(hits["rocket-turret", "big-metallic-asteroid"], 864, places=2)
        self.assertAlmostEqual(hits["rocket-turret", "huge-metallic-asteroid"], 9.6, places=2)
        self.assertAlmostEqual(hits["laser-turret", "small-metallic-asteroid"], 97.6, places=2)
        self.assertAlmostEqual(hits["laser-turret", "medium-metallic-asteroid"], 12.2, places=2)

    def test_a_fusion_plant_runs_on_little_coolant(self):
        # The cooler turns hot fluoroketone back cold with nothing lost, and a loop in use
        # holds only a few dozen in flight: one plant carries a 75 MW load on 50 cold, and
        # on 20 makes one generator's worth. A loop starts near 3,400 and a reactor that
        # dies takes about 1,000 with it (NOTES.md): rebuilds need no refill for a while.
        data = platform.build(railguns=4, guns=6, thrusters=1, power=1).to_dict()
        load = 75e6 / 60  # J a tick
        made = []
        for coolant in (50, 20):
            try:
                self.plant_flight(data, {"fusion-power-cell": 10}, coolant=coolant)
                self.server.command(
                    "/sc local s = storage.flight.platform.surface local e = s.create_entity{name = "
                    "'electric-energy-interface', position = s.find_non_colliding_position('electric-energy-interface', "
                    f"{{0, -12}}, 40, 1), force = 'player'}} e.power_production = 0 e.electric_buffer_size = {load} "
                    f"e.power_usage = {load} e.destructible = false")
                stats = ("/sc rcon.print(storage.flight.platform.surface.global_electric_network_statistics"
                         ".output_counts['fusion-generator'] or 0)")
                _step(self.server, 600, timeout=60)
                before = float(self.server.command(stats).strip())
                _step(self.server, 600, timeout=60)
                made.append((float(self.server.command(stats).strip()) - before) / 10 / 1e6)
            finally:
                self.server.call("flight_teardown")
        self.assertGreater(made[0], 85)  # the load, the reactor's 10 MW and the cooler's
        self.assertLess(made[1], 60)

    def test_flight_counts_what_it_supplies(self):
        # A budget for making supplies on board: the flight counts what the script
        # gives (fuel and oxidizer, ammo, power) and what the hub rebuilds. Kept
        # full, a thruster runs at max_performance: fluid_usage 2 a tick of each
        # fluid (dump), 120 a second. Flown from Nauvis toward Vulcanus, where
        # asteroids are few and small: at the solar system edge they killed this
        # small platform in some flights before its 20 s were up.
        data = platform.build(railguns=1, guns=2, thrusters=1).to_dict()
        ghost = ("/sc local s = storage.flight.platform.surface local y = 0 "
                 "for _, t in pairs(s.find_tiles_filtered{name = 'space-platform-foundation'}) do "
                 "y = math.min(y, t.position.y) end "
                 "s.create_entity{name = 'tile-ghost', inner_name = 'space-platform-foundation', "
                 "position = {0, y - 1}, force = 'player'}")
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "fuel": True,
                "power": True, "ammo": platform.AMMO, "research": {"construction-robotics": 1},
                "supplies": {"gun-turret": 1}}))
            self.assertNotIn("error", setup)
            _step(self.server, 600, timeout=60)
            self.server.command("/sc storage.flight.platform.surface.find_entities_filtered{name = 'gun-turret'}[1]"
                                ".die()")
            self.server.command(ghost)
            _step(self.server, 600, timeout=60)
            got = self.server.call("flight_read")
        finally:
            self.server.call("flight_teardown")
        self.assertIs(got["alive"], True, got.get("ended"))
        used = {k: n - got["held"].get(k, 0) for k, n in got["supplied"].items()}
        for fluid in ("thruster-fuel", "thruster-oxidizer"):
            self.assertAlmostEqual(used[fluid] / 20, 120, delta=6)
        # At least the turret and tile made to go; asteroids can take a tile or two as well.
        self.assertGreaterEqual(got["rebuilt"].get("gun-turret", 0), 1, got["rebuilt"])
        self.assertGreaterEqual(got["rebuilt"].get("space-platform-foundation", 0), 1, got["rebuilt"])
        # A turret's load is held, not used, until it fires; the dead turret's went with it.
        self.assertGreaterEqual(used["uranium-rounds-magazine"], 10)
        self.assertGreater(got["power_j"], 10e6)  # the railgun charging its 11 MJ buffer, at least

    def test_platform_makes_its_own_fuel_in_flight(self):
        # fuel=True: after the start (thrusters full, the platform moving, as if it
        # arrived from the last leg) no fuel by script. Its collectors, crushers and
        # chemical plants keep it going on their own: a plant makes 37.5 fuel or
        # oxidizer a second (75 every 2 s), and thrust settles where the thruster
        # uses what they make, about 0.62 km a tick (NOTES.md).
        from tools.plan import HIGH_RESEARCH

        data = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True).to_dict()
        # From 0.4 of the route, where chunks are plenty: from the solar system edge it
        # sometimes never starts (NOTES.md).
        # Speed dips once the start's fuel is used, until chunks reach the plants: 60 to 90 s in
        # 8 flights, and once over 150 s. 240 s lets a late recovery settle.
        [flight] = platform.flight_tests(fuel=True, seconds=240, start=0.4, research=HIGH_RESEARCH)
        flown = run_flight(self.server, data, flight, Report(self.server.version))
        self.assertEqual((flown.error, flown.built), ("", flown.entities))
        self.assertTrue(flown.survived, flown.ended)
        fluids = ("thruster-fuel", "thruster-oxidizer")
        self.assertEqual({k: flown.supplied.get(k) for k in fluids}, {k: 1000 for k in fluids})  # the start alone
        for k in fluids:
            self.assertGreater(flown.made.get(k, 0), 2000, flown.made)
        self.assertGreater(flown.log[-1]["speed"], 0.4, flown.log)

    def test_the_advanced_fuel_module_makes_fuel_from_chunks_on_its_belt(self):
        # fuel="advanced": 1,500 fuel or oxidizer from 2 carbon or iron ore, a calcite and 100 water.
        # An oxide chunk on the belt every 2 s, and a carbonic or a metallic one in turn, keep both
        # plants going: each oxide crusher's ice goes to its ice plant, its calcite to its thruster
        # plant and the rest onto the belt, so it never stops for calcite. 4 crafts of each in 90 s:
        # the plain module's plants make 37.5 a second, 3,375 in 90 s at best. Put on the belt by
        # script from Nauvis toward Vulcanus, where no asteroid is needed, and read once at the end.
        data = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel="advanced").to_dict()
        crushers = [e["position"]["x"] for e in data["blueprint"]["entities"] if e["name"] == "crusher"]
        xb = int(min(crushers) + 2)  # the belt, between the crushers (2 wide, 1 off it)

        def put(chunk):
            return ("/sc local b = storage.flight.platform.surface.find_entities_filtered{name = 'transport-belt', "
                    f"position = {{{xb + 0.5}, {platform.HUB + 0.5}}}}}[1] b.get_transport_line(1)"
                    f".insert_at_back({{name = '{chunk}-asteroid-chunk', count = 1}})")
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "power": True, "ammo": platform.AMMO,
                "speed": SPEED,
                "research": {"space-platform": 1, "space-platform-thruster": 1, "advanced-asteroid-processing": 1}}))
            self.assertNotIn("error", setup)
            for k in range(45):
                for chunk in ("oxide", "carbonic" if k % 2 else "metallic"):
                    self.server.command(put(chunk))
                _step(self.server, 120, timeout=60)
            got = self.server.call("flight_read")
        finally:
            self.server.call("flight_teardown")
        made = got["made"] if isinstance(got.get("made"), dict) else {}
        for fluid in ("thruster-fuel", "thruster-oxidizer"):
            self.assertGreaterEqual(made.get(fluid, 0), 4 * 1500, made)

    def test_a_promethium_chunk_on_the_chunk_belt_reaches_the_hub(self):
        # promethium=True: the filter inserter takes it off the chunk belt, the belt in the
        # gap above the hub carries it west and an inserter drops it in; with take, the
        # script empties it from the hub each second and counts it. Placed by script,
        # from Nauvis toward Vulcanus, where no promethium spawns: no asteroid is needed,
        # and 15 s is more than the 11 tiles of belt take, whatever the tick.
        data = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True, promethium=True).to_dict()
        [f] = [e for e in data["blueprint"]["entities"] if e["name"] == "fast-inserter" and e.get("use_filters")
               and [x["name"] for x in e["filters"]] == [platform.PROMETHIUM]]
        x, y = math.floor(f["position"]["x"]) + 1, math.floor(f["position"]["y"]) - 2  # the chunk belt, upstream
        put = ("/sc local b = storage.flight.platform.surface.find_entities_filtered{name = 'transport-belt', "
               f"position = {{{x + 0.5}, {y + 0.5}}}}}[1] rcon.print(tostring(b and b.get_transport_line(1)"
               f".insert_at_back({{name = '{platform.PROMETHIUM}', count = 1}})))")
        for take in ([platform.PROMETHIUM], []):
            try:
                setup = self.server.call("flight_setup", json.dumps({
                    "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "fuel": True, "power": True,
                    "ammo": platform.AMMO, "take": take or None}))
                self.assertNotIn("error", setup)
                self.assertEqual(self.server.command(put).strip(), "true")
                _step(self.server, 900, timeout=60)
                got = self.server.call("flight_read")
            finally:
                self.server.call("flight_teardown")
            cargo = {c["name"]: c["count"] for c in got["cargo"] or [] if isinstance(c, dict)}
            if take:
                self.assertEqual(got["taken"], {platform.PROMETHIUM: 1})
                self.assertNotIn(platform.PROMETHIUM, cargo)
            else:
                self.assertEqual(cargo.get(platform.PROMETHIUM), 1, cargo)  # in the hub: one a slot

    def test_the_hub_feeds_every_turret(self):
        # ammo_feed with no ammo by script: from empty, the hub's filtered inserters, the
        # belts and an inserter at each turret fill every railgun and gun turret. Nauvis
        # toward Vulcanus: few asteroids, and none needed; read after 60 s, whatever the
        # tick. loaded fills each turret from the hub once, to 10 (automated_ammo_count).
        data = platform.build(railguns=4, guns=6, thrusters=1, ammo_feed=True).to_dict()
        supplies = {"railgun-ammo": 500, "uranium-rounds-magazine": 500}  # more than the belts hold, in 56 slots
        ammo = ("/sc local out = {} for _, t in pairs(storage.flight.platform.surface.find_entities_filtered"
                "{type = 'ammo-turret'}) do out[#out + 1] = t.get_inventory(defines.inventory.turret_ammo)"
                ".get_item_count() end rcon.print(helpers.table_to_json(out))")
        hub = ("/sc rcon.print(storage.flight.platform.hub.get_inventory(defines.inventory.hub_main)"
               ".get_item_count('railgun-ammo'))")
        for loaded in (None, platform.FED):
            try:
                setup = self.server.call("flight_setup", json.dumps({
                    "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "fuel": True, "power": True,
                    "supplies": supplies, "feed": sorted(supplies), "loaded": loaded, "speed": 100}))
                self.assertNotIn("error", setup)
                start, stocked = json.loads(self.server.command(ammo)), int(self.server.command(hub))
                _step(self.server, 3600, timeout=120)
                got = self.server.call("flight_read")
                counts = json.loads(self.server.command(ammo))
            finally:
                self.server.call("flight_teardown")
            if loaded:
                self.assertEqual((start, stocked), ([10] * 10, 460))  # 4 railguns' 10 out of the hub
            else:
                self.assertEqual(start, [0] * 10)
            self.assertTrue(all(n > 0 for n in counts), counts)
            self.assertGreaterEqual(sum(counts), 80, counts)
            self.assertGreaterEqual(got["fed"]["railgun-ammo"], 40)
            self.assertGreaterEqual(got["fed"]["uranium-rounds-magazine"], 60)

    def test_bp_plan_plans_and_verifies_a_trip_for_a_design(self):
        # The whole command on the smallest design that keeps promethium, its flights short: it
        # validates the blueprint, measures it at two starts, plans, and flies the plan whole once.
        # The trips searched are held to the shortest (turn 0.001, no stay), so the flight that
        # verifies it is short too. Only the plan's shape is asserted: what 20 s flights meet is up
        # to the route.
        import contextlib
        import io
        from unittest import mock

        import tempfile

        from tools import bp, plan, trip
        from tools.library import plan_path, save

        out = io.StringIO()
        design = {"railguns": 8, "guns": 4, "thrusters": 1, "fuel": 1, "promethium": 1}
        with tempfile.TemporaryDirectory() as tmp:
            # --save files the plan beside the design's blueprint in a library.
            filed = save(plan.build("platform", design), Path(tmp))
            with mock.patch.object(plan, "STARTS", (0.0, 0.1)), mock.patch.object(plan, "SECONDS", 20), \
                    mock.patch.object(plan, "VERIFY_SECONDS", 60), mock.patch.object(trip, "turns", lambda _: [0.001]), \
                    mock.patch.object(trip, "STAYS", (0.0,)), mock.patch.object(bp, "LIBRARY", Path(tmp)), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                bp.main(["plan", "platform", *(f"{k}={v}" for k, v in design.items()),
                         "--runs", "1", "--verify", "1", "--json", "--save"])
            got = json.loads(out.getvalue())
            self.assertEqual(json.loads(plan_path(filed).read_text()), got)
            self.assertEqual(plan.problems(Path(tmp), self.server.version), [])
        self.assertEqual((got["generator"], got["game"]), ("platform", self.server.version))
        self.assertEqual(sorted(got["measured"]), ["0.0", "0.1"])
        self.assertEqual(got["research"], plan.research_for({"promethium": 1}))
        self.assertIsNone(got["error"])
        self.assertTrue(got["stock"] and got["trip"]["loaded slots"] <= plan.capacity({}))
        self.assertEqual(got["verified"]["flown"]["flights"], 1)
        with self.assertRaises(SystemExit) as stopped, contextlib.redirect_stderr(io.StringIO()):
            bp.main(["plan", "platform", "railguns=8", "guns=4", "thrusters=1", "fuel=1"])
        self.assertIn("promethium", str(stopped.exception))

    def test_a_flight_can_hold_the_hubs_stock(self):
        # hold (a measurement, not a trip): the script tops the held items back up to their
        # stock each second, so nothing runs out and the hub's room doesn't bind, and what the
        # feed draws still counts as fed. Nauvis toward Vulcanus: none of it needs asteroids;
        # read after 60 s, whatever the tick.
        data = platform.build(railguns=4, guns=6, thrusters=1, ammo_feed=True).to_dict()
        supplies = {"railgun-ammo": 20, "uranium-rounds-magazine": 100}  # less than the belts take
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "fuel": True, "power": True,
                "supplies": supplies, "feed": sorted(supplies), "loaded": platform.FED, "hold": sorted(supplies),
                "speed": 100}))
            self.assertNotIn("error", setup)
            _step(self.server, 3600, timeout=120)
            got = self.server.call("flight_read")
        finally:
            self.server.call("flight_teardown")
        cargo = {c["name"]: c["count"] for c in got["cargo"]}
        self.assertEqual({k: cargo.get(k, 0) for k in supplies}, supplies)
        self.assertGreater(got["fed"]["railgun-ammo"], supplies["railgun-ammo"])  # more than it ever held
        self.assertGreater(got["fed"]["uranium-rounds-magazine"], 60)
        self.assertFalse(got["ran_out"])  # nothing ran out

    def test_feed_research_speeds_the_hubs_inserters(self):
        # ammo_feed's hub inserters bind its feed 0.1 out (NOTES.md): a filtered fast inserter
        # on the hub's north face moves one magazine a swing, 2.5 a second, until inserter
        # capacity research adds to its hand (levels 2 and 7: 3 a swing). It drops onto a belt
        # long enough not to back up; the hub's count is read 5 and 15 s in, whatever the tick.
        bp = Blueprint()
        for x in range(-6, 7):
            for y in range(-126, 6):
                bp.tiles.append("space-platform-foundation", position=(x, y))
        bp.entities.append("fast-inserter", tile_position=(-3, -5), direction=Direction.SOUTH, use_filters=True)
        bp.entities[-1].set_item_filter(0, platform.AMMO["gun-turret"])
        bp.entities.append("medium-electric-pole", tile_position=(-5, -5))
        for y in range(-6, -126, -1):
            bp.entities.append("transport-belt", tile_position=(-3, y), direction=Direction.NORTH)
        hub = ("/sc rcon.print(storage.flight.platform.hub.get_inventory(defines.inventory.hub_main)"
               f".get_item_count('{platform.AMMO['gun-turret']}'))")
        rate = {}
        for name, research in (("none", {}), ("feed", platform.FEED_RESEARCH)):
            try:
                setup = self.server.call("flight_setup", json.dumps({
                    "blueprint": encode(bp.to_dict()), "from": "nauvis", "to": "vulcanus", "power": True,
                    "supplies": {platform.AMMO["gun-turret"]: 500}, "research": research}))
                self.assertNotIn("error", setup)
                _step(self.server, 300, timeout=60)
                before = int(self.server.command(hub))
                _step(self.server, 600, timeout=60)
                rate[name] = (before - int(self.server.command(hub))) / 10
            finally:
                self.server.call("flight_teardown")
        self.assertAlmostEqual(rate["none"], 2.5, delta=0.2)
        self.assertGreaterEqual(rate["feed"], 5.0, rate)

    def test_a_reserve_tank_shares_the_thrusters_fill(self):
        # reserve=True: a storage tank on each thruster input joins its line, which has
        # one fill level, so primed through the thruster the tank fills too, and they
        # drain together: thrust follows the reserve. What the tanks hold counts as held,
        # not used. Flown from Nauvis toward Vulcanus, where asteroids are few.
        data = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True, reserve=True).to_dict()
        [flight] = platform.flight_tests(fuel=True, reserve=True)
        fill = ("/sc local s = storage.flight.platform.surface local out = {tank = {}} "
                "for _, t in pairs(s.find_entities_filtered{name = 'storage-tank'}) do "
                "for k, v in pairs(t.get_fluid_contents()) do out.tank[k] = v end end "
                "out.thruster = s.find_entities_filtered{name = 'thruster'}[1].get_fluid_contents() "
                "rcon.print(helpers.table_to_json(out))")
        try:
            setup = self.server.call("flight_setup", json.dumps({
                "blueprint": encode(data), "from": "nauvis", "to": "vulcanus", "power": True,
                "ammo": platform.AMMO, "research": flight.research, "primed": flight.primed,
                "start_speed": flight.start_speed}))
            self.assertNotIn("error", setup)
            primed = json.loads(self.server.command(fill))
            _step(self.server, 1800, timeout=60)
            later = json.loads(self.server.command(fill))
            got = self.server.call("flight_read")
        finally:
            self.server.call("flight_teardown")
        self.assertIs(got["alive"], True, got.get("ended"))
        for k in ("thruster-fuel", "thruster-oxidizer"):
            self.assertAlmostEqual(primed["tank"][k], 25000, delta=1)  # full
            self.assertAlmostEqual(primed["thruster"][k], 1000, delta=1)
            self.assertLess(later["tank"][k], 24000)  # 30 s of thrust came out of it
            self.assertAlmostEqual(later["tank"][k] / 25000, later["thruster"][k] / 1000, delta=0.01)
            self.assertGreaterEqual(got["held"][k], later["tank"][k])

    def test_thrusters_need_empty_space_behind(self):
        # A thruster's exhaust needs empty space behind it (about 88 tiles):
        # with foundation there, the game won't build it, and the platform goes nowhere.
        report = Report(self.server.version)
        flown = run_flight(self.server, self.thrusters(behind=4), Flight("blocked", seconds=10, fuel=True), report)
        self.assertEqual(flown.built, 0)
        self.assertTrue(any("built 0 of 2" in w for w in report.warnings), report.lines())
        self.assertEqual(flown.km, 0)

    def observe_row(self, seconds=120, tweak=None, **params):
        """The observer's groups for an assembly row run as its flow test, past its warmup;
        `tweak` changes the blueprint's entities first."""
        bp = assembly_row.build(**params)
        if tweak:
            for e in bp.entities:
                tweak(e)
        ids = {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id}
        [flow] = assembly_row.flow_tests(**params)
        _ok(self.server.call("flow_setup", json.dumps({"blueprint": encode(bp.to_dict()), "speed": FLOW_SPEED})))
        try:
            _ok(self.server.call("flow_start", json.dumps({
                "feeds": [{"entity": ids[f.entity], "lane": f.lane, "item": f.item, "pooled": False} for f in flow.feed],
                "drains": [ids[d] for d in flow.drain], "fluids": []})))
            _wait_ticks(self.server, int(flow.warmup * 60), timeout=60)
            groups = observe.observe(self.server.rcon, seconds)
            print("\n".join(observe.lines(groups, every=True)))
            return [g for g in groups if g["recipe"] == params["recipe"]]
        finally:
            self.server.call("flow_teardown")

    def test_the_observer_finds_an_overbuilt_row_short_of_ingredients(self):
        # Six circuit machines a side where one belt feeds about four in all.
        [g] = self.observe_row(recipe="electronic-circuit", machines=6)
        self.assertEqual(g["count"], 12)
        self.assertAlmostEqual(g["products"]["electronic-circuit"]["actual"], 5, delta=0.5)
        self.assertAlmostEqual(g["products"]["electronic-circuit"]["rated"], 18)
        self.assertIn("ingredient shortage: the inputs feed about", g["diagnosis"])
        self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None))
        # What it would build instead: a row making what it makes in about four machines, which does.
        [g] = observe.suggest([g])
        s = g["suggestion"]
        print(observe._suggestion_text(g))
        self.assertEqual((s["kind"], s["generator"], s["rows"]), ("build", "assembly_row", 1), s)
        self.assertAlmostEqual(s["target"], 5, delta=0.5)
        self.assertLessEqual(s["machines"], 4)
        bp = assembly_row.build(**s["params"])
        [flow] = assembly_row.flow_tests(**s["params"])
        report = self.run_flow(bp.to_dict(), [dataclasses.replace(flow, expect={s["item"]: s["target"]}, at_least=True)],
                               {e.id: n for n, e in enumerate(bp.entities, start=1) if e.id})
        self.assertTrue(report.ok, report.lines())

    def test_the_observer_models_modules_and_beacons(self):
        [g] = self.observe_row(recipe="automation-science-pack", modules="speed-module-3", beacons="speed-module-3",
                               sides=1, machines=2)
        self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None))
        self.assertGreater(g["crafting_speed"], 0.75 * 2)  # the beacons count
        self.assertAlmostEqual(g["crafting_speed"], g["model_crafting_speed"], places=4)
        self.assertEqual(g["diagnosis"], "at rate")

    def test_the_observer_models_base_effects(self):
        # An EM plant makes 50% more, even of accumulators, whose recipe takes no productivity modules.
        [g] = self.observe_row(recipe="accumulator", machine="electromagnetic-plant", sides=1, machines=2)
        self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None))
        self.assertAlmostEqual(g["products"]["accumulator"]["rated"], 2 * 0.2 * 1.5)
        self.assertEqual(g["diagnosis"], "at rate")

    def test_the_observer_models_mixed_and_partly_filled_slots(self):
        def mixed(e):
            if e.name == "assembling-machine-3":
                e.item_requests = []
                e.request_modules("speed-module-3", range(2))
                e.request_modules("productivity-module-3", [2])
        [g] = self.observe_row(recipe="automation-science-pack", machine="assembling-machine-3",
                               modules="speed-module-3", sides=1, machines=2, tweak=mixed)
        self.assertEqual(g["modules"], "1 productivity-module-3, 2 speed-module-3")
        self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None))
        self.assertAlmostEqual(g["crafting_speed"], 1.25 * (1 + 1 - 0.15), places=4)

    def test_the_observer_models_quality(self):
        def quality(e):
            if e.name == "assembling-machine-3":
                e.quality = "legendary"
                e.item_requests = []
                e.request_modules("speed-module-3", range(4), "epic")
            elif e.name == "beacon":
                e.quality = "rare"
                e.item_requests = []
                e.request_modules("speed-module-2", range(2), "uncommon")
        [g] = self.observe_row(recipe="automation-science-pack", machine="assembling-machine-3",
                               modules="speed-module-3", beacons="speed-module-3", sides=1, machines=2, tweak=quality)
        self.assertEqual((g["quality"], g["modules"]), ("legendary", "4 speed-module-3 (epic)"))
        self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None))
        self.assertAlmostEqual(g["crafting_speed"], g["model_crafting_speed"], places=3)  # the game rounds
        self.assertGreater(g["crafting_speed"], 1.25 * 2.5 * (1 + 4 * 0.5 * 1.9))  # the beacons count too

    def test_flow_expectation_is_a_rate(self):
        data, ids = self.column(furnaces=2)
        [flow] = smelting_column.flow_tests(furnaces=2)
        report = self.run_flow(data, [Flow("too much", flow.feed, flow.drain, {"iron-plate": 2.0})], ids)
        self.assertTrue(any("expected 2/s" in e for e in report.errors), report.lines())

    def test_flow_tests_return_what_they_measured(self):
        # Two stone furnaces per side make 4 x 0.3125 = 1.25 plates/s; every window is kept.
        data, ids = self.column(furnaces=2)
        [flow] = smelting_column.flow_tests(furnaces=2)
        report = Report(self.server.version)
        [ok] = run_flow_tests(self.server, data, [flow], ids, report)
        self.assertEqual(ok.passed, 1)
        self.assertAlmostEqual(ok.rate("iron-plate"), 1.25, delta=0.03 * 1.25)
        [short] = run_flow_tests(self.server, data, [dataclasses.replace(flow, expect={"iron-plate": 2.0}, settle=2)],
                                 ids, report)
        self.assertIsNone(short.passed)
        self.assertEqual(len(short.windows), 2)
        self.assertAlmostEqual(short.rate("iron-plate"), 1.25, delta=0.03 * 1.25)


class Hold(unittest.TestCase):
    """Which windows pass a flow case, on a server that replays rates."""

    def run_rates(self, rates, settle):
        replay = iter(rates)

        class Server:
            def call(self, name, *args):
                return {"ticks": 6000, "counts": {"pack": next(replay) * 100}} if name == "flow_read" else {}

        report = Report("2.1")
        flow = Flow("factory", [], [], {"pack": 0.5}, at_least=True, settle=settle)
        with mock.patch("validator.flow._wait_ticks"), mock.patch("validator.flow.encode", return_value=""):
            [got] = run_flow_tests(Server(), {}, [flow], {}, report)
        return got.passed, len(got.windows), report

    def test_a_burst_does_not_pass(self):
        # Utility science at 0.5/s on the bus, as measured: it settles at 0.478.
        passed, windows, report = self.run_rates([0.441, 0.409, 0.404, 0.407, 0.432, 0.499, 0.467, 0.476], settle=8)
        self.assertEqual((passed, windows), (None, 8))
        self.assertIn("0.476/s, expected at least 0.5/s", report.errors[0])
        self.assertIn("after 8 windows", report.errors[0])

    def test_a_rate_that_holds_for_a_second_window_passes(self):
        self.assertEqual(self.run_rates([0.5, 0.5], settle=4)[:2], (1, 2))
        passed, windows, report = self.run_rates([0.4, 0.5, 0.5], settle=4)
        self.assertEqual((passed, windows, report.errors), (2, 3, []))

    def test_a_rate_reached_in_the_last_window_gets_one_more_to_hold(self):
        self.assertEqual(self.run_rates([0.4, 0.5, 0.5], settle=2)[:2], (2, 3))
        passed, windows, report = self.run_rates([0.4, 0.5, 0.4], settle=2)
        self.assertEqual((passed, windows), (None, 3))
        self.assertIn("after 3 windows", report.errors[0])

    def test_a_case_of_one_window_passes_on_it(self):
        self.assertEqual(self.run_rates([0.5], settle=1)[:2], (1, 1))
        self.assertEqual(self.run_rates([0.4], settle=1)[:2], (None, 1))


@unittest.skipUnless(locate() or os.environ.get("GHOSTWRITER_REQUIRE_FACTORIO"),
                     "no Factorio executable (run `python -m validator.fetch`)")
class AchievementsRepeat(unittest.TestCase):
    def test_the_game_still_answers_as_recorded(self):
        # The RCON gate (tools/observe.py) is built on this; a new game version must re-record it.
        path = FIXTURES / "rcon_achievements.json"
        if not path.exists():
            self.skipTest("no recorded reply (tests/fixtures/rcon_achievements.json)")
        recorded = json.loads(path.read_text())
        from validator.achievements import probe
        self.assertEqual(probe(), recorded)


if __name__ == "__main__":
    unittest.main()
