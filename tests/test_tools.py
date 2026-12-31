"""Run: python -m unittest discover tests"""

import contextlib
import copy
import inspect
import io
import json
import math
import socket
import struct
import tempfile
import threading
import unittest
import warnings
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from draftsman.blueprintable import Blueprint, BlueprintBook, DeconstructionPlanner, UpgradePlanner

from generators import (assembly_row, cell, crusher_row, factory, fluid_block, fluid_row, platform, production,
                        recycler_row, smelting_column)
from generators.gated_requester import build
from tools import layout, pipes, rates
from tools.check import check
from tools.codec import CodecError, decode, encode, root_key
from tools.factorio import data_dir
from tools.library import entries, is_entry, load_book, plan_path, save
from tools.settings import game_settings, known, registry
from validator.server import _free_port
from validator.tests_file import library_tests

FIXTURES = Path(__file__).parent / "fixtures"
# The hand-built string from the planning handoff. Not in library/ until it
# is confirmed in game. Its requester chest uses 2.1 keys (see NOTES.md).
HANDOFF = (FIXTURES / "gated_requester_handoff.txt").read_text()
# Real exports from a 2.1.22 headless server, settings flipped from defaults.
GAME_21 = sorted((FIXTURES / "game-2.1.22").glob("*.txt"))


def generated() -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return build().to_dict()


def errors(data) -> list[str]:
    return [p for p in check(data) if "error" in p.split(": ")[0]]


class Codec(unittest.TestCase):
    def test_round_trip_is_lossless(self):
        data = decode(HANDOFF)
        self.assertEqual(decode(encode(data)), data)

    def test_raw_json_accepted(self):
        import json

        self.assertEqual(decode(json.dumps(decode(HANDOFF))), decode(HANDOFF))

    def test_unknown_version_byte(self):
        with self.assertRaises(CodecError):
            decode("1" + HANDOFF.strip()[1:])


class GatedRequester(unittest.TestCase):
    def test_wires_match_handoff_example(self):
        # Connector IDs checked against defines.wire_connector_id in 2.0.77
        # and 2.1.22 headless servers: input red 1, output red 3, chest red 1.
        self.assertEqual(generated()["blueprint"]["wires"], [[3, 1, 2, 1], [2, 3, 1, 1]])
        self.assertEqual(decode(HANDOFF)["blueprint"]["wires"], [[3, 1, 2, 1], [2, 3, 1, 1]])

    def test_requester_uses_mode_field_2_1_migrates(self):
        chest = generated()["blueprint"]["entities"][0]
        self.assertEqual(chest["control_behavior"], {"circuit_mode_of_operation": 1})

    def test_generated_is_clean(self):
        self.assertEqual(check(generated()), [])


COLUMN_VARIANTS = [
    {},
    {"furnace": "steel-furnace"},
    {"furnace": "electric-furnace"},
    {"furnace": "electric-furnace", "pole": "small-electric-pole"},
    {"pole": "small-electric-pole"},
    {"sides": 1},
    {"recipe": "steel-plate", "belt": "turbo-transport-belt", "furnaces": 3},
    {"furnaces": 1},
    {"furnace": "electric-furnace", "beacons": "speed-module-3", "pole": "small-electric-pole"},
]


def column(**params) -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return smelting_column.build(**params).to_dict()["blueprint"]


def assert_powered(test: unittest.TestCase, bp: dict, label):
    """Every electric entity overlaps a pole's supply area and every pole is on
    one copper network. Independent of how a generator placed them."""
    from draftsman.data import entities as protos

    ents = bp["entities"]
    poles = {e["entity_number"]: e for e in ents if e["name"].endswith("electric-pole")}
    for e in ents:
        p = protos.raw[e["name"]]
        if p.get("energy_source", {}).get("type") != "electric":
            continue
        half = p["collision_box"][1][0]
        test.assertTrue(any(
            all(abs(e["position"][k] - q["position"][k]) < protos.raw[q["name"]]["supply_area_distance"] + half
                for k in "xy")
            for q in poles.values()), (label, e))
    group = {n: n for n in poles}

    def root(n):
        while group[n] != n:
            n = group[n]
        return n

    for a, ca, b, cb in bp.get("wires", []):
        if (ca, cb) != (5, 5):  # pole_copper; others are circuit wires
            test.assertTrue(ca in (1, 2, 3, 4) and cb in (1, 2, 3, 4), (label, a, ca, b, cb))
            continue
        group[root(a)] = root(b)
    test.assertEqual(len({root(n) for n in poles}), 1, label)


class Poles(unittest.TestCase):
    """layout.poles: every powered entity in a supply area, every pole on one network."""

    def assert_one_network(self, pole, placed, powered, allowed):
        from draftsman.data import entities as protos

        p = protos.raw[pole]
        w = math.ceil(2 * p["collision_box"][1][0])
        tiles = [{(x + i, y + j) for i in range(w) for j in range(w)} for x, y in placed]
        self.assertLessEqual(set().union(*tiles), set(allowed))
        self.assertEqual(sum(map(len, tiles)), len(set().union(*tiles)), "poles overlap")
        centres = [(x + w / 2, y + w / 2) for x, y in placed]
        for x, y, h in powered:
            self.assertTrue(any(abs(x - cx) < p["supply_area_distance"] + h and abs(y - cy) < p["supply_area_distance"] + h
                                for cx, cy in centres), (x, y))
        group = {0}
        while True:
            more = {k for k, c in enumerate(centres) if k not in group
                    and any(math.dist(c, centres[g]) <= p["maximum_wire_distance"] for g in group)}
            if not more:
                break
            group |= more
        self.assertEqual(len(group), len(centres), "poles on more than one network")

    def foundry_row(self):
        # Foundries (5x5) both sides of a pipe: inserter columns 1 and 13, two inserters a machine.
        powered, free = [], {1: [], 13: []}
        for y0 in range(0, 30, 5):
            for x in (1, 13):
                powered += [(x + 0.5, y0 + 0.5, 0.15), (x + 0.5, y0 + 1.5, 0.15)]
                free[x] += [y0 + 2, y0 + 3, y0 + 4]
            powered += [(4.5, y0 + 2.5, 2.35), (10.5, y0 + 2.5, 2.35)]
        return powered, free

    def test_inserter_columns_past_wire_reach_join_through_a_bridge(self):
        # 12 tiles apart, past a medium pole's 9: each column is covered on its own and a
        # pole on the free row past the end joins them.
        powered, free = self.foundry_row()
        bridges = {(x, -1) for x in range(2, 13)}
        placed = layout.poles("medium-electric-pole", powered, free, bridges)
        self.assertEqual({x for x, _ in placed} & {1, 13}, {1, 13})
        self.assert_one_network("medium-electric-pole", placed, powered,
                                {(x, y) for x, ys in free.items() for y in ys} | bridges)
        with self.assertRaisesRegex(ValueError, "join"):
            layout.poles("medium-electric-pole", powered, free)

    def test_a_substation_takes_two_free_columns(self):
        powered, _ = self.foundry_row()
        free = {x: list(range(-2, 32)) for x in (6, 7)}  # a two-tile channel down the middle
        placed = layout.poles("substation", powered, free)
        self.assert_one_network("substation", placed, powered, {(x, y) for x, ys in free.items() for y in ys})
        with self.assertRaisesRegex(ValueError, "can't power"):
            layout.poles("substation", powered, {6: list(range(-2, 32))})  # one tile wide: it doesn't fit

    def test_columns_in_reach_keep_shared_rows(self):
        # Assembler rows (3x3) both sides: columns 8 apart share rows, as before.
        powered, free = [], {1: [], 9: []}
        for y0 in range(0, 18, 3):
            for x in (1, 9):
                powered.append((x + 0.5, y0 + 0.5, 0.15))
                free[x] += [y0 + 1, y0 + 2]
            powered += [(3.5, y0 + 1.5, 1.35), (7.5, y0 + 1.5, 1.35)]
        placed = layout.poles("medium-electric-pole", powered, free)
        self.assertEqual(sorted(y for x, y in placed if x == 1), sorted(y for x, y in placed if x == 9))
        self.assert_one_network("medium-electric-pole", placed, powered, {(x, y) for x, ys in free.items() for y in ys})


class SmeltingColumn(unittest.TestCase):
    def test_default_saturates_a_yellow_belt(self):
        # 24 stone furnaces per side fill one 7.5/s lane each: 15 iron-plate/s.
        names = Counter(e["name"] for e in column()["entities"])
        self.assertEqual(names, {"transport-belt": 144, "inserter": 96, "stone-furnace": 48,
                                 "medium-electric-pole": 12})

    def test_furnace_limit_follows_the_belts(self):
        limit = {
            ("stone-furnace", "iron-plate", "transport-belt"): 24,  # output lane: 7.5 / 0.3125
            ("steel-furnace", "iron-plate", "transport-belt"): 12,
            ("electric-furnace", "iron-plate", "transport-belt"): 12,
            ("stone-furnace", "stone-brick", "transport-belt"): 12,  # ore lane: 7.5 / (2 * 0.3125)
            ("steel-furnace", "steel-plate", "transport-belt"): 12,  # ore lane: 7.5 / (5 / 8)
            ("electric-furnace", "stone-brick", "transport-belt"): 12,  # both ore lanes
            ("stone-furnace", "iron-plate", "express-transport-belt"): 72,
        }
        for (furnace, recipe, belt), n in limit.items():
            self.assertEqual(smelting_column.plan(furnace, recipe, belt).limit, n, (furnace, recipe, belt))

    def test_variants_check_clean(self):
        for params in COLUMN_VARIANTS:
            self.assertEqual(check({"blueprint": column(**params)}), [], params)

    def test_every_powered_entity_is_on_one_pole_network(self):
        for params in COLUMN_VARIANTS:
            assert_powered(self, column(**params), params)

    def test_flow_tests_name_built_belts(self):
        for params in COLUMN_VARIANTS:
            bp = smelting_column.build(**params)
            ids = {e.id for e in bp.entities if e.id}
            for flow in smelting_column.flow_tests(**params):
                self.assertLessEqual({f.entity for f in flow.feed} | set(flow.drain), ids, params)

    def test_bad_sides(self):
        with self.assertRaises(ValueError):
            smelting_column.build(sides=3)

    def test_filed_column_is_still_what_build_makes(self):
        # The library copy and its tests file were written from build(); a
        # generator change that alters it needs a refile.
        filed = json.loads((LIBRARY / "smelting" / "smelting-column-48-stone-furnace-iron-plate.json").read_text())
        self.assertEqual({"blueprint": column()}, filed)


class Rates(unittest.TestCase):
    def test_recipe_defaults(self):
        gear = rates.recipe("iron-gear-wheel")  # 2.1 omits the default time and categories
        self.assertEqual((gear.time, gear.categories), (0.5, ("crafting",)))
        self.assertEqual(gear.ingredients, {"iron-plate": 2})
        self.assertEqual(rates.recipe("copper-cable").results, {"copper-cable": 2})

    def test_refuses_fluids_and_wrong_machines(self):
        with self.assertRaisesRegex(ValueError, "fluid"):
            rates.recipe("plastic-bar")
        with self.assertRaisesRegex(ValueError, "can't craft"):
            rates.crafts_per_second("assembling-machine-2", rates.recipe("iron-plate"))

    def test_belts_and_inserters(self):
        self.assertEqual(rates.lane_rate("transport-belt"), 7.5)
        self.assertEqual(rates.lane_rate("turbo-transport-belt"), 30)
        fast = rates.inserter_rate("fast-inserter", "transport-belt", True)
        self.assertGreater(fast, 2 * rates.inserter_rate("inserter", "transport-belt", True))

    def test_handover_rates_are_measured_machine_to_machine(self):
        # From one machine's output straight into another's input (validator.measure --handover).
        fast = rates.handover_rate("fast-inserter")
        self.assertGreater(fast, 2 * rates.handover_rate("inserter"))
        self.assertLess(rates.handover_rate("long-handed-inserter"), fast)
        with self.assertRaisesRegex(ValueError, "no measured"):
            rates.handover_rate("stack-inserter")

    def test_inserter_rates_match_settings_registry_version(self):
        version = json.loads(rates.INSERTER_RATES.read_text())["game_version"]
        self.assertEqual(version, registry()["game_version"])


ROW_VARIANTS = [
    {},
    {"recipe": "copper-cable"},
    {"recipe": "electronic-circuit", "machine": "assembling-machine-1"},
    {"recipe": "electronic-circuit"},  # three input inserters: poles in gap rows
    {"recipe": "inserter", "machine": "assembling-machine-1"},  # three ingredients: second belt
    {"recipe": "iron-gear-wheel", "machine": "assembling-machine-3", "belt": "express-transport-belt"},
    {"sides": 1, "machines": 2},
    {"pole": "small-electric-pole"},
]


def row(**params) -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return assembly_row.build(**params).to_dict()["blueprint"]


class AssemblyRow(unittest.TestCase):
    def test_variants_check_clean_and_are_powered(self):
        for params in ROW_VARIANTS:
            bp = row(**params)
            self.assertEqual(check({"blueprint": bp}), [], params)
            assert_powered(self, bp, params)

    def test_inserters_follow_the_measured_rates(self):
        # Gears in assembling-machine-2: 1.5 crafts/s need 3 iron-plate/s in,
        # more than three basic inserters move with the margin; two fast ones do.
        p = assembly_row.plan()
        self.assertEqual((p.feeders, p.output), ([("fast-inserter", 2)], ("fast-inserter", 1)))
        self.assertEqual(p.limit, 5)  # 5 x 3 plates/s fills both lanes of a yellow belt
        # 2 plates/s: one fast inserter beats three basic ones; forcing basic gives three.
        self.assertEqual(assembly_row.plan(machine="assembling-machine-1").feeders, [("fast-inserter", 1)])
        self.assertEqual(assembly_row.plan(machine="assembling-machine-1", inserter="inserter").feeders,
                         [("inserter", 3)])

    def test_ingredients_spread_over_belts(self):
        p = assembly_row.plan(recipe="inserter", machine="assembling-machine-1")
        self.assertEqual(len(p.lanes), 2)
        self.assertEqual(p.feeders[1][0], "long-handed-inserter")
        self.assertEqual({i for ls in p.lanes for i in ls.values()},
                         {"electronic-circuit", "iron-gear-wheel", "iron-plate"})
        self.assertEqual(assembly_row.plan(recipe="electronic-circuit").gap, 1)

    def test_flow_tests_name_built_belts(self):
        for params in ROW_VARIANTS:
            bp = assembly_row.build(**params)
            ids = {e.id for e in bp.entities if e.id}
            for flow in assembly_row.flow_tests(**params):
                self.assertLessEqual({f.entity for f in flow.feed} | set(flow.drain), ids, params)

    def test_impossible_rows_say_why(self):
        with self.assertRaisesRegex(ValueError, "no input layout"):
            assembly_row.build(recipe="electronic-circuit", machine="assembling-machine-3")
        with self.assertRaisesRegex(ValueError, "fluid"):
            assembly_row.build(recipe="processing-unit")


class RecyclerRow(unittest.TestCase):
    def test_variants_check_clean_and_are_powered(self):
        for params in ({}, {"sides": 1}, {"recipe": "iron-gear-wheel-recycling"},
                       {"beacons": "speed-module-3", "modules": "quality-module-3"},
                       {"belt": "turbo-transport-belt", "research": "inserter-capacity-bonus=7"},
                       {"pole": "small-electric-pole"}):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                bp = recycler_row.build(**params).to_dict()["blueprint"]
            self.assertEqual(check({"blueprint": bp}), [], params)
            assert_powered(self, bp, params)

    def test_a_scrap_row_sizes_to_its_results_lane(self):
        # 2.5 crafts/s a recycler, 0.6 results a craft at the mean: a yellow lane takes 5 a side.
        p = recycler_row.plan()
        self.assertEqual(p.feeder, ("fast-inserter", 2))
        self.assertAlmostEqual(p.crafts, 2.5)
        self.assertEqual((p.limit, p.machines), (5, 5))
        self.assertAlmostEqual(sum(p.rates().values()), 15)
        self.assertAlmostEqual(p.rates()["iron-gear-wheel"], 5)
        self.assertEqual(p.product, "iron-gear-wheel")
        self.assertIn("iron-gear-wheel 5/s", recycler_row.build().description)

    def test_gear_recycling_gives_back_the_mean_plates_its_inserters_feed(self):
        # 16 crafts/s rated: two fast inserters feed what they can, half a plate a gear back.
        p = recycler_row.plan(recipe="iron-gear-wheel-recycling")
        fed = 2 * rates.recycler_feed_rate("fast-inserter", "transport-belt")
        self.assertAlmostEqual(p.crafts, fed)
        self.assertEqual(p.limit, 2)  # 2 x 2.8 plates/s in a 7.5/s lane
        self.assertEqual(list(p.rates()), ["iron-plate"])
        self.assertAlmostEqual(p.rates()["iron-plate"], 2 * 2 * fed * 0.5)

    def test_the_results_lane_binds_past_its_limit(self):
        p = recycler_row.plan(machines=8)
        self.assertAlmostEqual(sum(p.rates().values()), 2 * rates.lane_rate("transport-belt"))

    def test_a_recycler_past_its_lane_crafts_at_what_the_lane_takes(self):
        # A roboport gives back 33.75 at the mean: 4.8 crafts/s rated (speed modules), 54/s past a 30/s lane,
        # so it crafts 30 / 33.75 a second, one recycler a side, one inserter feeding it.
        params = {"recipe": "roboport-recycling", "belt": "turbo-transport-belt", "modules": "speed-module-3",
                  "research": "inserter-capacity-bonus=7"}
        p = recycler_row.plan(**params)
        self.assertAlmostEqual(p.rated, 4.8)
        self.assertAlmostEqual(p.crafts, 30 / 33.75)
        self.assertEqual((p.limit, p.machines, p.feeder[1]), (1, 1, 1))
        self.assertAlmostEqual(sum(p.rates().values()), 60)
        self.assertIn("each recycler crafts 0.889 of its 4.8/s", recycler_row.build(**params).description)
        # A yellow lane: 2 plates an iron chest, 3.75 chests/s.
        self.assertAlmostEqual(recycler_row.plan(recipe="iron-chest-recycling").crafts, 3.75)
        # Each waits holding up to a stack of each result, which the window and bands make room for:
        # two stacks of 100 steel (the product) within 3% of 20/s take 333 s, two of 200 circuits 6% of it.
        [flow] = recycler_row.flow_tests(**params)
        self.assertAlmostEqual(flow.window, 2 * 100 / (0.03 * 20))
        self.assertAlmostEqual(flow.tolerances["advanced-circuit"], 0.06, delta=0.01)  # and its spread
        self.assertFalse(recycler_row.plan().lane_bound)

    def test_flow_tests_expect_every_result_within_its_spread(self):
        bp = recycler_row.build()
        [flow] = recycler_row.flow_tests()
        self.assertLessEqual({f.entity for f in flow.feed} | set(flow.drain), {e.id for e in bp.entities if e.id})
        self.assertEqual(set(flow.expect) | {"holmium-ore"}, set(rates.recipe_any("scrap-recycling", True).results))
        # The commonest result is held closest; rarer ones get a wider band, never under 3%.
        tol = flow.tolerances
        self.assertLess(tol["iron-gear-wheel"], tol["steel-plate"])
        self.assertGreaterEqual(min(tol.values()), 0.03)
        self.assertLessEqual(max(tol.values()), 0.5)

    def test_refuses_what_a_recycler_cant_do(self):
        with self.assertRaisesRegex(ValueError, "recycler can't craft"):
            recycler_row.plan(recipe="iron-gear-wheel")


class CrusherRow(unittest.TestCase):
    def test_variants_check_clean_and_are_powered(self):
        for params in ({}, {"sides": 1}, {"recipe": "metallic-asteroid-reprocessing"},
                       {"recipe": "advanced-metallic-asteroid-crushing", "modules": "productivity-module-3"},
                       {"belt": "turbo-transport-belt", "research": "inserter-capacity-bonus=7", "productivity": 0.3},
                       {"modules": "speed-module-3"}, {"pole": "small-electric-pole"},
                       {"recipe": "metallic-asteroid-reprocessing", "beacons": "speed-module-3"},
                       {"beacons": "speed-module-3", "modules": "productivity-module-3", "sides": 1},
                       {"recipe": "metallic-asteroid-reprocessing", "beacons": "speed-module-3",
                        "pole": "small-electric-pole"}):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                bp = crusher_row.build(**params).to_dict()["blueprint"]
            self.assertEqual(check({"blueprint": bp}), [], params)
            assert_powered(self, bp, params)

    def test_crushing_counts_its_returned_chunk_at_its_mean(self):
        # 20 ore and 0.3 chunks a craft, 0.5 crafts/s: more than three inserters move without research,
        # so three of the fastest take out what they can and the crusher crafts at that.
        p = crusher_row.plan()
        self.assertEqual(p.recipe.results, {"iron-ore": 20, "metallic-asteroid-chunk": 0.3})
        self.assertEqual(p.feeder, ("inserter", 1))
        self.assertEqual(p.output, ("fast-inserter", 3))  # bulk is no faster with one item a hand
        self.assertAlmostEqual(p.crafts, 3 * rates.inserter_rate("fast-inserter", "transport-belt", False) / 20.3)
        self.assertTrue(p.output_bound)
        self.assertEqual(p.product, "iron-ore")
        self.assertIn("iron-ore", crusher_row.build().description)

    def test_reprocessing_shares_one_draw_between_three_chunks(self):
        p = crusher_row.plan(recipe="metallic-asteroid-reprocessing")
        for chunk, mean in (("metallic", 0.4), ("carbonic", 0.2), ("oxide", 0.2)):
            self.assertAlmostEqual(p.recipe.results[f"{chunk}-asteroid-chunk"], mean)
        self.assertAlmostEqual(p.crafts, 0.5)
        self.assertFalse(p.output_bound)
        self.assertEqual(p.limit, 15)  # 0.4 results/s a crusher in 85% of a 7.5/s lane
        # One crusher whose own three inserters fill a lane still gets a row.
        self.assertEqual(crusher_row.plan().limit, 1)

    def test_research_productivity_makes_more_up_to_the_cap(self):
        made = crusher_row.plan(recipe="advanced-metallic-asteroid-crushing", productivity=0.3).recipe.results
        self.assertAlmostEqual(made["iron-ore"], 13)
        # The returned chunk is ignored by stats, so by productivity too (its default): no bonus chunks.
        self.assertAlmostEqual(made["metallic-asteroid-chunk"], 0.1)
        capped = crusher_row.plan(recipe="advanced-metallic-asteroid-crushing", productivity=5).recipe.results
        self.assertAlmostEqual(capped["copper-ore"], 16)  # +300% at most

    def test_chunks_move_one_a_swing_whatever_the_research(self):
        # A chunk stacks to 1, so a researched hand still holds one: chunks move at the rates without research.
        p = crusher_row.plan(belt="turbo-transport-belt", research="inserter-capacity-bonus=7")
        inserter, k = p.output
        per_craft = (20 / rates.inserter_rate(inserter, p.belt, False, p.research)
                     + 0.3 / rates.inserter_rate(inserter, p.belt, False))
        self.assertLessEqual(p.crafts * per_craft, k * crusher_row.MARGIN + 1e-9)

    def test_flow_tests_expect_every_result_within_its_spread(self):
        bp = crusher_row.build(recipe="metallic-asteroid-reprocessing")
        [flow] = crusher_row.flow_tests(recipe="metallic-asteroid-reprocessing")
        self.assertLessEqual({f.entity for f in flow.feed} | set(flow.drain), {e.id for e in bp.entities if e.id})
        self.assertEqual(set(flow.expect), {"metallic-asteroid-chunk", "carbonic-asteroid-chunk",
                                            "oxide-asteroid-chunk"})
        self.assertLess(flow.tolerances["metallic-asteroid-chunk"], flow.tolerances["oxide-asteroid-chunk"])
        [flow] = crusher_row.flow_tests(productivity=0.3)
        self.assertEqual(flow.productivity, {"metallic-asteroid-crushing": 0.3})
        self.assertEqual(flow.tolerances["iron-ore"], 0.03)

    def test_refuses_what_a_crusher_row_cant_do(self):
        with self.assertRaisesRegex(ValueError, "crusher can't craft"):
            crusher_row.plan(recipe="iron-gear-wheel")

    def test_beacons_outside_the_input_belts_reach_every_crusher_alike(self):
        # A beacon column beside each input belt, one beacon by each crusher and one past each end:
        # every crusher takes three, the row crafting and drawing for them.
        r = rates.recipe_any("metallic-asteroid-reprocessing", means=True)
        p = crusher_row.plan(recipe=r.name, beacons="speed-module-3")
        self.assertEqual(p.beacons_per_machine, 3)
        self.assertAlmostEqual(p.rated, rates.crafts_per_second("crusher", r, "", "speed-module-3", 3))
        self.assertGreater(p.crafts, crusher_row.plan(recipe=r.name).crafts * 3)
        bp = crusher_row.build(recipe=r.name, beacons="speed-module-3")
        beacons = [(e.tile_position["x"] + 1.5, e.tile_position["y"] + 1.5)
                   for e in bp.entities if e.name == "beacon"]
        crushers = [(e.tile_position["x"] + 1, e.tile_position["y"] + 1.5) for e in bp.entities if e.name == "crusher"]
        self.assertEqual(len(beacons), p.sides * (p.machines + 2))
        self.assertEqual({layout.beacons_reaching(c, (0.7, 1.2), beacons) for c in crushers}, {3})
        plain = crusher_row.plan(recipe=r.name, machines=p.machines)
        self.assertGreater(p.watts(), plain.watts() + len(beacons) * rates.beacon_watts())
        # Beaconed past its turbo lane, a crusher crafts at what three inserters side by side put on it.
        t = crusher_row.plan(belt="turbo-transport-belt", research="inserter-capacity-bonus=7", beacons="speed-module-3")
        self.assertAlmostEqual(t.crafts, crusher_row.FILL["turbo-transport-belt"] * 30 / 20.3)
        # Crushing allows productivity (reprocessing doesn't): modules the beacons speed up again.
        c = rates.recipe_any("metallic-asteroid-crushing", means=True)
        q = crusher_row.plan(modules="productivity-module-3", beacons="speed-module-3")
        self.assertAlmostEqual(q.rated, rates.crafts_per_second("crusher", c, "productivity-module-3",
                                                                "speed-module-3", 3))
        self.assertAlmostEqual(q.recipe.results["iron-ore"], 20 * 1.2)




CELL_VARIANTS = [
    {},  # copper cable straight into electronic circuits, assembling machine 2
    {"recipe": "inserter", "producer": "iron-gear-wheel"},  # circuits and iron on the belt, gears handed over
    {"recipe": "transport-belt", "producer": "iron-gear-wheel", "sides": 1, "consumers": 2},  # iron on both lanes
    {"recipe": "advanced-circuit", "producer": "copper-cable", "belts": 2},  # copper near; circuits, plastic far
    {"recipe": "engine-unit", "producer": "iron-gear-wheel", "sides": 1, "belts": 2},  # iron near; steel, pipes far
]
# An inserter's blueprint direction is the side it picks up from (NOTES.md): pickup, then drop.
REACH = {0: ((0, -1), (0, 1)), 4: ((1, 0), (-1, 0)), 8: ((0, 1), (0, -1)), 12: ((-1, 0), (1, 0))}


def cell_bp(**params) -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return cell.build(**params).to_dict()["blueprint"]


def inserter_ends(bp: dict):
    """(inserter, entity it picks from, entity it drops into) for each inserter, by covered tile."""
    from tools.density import footprint

    at = {t: e for e in bp["entities"] for t in footprint(e)}
    for e in bp["entities"]:
        if e["name"].endswith("inserter"):
            x, y = math.floor(e["position"]["x"]), math.floor(e["position"]["y"])
            (px, py), (dx, dy) = REACH[e.get("direction", 0)]
            k = 2 if e["name"] == "long-handed-inserter" else 1  # it reaches two tiles each way
            yield e, at.get((x + k * px, y + k * py)), at.get((x + k * dx, y + k * dy))


class Cell(unittest.TestCase):
    def test_the_chain_follows_the_recipe_ratio(self):
        # Assembling machine 2 makes 3 cable/s and a circuit machine uses 4.5: a producer at
        # each end of the chain and between every two consumers, which hand over by inserter.
        p = cell.plan(consumers=2)
        self.assertEqual(p.chain.count("P") - p.chain.count("C"), 1)
        self.assertTrue(all(a != b for a, b in zip(p.chain, p.chain[1:])))
        made = p.chain.count("P") * p.p_crafts * p.producer.results["copper-cable"]
        used = p.chain.count("C") * p.c_crafts * p.consumer.ingredients["copper-cable"]
        self.assertGreaterEqual(made, used - 1e-9)
        self.assertEqual(p.lanes, {"left": "copper-plate", "right": "iron-plate"})
        self.assertEqual(cell.plan(recipe="transport-belt", producer="iron-gear-wheel").lanes,
                         {"left": "iron-plate", "right": "iron-plate"})

    def test_longer_chains_join_groups_and_belts_carry_what_consumers_draw(self):
        # Three circuit consumers: a group of two and a group of one, five producers,
        # whose 7.5 copper plates/s just fill a yellow lane.
        self.assertEqual(cell.plan(consumers=3).chain, "PCPCPPCP")
        # A gear machine makes ten times what a red science machine uses: one producer
        # between each two consumers, drawing only what they take, so the belt carries more.
        p = cell.plan(recipe="automation-science-pack", producer="iron-gear-wheel")
        self.assertGreater(p.chain.count("C"), 4)
        self.assertEqual(p.chain.count("C"), 2 * p.chain.count("P"))

    def test_variants_check_clean_powered_and_unoverlapped(self):
        from tools.density import footprint

        for params in CELL_VARIANTS:
            bp = cell_bp(**params)
            self.assertEqual(check({"blueprint": bp}), [], params)
            assert_powered(self, bp, params)
            tiles = [t for e in bp["entities"] for t in footprint(e)]
            self.assertEqual(len(tiles), len(set(tiles)), params)

    def test_every_inserter_joins_what_it_should(self):
        for params in CELL_VARIANTS:
            p = cell.plan(**params)
            bp = cell_bp(**params)
            seen = Counter()
            for e, src, dst in inserter_ends(bp):
                self.assertIsNotNone(src, (params, e))
                self.assertIsNotNone(dst, (params, e))
                kinds = (src.get("recipe") or src["name"], dst.get("recipe") or dst["name"])
                if kinds == (p.producer.name, p.consumer.name):
                    seen["handover"] += 1
                elif dst.get("recipe") and src["name"] == p.belt:
                    seen["feed"] += 1
                elif kinds == (p.consumer.name, p.belt):
                    seen["out"] += 1
                else:
                    self.fail((params, "an inserter joins", kinds))
            consumers = p.sides * p.chain.count("C")
            self.assertGreaterEqual(seen["handover"], consumers, params)  # every consumer gets the item
            self.assertEqual(seen["out"], consumers * p.output[1], params)

    def test_flow_tests_name_built_belts(self):
        for params in CELL_VARIANTS:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ids = {e.id for e in cell.build(**params).entities if e.id}
            for flow in cell.flow_tests(**params):
                self.assertLessEqual({f.entity for f in flow.feed} | set(flow.drain), ids, params)
                p = cell.plan(**params)
                self.assertAlmostEqual(flow.expect[p.product], p.sides * p.per_side)

    def test_a_second_belt_takes_the_consumers_other_items(self):
        # Three items don't fit one belt's two lanes: with belts=2 the producer's ingredients stay
        # on the near belt, the consumer's others go on a far one, reached by long-handed inserters.
        p = cell.plan(recipe="advanced-circuit", producer="copper-cable", belts=2)
        self.assertEqual(p.lanes, {"left": "copper-plate", "right": "copper-plate"})
        self.assertEqual(p.far, {"left": "electronic-circuit", "right": "plastic-bar"})
        self.assertEqual(p.feeders["C"][0], "long-handed-inserter")
        self.assertIn(p.feeders["P"][0], cell.REGULAR)
        engine = cell.plan(recipe="engine-unit", producer="iron-gear-wheel", belts=2)
        self.assertEqual((engine.lanes["left"], set(engine.far.values())), ("iron-plate", {"steel-plate", "pipe"}))
        # Two items still fit one belt, as before, whatever belts allows.
        self.assertEqual(cell.plan().far, {})
        self.assertEqual(cell.plan(recipe="inserter", producer="iron-gear-wheel", belts=2).far, {})

    def test_impossible_cells_say_why(self):
        with self.assertRaisesRegex(ValueError, "doesn't use"):
            cell.plan(recipe="iron-gear-wheel", producer="copper-cable")
        with self.assertRaisesRegex(ValueError, "fluid"):
            cell.plan(recipe="processing-unit", producer="electronic-circuit")
        with self.assertRaisesRegex(ValueError, "items on one input belt .* belts=2 adds a second"):
            cell.plan(recipe="engine-unit", producer="iron-gear-wheel")  # steel, pipes and iron: belts=1
        with self.assertRaisesRegex(ValueError, "belts is 1 or 2"):
            cell.plan(belts=3)
        with self.assertRaisesRegex(ValueError, "takes 3 items"):
            cell.plan(recipe="assembling-machine-2", producer="iron-gear-wheel", belts=2)  # steel, circuits, machines

    def test_ingredients_per_craft_count_what_the_producers_use(self):
        # A circuit takes 3 cable, which take 1.5 copper plates.
        self.assertEqual(cell.ingredients(), {"iron-plate": 1, "copper-plate": 1.5})


FLUID_VARIANTS = [
    {},  # plastic: coal through a long-handed inserter, petroleum gas from the pipe
    {"recipe": "battery", "machines": 3},
    {"recipe": "explosives"},
    {"recipe": "processing-unit", "machines": 2},  # assembling-machine-2, gap rows for poles
    {"recipe": "solid-fuel-from-light-oil", "sides": 1, "machines": 2},
]


def fluid(**params) -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return fluid_row.build(**params).to_dict()["blueprint"]


class FluidRow(unittest.TestCase):
    def test_variants_check_clean_and_are_powered(self):
        for params in FLUID_VARIANTS:
            bp = fluid(**params)
            self.assertEqual(check({"blueprint": bp}), [], params)
            assert_powered(self, bp, params)

    def test_machines_face_the_pipe(self):
        # Chemical plant inputs are on its north face: turned east on the left, west on the right.
        bp = fluid()
        (pipe_x,) = {e["position"]["x"] for e in bp["entities"] if e["name"] == "pipe"}
        plants = [e for e in bp["entities"] if e["name"] == "chemical-plant"]
        self.assertEqual({e["direction"] for e in plants if e["position"]["x"] < pipe_x}, {4})
        self.assertEqual({e["direction"] for e in plants if e["position"]["x"] > pipe_x}, {12})

    def test_product_belt_carries_only_the_product(self):
        p = fluid_row.plan()
        self.assertEqual((p.near, p.far), (None, ["coal"]))
        self.assertEqual(p.feeders[1][0], "long-handed-inserter")
        self.assertEqual((p.fluid, p.fluid_rate), ("petroleum-gas", 120))  # 6 plants x 1 craft/s x 20

    def test_full_lanes_get_fast_outputs(self):
        # 15 explosives plants per side fill a yellow lane; basic inserters fall short there.
        self.assertEqual(fluid_row.plan(recipe="explosives").output[0], "fast-inserter")
        self.assertEqual(fluid_row.plan(recipe="explosives", machines=5).output[0], "inserter")

    def test_flow_tests_name_built_entities(self):
        for params in FLUID_VARIANTS:
            bp = fluid_row.build(**params)
            ids = {e.id for e in bp.entities if e.id}
            for flow in fluid_row.flow_tests(**params):
                named = {f.entity for f in flow.feed} | set(flow.drain) | {f.entity for f in flow.fluids}
                self.assertLessEqual(named, ids, params)

    def test_refuses_what_one_pipe_cant_do(self):
        with self.assertRaisesRegex(ValueError, "exactly one fluid"):
            fluid_row.plan(recipe="sulfur")  # water and petroleum gas
        with self.assertRaisesRegex(ValueError, "is a fluid"):
            fluid_row.plan(recipe="sulfuric-acid")  # a fluid product

    def test_too_many_solids_says_so(self):
        with self.assertRaisesRegex(ValueError, r"no layout fits \(4 solid ingredients, .* carry 3\)"):
            fluid_row.plan(recipe="supercapacitor", machine="electromagnetic-plant", belt="turbo-transport-belt")


def pipe_networks(bp: dict) -> dict:
    return pipes.networks(bp)


BLOCK_VARIANTS = [
    {},  # heavy oil cracking: water and heavy oil north, light oil south
    {"recipe": "light-oil-cracking"},
    {"recipe": "lubricant"},
    {"recipe": "advanced-oil-processing"},  # three outputs north, two inputs south
    {"recipe": "sulfur"},  # two fluids in, sulfur out on belts
    {"recipe": "sulfuric-acid", "machines": 3},  # items in on belts, a belt per machine
    {"recipe": "sulfuric-acid", "belt": "fast-transport-belt"},  # a belt per two machines
]


def block(**params) -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return fluid_block.build(**params).to_dict()["blueprint"]


class FluidBlock(unittest.TestCase):
    def test_a_fluid_both_in_and_out_is_fed_on_its_input_side(self):
        # Coal liquefaction takes heavy oil in on the south and makes more on the north.
        (flow,) = fluid_block.flow_tests(recipe="coal-liquefaction", machines=2)
        sinks = {(f.entity, f.sink) for f in flow.fluids if f.fluid == "heavy-oil"}
        self.assertEqual(sinks, {("south_heavy-oil", False), ("north_heavy-oil", True)})
        # The game's statistics leave out the 25 heavy oil a craft takes back (ignored_by_stats).
        self.assertAlmostEqual(flow.expect["heavy-oil"], 2 * 0.2 * 65)

    def test_variants_check_clean_and_are_powered(self):
        for params in BLOCK_VARIANTS:
            bp = block(**params)
            self.assertEqual(check({"blueprint": bp}), [], params)
            assert_powered(self, bp, params)

    def test_every_pipe_network_carries_one_fluid(self):
        # Each machine connection names its fluid; a network reaching two fluids would mix them.
        for params in BLOCK_VARIANTS:
            p = fluid_block.plan(**{k: v for k, v in params.items()})
            bp = block(**params)
            nets = pipe_networks(bp)
            fluids = {}
            for e in bp["entities"]:
                if e["name"] != p.machine:
                    continue
                x0 = int(e["position"]["x"] - p.size / 2)
                for side, conns in p.sides.items():
                    row = -1 if side == "north" else p.size
                    for offset, fluid in conns:
                        tile = (x0 + offset, row)
                        self.assertIn(tile, nets, (params, side, fluid))
                        fluids.setdefault(nets[tile], set()).add(fluid)
            self.assertTrue(all(len(f) == 1 for f in fluids.values()), (params, fluids))
            # And one network per fluid line, all machines on it.
            self.assertEqual(len(fluids), len(p.fluids("north")) + len(p.fluids("south")), params)

    def test_fluids_go_to_boxes_in_recipe_order(self):
        p = fluid_block.plan(recipe="sulfur")  # water, then petroleum gas
        self.assertEqual(p.sides["north"], [(0, "water"), (2, "petroleum-gas")])
        p = fluid_block.plan(recipe="advanced-oil-processing")
        self.assertEqual(p.sides["south"], [(1, "water"), (3, "crude-oil")])
        self.assertEqual([f for _, f in p.sides["north"]], ["heavy-oil", "light-oil", "petroleum-gas"])

    def test_belts_share_or_not(self):
        self.assertEqual(fluid_block.plan(recipe="sulfuric-acid").per_belt, 1)  # 10 sulfur/s > a yellow lane
        self.assertEqual(fluid_block.plan(recipe="sulfuric-acid", belt="fast-transport-belt").per_belt, 2)
        self.assertEqual(fluid_block.plan(recipe="sulfur").item_out, "sulfur")

    def test_flow_tests_name_built_entities(self):
        for params in BLOCK_VARIANTS:
            bp = fluid_block.build(**params)
            ids = {e.id for e in bp.entities if e.id}
            for flow in fluid_block.flow_tests(**params):
                named = {f.entity for f in flow.feed} | set(flow.drain) | {f.entity for f in flow.fluids}
                self.assertLessEqual(named, ids, params)

class Production(unittest.TestCase):
    def test_a_producer_only_one_row_uses_fuses_into_a_cell_with_it(self):
        # Cable goes only into circuits: one cell hands it over, and the inputs don't change.
        steps, inputs = production.solve("electronic-circuit", 5)
        fused = production.fuse(steps, "electronic-circuit", "transport-belt")
        self.assertEqual([(s.generator, s.item) for s in fused], [("cell", "electronic-circuit")])
        self.assertEqual(fused[0].params["producer"], "copper-cable")
        self.assertGreaterEqual(fused[0].rows * fused[0].rate, 5 * production.SLACK - 1e-9)
        # Gears go into red science only: fused. In green science they go into inserters and
        # belts, so they stay a row, while cable still fuses into the circuits for the inserters.
        red = production.fuse(production.solve("automation-science-pack", 1)[0], "automation-science-pack",
                              "transport-belt")
        self.assertEqual([(s.generator, s.params.get("producer")) for s in red], [("cell", "iron-gear-wheel")])
        green = production.fuse(production.solve("logistic-science-pack", 1)[0], "logistic-science-pack",
                                "transport-belt")
        kinds = {s.item: (s.generator, s.params.get("producer")) for s in green}
        self.assertEqual(kinds["iron-gear-wheel"], ("assembly_row", None))
        self.assertEqual(kinds["electronic-circuit"], ("cell", "copper-cable"))
        self.assertNotIn("copper-cable", kinds)

    def test_a_shared_product_fuses_into_each_consumer_that_takes_a_cell(self):
        def consumed(s, product):  # what a step's demand takes of a product
            r = rates.recipe_any(s.params["recipe"])
            return s.demand * r.ingredients.get(product, 0) / r.results[s.item]

        # Cable feeds circuits and advanced circuits, the factory's product. Advanced circuits
        # can't take a cell (plastic, circuits and copper on one belt), so they keep a cable row
        # sized for their share; the circuits take theirs in a cell.
        steps, inputs = production.solve("advanced-circuit", 1)
        single = production.fuse(steps, "advanced-circuit", "transport-belt")
        self.assertNotIn("cell", [s.generator for s in single])  # cable has two users
        shared = production.fuse(steps, "advanced-circuit", "transport-belt", shared=True)
        kinds = {s.item: s for s in shared}
        self.assertEqual((kinds["electronic-circuit"].generator, kinds["electronic-circuit"].params["producer"]),
                         ("cell", "copper-cable"))
        cable = kinds["copper-cable"]
        self.assertEqual(cable.generator, "assembly_row")
        before = {s.item: s for s in steps}
        left = consumed(before["advanced-circuit"], "copper-cable")
        self.assertAlmostEqual(cable.demand, left)  # the rest of the demand, the old way
        self.assertAlmostEqual(cable.demand + consumed(before["electronic-circuit"], "copper-cable"),
                               before["copper-cable"].demand)  # the shares add up
        self.assertGreaterEqual(cable.rows * cable.rate, left * production.SLACK - 1e-9)  # slack kept
        # Gears feed inserters and belts in green science: both take a cell, so no gear row is left.
        green = production.fuse(production.solve("logistic-science-pack", 1)[0], "logistic-science-pack",
                                "transport-belt", shared=True)
        kinds = {s.item: (s.generator, s.params.get("producer")) for s in green}
        self.assertNotIn("iron-gear-wheel", kinds)
        self.assertEqual(kinds["inserter"], ("cell", "iron-gear-wheel"))
        self.assertEqual(kinds["transport-belt"], ("cell", "iron-gear-wheel"))
        # Where a product has one user, it fuses as before.
        self.assertEqual([(s.generator, s.params.get("producer")) for s in production.fuse(
            production.solve("electronic-circuit", 5)[0], "electronic-circuit", "transport-belt", shared=True)],
            [("cell", "copper-cable")])

    def test_an_item_only_supplied_is_refused_with_what_would_make_it(self):
        # Steel without smelt=1 was an input to supply, so the "factory" was a belt
        # carrying it through, and the compact layout crashed on no rows at all.
        for item, kw, why in (("steel-plate", {}, "smelt=1"), ("iron-plate", {}, "smelt=1"),
                              ("petroleum-gas", {}, "oil=1"), ("iron-gear-wheel", {"raw": "iron-gear-wheel"}, "raw="),
                              ("iron-ore", {}, "no recipe")):
            with self.subTest(item), self.assertRaisesRegex(ValueError, why):
                production.solve(item, 1, **kw)
        steps, _ = production.solve("steel-plate", 1, smelt=1)
        self.assertEqual(steps[-1].item, "steel-plate")

    def test_green_circuits(self):
        steps, inputs = production.solve("electronic-circuit", 5)
        self.assertEqual(inputs, {"iron-plate": 5, "copper-plate": 7.5})
        self.assertEqual([(s.item, s.demand) for s in steps], [("copper-cable", 15), ("electronic-circuit", 5)])
        for s in steps:
            self.assertGreaterEqual(s.rows * s.rate, s.demand, s)

    def test_rows_cover_demand_and_respect_the_tier(self):
        for item, rate, kw in (("inserter", 2, {}), ("transport-belt", 15, {}), ("advanced-circuit", 1, {}),
                               ("electronic-circuit", 5, {"machine": "assembling-machine-1"})):
            steps, _ = production.solve(item, rate, **kw)
            allowed = production.MACHINES[production.MACHINES.index(kw.get("machine", "assembling-machine-2")):]
            for s in steps:
                self.assertGreaterEqual(s.rows * s.rate + 1e-9, s.demand, (item, s))
                self.assertIn(s.params["machine"], allowed + ("chemical-plant",), (item, s))

    def test_inputs(self):
        _, inputs = production.solve("advanced-circuit", 1)  # plastic is made from petroleum gas and coal
        self.assertNotIn("plastic-bar", inputs)
        self.assertIn("petroleum-gas", inputs)
        steps, inputs = production.solve("electronic-circuit", 5, smelt=1)
        self.assertEqual(inputs, {"iron-ore": 5, "copper-ore": 7.5})
        self.assertEqual(steps[0].generator, "smelting_column")
        steps, inputs = production.solve("electronic-circuit", 5, raw="copper-cable")
        self.assertEqual(inputs, {"iron-plate": 5, "copper-cable": 15})
        self.assertEqual([s.item for s in steps], ["electronic-circuit"])

    def test_book_matches_parts(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            data = production.build(item="inserter", rate=2).to_dict()
        children = data["blueprint_book"]["blueprints"]
        self.assertEqual(len(children), len(production.parts(item="inserter", rate=2)))
        self.assertEqual(errors(data), [])

    def test_fluid_recipes_get_fluid_rows(self):
        steps, inputs = production.solve("advanced-circuit", 1)
        self.assertEqual({s.item: s.generator for s in steps}["plastic-bar"], "fluid_row")
        self.assertEqual((inputs["petroleum-gas"], inputs["coal"]), (20, 1))
        _, inputs = production.solve("processing-unit", 0.5)
        self.assertEqual(inputs["water"], 8.75)  # sulfur and acid made here: 0.25 x 30/2 + 2.5 x 100/50

    def test_long_book_descriptions_fit_the_game(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            data = production.build(item="flying-robot-frame", rate=0.2).to_dict()
        self.assertEqual(errors(data), [])
        self.assertIn("Supply", data["blueprint_book"]["description"])

    def test_oil_block_tiles_are_measured(self):
        # Bounding-box areas at 1 and 3 machines (2.1.23 / Draftsman 4.0.1): basic 48, 128;
        # advanced 90, 240; cracking 32, 80.
        self.assertEqual(production._tiles("basic-oil-processing"), (40, 8))
        self.assertEqual(production._tiles("advanced-oil-processing"), (75, 15))
        self.assertEqual(production._tiles("heavy-oil-cracking"), (24, 8))

    def test_oil_balance(self):
        # oil=advanced is the old fixed chain: 10 plastic/s needs 100 petroleum gas/s, refining
        # 100/97.5 crafts/s with all heavy and light oil cracked down; water and crude follow.
        steps, inputs = production.solve("plastic-bar", 10, oil="advanced")
        self.assertAlmostEqual(inputs["crude-oil"], 100 * 100 / 97.5, places=6)
        self.assertAlmostEqual(inputs["water"], 135.897, places=3)
        self.assertEqual([s.item for s in steps[:3]],
                         ["advanced-oil-processing", "heavy-oil-cracking", "light-oil-cracking"])
        self.assertEqual(steps[0].params["machines"], 6)  # 1.03 crafts/s at 0.2 per refinery

    def test_oil_picks_basic_for_petroleum_only(self):
        # Fewer tiles: 12 basic refineries (488 tiles) against advanced with cracking (649).
        steps, inputs = production.solve("plastic-bar", 10, oil=1)
        self.assertEqual([(s.item, s.params["machines"]) for s in steps if s.generator == "fluid_block"
                          and s.item in production.RECIPES[1]], [("basic-oil-processing", 12)])
        self.assertAlmostEqual(inputs["crude-oil"], 100 * 100 / 45, places=3)
        self.assertNotIn("water", inputs)
        steps, _ = production._oil({"heavy-oil": 0, "light-oil": 0, "petroleum-gas": 3})
        self.assertEqual([(s.item, s.params["machines"]) for s in steps], [("basic-oil-processing", 1)])

    def test_oil_picks_advanced_for_mixed_demand(self):
        steps, _ = production._oil({"heavy-oil": 5, "light-oil": 20, "petroleum-gas": 20})
        self.assertEqual([(s.item, s.params["machines"]) for s in steps],
                         [("advanced-oil-processing", 2), ("heavy-oil-cracking", 1)])

    def test_oil_plans_balance(self):
        # Independent of the solver: recompute net oil from the recipes and the planned crafts.
        from tools import rates

        cases = [({"heavy-oil": 0, "light-oil": 0, "petroleum-gas": p}, oil) for p in (3, 100) for oil in (1, "advanced")]
        cases += [({"heavy-oil": 20, "light-oil": 0, "petroleum-gas": 0}, 1),  # lubricant
                  ({"heavy-oil": 0, "light-oil": 30, "petroleum-gas": 0}, 1),  # light oil only: basic can't
                  ({"heavy-oil": 5, "light-oil": 20, "petroleum-gas": 20}, 1),
                  ({"heavy-oil": 0, "light-oil": 0, "petroleum-gas": 30}, "coal"),
                  ({"heavy-oil": 20, "light-oil": 0, "petroleum-gas": 0}, "coal")]
        for need, oil in cases:
            steps, inputs = production._oil(need, oil)
            made = dict.fromkeys(production.OIL, 0.0)
            for s in steps:
                self.assertGreaterEqual(s.rate, s.demand * production.SLACK - 1e-6, (need, oil, s))
                r = rates.recipe_any(s.item)
                for f in production.OIL:
                    made[f] += s.demand * (r.results.get(f, 0) - r.fluids.get(f, 0))
            self.assertAlmostEqual(made["heavy-oil"], need["heavy-oil"], places=6, msg=(need, oil))
            self.assertAlmostEqual(made["light-oil"], need["light-oil"], places=6, msg=(need, oil))
            self.assertAlmostEqual(made["petroleum-gas"] - need["petroleum-gas"],
                                   -inputs.get("petroleum-gas", 0), places=6, msg=(need, oil))

    def test_oil_line_names_the_plan_and_its_crude(self):
        self.assertEqual(production.oil_line("plastic-bar", 10, oil=1),
                         "oil: basic-oil-processing x12; crude oil 222/s (advanced with cracking would use 103/s)")
        self.assertEqual(production.oil_line("electronic-circuit", 5, oil=1), "")  # no oil in it
        self.assertEqual(production.oil_line("plastic-bar", 10, oil="advanced"), "")

    def test_oil_plans_past_ten_thousand_machines(self):
        # 10,000 plastic/s: 100,000 petroleum gas/s takes ceil(100,000 * 1.05 / 9) basic refineries.
        steps, _ = production._oil({"heavy-oil": 0, "light-oil": 0, "petroleum-gas": 100_000})
        self.assertEqual([(s.item, s.params["machines"]) for s in steps], [("basic-oil-processing", 11_667)])

    def test_empty_oil_means_none(self):
        for oil in ("", None):  # the CLI's oil= arrives as ""
            steps, inputs = production.solve("plastic-bar", 1, oil=oil)
            self.assertIn("petroleum-gas", inputs)
            self.assertFalse(any(s.item in production.RECIPES[1] for s in steps))

    def test_solid_fuel_row_tiles_are_measured(self):
        # A fluid row of 1 and 3 machines a side (2 and 6 machines): 44 and 110 tiles.
        self.assertEqual(production._tiles("solid-fuel-from-light-oil"), (16.5, 11))

    def test_solid_fuel_without_oil_is_made_from_light_oil(self):
        steps, inputs = production.solve("solid-fuel", 1)
        self.assertEqual([(s.item, s.generator, s.params["recipe"]) for s in steps],
                         [("solid-fuel", "fluid_row", "solid-fuel-from-light-oil")])
        self.assertAlmostEqual(inputs["light-oil"], 10)

    def test_solid_fuel_joins_the_oil_plan(self):
        from tools import rates

        for item, rate, oil in (("solid-fuel", 2, 1), ("solid-fuel", 2, "advanced"), ("rocket-fuel", 1, 1)):
            steps, inputs = production.solve(item, rate, oil=oil)
            fuel = [s for s in steps if s.item == "solid-fuel"]
            self.assertEqual(len(fuel), 1, (item, oil))  # one recipe, one row
            self.assertIn(fuel[0].params["recipe"], production.SOLID_FUEL.values())
            self.assertEqual(fuel[0].generator, "fluid_row")
            self.assertGreaterEqual(fuel[0].rate * fuel[0].rows, fuel[0].demand * production.SLACK - 1e-6)
            made = sum(s.demand * rates.recipe_any(s.item).results.get("solid-fuel", 0)
                       for s in steps if s.generator == "fluid_block")
            self.assertEqual(made, 0)  # solid fuel comes from its row, not a block
            self.assertNotIn("solid-fuel", inputs)

    def test_rocket_fuel_burns_surplus_petroleum(self):
        # Before solid fuel joined the oil plan, rocket fuel at 1/s left 8.63 petroleum gas/s over.
        _, inputs = production.solve("rocket-fuel", 1, oil=1)
        self.assertGreater(inputs.get("petroleum-gas", 0), -8.6)

    def test_oil_from_coal_needs_no_crude(self):
        steps, inputs = production._oil({"heavy-oil": 0, "light-oil": 0, "petroleum-gas": 30}, "coal")
        self.assertEqual(steps[0].item, "coal-liquefaction")
        self.assertNotIn("crude-oil", inputs)
        self.assertGreater(inputs["coal"], 0)
        self.assertGreater(inputs["steam"], 0)

    def test_coal_chain_feeds_liquefactions_own_heavy_oil_from_a_source(self):
        # The game's statistics leave out the heavy oil liquefaction takes back, so the chain
        # test feeds it from a source: pooled, it was taken twice (lubricant 7.96 of 10/s).
        _, (flow,) = production.chain_tests(item="lubricant", rate=10, oil="coal")
        heavy = [f for f in flow.fluids if f.fluid == "heavy-oil" and not f.sink]
        self.assertEqual(sorted(f.pooled for f in heavy), [False, True])  # liquefaction's, lubricant's
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertIn("Put 100 heavy-oil in each coal-liquefaction once",
                          production.build(item="plastic-bar", rate=1.5, oil="coal").description)
            # Priming, cracking and a surplus in one book still fit the game's description.
            text = production.build(item="lubricant", rate=10, oil="coal").description
        from tools.check import TEXT_LIMITS
        self.assertLessEqual(len(text.encode()), TEXT_LIMITS["description"])

    def test_unknown_oil_value_is_refused(self):
        for oil in ("crude", "Advanced", 2):
            with self.assertRaisesRegex(ValueError, "advanced"):
                production.solve("plastic-bar", 1, oil=oil)

    def test_oil_surplus_is_reported(self):
        _, inputs = production.solve("lubricant", 20, oil=1)  # heavy oil only: petroleum gas left over
        self.assertLess(inputs["petroleum-gas"], 0)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertIn("left over", production.build(item="lubricant", rate=20, oil=1).description)

    def test_two_fluid_and_fluid_products_get_blocks(self):
        steps, inputs = production.solve("processing-unit", 0.5)
        kinds = {s.item: s.generator for s in steps}
        self.assertEqual((kinds["sulfur"], kinds["sulfuric-acid"]), ("fluid_block", "fluid_block"))
        self.assertIn("petroleum-gas", inputs)  # supplied without oil=1
        self.assertNotIn("sulfuric-acid", inputs)

    def test_unfeedable_item_says_how_to_supply_it(self):
        with self.assertRaisesRegex(ValueError, "raw=assembling-machine-1"):
            production.solve("assembling-machine-1", 0.5)

    def test_chain_packs_every_row(self):
        from tools.check import check

        params = {"item": "advanced-circuit", "rate": 1, "oil": "advanced"}
        data, (flow,) = production.chain_tests(**params)
        book = production.build(**params).to_dict()["blueprint_book"]["blueprints"]
        entities = data["blueprint"]["entities"]
        self.assertEqual(len(entities), sum(len(b["blueprint"]["entities"]) for b in book))
        self.assertEqual([e["entity_number"] for e in entities], list(range(1, len(entities) + 1)))
        spots = [(e["position"]["x"], e["position"]["y"]) for e in entities]
        self.assertEqual(len(spots), len(set(spots)))
        self.assertEqual(check(data), [])
        # Every feed, drain and fluid line names a real entity.
        named = {e["entity_number"] for e in entities}
        self.assertLessEqual({f.entity for f in flow.feed + flow.fluids} | set(flow.drain), named)

    def test_chain_pools_intermediates_only(self):
        _, (flow,) = production.chain_tests(item="advanced-circuit", rate=1, oil="advanced")
        self.assertTrue(flow.at_least)
        self.assertEqual(flow.expect, {"advanced-circuit": 1.0})
        self.assertNotIn("advanced-circuit", flow.caps)
        self.assertIn("plastic-bar", flow.caps)
        pooled = {f.item for f in flow.feed if f.pooled}
        self.assertIn("electronic-circuit", pooled)
        self.assertNotIn("iron-plate", pooled)  # the book's own input
        self.assertTrue(all(f.pooled for f in flow.fluids if f.fluid == "petroleum-gas" and not f.sink))
        self.assertFalse(any(f.pooled for f in flow.fluids if f.fluid in ("crude-oil", "water")))
        # Cracking feeds (the only heavy and light oil users here) come last:
        # they get what the other rows leave.
        pooled = [f.fluid for f in flow.fluids if f.pooled]
        cracked = [k for k, fluid in enumerate(pooled) if fluid in ("heavy-oil", "light-oil")]
        self.assertTrue(cracked)
        self.assertEqual(cracked, list(range(len(pooled) - len(cracked), len(pooled))))

EMP = {"machine": "electromagnetic-plant", "belt": "turbo-transport-belt"}
RESEARCH = "inserter-capacity-bonus=7"


class SpaceAgeMachines(unittest.TestCase):
    def test_electromagnetic_plants_make_circuits_with_bulk_inserters(self):
        # Speed 2: 4 circuits a second take 16 items/s, seven fast inserters where a 4x4 plant has
        # four tiles. Full bulk hands (research) take them in two; the plant makes 50% more.
        with self.assertRaisesRegex(ValueError, "at least 7 inserters.*research=inserter-capacity-bonus=2"):
            assembly_row.plan(recipe="electronic-circuit", **EMP)
        p = assembly_row.plan(recipe="electronic-circuit", research=RESEARCH, **EMP)
        self.assertEqual((p.size, p.feeders[0][0], p.output), (4, "bulk-inserter", ("bulk-inserter", 1)))
        self.assertAlmostEqual(p.crafts, 4)
        self.assertAlmostEqual(p.recipe.results["electronic-circuit"], 1.5)
        self.assertAlmostEqual(p.per_side, p.machines * 4 * 1.5)
        bp = row(recipe="electronic-circuit", research=RESEARCH, **EMP)
        self.assertEqual(check({"blueprint": bp}), [])
        assert_powered(self, bp, "electromagnetic-plant")
        tiles = [t for e in bp["entities"] for t in footprint(e)]
        self.assertEqual(len(tiles), len(set(tiles)))

    def test_beacons_around_electromagnetic_plants_are_counted_from_their_spots(self):
        p = assembly_row.plan(recipe="advanced-circuit", beacons="speed-module", **EMP)
        self.assertEqual(assembly_row.beacons_per_machine("electromagnetic-plant", 2), 2)
        bp = row(recipe="advanced-circuit", beacons="speed-module", **EMP)
        self.assertEqual(check({"blueprint": bp}), [])
        assert_powered(self, bp, "beacons")
        self.assertEqual(sum(e["name"] == "beacon" for e in bp["entities"]), 2 * (p.machines + 1))

    def test_bulk_inserters_only_where_fewer_are_needed(self):
        # Without research a bulk hand holds one item, no faster than a fast inserter: never picked.
        for params in ROW_VARIANTS:
            p = assembly_row.plan(**params)
            self.assertNotIn("bulk-inserter", [i for i, _ in p.feeders + [p.output]], params)
        # With research a fast inserter still feeds a gear machine 2 alone: no bulk one.
        self.assertEqual(assembly_row.plan(research=RESEARCH).feeders, [("fast-inserter", 1)])

    def test_researched_bulk_inserters_draw_their_measured_energy(self):
        # More items a swing: under half the energy an item it takes with none (measured off a yellow belt).
        self.assertLess(rates.inserter_watts("bulk-inserter", "transport-belt", 1, 1, RESEARCH),
                        rates.inserter_watts("bulk-inserter", "transport-belt", 1, 1) / 2)

    def test_a_faster_belt_fills_a_researched_hand_fuller(self):
        # Off a turbo belt a bulk hand fills a swing where a yellow one leaves it part empty.
        turbo = rates.inserter_watts("bulk-inserter", "turbo-transport-belt", 1, 1, RESEARCH)
        self.assertLess(turbo, 0.9 * rates.inserter_watts("bulk-inserter", "transport-belt", 1, 1, RESEARCH))

    def test_an_electromagnetic_fluid_row_powers_both_sides(self):
        # Processing units: its first fluid input faces the pipe. The inserter columns are ten
        # tiles apart, past a medium pole's wire reach: a bridge pole joins them.
        p = fluid_row.plan(recipe="processing-unit", **EMP)
        self.assertEqual((p.size, p.sides), (4, 2))
        for sides in (1, 2):
            bp = fluid(recipe="processing-unit", sides=sides, **EMP)
            self.assertEqual(check({"blueprint": bp}), [], sides)
            assert_powered(self, bp, sides)
            self.assertEqual({e.get("direction", 0) for e in bp["entities"] if e["name"] == "electromagnetic-plant"},
                             {8} if sides == 1 else {8, 0})

    def test_a_foundry_row_powers_both_sides(self):
        bp = fluid(recipe="casting-iron", machine="foundry", belt="turbo-transport-belt")
        self.assertEqual(check({"blueprint": bp}), [])
        assert_powered(self, bp, "foundry")
        # A substation is two tiles wide: no 2x2 of the row is free for it.
        with self.assertRaisesRegex(ValueError, "can't power"):
            fluid_row.plan(recipe="casting-iron", machine="foundry", belt="turbo-transport-belt", pole="substation")

    def test_the_planner_builds_circuits_in_electromagnetic_plants(self):
        steps, inputs = production.solve("electronic-circuit", 5, research=RESEARCH, **EMP)
        machines = {s.item: s.params["machine"] for s in steps}
        self.assertEqual(machines["electronic-circuit"], "electromagnetic-plant")
        # 50% more a craft: 5 circuits/s take 10 cable/s, not 15, and cable in a plant too.
        self.assertAlmostEqual({s.item: s.demand for s in steps}["copper-cable"], 10)
        self.assertEqual(machines["copper-cable"], "electromagnetic-plant")
        self.assertAlmostEqual(inputs["iron-plate"], 5 / 1.5)
        for s in steps:
            self.assertGreaterEqual(s.rows * s.rate, s.demand, s)

    def test_what_an_electromagnetic_plant_cant_craft_falls_back_to_an_assembler(self):
        steps, _ = production.solve("inserter", 1, **EMP)
        machines = {s.item: s.params["machine"] for s in steps}
        self.assertEqual(machines["iron-gear-wheel"], "assembling-machine-3")
        steps, _ = production.solve("advanced-circuit", 1, **EMP)
        self.assertEqual({s.item: s.params["machine"] for s in steps}["advanced-circuit"], "electromagnetic-plant")

    def test_the_planner_says_which_belt_feeds_an_electromagnetic_plant(self):
        # Cable at 12/s a plant fills more than a yellow lane: assembling machines make it, and the
        # step says what belt would let the plant.
        steps, _ = production.solve("copper-cable", 5, machine="electromagnetic-plant", research=RESEARCH)
        (cable,) = steps
        self.assertEqual(cable.params["machine"], "assembling-machine-3")
        self.assertIn("belt=fast-transport-belt", cable.note)


class Casting(unittest.TestCase):
    def test_no_casting_changes_nothing(self):
        for item, rate in (("automation-science-pack", 1), ("electronic-circuit", 5), ("steel-plate", 1)):
            kw = {"smelt": 1} if item == "steel-plate" else {}
            self.assertEqual(production.solve(item, rate, casting="", **kw), production.solve(item, rate, **kw))

    def test_gears_are_cast_from_molten_iron_melted_from_ore(self):
        steps, inputs = production.solve("iron-gear-wheel", 6, casting="ore")
        by = {s.item: s for s in steps}
        self.assertEqual(list(by), ["molten-iron", "iron-gear-wheel"])
        gear = by["iron-gear-wheel"]
        self.assertEqual((gear.generator, gear.params["recipe"], gear.params["machine"]),
                         ("fluid_row", "casting-iron-gear-wheel", "foundry"))
        self.assertEqual((by["molten-iron"].generator, by["molten-iron"].params["recipe"]),
                         ("fluid_block", "iron-ore-melting"))
        self.assertEqual(set(inputs), {"iron-ore", "calcite"})  # no plates
        for s in steps:
            self.assertGreaterEqual(s.rows * s.rate, s.demand, s)

    def test_demand_takes_the_foundrys_productivity(self):
        # +50% a craft: 6 gears/s are 4 crafts of 10 molten iron, which is 40 / 750 melts a second.
        steps, inputs = production.solve("iron-gear-wheel", 6, casting="ore")
        self.assertAlmostEqual({s.item: s.demand for s in steps}["molten-iron"], 40)
        self.assertAlmostEqual(inputs["iron-ore"], 40 / 750 * 50)
        self.assertAlmostEqual(inputs["calcite"], 40 / 750)

    def test_plates_cast_where_an_assembler_takes_them(self):
        # Red science: copper plates cast for the assembler, gears cast straight from molten iron.
        steps, inputs = production.solve("automation-science-pack", 1, casting="ore")
        recipes_ = {s.item: s.params["recipe"] for s in steps}
        self.assertEqual(recipes_["copper-plate"], "casting-copper")
        self.assertEqual(recipes_["iron-gear-wheel"], "casting-iron-gear-wheel")
        self.assertNotIn("iron-plate", recipes_)
        self.assertEqual(set(inputs), {"iron-ore", "copper-ore", "calcite"})

    def test_lava_leaves_stone_to_take_away(self):
        # 3 plates/s: one cast a second of 20 molten iron; a lava melt makes 375 of it and 15 stone.
        steps, inputs = production.solve("iron-plate", 3, casting="lava")
        melt = {s.item: s for s in steps}["molten-iron"]
        self.assertEqual(melt.params["recipe"], "molten-iron-from-lava")
        self.assertAlmostEqual(inputs["lava"], 20 / 375 * 500)
        self.assertAlmostEqual(inputs["stone"], -20 / 375 * 15)  # a surplus: negative
        self.assertIn("stone/s", production.build(item="iron-plate", rate=3, casting="lava").description)
        p = factory.rows_and_lines(item="iron-plate", rate=3, casting="lava")
        (stone,) = p["lines"]["stone"]
        self.assertEqual(stone.top, "surplus")
        # The melt's belt brings calcite on one lane and takes stone away on the other.
        (flow,) = fluid_block.flow_tests(**melt.params)
        self.assertEqual([(f.lane, f.item) for f in flow.feed], [("left", "calcite")] * melt.params["machines"])
        self.assertGreater(flow.expect["stone"], 0)

    def test_an_item_without_a_casting_recipe_is_unaffected(self):
        self.assertEqual(production.solve("plastic-bar", 5, casting="ore"), production.solve("plastic-bar", 5))
        steps, _ = production.solve("electronic-circuit", 5, casting="ore")
        self.assertEqual({s.item: s.params["recipe"] for s in steps}["electronic-circuit"], "electronic-circuit")

    def test_what_no_foundry_row_fits_is_made_the_usual_way(self):
        # Cast cable comes 18/s a foundry, past a yellow lane: assembled from cast copper plates.
        steps, _ = production.solve("copper-cable", 5, casting="ore")
        recipes_ = {s.item: s.params["recipe"] for s in steps}
        self.assertEqual((recipes_["copper-cable"], recipes_["copper-plate"]), ("copper-cable", "casting-copper"))
        # On turbo belts, with full bulk hands (six inserters a foundry without).
        steps, _ = production.solve("copper-cable", 5, casting="ore", belt="turbo-transport-belt", research=RESEARCH)
        self.assertEqual({s.item: s.params["recipe"] for s in steps}["copper-cable"], "casting-copper-cable")

    def test_foundries_take_modules_and_research(self):
        # Speed modules: one melt takes 7.5 ore/s, a whole yellow lane; the error says what to pass.
        with self.assertRaisesRegex(ValueError, "iron-ore-melting.*faster belt"):
            production.solve("iron-gear-wheel", 6, casting="ore", modules="speed-module")
        steps, _ = production.solve("iron-gear-wheel", 6, casting="ore", modules="speed-module", research=RESEARCH,
                                    belt="fast-transport-belt")
        for s in steps:
            self.assertEqual((s.params.get("modules"), s.params.get("research")), ("speed-module", RESEARCH), s)

    def test_unknown_casting_is_refused(self):
        with self.assertRaisesRegex(ValueError, "casting is one of"):
            production.solve("iron-plate", 1, casting="ice")


FACTORIES = [
    {"item": "electronic-circuit", "rate": 5},
    {"item": "advanced-circuit", "rate": 1, "oil": "advanced"},  # refinery, cracking, a fluid row
    {"item": "electronic-circuit", "rate": 5, "smelt": 1},  # burner furnaces: coal comes up the bus too
]


def factory_built(**params):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bp, p = factory._build(factory.plan(**params))
        return bp, p, bp.to_dict()["blueprint"]


def footprint(e) -> list[tuple[int, int]]:
    """Tiles an entity in blueprint form covers, from its collision box and direction."""
    from draftsman.data import entities as protos

    (x1, y1), (x2, y2) = protos.raw[e["name"]]["collision_box"]
    w, h = math.ceil(x2 - x1), math.ceil(y2 - y1)
    if e.get("direction", 0) in (4, 12):
        w, h = h, w
    x0, y0 = round(e["position"]["x"] - w / 2), round(e["position"]["y"] - h / 2)
    return [(x0 + dx, y0 + dy) for dx in range(w) for dy in range(h)]


def module_slots_filled(e: dict) -> dict[str, int]:
    """Module -> slots a blueprint entity's item requests fill."""
    return {r["id"]["name"]: len(r["items"]["in_inventory"]) for r in e.get("items", [])}


class Modules(unittest.TestCase):
    def test_speed_modules_speed_machines_with_slots(self):
        gear = rates.recipe("iron-gear-wheel")
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", gear, "speed-module-3"), 7.5)
        self.assertEqual(rates.crafts_per_second("assembling-machine-3", gear, ""), 2.5)
        self.assertEqual(rates.crafts_per_second("assembling-machine-3", gear, "efficiency-module"), 2.5)
        self.assertEqual(rates.crafts_per_second("assembling-machine-1", gear, "speed-module-3"), 1)  # no slots
        self.assertEqual(rates.module_slots("assembling-machine-3", "speed-module"), 4)
        self.assertEqual(rates.module_slots("assembling-machine-3"), 0)
        self.assertEqual(rates.module_slots("stone-furnace", "speed-module"), 0)

    def test_a_recipe_without_speed_takes_no_modules(self):
        from unittest import mock

        from draftsman.data import recipes

        gear = rates.recipe("iron-gear-wheel")
        with mock.patch.dict(recipes.raw["iron-gear-wheel"], {"allow_speed": False}):
            self.assertEqual(rates.crafts_per_second("assembling-machine-3", gear, "speed-module-3"), 2.5)
            self.assertEqual(rates.module_slots("assembling-machine-3", "speed-module-3", gear), 0)

    def test_only_modules(self):
        for name, why in (("iron-plate", "not a module"), ("nope", "unknown")):
            with self.subTest(name), self.assertRaisesRegex(ValueError, why):
                rates.check_modules(name)
        for name in ("speed-module", "efficiency-module-3", "productivity-module-3", ""):
            rates.check_modules(name)

    def test_productivity_makes_more_per_craft(self):
        gear, inserter = rates.recipe("iron-gear-wheel"), rates.recipe("inserter")
        self.assertEqual(rates.made("assembling-machine-3", gear, "productivity-module-3").results,
                         {"iron-gear-wheel": 1.4})
        self.assertEqual(rates.made("assembling-machine-3", gear, "productivity-module-3").ingredients,
                         gear.ingredients)
        self.assertIs(rates.made("assembling-machine-3", gear, ""), gear)
        self.assertIs(rates.made("assembling-machine-3", gear, "speed-module-3"), gear)
        self.assertEqual(rates.productivity("assembling-machine-2", gear, "productivity-module"), 0.08)
        self.assertEqual(rates.module_slots("assembling-machine-3", "productivity-module-3", inserter), 0)
        self.assertEqual(rates.module_slots("assembling-machine-3", "speed-module-3", inserter), 4)
        self.assertIs(rates.made("assembling-machine-3", inserter, "productivity-module-3"), inserter)
        self.assertEqual(rates.crafts_per_second("assembling-machine-3", inserter, "productivity-module-3"), 2.5)
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", gear, "productivity-module-3"),
                               1.25 * (1 - 4 * 0.15) / 0.5)

    def test_productivity_skips_what_the_recipe_takes_back(self):
        coal = rates.recipe_any("coal-liquefaction")
        made = rates.made("oil-refinery", coal, "productivity-module-3").results
        self.assertAlmostEqual(made["heavy-oil"], 90 + 0.3 * (90 - 25))
        self.assertAlmostEqual(made["light-oil"], 20 * 1.3)
        (flow,) = fluid_block.flow_tests(recipe="coal-liquefaction", modules="productivity-module-3")
        p = fluid_block.plan(recipe="coal-liquefaction", modules="productivity-module-3")
        self.assertAlmostEqual(flow.expect["heavy-oil"], p.machines * p.crafts * (90 - 25) * 1.3)

    def test_rows_make_more_with_productivity(self):
        plain = assembly_row.plan(machine="assembling-machine-3", machines=2)
        prod = assembly_row.plan(machine="assembling-machine-3", machines=2, modules="productivity-module")
        self.assertAlmostEqual(prod.per_side, prod.crafts * 2 * 1.16)
        self.assertAlmostEqual(prod.crafts, plain.crafts * 0.8)
        bp = row(machine="assembling-machine-3", machines=2, modules="productivity-module")
        machines = [e for e in bp["entities"] if e["name"] == "assembling-machine-3"]
        self.assertTrue(machines and all(module_slots_filled(e) == {"productivity-module": 4} for e in machines))
        (flow,) = assembly_row.flow_tests(machine="assembling-machine-3", machines=2, modules="productivity-module")
        self.assertAlmostEqual(flow.expect["iron-gear-wheel"], 2 * prod.per_side)
        bp = row(recipe="pipe", machine="assembling-machine-3", machines=2, modules="productivity-module")
        self.assertFalse(any("items" in e for e in bp["entities"]))
        c = cell.plan(modules="productivity-module")
        self.assertAlmostEqual(c.per_side, c.chain.count("C") * c.c_crafts * 1.08)
        furnace = smelting_column.plan("electric-furnace", modules="productivity-module")
        self.assertAlmostEqual(furnace.product_rate, furnace.ore_rate * 1.08)
        self.assertAlmostEqual(fluid_row.plan(modules="productivity-module").per_side,
                               fluid_row.plan(modules="productivity-module").crafts
                               * fluid_row.plan(modules="productivity-module").machines * 2 * 1.12)

    def test_the_planner_needs_less_with_productivity(self):
        kw = {"machine": "assembling-machine-3"}
        plain, plain_in = production.solve("automation-science-pack", 1, **kw)
        prod, prod_in = production.solve("automation-science-pack", 1, modules="productivity-module-3", **kw)
        gear = {s.item: s for s in plain}["iron-gear-wheel"], {s.item: s for s in prod}["iron-gear-wheel"]
        pack = {s.item: s for s in prod}["automation-science-pack"]
        if rates.module_slots(pack.params["machine"], pack.params.get("modules", "")):
            self.assertAlmostEqual(gear[1].demand, 1 / 1.4)
        self.assertLess(gear[1].demand, gear[0].demand)
        for plate in ("iron-plate", "copper-plate"):
            self.assertLess(prod_in[plate], plain_in[plate])

    def test_productivity_plans_make_what_they_need(self):
        for item, kw in (("automation-science-pack", {"machine": "assembling-machine-3"}),
                         ("electronic-circuit", {"smelt": 1, "furnace": "electric-furnace"}),
                         ("plastic-bar", {"oil": "advanced"})):
            with self.subTest(item):
                steps, inputs = production.solve(item, 2, modules="productivity-module-3", **kw)
                made = dict.fromkeys([*(s.item for s in steps), *inputs], 0.0)
                used = dict.fromkeys(made, 0.0)
                used[item] = 2
                for s in steps:
                    r = rates.recipe_any(s.params["recipe"])
                    m = production._made(s, r)
                    crafts = s.demand / m.results[s.item] if s.item in m.results else s.demand
                    for k, v in m.results.items():
                        made[k] = made.get(k, 0) + crafts * v
                    for k, v in [*r.ingredients.items(), *r.fluids.items()]:
                        used[k] = used.get(k, 0) + crafts * v
                    if s.item in m.results:
                        self.assertGreaterEqual(s.rows * s.rate, s.demand - 1e-9, s)
                for k, v in inputs.items():
                    made[k] += v
                for k in used:
                    self.assertGreaterEqual(made.get(k, 0), used[k] - 1e-6, k)

    def test_every_crafting_machine_gets_modules(self):
        from draftsman.data import entities as protos

        cases = [(row, {}, "assembling-machine-2"),
                 (cell_bp, {}, "assembling-machine-2"),
                 (fluid, {}, "chemical-plant"),
                 (block, {}, "chemical-plant"),
                 (block, {"recipe": "advanced-oil-processing"}, "oil-refinery"),
                 (column, {"furnace": "electric-furnace"}, "electric-furnace")]
        for build, params, machine in cases:
            with self.subTest(machine=machine, **params):
                bp = build(**params, modules="speed-module")
                machines = [e for e in bp["entities"] if e["name"] == machine]
                self.assertTrue(machines)
                slots = protos.raw[machine]["module_slots"]
                self.assertTrue(all(module_slots_filled(e) == {"speed-module": slots} for e in machines))
                self.assertEqual(check({"blueprint": bp}), [])
                self.assertFalse(any("items" in e for e in build(**params)["entities"]))
        # No slots, no modules.
        stone = column(modules="speed-module")
        self.assertFalse(any("items" in e for e in stone["entities"]))

    def test_a_smelting_column_picks_inserters_its_furnaces_need(self):
        # Measured in game: a basic inserter can't feed an electric furnace with speed-module-3s
        # (1.25 ore/s), and under productivity, out-of-step furnaces leave gaps on the plate
        # lane too short for basic inserters to drop into: those columns fell 5 to 10% short.
        def inserters(**params):
            bp = smelting_column.build(furnace="electric-furnace", **params).to_dict()["blueprint"]
            return Counter(e["name"] for e in bp["entities"] if "inserter" in e["name"])

        self.assertEqual(inserters(), {"inserter": 48})
        self.assertEqual(inserters(modules="speed-module-3"), {"fast-inserter": 24})
        self.assertEqual(inserters(modules="productivity-module-3"), {"inserter": 28, "fast-inserter": 28})
        self.assertEqual(inserters(modules="productivity-module-3", inserter="inserter"), {"inserter": 56})
        self.assertEqual(Counter(e["name"] for e in smelting_column.build().to_dict()["blueprint"]["entities"]
                                 if "inserter" in e["name"]), {"inserter": 96})

    def test_rows_are_sized_with_the_speed(self):
        self.assertEqual(smelting_column.plan("electric-furnace").limit, 12)
        self.assertEqual(smelting_column.plan("electric-furnace", modules="speed-module").limit, 8)  # 7.5 / 0.875
        fast = assembly_row.plan(modules="speed-module")
        self.assertAlmostEqual(fast.crafts, 1.5 * 1.4)
        self.assertAlmostEqual(cell.plan(modules="speed-module").c_crafts, cell.plan().c_crafts * 1.4)
        self.assertAlmostEqual(fluid_row.plan(modules="speed-module").crafts, fluid_row.plan().crafts * 1.6)
        (flow,) = assembly_row.flow_tests(modules="speed-module")
        self.assertAlmostEqual(flow.expect[fast.product], fast.sides * fast.per_side)

    def test_fluid_blocks_craft_faster(self):
        plain = fluid_block.plan()
        self.assertEqual(plain.crafts, 1 / 2)  # chemical plant, heavy oil cracking in 2 s
        self.assertEqual(fluid_block.plan(modules="").crafts, plain.crafts)
        self.assertAlmostEqual(fluid_block.plan(modules="speed-module").crafts, plain.crafts * 1.6)

    def test_the_planner_sizes_rows_with_modules(self):
        def machines(steps):
            return sum(s.rows * s.params["sides"] * s.params["machines"] for s in steps)

        plain, _ = production.solve("automation-science-pack", 1, machine="assembling-machine-3")
        fast, _ = production.solve("automation-science-pack", 1, machine="assembling-machine-3", modules="speed-module-3")
        self.assertLess(machines(fast), machines(plain))
        self.assertTrue(all("modules" not in s.params for s in plain))
        self.assertEqual(fast[-1].params["modules"], "speed-module-3")
        smelted, _ = production.solve("iron-gear-wheel", 5, smelt=1, furnace="electric-furnace", modules="speed-module")
        self.assertTrue(all(s.params["modules"] == "speed-module" for s in smelted))
        red, _ = production.solve("automation-science-pack", 1, modules="speed-module")
        (fused,) = production.fuse(red, "automation-science-pack", "transport-belt")
        self.assertEqual((fused.generator, fused.params["modules"]), ("cell", "speed-module"))
        oil, _ = production.solve("plastic-bar", 5, oil="advanced", modules="speed-module")
        self.assertTrue(all(s.params.get("modules") == "speed-module" for s in oil), oil)

    def test_modules_never_cost_machines(self):
        # A sped-up machine can want more inserters than fit; its tier then runs without
        # modules, instead of dropping to a slower tier with more machines.
        def machines(steps):
            return {s.item: (s.params["machine"], s.rows * s.params["sides"] * s.params["machines"]) for s in steps}

        for item, rate in (("electronic-circuit", 10), ("automation-science-pack", 1), ("iron-gear-wheel", 10)):
            plain, _ = production.solve(item, rate, machine="assembling-machine-3")
            fast, _ = production.solve(item, rate, machine="assembling-machine-3", modules="speed-module-3")
            for made, (machine, n) in machines(fast).items():
                self.assertLessEqual(n, machines(plain)[made][1], (item, made))
                self.assertEqual(machine, machines(plain)[made][0], (item, made))

    def test_factory_threads_modules(self):
        p = factory.rows_and_lines("automation-science-pack", 1, modules="speed-module")
        self.assertTrue(all(r.step.params["modules"] == "speed-module" for r in p["rows"]))
        bp = factory.build("automation-science-pack", 1, layout="bus", modules="speed-module").to_dict()["blueprint"]
        machines = [e for e in bp["entities"] if e["name"] == "assembling-machine-2"]
        self.assertTrue(machines and all(module_slots_filled(e) == {"speed-module": 2} for e in machines))

    def test_factory_feeds_less_with_productivity(self):
        def demand(modules):
            got = {}
            for r in factory.rows_and_lines("automation-science-pack", 1, machine="assembling-machine-3",
                                            modules=modules)["rows"]:
                for port in r.ports:
                    for k, v in port.demand.items():
                        got[k] = got.get(k, 0) + v
            return got

        plain, prod = demand(""), demand("productivity-module-3")
        for plate in ("iron-plate", "copper-plate"):
            self.assertLess(prod[plate], plain[plate])


class Effects(unittest.TestCase):
    """What a machine really holds and receives; the numbers were read off machines in a real game (2.1)."""
    GEAR = rates.recipe("iron-gear-wheel")

    @staticmethod
    def held(*modules):
        """[(module, quality)] per module held, from (module, count, quality)."""
        return [(m, q) for m, n, q in modules for _ in range(n)]

    def test_machines_with_a_base_effect_make_more_everywhere(self):
        iron, acc = rates.recipe_any("casting-iron"), rates.recipe("accumulator")
        self.assertEqual(rates.productivity("foundry", iron), 0.5)
        self.assertEqual(rates.made("foundry", iron).results, {"iron-plate": 3})
        self.assertEqual(rates.productivity("biochamber", rates.recipe_any("rocket-fuel-from-jelly")), 0.5)
        self.assertEqual(rates.productivity("assembling-machine-3", self.GEAR), 0)
        # Even where the recipe allows no productivity: an EM plant finished 9 accumulators where it crafted 6.
        self.assertEqual(rates.made("electromagnetic-plant", acc).results, {"accumulator": 1.5})
        self.assertAlmostEqual(rates.productivity("electromagnetic-plant", rates.recipe("advanced-circuit"),
                                                  "productivity-module-3"), 1.0)
        self.assertAlmostEqual(rates.crafts_per_second("foundry", iron), 4 / 3.2)
        from unittest import mock

        from draftsman.data import entities as protos
        with mock.patch.dict(protos.raw["foundry"], {"effect_receiver": {"base_effect": {"consumption": -0.5}}}):
            self.assertAlmostEqual(rates.machine_watts("foundry", iron),
                                   rates.watts(protos.raw["foundry"]["energy_usage"]) * (0.5 + 1 / 30))

    def test_mixed_and_partly_filled_slots(self):
        jelly = rates.recipe_any("rocket-fuel-from-jelly")
        mixed = self.held(("efficiency-module-2", 2, "normal"), ("productivity-module-2", 2, "normal"))
        self.assertAlmostEqual(rates.crafts_per_second("biochamber", jelly, mixed) * jelly.time, 1.6)
        self.assertAlmostEqual(rates.productivity("biochamber", jelly, mixed), 0.62)
        three = self.held(("speed-module-3", 2, "normal"), ("productivity-module-3", 1, "normal"))
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", self.GEAR, three), 1.25 * 1.85 / 0.5)
        self.assertAlmostEqual(rates.productivity("assembling-machine-3", self.GEAR, three), 0.1)
        self.assertAlmostEqual(rates.made("assembling-machine-3", self.GEAR, three).results["iron-gear-wheel"], 1.1)
        with self.assertRaisesRegex(ValueError, "slots"):
            rates.crafts_per_second("assembling-machine-2", self.GEAR, three)

    def test_quality_modules_grow_their_good_effects(self):
        iron, plastic = rates.recipe_any("casting-iron"), rates.recipe_any("plastic-bar")
        rare = self.held(("speed-module-2", 4, "rare"))
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", self.GEAR, rare) * 0.5, 3.65)
        mixed = self.held(("speed-module-2", 2, "rare"), ("productivity-module-2", 1, "rare"),
                          ("productivity-module-2", 1, "epic"))
        self.assertAlmostEqual(rates.crafts_per_second("foundry", iron, mixed) * iron.time, 7.04)
        self.assertAlmostEqual(rates.productivity("foundry", iron, mixed), 0.71)
        # A legendary productivity 3 slows by its 15%, unscaled, and adds 25%.
        legendary = self.held(("productivity-module-3", 4, "legendary"))
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", self.GEAR, legendary) * 0.5, 0.5)
        self.assertAlmostEqual(rates.productivity("assembling-machine-3", self.GEAR, legendary), 1.0)
        # An uncommon efficiency 2 saves 52%: two speed 1s (+100%) and it draw +48%.
        saver = self.held(("speed-module", 2, "normal"), ("efficiency-module-2", 1, "uncommon"))
        self.assertAlmostEqual(rates.machine_watts("chemical-plant", plastic, saver), 210e3 * 1.48 + 7e3)
        self.assertAlmostEqual(rates.crafts_per_second("chemical-plant", plastic, saver), 1.4)

    def test_a_quality_machine_crafts_faster(self):
        plastic = rates.recipe_any("plastic-bar")
        held = self.held(("productivity-module-2", 3, "rare"))
        self.assertAlmostEqual(rates.crafts_per_second("chemical-plant", plastic, held, quality="legendary"), 1.75)
        self.assertAlmostEqual(rates.productivity("chemical-plant", plastic, held), 0.288)
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", self.GEAR, quality="uncommon"),
                               1.25 * 1.3 / 0.5)

    def test_beacons_each_with_their_own_quality_and_modules(self):
        uncommon = ("uncommon", self.held(("speed-module-2", 2, "uncommon")))
        # Three uncommon beacons of uncommon speed 2s: 3 x 0.78 x (1.5 + 0.2) x 0.5773.
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", self.GEAR, "", [uncommon] * 3) * 0.5,
                               1.25 * (1 + 2.2966), places=3)
        # An empty or unpowered beacon still counts in the profile: 1.0 x 1.5 x 0.7071.
        full, empty = ("normal", self.held(("speed-module-3", 2, "normal"))), ("normal", [])
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", self.GEAR, "", [full, empty]) * 0.5,
                               2.5759, places=3)
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", self.GEAR, "", [full, full]),
                               rates.crafts_per_second("assembling-machine-3", self.GEAR, "", "speed-module-3", 2))
        for bad in ([("normal", self.held(("productivity-module-3", 1, "normal")))],
                    [("normal", self.held(("speed-module-3", 3, "normal")))]):
            with self.subTest(bad), self.assertRaises(ValueError):
                rates.crafts_per_second("assembling-machine-3", self.GEAR, "", bad)

    def test_research_adds_productivity_up_to_the_cap(self):
        self.assertEqual(rates.productivity("assembling-machine-3", self.GEAR, research=0.5), 0.5)
        self.assertEqual(rates.made("assembling-machine-3", self.GEAR, research=0.5).results, {"iron-gear-wheel": 1.5})
        # 1.75 from the plant and its legendary modules plus 2.5 research made 4 per craft in game: capped at +300%.
        legendary = self.held(("productivity-module-3", 5, "legendary"))
        circuit = rates.recipe("electronic-circuit")
        self.assertAlmostEqual(rates.productivity("electromagnetic-plant", circuit, legendary), 1.75)
        self.assertEqual(rates.productivity("electromagnetic-plant", circuit, legendary, research=2.5), 3)
        self.assertAlmostEqual(rates.crafts_per_second("electromagnetic-plant", circuit, legendary) * 0.5, 0.5)


class Beacons(unittest.TestCase):
    PACK = {"recipe": "automation-science-pack", "machine": "assembling-machine-3"}

    def test_beacons_speed_machines_that_take_their_effects(self):
        gear = rates.recipe("iron-gear-wheel")
        bonus = 2 * 2 * 0.5 * 1.5 * 0.7071
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", gear, "", "speed-module-3", 2),
                               1.25 * (1 + bonus) / 0.5)
        self.assertAlmostEqual(rates.crafts_per_second("assembling-machine-3", gear, "productivity-module-3",
                                                       "speed-module-3", 2), 1.25 * (1 - 0.6 + bonus) / 0.5)
        self.assertEqual(rates.crafts_per_second("assembling-machine-1", gear, "", "speed-module-3", 2), 1)
        self.assertEqual(rates.crafts_per_second("assembling-machine-3", gear, "", "efficiency-module-3", 2), 2.5)
        self.assertEqual(rates.crafts_per_second("assembling-machine-3", gear, "", "speed-module-3", 0), 2.5)
        self.assertEqual(rates.crafts_per_second("assembling-machine-3", gear, "", "", 2), 2.5)

    def test_beacons_take_only_speed_and_efficiency_modules(self):
        for name in ("productivity-module", "quality-module", "iron-plate"):
            with self.subTest(name), self.assertRaises(ValueError):
                rates.check_beacon_modules(name)
        for name in ("speed-module-3", "efficiency-module", ""):
            rates.check_beacon_modules(name)
        with self.assertRaises(ValueError):
            assembly_row.plan(**self.PACK, beacons="productivity-module-3")

    def test_every_machine_sits_between_two_beacons(self):
        from draftsman.data import entities as protos

        reach = protos.raw["beacon"]["supply_area_distance"] + 1.5 + rates.half_width("assembling-machine-3")
        for params in ({}, {"modules": "productivity-module-3"}, {"sides": 1, "machines": 3}):
            with self.subTest(**params):
                p = assembly_row.plan(**self.PACK, **params, beacons="speed-module-3")
                bp = row(**self.PACK, **params, beacons="speed-module-3")
                beacons = [e for e in bp["entities"] if e["name"] == "beacon"]
                machines = [e for e in bp["entities"] if e["name"] == "assembling-machine-3"]
                self.assertEqual(len(machines), p.sides * p.machines)
                self.assertEqual(len(beacons), p.sides * (p.machines + 1))
                self.assertTrue(all(module_slots_filled(b) == {"speed-module-3": 2} for b in beacons))
                for m in machines:
                    near = [b for b in beacons
                            if all(abs(b["position"][k] - m["position"][k]) < reach for k in "xy")]
                    self.assertEqual(len(near), 2, m)
                self.assertEqual(check({"blueprint": bp}), [])
                assert_powered(self, bp, params)
        self.assertFalse(any(e["name"] == "beacon" for e in row(**self.PACK)["entities"]))
        self.assertEqual(row(**self.PACK, beacons=""), row(**self.PACK))

    def test_rows_are_sized_with_the_beacons(self):
        plain = assembly_row.plan(**self.PACK)
        fast = assembly_row.plan(**self.PACK, beacons="speed-module-3")
        r = rates.recipe("automation-science-pack")
        self.assertAlmostEqual(fast.crafts, rates.crafts_per_second("assembling-machine-3", r, "", "speed-module-3", 2))
        self.assertGreater(fast.crafts, plain.crafts)
        (flow,) = assembly_row.flow_tests(**self.PACK, beacons="speed-module-3")
        self.assertAlmostEqual(flow.expect[fast.product], fast.sides * fast.per_side)

    def test_the_planner_needs_fewer_machines_with_beacons(self):
        def machines(steps):
            return {s.item: s.rows * s.params["sides"] * s.params["machines"] for s in steps}

        kw = {"machine": "assembling-machine-3", "modules": "productivity-module-3"}
        plain, _ = production.solve("automation-science-pack", 2, **kw)
        fast, _ = production.solve("automation-science-pack", 2, beacons="speed-module-3", **kw)
        self.assertLess(sum(machines(fast).values()), sum(machines(plain).values()))
        self.assertEqual({s.item: s for s in fast}["automation-science-pack"].params["beacons"], "speed-module-3")
        self.assertTrue(all("beacons" not in s.params for s in plain))
        for item, rate, kw in (("electronic-circuit", 10, {"machine": "assembling-machine-3"}),
                               ("iron-gear-wheel", 10, {}),
                               ("logistic-science-pack", 1, {"machine": "assembling-machine-3"}),
                               ("automation-science-pack", 1, {"modules": "speed-module"})):
            with self.subTest(item):
                plain, _ = production.solve(item, rate, **kw)
                fast, _ = production.solve(item, rate, beacons="speed-module-3", **kw)
                for made, n in machines(fast).items():
                    self.assertLessEqual(n, machines(plain)[made], made)

    def test_beacons_never_lay_out_larger(self):
        # A beaconed row has a machine every 6 tiles, not 3: it only pays where it saves enough
        # machines. Measured without this, these came out 15 to 29% larger (compact; bus agrees).
        from tools.density import density

        def area(**kw):
            return density(factory.build(item, rate, machine="assembling-machine-3", layout="bus", **kw).to_dict())[0]["area"]

        for item, rate, modules in (("automation-science-pack", 2, "speed-module-3"),
                                    ("logistic-science-pack", 1, "speed-module-3"),
                                    ("inserter", 2, "productivity-module-3"),
                                    ("automation-science-pack", 2, "productivity-module-3")):
            with self.subTest(item, modules=modules):
                self.assertLessEqual(area(modules=modules, beacons="speed-module-3"), area(modules=modules))

    def test_cells_and_fluid_blocks_take_no_beacons(self):
        for item, kw in (("automation-science-pack", {"smelt": 1, "furnace": "electric-furnace",
                                                      "machine": "assembling-machine-3",
                                                      "modules": "productivity-module-3"}),
                         ("plastic-bar", {"oil": "advanced"})):
            with self.subTest(item):
                steps, _ = production.solve(item, 2, beacons="speed-module-3", **kw)
                if item != "plastic-bar":
                    self.assertTrue(any("beacons" in s.params for s in steps))
                    # Smelting columns are offered beacons too, and weighed.
                    self.assertTrue(all(s.tradeoff for s in steps if s.generator == "smelting_column"))
                self.assertTrue(all("beacons" not in s.params for s in steps
                                    if s.generator not in ("assembly_row", "fluid_row", "smelting_column")))
        steps, _ = production.solve("automation-science-pack", 2, machine="assembling-machine-3",
                                    modules="productivity-module-3", beacons="speed-module-3")
        self.assertTrue(any("beacons" in s.params for s in steps))
        self.assertEqual(production.fuse(steps, "automation-science-pack", "transport-belt"), steps)

    def test_every_furnace_sits_between_two_beacons(self):
        from draftsman.data import entities as protos

        reach = protos.raw["beacon"]["supply_area_distance"] + 1.5 + rates.half_width("electric-furnace")
        r = rates.recipe("iron-plate")
        kw = {"furnace": "electric-furnace", "beacons": "speed-module-3"}
        for params in ({}, {"modules": "productivity-module-3"}, {"sides": 1, "furnaces": 3}):
            with self.subTest(**params):
                p = smelting_column.plan(**kw, **params)
                bp = column(**kw, **params)
                beacons = [e for e in bp["entities"] if e["name"] == "beacon"]
                furnaces = [e for e in bp["entities"] if e["name"] == "electric-furnace"]
                self.assertEqual(len(furnaces), p.sides * p.furnaces)
                self.assertEqual(len(beacons), p.sides * (p.furnaces + 1))
                self.assertEqual(p.beacons_per_furnace, 2)
                self.assertTrue(all(module_slots_filled(b) == {"speed-module-3": 2} for b in beacons))
                for m in furnaces:
                    near = [b for b in beacons
                            if all(abs(b["position"][k] - m["position"][k]) < reach for k in "xy")]
                    self.assertEqual(len(near), 2, m)
                modules = params.get("modules", "")
                made = rates.made("electric-furnace", r, modules).results["iron-plate"]
                self.assertAlmostEqual(p.product_rate, made * rates.crafts_per_second(
                    "electric-furnace", r, modules, "speed-module-3", 2))
                self.assertGreater(p.product_rate, smelting_column.plan("electric-furnace", modules=modules).product_rate)
                self.assertEqual(check({"blueprint": bp}), [])
                assert_powered(self, bp, params)
        self.assertEqual(column(furnace="electric-furnace", beacons=""), column(furnace="electric-furnace"))

    def test_burner_furnaces_take_no_beacons(self):
        for furnace in ("stone-furnace", "steel-furnace"):
            with self.subTest(furnace), self.assertRaisesRegex(ValueError, "beacon"):
                smelting_column.plan(furnace, beacons="speed-module-3")
        steps, _ = production.solve("iron-plate", 10, smelt=1, beacons="speed-module-3")  # steel furnaces
        self.assertTrue(all("beacons" not in s.params and not s.tradeoff for s in steps))

    def test_smelting_columns_take_beacons_only_where_they_lay_out_smaller(self):
        from tools.density import density

        def area(**kw):
            return density(factory.build("iron-plate", rate, smelt=1, furnace="electric-furnace", layout="bus",
                                         **kw).to_dict())[0]["area"]

        for rate, modules in ((30, ""), (10, "productivity-module-3")):
            with self.subTest(rate, modules=modules):
                kw = {"modules": modules} if modules else {}
                self.assertLessEqual(area(**kw, beacons="speed-module-3"), area(**kw))
                steps, _ = production.solve("iron-plate", rate, smelt=1, furnace="electric-furnace",
                                            beacons="speed-module-3", **kw)
                (plate,) = steps
                self.assertIsNotNone(plate.tradeoff)

    def test_beacons_that_save_no_tiles_are_kept_only_where_they_draw_less(self):
        steps, _ = production.solve("automation-science-pack", 2, "assembling-machine-3", smelt=1,
                                    furnace="electric-furnace", modules="productivity-module-3",
                                    beacons="speed-module-3")
        ties = [s for s in steps if s.tradeoff and s.tradeoff[0] == 0]
        self.assertTrue(ties)
        for s in ties:
            self.assertEqual("beacons" in s.params, s.tradeoff[1] < 0, s.item)

    def test_fluid_row_machines_take_beacons_from_both_columns(self):
        from draftsman.data import entities as protos

        reach = protos.raw["beacon"]["supply_area_distance"] + 1.5 + rates.half_width("chemical-plant")
        # Plastic is inserter-bound with beacons; batteries and explosives aren't.
        for params in ({"recipe": "battery"}, {"recipe": "battery", "sides": 1, "machines": 3},
                       {"recipe": "explosives", "machines": 2}):
            with self.subTest(**params):
                p = fluid_row.plan(**params, beacons="speed-module-3")
                bp = fluid(**params, beacons="speed-module-3")
                beacons = [e for e in bp["entities"] if e["name"] == "beacon"]
                machines = [e for e in bp["entities"] if e["name"] == "chemical-plant"]
                self.assertEqual(len(machines), p.sides * p.machines)
                self.assertEqual(len(beacons), p.sides * (p.machines + 1))
                self.assertEqual(p.beacons_per_machine, 2 * p.sides)
                self.assertTrue(all(module_slots_filled(b) == {"speed-module-3": 2} for b in beacons))
                for m in machines:
                    near = [b for b in beacons
                            if all(abs(b["position"][k] - m["position"][k]) < reach for k in "xy")]
                    self.assertEqual(len(near), p.beacons_per_machine, m)
                self.assertEqual(check({"blueprint": bp}), [])
                assert_powered(self, bp, params)
                # One pipe, beside every machine.
                nets = pipe_networks(bp)
                (pipe_x,) = {x for x, _ in nets}
                self.assertEqual(len(set(nets.values())), 1)
                for m in machines:
                    y = int(m["position"]["y"])
                    self.assertLessEqual({(pipe_x, y + d) for d in (-1, 0, 1)}, set(nets))
        self.assertFalse(any(e["name"] == "beacon" for e in fluid()["entities"]))
        self.assertEqual(fluid(beacons=""), fluid())

    def test_fluid_rows_are_sized_with_their_beacons(self):
        r = rates.recipe("battery", fluids=True)
        for sides in (1, 2):
            with self.subTest(sides=sides):
                p = fluid_row.plan(recipe="battery", sides=sides, beacons="speed-module-3")
                self.assertAlmostEqual(p.crafts, rates.crafts_per_second("chemical-plant", r, "", "speed-module-3",
                                                                         p.beacons_per_machine))
                self.assertGreater(p.crafts, fluid_row.plan(recipe="battery", sides=sides).crafts)
        (flow,) = fluid_row.flow_tests(recipe="battery", beacons="speed-module-3")
        p = fluid_row.plan(recipe="battery", beacons="speed-module-3")
        self.assertAlmostEqual(flow.expect[p.product], p.sides * p.per_side)

    def test_fluid_rows_take_beacons_only_where_they_lay_out_smaller(self):
        from tools.density import density

        def area(**kw):
            return density(factory.build(item, rate, layout="bus", oil="advanced", **kw).to_dict())[0]["area"]

        for item, rate in (("plastic-bar", 5), ("battery", 3), ("explosives", 5)):
            with self.subTest(item):
                self.assertLessEqual(area(beacons="speed-module-3"), area())
        steps, _ = production.solve("battery", 3, oil="advanced", beacons="speed-module-3")
        (battery,) = [s for s in steps if s.item == "battery"]
        self.assertEqual((battery.generator, battery.params.get("beacons")), ("fluid_row", "speed-module-3"))
        # Plastic outruns its inserters with beacons: its row runs without.
        steps, _ = production.solve("plastic-bar", 5, oil="advanced", beacons="speed-module-3")
        self.assertNotIn("beacons", {s.item: s for s in steps}["plastic-bar"].params)

    def test_factory_threads_beacons(self):
        p = factory.rows_and_lines("automation-science-pack", 1, machine="assembling-machine-3",
                                   modules="productivity-module-3", beacons="speed-module-3")
        self.assertTrue(any(r.step.params.get("beacons") == "speed-module-3" for r in p["rows"]))
        bp = factory.build("automation-science-pack", 1, machine="assembling-machine-3", layout="bus",
                           modules="productivity-module-3", beacons="speed-module-3").to_dict()["blueprint"]
        self.assertTrue(any(e["name"] == "beacon" for e in bp["entities"]))


class Power(unittest.TestCase):
    GEAR = rates.recipe("iron-gear-wheel")

    def test_a_machine_draws_its_usage_with_modules_plus_its_drain(self):
        # Measured in game: an am2 draws 155 kW crafting, 5 kW (usage / 30) idle; 365 kW with two speed 3s.
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-2", self.GEAR), 155e3)
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-2", self.GEAR, utilisation=0), 5e3)
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-2", self.GEAR, utilisation=0.5), 80e3)
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-2", self.GEAR, "speed-module-3"), 365e3)

    def test_consumption_is_floored_at_minus_80_percent(self):
        # Two efficiency 1s (-60%) drew 65 kW in game, two efficiency 3s (-100%) 35 kW: the floor.
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-2", self.GEAR, "efficiency-module"), 65e3)
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-2", self.GEAR, "efficiency-module-3"), 35e3)
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-3", self.GEAR, "efficiency-module-3",
                                                   "efficiency-module-3", 4), 0.2 * 375e3 + 12.5e3)

    def test_beacons_pass_on_their_modules_consumption(self):
        bonus = 2 * 2 * 0.7 * 1.5 * 0.7071
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-3", self.GEAR, "", "speed-module-3", 2),
                               375e3 * (1 + bonus) + 12.5e3)
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-3", self.GEAR, "productivity-module-3",
                                                   "speed-module-3", 2), 375e3 * (1 + 3.2 + bonus) + 12.5e3)
        # An am1 takes no beacon effects.
        self.assertAlmostEqual(rates.machine_watts("assembling-machine-1", self.GEAR, "", "speed-module-3", 2), 77.5e3)

    def test_burner_machines_draw_no_electricity(self):
        plate = rates.recipe("iron-plate")
        for furnace in ("stone-furnace", "steel-furnace"):
            self.assertEqual(rates.machine_watts(furnace, plate), 0)
        self.assertAlmostEqual(rates.machine_watts("electric-furnace", plate), 186e3)

    def test_a_beacon_draws_the_same_whatever_it_holds(self):
        # 480 kW in game with two speed 3s and no machine to reach.
        self.assertEqual(rates.beacon_watts(), 480e3)

    def test_inserters_draw_their_drain_and_measured_energy_per_item(self):
        yellow = "transport-belt"
        self.assertAlmostEqual(rates.inserter_watts("fast-inserter", yellow, 2, 0), 1e3)
        per_item = rates.inserter_watts("fast-inserter", yellow, 1, 1) - 500
        self.assertGreater(per_item, 5e3)  # several kJ an item: a quarter of a gear row's draw
        self.assertAlmostEqual(rates.inserter_watts("fast-inserter", yellow, 3, 2), 1500 + 2 * per_item)
        with self.assertRaisesRegex(ValueError, "no measured energy per item for fast-inserter on stone"):
            rates.inserter_watts("fast-inserter", "stone", 1, 1)

    def test_energy_per_item_is_measured_per_belt(self):
        # Every inserter and belt validator.measure measures, with no research and at each research.
        from validator.measure import BELTS, INSERTERS
        data = json.loads(rates.INSERTER_RATES.read_text())
        for table in [data, *data["researched"].values()]:
            self.assertEqual({i: set(b) for i, b in table["energy_per_item"].items()},
                             {i: set(BELTS) for i in INSERTERS})

    def test_power_reads_in_megawatts(self):
        self.assertEqual(rates.megawatts(2.43e6), "2.4 MW")
        self.assertEqual(rates.megawatts(310e3), "0.31 MW")

    def test_rows_state_their_draw(self):
        rows = [(assembly_row, {"recipe": "electronic-circuit"}),
                (assembly_row, {"recipe": "automation-science-pack", "machine": "assembling-machine-3",
                                "modules": "productivity-module-3", "beacons": "speed-module-3"}),
                (fluid_row, {"recipe": "plastic-bar", "modules": "productivity-module-3"}),
                (smelting_column, {"furnace": "electric-furnace"}), (smelting_column, {}),
                (cell, {}), (fluid_block, {"recipe": "sulfuric-acid"})]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for gen, params in rows:
                with self.subTest(gen.__name__, **params):
                    w = gen.plan(**params).watts()
                    self.assertIn(f"Draws about {rates.megawatts(w)}.", gen.build(**params).description)

    def test_a_row_draws_its_machines_beacons_and_inserters(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            p = assembly_row.plan(recipe="automation-science-pack", machine="assembling-machine-3",
                                  modules="productivity-module-3", beacons="speed-module-3", sides=1, machines=2)
        machines = 2 * rates.machine_watts(p.machine, p.recipe, p.modules, p.beacons, 2)
        self.assertGreater(p.watts(), machines + 3 * rates.beacon_watts())
        self.assertLess(p.watts(), 1.3 * (machines + 3 * rates.beacon_watts()))
        # Half the output: the machines idle half the time, beacons draw the same.
        self.assertLess(p.watts(0.5), p.watts() - 0.45 * machines)

    def test_the_planner_reports_power_and_the_beacon_tradeoff(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            steps, _ = production.solve("automation-science-pack", 2, machine="assembling-machine-3",
                                        modules="productivity-module-3", beacons="speed-module-3")
            lines = production.power_lines(steps)
        self.assertTrue(all(production.watts(s) > 0 for s in steps))
        self.assertTrue(any(s.tradeoff for s in steps))
        self.assertRegex("\n".join(lines), r"beacons (kept|dropped): [+-]\d+ tiles, [+-][\d.]+ MW")
        self.assertEqual(f"{rates.megawatts(sum(map(production.watts, steps)))} in all", lines[-2])
        # Two of the science pack's machines make 1.8 times the rate: the last line says what that draws.
        times = production.headroom(steps)
        self.assertAlmostEqual(times, min(s.rows * s.rate / s.demand for s in steps))
        self.assertGreater(times, 1.5)
        full = sum(production.watts(s, times) for s in steps)
        self.assertTrue(lines[-1].startswith(f"{rates.megawatts(full)} at full speed ({times:.2g} times the rate)"))

    def test_the_planner_leaves_out_full_speed_where_its_the_target(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            steps, _ = production.solve("iron-gear-wheel", 1)
            steps, _ = production.solve("iron-gear-wheel", production.headroom(steps) / production.SLACK)
        self.assertTrue(production.power_lines(steps)[-1].endswith(" in all"))


class Factory(unittest.TestCase):
    def test_rows_with_cells_take_the_producers_ingredients(self):
        # Fused, the circuits' rows take copper plates and iron; no cable row or line is left.
        p = factory.rows_and_lines(item="electronic-circuit", rate=5, cells=1)
        self.assertEqual({r.step.generator for r in p["rows"]}, {"cell"})
        self.assertNotIn("copper-cable", p["lines"])
        demand = Counter()
        for r in p["rows"]:
            for port in r.ports:
                demand.update(port.demand)
        self.assertAlmostEqual(demand["copper-plate"] / demand["iron-plate"], 1.5)
        self.assertIn("copper-cable", factory.rows_and_lines(item="electronic-circuit", rate=5)["lines"])

    def test_the_compact_search_keeps_cells_only_where_smaller(self):
        from tools.density import density

        def laid(**params):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                got = factory._compact("compact", params, cells=params.pop("cells", 1))
                return got[0]["steps"], got[1].area

        steps, area = laid(item="electronic-circuit", rate=5)
        plain_steps, plain = laid(item="electronic-circuit", rate=5, cells=0)
        self.assertEqual([s.generator for s in steps], ["cell"])
        self.assertNotIn("cell", [s.generator for s in plain_steps])
        self.assertLess(area, plain)
        steps, _ = laid(item="automation-science-pack", rate=1)  # its cell would be larger
        self.assertNotIn("cell", [s.generator for s in steps])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertEqual(density(factory.build(item="electronic-circuit", rate=5).to_dict())[0]["area"], area)

    def test_research_never_lays_out_larger_than_without_it(self):
        # At 7 the acid plant's one inserter leaves its pole north of the pipes, a row taller,
        # and the factory grows from 228 to 240 tiles. The rows sized without research work
        # for a researched player too, so the smaller layout is kept.
        def area(**params):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return factory._compact("compact", params)[1].area

        acid = {"item": "sulfuric-acid", "rate": 10}
        self.assertLessEqual(area(**acid, research="inserter-capacity-bonus=7"), area(**acid))

    def test_rows_without_research_get_a_quarter_of_the_steps_whatever_the_researched_take(self):
        # They're tried after the researched ones, so a tie keeps the researched rows; the
        # biggest requests' researched rows take every step, and they still get compared.
        from unittest import mock

        from tools import compact

        params, given = {"item": "electronic-circuit", "rate": 5, "research": "inserter-capacity-bonus=7"}, []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            laid = compact.build(factory.rows_and_lines(**params))

            def build(p, work, beat):
                researched = any("research" in s.params for s in p["steps"])
                given.append((researched, work.steps))
                if researched:
                    work.spend(work.left)  # the researched rows take every step
                return laid

            with mock.patch.object(compact, "build", build):
                factory._compact("compact", params, budget=0.4)  # a budget no other test asks for
        unresearched = [steps for researched, steps in given if not researched]
        self.assertTrue(unresearched, "rows without research weren't laid out")
        self.assertTrue(all(steps >= compact.STEPS / 4 for steps in unresearched))
        self.assertEqual([researched for researched, _ in given], sorted(r for r, _ in given)[::-1])

    def test_rows_research_leaves_the_same_are_laid_out_once(self):
        from unittest import mock

        from tools import compact

        real, given = compact.build, []
        with mock.patch.object(compact, "build", lambda p, work, beat: given.append(p) or real(p, work, beat)), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore")
            factory._compact("compact", {"item": "lubricant", "rate": 10, "research": "inserter-capacity-bonus=7"},
                             budget=38)  # a budget no other test asks for
        self.assertEqual(len(given), 1)

    def test_effort_multiplies_the_steps_of_the_search_and_the_exact_pass(self):
        from unittest import mock

        from tools import compact

        params, given = {"item": "iron-gear-wheel", "rate": 1}, []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            laid = compact.build(factory.rows_and_lines(**params))
            build = lambda p, work, beat: given.append(("build", work.steps)) or laid  # noqa: E731
            exact = lambda p, beat, work: given.append(("exact", work.steps)) or (None, True)  # noqa: E731
            with mock.patch.object(compact, "build", build), mock.patch.object(compact, "exact", exact):
                factory._compact("compact", params, budget=0.43, effort=3)  # a budget no other test asks for
                factory._compact("compact", params, budget=0.43)
        self.assertEqual(given, [("build", compact.STEPS * 3), ("exact", compact.EXACT * 3),
                                 ("build", compact.STEPS), ("exact", compact.EXACT)])

    def test_effort_gives_the_seconds_safety_as_many_times_over(self):
        # A run that more steps make longer isn't cut by the clock it would have had at effort 1.
        import time
        from unittest import mock

        from tools import compact

        params, given = {"item": "iron-gear-wheel", "rate": 1, "raw": "iron-plate"}, []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            laid = compact.build(factory.rows_and_lines(**params))
            build = lambda p, work, beat: given.append(work.deadline - time.monotonic()) or laid  # noqa: E731
            with mock.patch.object(compact, "build", build), \
                    mock.patch.object(compact, "exact", lambda p, beat, work: (None, True)):
                factory._compact("compact", params, effort=7)
        self.assertGreater(given[0], compact.BUDGET * 6)

    def test_a_search_the_seconds_cut_says_so_and_never_claims_optimal(self):
        import contextlib
        import io
        import time
        from unittest import mock

        from tools import compact

        params = {"item": "iron-gear-wheel", "rate": 1, "raw": "iron-plate", "belt": "fast-transport-belt"}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            laid = compact.build(factory.rows_and_lines(**params))

            def build(p, work, beat):
                while not work.late():  # a machine too slow for the safety
                    time.sleep(0.01)
                return laid

            err = io.StringIO()
            with mock.patch.object(compact, "build", build), contextlib.redirect_stderr(err), \
                    mock.patch.object(compact, "exact", lambda p, beat, work: (None, True)):
                _, got = factory._compact("compact", params, budget=0.05, say=True)
        self.assertTrue(got.late)
        self.assertFalse(got.optimal)
        self.assertIn("budget=0.05 seconds ran out", err.getvalue())

    def test_effort_is_a_whole_number_of_times_one_or_more(self):
        for effort in (0, -2, 2.5, "lots", True):
            with self.subTest(effort=effort), self.assertRaisesRegex(ValueError, "effort"):
                factory.build(item="iron-gear-wheel", rate=1, effort=effort)

    def test_the_cli_refuses_an_effort_that_isnt_one(self):
        import contextlib
        import io

        from tools import bp

        err = io.StringIO()
        with self.assertRaises(SystemExit) as stopped, contextlib.redirect_stderr(err):
            bp.main(["gen", "factory", "item=iron-gear-wheel", "rate=1", "effort=0"])
        self.assertIn("effort", str(stopped.exception.code))

    def test_a_request_the_exact_pass_settles_lays_out_the_same_at_any_effort(self):
        # Iron gears are optimal on shelves at effort 1: more steps can't find smaller, and
        # the same effort always lays out the same.
        params = {"item": "iron-gear-wheel", "rate": 1, "belt": "fast-transport-belt"}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            once = factory.build(**params).to_dict()
            factory._COMPACT.clear()
            again = factory.build(**params, effort=2).to_dict()
            factory._COMPACT.clear()
            self.assertEqual(factory.build(**params, effort=2).to_dict(), again)
        self.assertEqual(again, once)

    def test_the_rows_as_solved_get_a_quarter_of_the_steps_whatever_the_cells_take(self):
        # Cells are laid out first, as their rows are usually the smaller (processing units
        # 4,250 tiles with shared cells against 8,346 without), and can take every step.
        from unittest import mock

        from tools import compact

        params, given = {"item": "electronic-circuit", "rate": 5}, []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            laid = {fused: compact.build(factory.rows_and_lines(**params, cells=fused)) for fused in (0, 1)}

            def build(p, work, beat):
                fused = any(s.generator == "cell" for s in p["steps"])
                given.append((fused, work.steps))
                if fused:
                    work.spend(work.left)  # the cells take every step
                return laid[fused]

            with mock.patch.object(compact, "build", build):
                got = factory._compact("compact", params, budget=1.5)  # a budget no other test asks for
        self.assertEqual([fused for fused, _ in given], [True, False])
        self.assertGreaterEqual(given[1][1], compact.STEPS / 4)
        self.assertEqual(got[1].area, laid[1].area)

    def test_the_search_tries_shared_cells_where_they_differ(self):
        # Cable feeds circuits and advanced circuits: one-user fusion finds nothing, so only the
        # shared cells and the rows as solved are laid out; in green science gears feed inserters
        # and belts, so all three are. Each search after the first has at least a quarter of the
        # steps, and only looks for layouts smaller than the smallest so far (beat).
        import math
        from unittest import mock

        from tools import compact

        def tried(params, areas, budget):
            given = []

            def build(p, work, beat):
                cells = tuple(sorted(f"{s.params['producer']}>{s.item}" for s in p["steps"] if s.generator == "cell"))
                given.append((cells, work.steps, beat))
                return SimpleNamespace(area=areas[len(given) - 1], bp=None)

            with warnings.catch_warnings(), mock.patch.object(compact, "build", build):
                warnings.simplefilter("ignore")
                got = factory._compact("compact", params, budget=budget)
            return given, got

        given, got = tried({"item": "advanced-circuit", "rate": 1}, [800, 900], 1.25)  # budgets no other test asks for
        self.assertEqual([cells for cells, *_ in given], [("copper-cable>electronic-circuit",), ()])
        self.assertEqual([beat for *_, beat in given], [math.inf, 800])
        self.assertGreaterEqual(given[1][1], compact.STEPS / 4)
        self.assertEqual(got[1].area, 800)  # the smaller kept
        given, got = tried({"item": "logistic-science-pack", "rate": 1}, [800, 700, 900], 1.25)
        self.assertEqual([len(cells) for cells, *_ in given], [3, 1, 0])
        self.assertEqual([beat for *_, beat in given], [math.inf, 800, 700])
        self.assertTrue(all(steps >= compact.STEPS / 4 for _, steps, _ in given[1:]))
        self.assertEqual(got[1].area, 700)
        # A tie keeps the rows as solved, as when they were laid out first.
        _, got = tried({"item": "advanced-circuit", "rate": 1}, [800, 800], 1.26)
        self.assertNotIn("cell", [s.generator for s in got[0]["steps"]])

    def test_checks_clean_powered_and_nothing_overlaps(self):
        for params in FACTORIES:
            _, _, bp = factory_built(**params)
            self.assertEqual(check({"blueprint": bp}), [], params)
            assert_powered(self, bp, params)
            tiles = Counter(t for e in bp["entities"] for t in footprint(e))
            self.assertEqual([t for t, n in tiles.items() if n > 1], [], params)

    def test_build_prints_the_oil_line(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            factory.build(item="plastic-bar", rate=3, oil=1, layout="bus")
        self.assertIn("oil: basic-oil-processing", err.getvalue())

    def test_a_split_port_prefers_a_line_that_needs_over_three_quarters_of_it(self):
        # A plain splitter guarantees a line only half: utility science at 0.5/s settled at 0.478/s,
        # its advanced circuits short of the cable a split row gave a line that needed 0.5/s of it.
        p = factory.rows_and_lines("utility-science-pack", 0.5, oil=1)
        split = [q for r in p["rows"] for q in r.ports if len(q.outs) == 2]
        self.assertEqual([(q.name, q.prefer) for q in split], [("copper-cable", "right")] * 2)

        def prefer(*demand):
            row = SimpleNamespace(flow=SimpleNamespace(expect={"x": 10.0}))
            port = factory.Port("out", 0, 0, name="x")
            factory._supply("x", [[(None, (), d)] for d in demand], [(0, port)], [row])
            return port.prefer

        self.assertEqual([prefer(8, 2), prefer(7, 3), prefer(5, 5), prefer(3, 7), prefer(2, 8)],
                         ["left", "none", "none", "none", "right"])

    def test_a_split_port_on_the_bus_serves_the_line_it_prefers_first(self):
        _, p, bp = factory_built(item="utility-science-pack", rate=0.5, oil=1)
        at = {(e["position"]["x"], e["position"]["y"]): e for e in bp["entities"]}
        split = [(job, job.port) for job in p["jobs"] if job.kind == "return" and len(job.port.outs) == 2]
        self.assertEqual([job.part for job, _ in split], [0, 1] * 2)
        for job, port in split:
            splitter = next(e for (x, y), e in at.items() if e["name"] == "splitter" and "filter" not in e
                            and "output_priority" in e and x - 1 == port.x and port.y - 2 < y < port.y)
            self.assertEqual(splitter["output_priority"], "right")
            # Each part's belt turns west to its own line: the right output's to the second.
            turn = at[(port.x + job.part + 0.5, job.rows[0] + 0.5)]
            self.assertEqual((turn["name"], turn["direction"]), ("transport-belt", 12))

    def test_chosen_oil_plan_is_no_larger_built(self):
        # The milp's tile estimate leaves out the factory's water and gate lines: check the
        # pick against the built factory.
        from tools.density import density

        # Utility packs need lubricant (heavy oil) and a lot of petroleum gas: basic mixed in
        # with advanced measured 21,255 tiles built against 17,655 for advanced alone.
        for item, rate in (("plastic-bar", 3), ("plastic-bar", 10), ("utility-science-pack", 0.5)):
            area = {oil: density({"blueprint": factory_built(item=item, rate=rate, oil=oil)[2]})[0]["area"]
                    for oil in (1, "advanced")}
            self.assertLessEqual(area[1], area["advanced"], (item, rate))

    def test_a_row_fed_fluid_on_its_bottom_tile_clears_its_corridor(self):
        # Coal liquefaction takes coal by belt (a corridor tap south of the row) and steam on the
        # row's bottom tile: the row stands a tile further north so steam can come up past the tap.
        _, _, bp = factory_built(item="plastic-bar", rate=1.5, oil="coal")
        self.assertEqual(check({"blueprint": bp}), [])

    def test_coal_factory_primes_liquefaction_once(self):
        # Its heavy oil line starts empty, as in a player's game: the flow test puts four crafts'
        # worth into each liquefaction refinery once, and the factory tells the player to.
        steps, _ = production.solve("plastic-bar", 1.5, oil="coal")
        self.assertEqual(production.primes(steps), {"coal-liquefaction": {"heavy-oil": 100}})
        self.assertEqual(production.primes(production.solve("plastic-bar", 1.5, oil=1)[0]), {})
        for layout in ("bus", "compact"):
            (flow,) = factory.flow_tests(item="plastic-bar", rate=1.5, oil="coal", layout=layout)
            self.assertEqual(flow.prime, {"coal-liquefaction": {"heavy-oil": 100}}, layout)

    def test_each_fluid_line_is_one_network_of_its_own(self):
        _, p, bp = factory_built(**FACTORIES[1])
        nets = pipe_networks(bp)
        fluids = {}
        for tile, fluid in p["fluid_tiles"].items():
            fluids.setdefault(nets[tile], set()).add(fluid)
        self.assertTrue(all(len(f) == 1 for f in fluids.values()), fluids)
        # Each fluid's bus pipes are one network (past a cracking gate's pump is another).
        made = Counter(f for f in fluids.values() for f in f)
        self.assertEqual(made, {"water": 1, "crude-oil": 1, "heavy-oil": 1, "light-oil": 1, "petroleum-gas": 1})

    def test_busy_lines_split_between_belts(self):
        # 15 cable/s would fill a yellow belt to the top: two lines, each from its own rows.
        _, p, _ = factory_built(item="electronic-circuit", rate=5)
        self.assertEqual(len(p["lines"]["copper-cable"]), 2)
        _, p, _ = factory_built(item="transport-belt", rate=15)  # 22.5 iron/s comes in on two belts
        self.assertEqual([round(ln.demand, 2) for ln in p["lines"]["iron-plate"]], [11.25, 11.25])
        self.assertEqual(len(p["lines"]["transport-belt"]), 2)  # and leaves on two

    def test_a_row_can_feed_two_lines(self):
        # 80 cable/s from three rows of 30 for two belts' worth of users: the middle
        # row splits as it leaves, half to each line.
        _, p, bp = factory_built(item="processing-unit", rate=1, oil="advanced", machine="assembling-machine-3",
                                 belt="express-transport-belt")
        outs = [len(q.outs) for r in p["rows"] if r.step.item == "copper-cable" for q in r.ports if q.kind == "out"]
        self.assertEqual(outs, [1, 2, 1])
        self.assertEqual(check({"blueprint": bp}), [])

    def test_flow_test_feeds_the_bottom_and_drains_the_top(self):
        for params in FACTORIES[:2]:
            bp, p, _ = factory_built(**params)
            ids = {e.id for e in bp.entities if e.id}
            (flow,) = factory.flow_tests(**params, layout="bus")
            named = {f.entity for f in flow.feed} | set(flow.drain) | {f.entity for f in flow.fluids}
            self.assertLessEqual(named, ids, params)
            self.assertEqual(flow.drain, [f"out {ln.name} {ln.column}" for ln in p["lines"][params["item"]]])
            self.assertEqual({f.item for f in flow.feed}, {ln.name for named in p["lines"].values()
                                                           for ln in named if ln.supplied and not ln.fluid})

    def test_description_fits_the_game(self):
        for params in FACTORIES:
            _, _, bp = factory_built(**params)
            self.assertLessEqual(len(bp["description"].encode()), 500, params)


class Platform(unittest.TestCase):
    def build(self, **params):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return platform.build(**params).to_dict()["blueprint"]

    def test_nothing_stands_in_a_railguns_line(self):
        # Railgun shots hit everything along their line (north), own turrets included.
        for params in ({}, {"railguns": 6, "guns": 9, "thrusters": 1}):
            bp = self.build(**params)
            rails = [e for e in bp["entities"] if e["name"] == "railgun-turret"]
            others = [e for e in bp["entities"] if e["name"] != "railgun-turret"]
            for r in rails:
                ahead = [e for e in others if abs(e["position"]["x"] - r["position"]["x"]) < 2.5
                         and e["position"]["y"] < r["position"]["y"]]
                self.assertEqual(ahead, [], params)

    def test_thrusters_have_empty_space_behind(self):
        bp = self.build(thrusters=3)
        tiles = {(t["position"]["x"], t["position"]["y"]) for t in bp["tiles"]}
        for e in bp["entities"]:
            if e["name"] == "thruster":
                x, y = e["position"]["x"], e["position"]["y"]
                behind = [(tx, ty) for tx, ty in tiles if abs(tx + 0.5 - x) < 2 and ty > y + 2]
                self.assertEqual(behind, [])

    def test_railguns_target_big_and_huge_in_the_games_format(self):
        bp = self.build()
        for e in bp["entities"]:
            if e["name"] == "railgun-turret":
                self.assertEqual([t["index"] for t in e["priority-list"]], list(range(1, 9)))
                self.assertTrue(all(t["name"].startswith(("big-", "huge-")) for t in e["priority-list"]))
                self.assertIs(e["ignore-unprioritised"], True)

    def test_nothing_stands_in_a_railguns_arc(self):
        # A railgun fires in a 72-degree arc ahead of it (turn_range 0.2); with gun
        # turrets in its row, none may have a corner inside that arc.
        for params in ({"railguns": 6, "guns": 9, "thrusters": 1, "layout": "front"},
                       {"railguns": 3, "guns": 8, "thrusters": 1, "layout": "front"},
                       {"railguns": 6, "guns": 9, "thrusters": 1}):
            bp = self.build(**params)
            rails = [e for e in bp["entities"] if e["name"] == "railgun-turret"]
            guns = [e for e in bp["entities"] if e["name"] == "gun-turret"]
            for r in rails:
                for g in guns:
                    for cx in (-1, 1):
                        for cy in (-1, 1):
                            dx = g["position"]["x"] + cx - r["position"]["x"]
                            ahead = r["position"]["y"] - (g["position"]["y"] + cy)
                            if ahead > 0:
                                self.assertGreater(math.degrees(math.atan2(abs(dx), ahead)), 36, (params, g))

    def test_front_layout_puts_gun_turrets_in_the_railguns_row(self):
        bp = self.build(railguns=3, guns=8, thrusters=1, layout="front")
        row = sorted((e["position"]["x"], e["name"]) for e in bp["entities"]
                     if e["name"] in ("railgun-turret", "gun-turret"))
        self.assertEqual([n[:4] for _, n in row], ["gun-", "gun-", "rail"] * 3 + ["gun-", "gun-"])
        tops = {e["name"]: e["position"]["y"] - (2.5 if e["name"] == "railgun-turret" else 1) for e in bp["entities"]
                if e["name"] in ("railgun-turret", "gun-turret")}
        self.assertEqual(tops["railgun-turret"], tops["gun-turret"])  # front edges flush
        with self.assertRaises(ValueError):
            self.build(layout="ring")

    def test_powered_and_check_clean(self):
        for params in ({"railguns": 6, "guns": 9, "thrusters": 1},
                       {"railguns": 6, "guns": 9, "thrusters": 1, "layout": "front"},
                       {"railguns": 20, "guns": 24, "thrusters": 1, "layout": "front"},
                       {"railguns": 2, "guns": 12, "thrusters": 1, "layout": "front"},
                       {"railguns": 20, "guns": 24, "thrusters": 1, "cargo_bays": 8, "margin": 16}):
            bp = self.build(**params)
            self.assertEqual(errors({"blueprint": bp}), [], params)
            assert_powered(self, bp, "platform")  # the railguns; gun turrets need no power

    def test_cargo_bays_stand_beside_the_hub_joined_to_it(self):
        # A bay adds hub slots only joined to the hub, directly or through other bays
        # (NOTES.md): they fill the hub's rows east and west, nearest first, on
        # foundation, clear of every other entity and of the hub (tiles -4..3).
        from draftsman.data import entities as protos

        def footprint(e):
            (x0, y0), (x1, y1) = protos.raw[e["name"]]["collision_box"]
            x, y = e["position"]["x"], e["position"]["y"]
            return {(tx, ty) for tx in range(math.floor(x + x0), math.ceil(x + x1))
                    for ty in range(math.floor(y + y0), math.ceil(y + y1))}

        bp = self.build(railguns=1, guns=2, thrusters=1, cargo_bays=8)
        bays = [e for e in bp["entities"] if e["name"] == "cargo-bay"]
        self.assertEqual(sorted((e["position"]["x"], e["position"]["y"]) for e in bays),
                         sorted((s * x, y) for x in (6, 10) for s in (1, -1) for y in (-2, 2)))
        tiles = {(t["position"]["x"], t["position"]["y"]) for t in bp["tiles"]}
        hub = {(x, y) for x in range(-4, 4) for y in range(-4, 4)}
        others = set().union(*(footprint(e) for e in bp["entities"] if e["name"] != "cargo-bay"))
        for b in bays:
            self.assertEqual(len(footprint(b)), 16)
            self.assertLessEqual(footprint(b), tiles)
            self.assertFalse(footprint(b) & (hub | others), b)
        self.assertEqual(errors({"blueprint": bp}), [])
        nearest = self.build(cargo_bays=3)["entities"]
        self.assertEqual(sorted((e["position"]["x"], e["position"]["y"]) for e in nearest if e["name"] == "cargo-bay"),
                         [(-6, -2), (6, -2), (6, 2)])

    def test_filed_platforms_are_what_the_generator_builds(self):
        # library/platforms/ holds the generator's output for these parameters: the 32-railgun
        # platform of platform-foundation, and the promethium platform of platform-bays with
        # the hub feeding its turrets (platform-feed).
        from tools.plan import FILED_PLATFORM, PROMETHIUM_PLATFORM

        filed = {}
        for path in filter(is_entry, (Path(__file__).parent.parent / "library" / "platforms").glob("*.json")):
            bp = json.loads(path.read_text())["blueprint"]
            filed[bp["label"]] = bp
        for params in (FILED_PLATFORM, PROMETHIUM_PLATFORM):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                bp = platform.build(**{k: v for k, v in params.items()
                                       if k in inspect.signature(platform.build).parameters}).to_dict()["blueprint"]
            self.assertIn(bp["label"], list(filed), params)
            self.assertEqual(filed[bp["label"]], bp, params)

    def test_description_says_how_a_platform_with_bays_rebuilds(self):
        # The hub rebuilds only with construction-robotics researched, from what it
        # holds; bays are for that stock (NOTES.md). Without bays, nothing to say.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            bays = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8).description
            plain = platform.build(railguns=32, guns=32, thrusters=1).description
        self.assertIn("construction-robotics", bays)
        self.assertIn("foundation", bays)
        self.assertNotIn("construction-robotics", plain)
        self.assertLessEqual(len(bays.encode()), 500)  # the game cuts the rest

    def test_label_counts_in_the_singular_and_plural(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertEqual(platform.build(railguns=1, guns=1, thrusters=1, cargo_bays=1).label,
                             "Platform: 1 railgun, 1 gun turret, 1 thruster, 1 cargo bay")
            self.assertEqual(platform.build(railguns=2, guns=0, thrusters=2).label,
                             "Platform: 2 railguns, 0 gun turrets, 2 thrusters")

    def test_margin_is_spare_foundation_at_the_sides(self):
        # Asteroids eat foundation from the side ends inward, every row alike (NOTES.md):
        # margin adds columns there. Nothing moves, and nothing changes in front or
        # behind, where the thrusters need empty space.
        def extent(bp):
            xs, ys = [t["position"]["x"] for t in bp["tiles"]], [t["position"]["y"] for t in bp["tiles"]]
            return min(xs), max(xs), min(ys), max(ys)

        plain = self.build(railguns=4, guns=6, thrusters=1)
        wide = self.build(railguns=4, guns=6, thrusters=1, margin=5)
        x0, x1, y0, y1 = extent(plain)
        self.assertEqual(extent(wide), (x0 - 5, x1 + 5, y0, y1))
        self.assertEqual(len(wide["tiles"]), len(plain["tiles"]) + 2 * 5 * (y1 - y0 + 1))
        self.assertEqual(wide["entities"], plain["entities"])
        with self.assertRaises(ValueError):
            self.build(margin=-1)

    def test_flight_takes_supplies_for_the_hub(self):
        # Spares the hub rebuilds from and repair packs it repairs with.
        [flight] = platform.flight_tests(supplies={"repair-pack": 100})
        self.assertEqual(flight.supplies, {"repair-pack": 100})
        self.assertEqual(platform.flight_tests()[0].supplies, {})

    def test_a_flight_can_hold_its_stock(self):
        # A measurement holds what it supplies (validator.flight.Flight.hold); a trip holds nothing.
        [flight] = platform.flight_tests(supplies={"railgun-turret": 10}, hold=["railgun-turret"])
        self.assertEqual(flight.hold, ["railgun-turret"])
        self.assertEqual(platform.flight_tests()[0].hold, [])

    def test_a_round_trip_can_take_a_shock_as_it_turns(self):
        # A gap in the railgun line where asteroids are thickest, for the hub to close.
        self.assertEqual(platform.flight_tests(start=0.0, turn=0.02, shock=8)[0].shock, 8)
        self.assertEqual(platform.flight_tests()[0].shock, 0)
        with self.assertRaises(ValueError):
            platform.flight_tests(shock=8)  # no turn to take it at

    def test_a_trip_can_set_out_from_home_by_way_of_stops(self):
        # home and via: it sets out from Nauvis orbit, flies the stops to the route's origin, makes
        # its trip, and comes home the same way (validator.flight.Flight).
        [flight] = platform.flight_tests(turn=0.02, home="nauvis", via=["fulgora", "aquilo"])
        self.assertEqual((flight.home, flight.via), ("nauvis", ["fulgora", "aquilo"]))
        self.assertEqual((platform.flight_tests()[0].home, platform.flight_tests()[0].via), ("", []))
        with self.assertRaises(ValueError):
            platform.flight_tests(via=["aquilo"])  # stops on the way from nowhere
        with self.assertRaises(ValueError):
            platform.flight_tests(start=0.1, turn=0.2, home="nauvis")  # from home it flies the whole route

    def test_a_round_trip_turns_and_a_fed_platform_can_ready_in_orbit(self):
        [flight] = platform.flight_tests(turn=0.02, fill=True, ammo_feed=True)
        self.assertEqual((flight.turn, flight.fill), (0.02, True))
        self.assertEqual((platform.flight_tests()[0].turn, platform.flight_tests()[0].fill), (0.0, False))
        with self.assertRaises(ValueError):
            platform.flight_tests(fill=True)  # nothing for the hub to fill without its feed
        with self.assertRaises(ValueError):
            platform.flight_tests(start=0.1, turn=0.05)  # turns before it starts
        with self.assertRaises(ValueError):
            platform.flight_tests(start=0.1, reverse=True, turn=0.2)  # a flight back has nowhere to turn

    def test_side_guns_stand_at_both_side_ends(self):
        # Asteroids eat foundation from the side ends inward, past the gun row's reach
        # (NOTES.md): side_guns stands that many gun turrets in a column at each outer
        # edge, from the gun row down, on foundation, clear of everything else and out
        # of every railgun's arc. Nothing else changes.
        params = {"railguns": 32, "guns": 32, "thrusters": 1, "cargo_bays": 8, "fuel": True, "reserve": True,
                  "power": 2}
        plain, sides = self.build(**params), self.build(**params, side_guns=4)
        self.assertEqual(sides["entities"][:len(plain["entities"])], plain["entities"])
        self.assertEqual(sides["tiles"], plain["tiles"])
        added = sides["entities"][len(plain["entities"]):]
        self.assertEqual([e["name"] for e in added], ["gun-turret"] * 8)
        floor = {(t["position"]["x"], t["position"]["y"]) for t in sides["tiles"]}
        west, east = min(x for x, _ in floor), max(x for x, _ in floor)
        taken = {t for e in plain["entities"] for t in footprint(e)}
        for g in added:
            tiles = footprint(g)
            self.assertTrue(set(tiles) <= floor, g)
            self.assertFalse(set(tiles) & taken, g)
            self.assertIn(min(x for x, _ in tiles) if g["position"]["x"] < 0 else max(x for x, _ in tiles),
                          (west, east))
            taken |= set(tiles)
        self.assertEqual(sum(g["position"]["x"] < 0 for g in added), 4)
        rails = [e for e in sides["entities"] if e["name"] == "railgun-turret"]
        for r in rails:
            for g in added:
                for cx in (-1, 1):
                    for cy in (-1, 1):
                        dx = g["position"]["x"] + cx - r["position"]["x"]
                        ahead = r["position"]["y"] - (g["position"]["y"] + cy)
                        if ahead > 0:
                            self.assertGreater(math.degrees(math.atan2(abs(dx), ahead)), 36, g)
        self.assertEqual(errors({"blueprint": sides}), [])
        with self.assertRaises(ValueError):
            self.build(**params, side_guns=50)  # more than the side ends hold

    def test_flight_takes_a_magazine_for_the_gun_turrets(self):
        # Uranium can't be made in space: a flight can stock piercing rounds instead.
        [flight] = platform.flight_tests(magazine="piercing-rounds-magazine")
        self.assertEqual(flight.ammo, {"railgun-turret": "railgun-ammo", "gun-turret": "piercing-rounds-magazine",
                                       "rocket-turret": "rocket"})
        self.assertEqual(platform.flight_tests()[0].ammo, platform.AMMO)

    def test_rocket_turrets_take_the_big_asteroids_and_railguns_the_huge(self):
        # A rocket takes 10% off a big asteroid's health and kills it in 3 with the flight
        # research, where a railgun shot is a tenth of a hub slot and a rocket a hundredth;
        # huge asteroids shrug rockets off (99%), so railguns keep them (NOTES.md). The
        # rocket turrets stand in a row behind the gun turrets, ahead of the gap above the
        # hub, clear of the chunk belt: out of every railgun's line, on foundation.
        params = {"railguns": 32, "guns": 32, "thrusters": 1, "cargo_bays": 8, "fuel": True, "reserve": True,
                  "power": 2, "promethium": True}
        bp = self.build(**params, rockets=8)
        rockets = [e for e in bp["entities"] if e["name"] == "rocket-turret"]
        guns = [e for e in bp["entities"] if e["name"] == "gun-turret"]
        rails = [e for e in bp["entities"] if e["name"] == "railgun-turret"]
        self.assertEqual(len(rockets), 8)
        self.assertEqual(len(guns), 32)
        for e in rockets:
            self.assertEqual([t["index"] for t in e["priority-list"]], [1, 2, 3, 4])
            self.assertTrue(all(t["name"].startswith("big-") for t in e["priority-list"]), e)
            self.assertIs(e["ignore-unprioritised"], True)
            self.assertGreater(e["position"]["y"], max(g["position"]["y"] for g in guns))
            self.assertLessEqual(e["position"]["y"] + 1.5, -platform.HUB - 2)  # the gap above the hub stays clear
        for r in rails:
            self.assertTrue(all(t["name"].startswith("huge-") for t in r["priority-list"]), r)
        floor = {(t["position"]["x"], t["position"]["y"]) for t in bp["tiles"]}
        taken = Counter(t for e in bp["entities"] for t in footprint(e))
        self.assertEqual([t for t, n in taken.items() if n > 1], [])
        for e in rockets:
            self.assertTrue(set(footprint(e)) <= floor, e)
        belt = {e["position"]["x"] for e in bp["entities"] if e["name"] == "transport-belt"
                and e.get("direction", 0) == 8}  # the chunk belt, flowing south
        for e in rockets:
            self.assertFalse({x + 0.5 for x, _ in footprint(e)} & belt, e)
        self.assertEqual(errors({"blueprint": bp}), [])
        self.assertEqual(self.build(**params, rockets=0), self.build(**params))

    def test_filed_platform_is_what_build_makes(self):
        # New options leave the default as it was: the filed design still builds the same.
        filed = json.loads((LIBRARY / "platforms" / "platform-32-railguns-32-gun-turrets-1-thruster-8-cargo-bays.json")
                           .read_text())["blueprint"]
        bp = self.build(railguns=32, guns=32, thrusters=1, cargo_bays=8)
        self.assertEqual(bp["entities"], filed["entities"])
        self.assertEqual(bp["tiles"], filed["tiles"])
        self.assertEqual(self.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=False), bp)


def tiles_of(e: dict) -> set[tuple[int, int]]:
    from draftsman.data import entities as protos

    (x0, y0), (x1, y1) = protos.raw[e["name"]]["collision_box"]
    if e.get("direction", 0) in (4, 12):
        x0, y0, x1, y1 = -y1, x0, -y0, x1
    x, y = e["position"]["x"], e["position"]["y"]
    return {(tx, ty) for tx in range(math.floor(x + x0), math.ceil(x + x1))
            for ty in range(math.floor(y + y0), math.ceil(y + y1))}


def fluid_ends(e: dict) -> list[tuple[tuple[int, int], str]]:
    """(the tile a connection points into, its box) for chemical plants and thrusters built unrotated."""
    from draftsman.data import entities as protos

    p = protos.raw[e["name"]]
    if e["name"] == "chemical-plant":
        boxes = [(b["production_type"], b) for b in p["fluid_boxes"]]
    elif e["name"] == "thruster":
        boxes = [("fuel", p["fuel_fluid_box"]), ("oxidizer", p["oxidizer_fluid_box"])]
    else:
        return []
    assert e.get("direction", 0) == 0, e
    x, y = e["position"]["x"], e["position"]["y"]
    out = []
    for kind, box in boxes:
        for c in box["pipe_connections"]:
            dx, dy = pipes.VEC[c["direction"]]
            out.append(((math.floor(x + c["position"][0]) + dx, math.floor(y + c["position"][1]) + dy), kind))
    return out


class PlatformFuel(unittest.TestCase):
    """fuel=True: the platform makes its own thruster fuel and oxidizer from asteroid chunks."""

    def setUp(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.bp = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True).to_dict()["blueprint"]
        self.ents = self.bp["entities"]

    def named(self, name, **match):
        return [e for e in self.ents if e["name"] == name and all(e.get(k) == v for k, v in match.items())]

    def test_check_clean_and_nothing_overlaps(self):
        self.assertEqual(errors({"blueprint": self.bp}), [])
        seen = {}
        floor = {(t["position"]["x"], t["position"]["y"]) for t in self.bp["tiles"]}
        for e in self.ents:
            for t in tiles_of(e):
                self.assertNotIn(t, seen, (e, seen.get(t)))
                seen[t] = e
                if e["name"] != "asteroid-collector":
                    self.assertIn(t, floor, e)

    def test_collectors_sit_in_the_railguns_row_facing_out(self):
        # Chunks are made in front, where the turrets break asteroids up: collectors
        # elsewhere catch almost none (NOTES.md). Their front row and the 3 ahead are
        # empty space, and they stay out of every railgun's 72-degree arc.
        floor = {(t["position"]["x"], t["position"]["y"]) for t in self.bp["tiles"]}
        top = min(y for _, y in floor)
        rails = self.named("railgun-turret")
        self.assertEqual(len(rails), 32)
        collectors = self.named("asteroid-collector")
        self.assertEqual(len(collectors), 2)
        for c in collectors:
            self.assertEqual(c.get("direction", 0), 0)
            self.assertEqual({f["name"] for f in c["chunk-filter"]},
                             {"metallic-asteroid-chunk", "carbonic-asteroid-chunk", "oxide-asteroid-chunk"})
            x, y = c["position"]["x"], c["position"]["y"]
            self.assertEqual(y, top + 0.5)
            ahead = {(math.floor(x) + dx, top - k) for dx in (-1, 0, 1) for k in range(1, 5)}
            self.assertFalse(ahead & floor)
            for r in rails:
                for cx in (-1.5, 1.5):
                    dx = x + cx - r["position"]["x"]
                    front = r["position"]["y"] - (y - 1.5)
                    if front > 0:
                        self.assertGreater(math.degrees(math.atan2(abs(dx), front)), 36, (c, r))

    def test_one_belt_runs_from_the_collectors_to_a_void(self):
        # Chunks only: every crusher takes its own kind off it and puts back what it
        # returns; what reaches the end goes over the back edge into space.
        belts = {(math.floor(e["position"]["x"]), math.floor(e["position"]["y"])): e.get("direction", 0)
                 for e in self.named("transport-belt")}
        floor = {(t["position"]["x"], t["position"]["y"]) for t in self.bp["tiles"]}
        ins = {(math.floor(e["position"]["x"]), math.floor(e["position"]["y"])): e
               for e in self.ents if e["name"].endswith("inserter")}

        def follow(tile):
            path = [tile]
            while True:
                dx, dy = pipes.VEC[belts[path[-1]]]
                nxt = (path[-1][0] + dx, path[-1][1] + dy)
                if nxt not in belts:
                    return path
                path.append(nxt)

        ends = set()
        for c in self.named("asteroid-collector"):
            x, y = math.floor(c["position"]["x"]), math.floor(c["position"]["y"])
            self.assertEqual(ins[(x, y + 2)].get("direction", 0), 0)  # takes from the collector north of it
            ends.add(follow((x, y + 3))[-1])
        [(ex, ey)] = ends
        void = ins[(ex, ey + 1)]
        self.assertEqual((void["name"], void.get("direction", 0)), ("fast-inserter", 0))
        self.assertNotIn((ex, ey + 2), floor)  # it drops into space

    def test_each_crusher_feeds_its_plant_and_returns_its_chunk(self):
        expect = {"oxide-asteroid-crushing": "ice-melting", "carbonic-asteroid-crushing": "thruster-fuel",
                  "metallic-asteroid-crushing": "thruster-oxidizer"}
        crushers = self.named("crusher")
        self.assertEqual(sorted(c["recipe"] for c in crushers), sorted(["oxide-asteroid-crushing"] * 2 +
                                                                        ["carbonic-asteroid-crushing",
                                                                         "metallic-asteroid-crushing"]))
        at = {}
        for e in self.ents:
            for t in tiles_of(e):
                at[t] = e
        for c in crushers:
            mine = tiles_of(c)
            near = {at[(x + dx, y)]["entity_number"]: at[(x + dx, y)] for x, y in mine for dx in (-1, 1)
                    if (x + dx, y) in at and at[(x + dx, y)]["name"].endswith("inserter")}
            chunk = c["recipe"].replace("-crushing", "-chunk")
            returns = [i for i in near.values() if i.get("use_filters") and [f["name"] for f in i["filters"]] == [chunk]]
            self.assertEqual(len(returns), 1, c)
            # Some inserter beside the crusher drops into the plant that uses its product.
            plants = []
            for i in near.values():
                dx, dy = pipes.VEC[i.get("direction", 0)]
                x, y = math.floor(i["position"]["x"]), math.floor(i["position"]["y"])
                if (x - dx, y - dy) in at:
                    plants.append(at[(x - dx, y - dy)].get("recipe"))
            self.assertIn(expect[c["recipe"]], plants, c)

    def test_fuel_and_oxidizer_reach_the_thruster_on_their_own_lines(self):
        nets = pipes.networks(self.bp)
        touch = {}
        for e in self.ents:
            for tile, box in fluid_ends(e):
                if tile in nets:
                    kind = box if e["name"] == "thruster" else e["recipe"]
                    touch.setdefault(nets[tile], set()).add((kind, box if e["name"] != "thruster" else "input"))
        lines = sorted(touch.values(), key=sorted)
        self.assertEqual(lines, sorted([{("fuel", "input"), ("thruster-fuel", "output")},
                                        {("oxidizer", "input"), ("thruster-oxidizer", "output")}], key=sorted))
        # Each fuel and oxidizer plant gets its water straight from an ice plant above it.
        plants = {(e["position"]["x"], e["position"]["y"]): e["recipe"] for e in self.named("chemical-plant")}
        for (x, y), recipe in plants.items():
            if recipe in ("thruster-fuel", "thruster-oxidizer"):
                self.assertEqual(plants.get((x, y - 3)), "ice-melting", recipe)

    def test_refuses_what_it_doesnt_do(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaisesRegex(ValueError, "one thruster"):
                platform.build(railguns=32, guns=32, thrusters=2, fuel=True)
            with self.assertRaisesRegex(ValueError, "rows"):
                platform.build(railguns=32, guns=32, thrusters=1, layout="front", fuel=True)

    def test_flight_makes_its_own_fuel(self):
        [flight] = platform.flight_tests(fuel=True, research={"railgun-damage": 2})
        self.assertFalse(flight.fuel)  # no fuel by script
        self.assertEqual(flight.research, {"railgun-damage": 2, "space-platform": 1, "space-platform-thruster": 1})
        # It starts as if it arrived from the last leg: standing still it meets too few asteroids to start.
        self.assertTrue(flight.primed)
        self.assertEqual(flight.start_speed, platform.CRUISE)
        [plain] = platform.flight_tests()
        self.assertEqual((plain.fuel, plain.primed, plain.start_speed), (True, False, 0.0))

    def test_reserve_tanks_sit_on_the_thrusters_west_inputs(self):
        # reserve=True: a storage tank on each of the thruster's free west inputs, fuel on
        # its top row and oxidizer on its middle one, joined straight to it, so the tank
        # shares the line's one fill level (NOTES.md). On foundation, clear of the empty
        # strip behind the thruster.
        self.assertEqual(self.named("storage-tank"), [])  # fuel=True alone is unchanged
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            bp = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True,
                                reserve=True).to_dict()["blueprint"]
            with self.assertRaisesRegex(ValueError, "reserve"):
                platform.build(railguns=32, guns=32, thrusters=1, reserve=True)
        self.assertEqual(errors({"blueprint": bp}), [])
        [t] = [e for e in bp["entities"] if e["name"] == "thruster"]
        tx, ty = t["position"]["x"], t["position"]["y"]
        tanks = sorted((e for e in bp["entities"] if e["name"] == "storage-tank"), key=lambda e: e["position"]["y"])
        self.assertEqual([(e["position"]["x"], e["position"]["y"], e.get("direction", 0)) for e in tanks],
                         [(tx - 3.5, ty - 3, 0), (tx - 3.5, ty + 1, 4)])
        floor = {(p["position"]["x"], p["position"]["y"]) for p in bp["tiles"]}
        seen = set()
        for e in bp["entities"]:
            for tile in tiles_of(e):
                self.assertNotIn(tile, seen, e)
                seen.add(tile)
        for e in tanks:
            self.assertLessEqual(set(tiles_of(e)), floor)
        self.assertFalse({(x, y) for x in range(-2, 2) for y in range(15, 20)} & floor)  # behind the thruster

    def test_flight_fills_the_reserve(self):
        from draftsman.data import entities as protos

        from validator.flight import PRIME

        tank = protos.raw["storage-tank"]["fluid_box"]["volume"]
        [flight] = platform.flight_tests(fuel=True, reserve=True)
        self.assertFalse(flight.fuel)
        self.assertGreater(flight.primed, PRIME + tank)  # more than the line and its tank hold: the game fills them
        [alone] = platform.flight_tests(fuel=True)
        self.assertEqual(alone.primed, PRIME)
        # A control: the fuelled layout with fuel by script, flown as the plain one is.
        [control] = platform.flight_tests(fuel=True, script_fuel=True)
        self.assertEqual((control.fuel, control.primed, control.start_speed), (True, 0, 0.0))


class PlatformAdvancedFuel(PlatformFuel):
    """fuel="advanced": the module on the advanced thruster recipes, 1,500 fuel or oxidizer from 2
    carbon or iron ore, a calcite and 100 water, against 75 from 2 and 10 (NOTES.md)."""

    def setUp(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.bp = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8,
                                     fuel="advanced").to_dict()["blueprint"]
        self.ents = self.bp["entities"]

    def takes_from(self, crusher) -> set:
        """(what each inserter taking from this crusher drops into, its filter)."""
        at = {t: e for e in self.ents for t in tiles_of(e)}
        mine, out = set(tiles_of(crusher)), set()
        for i in self.ents:
            if not i["name"].endswith("inserter"):
                continue
            dx, dy = pipes.VEC[i.get("direction", 0)]  # the side it picks up from
            x, y = math.floor(i["position"]["x"]), math.floor(i["position"]["y"])
            if (x + dx, y + dy) in mine:
                to = at.get((x - dx, y - dy), {})
                out.add((to.get("recipe") or to.get("name"),
                         tuple(f["name"] for f in i["filters"]) if i.get("use_filters") else ()))
        return out

    def test_each_crusher_feeds_its_plant_and_returns_its_chunk(self):
        # An oxide crusher stands across its side's two plants: ice into the ice plant, calcite
        # into the thruster plant, and the calcite they don't take onto the belt, to the void, so
        # it never stops for calcite (it makes 2 a craft with 3 ice; a plant takes 1 a 100 water).
        # The carbonic and metallic crushers hand theirs straight to their thruster plant.
        crushers = self.named("crusher")
        self.assertEqual(sorted(c["recipe"] for c in crushers), sorted(
            ["advanced-oxide-asteroid-crushing"] * 2 + ["carbonic-asteroid-crushing", "metallic-asteroid-crushing"]))
        fed = []
        for c in crushers:
            out = self.takes_from(c)
            chunk = c["recipe"].replace("advanced-", "").replace("-crushing", "-chunk")
            self.assertIn(("transport-belt", (chunk,)), out, c)  # the chunk it returns, back on the belt
            if c["recipe"].startswith("advanced-oxide"):
                self.assertIn(("ice-melting", ()), out, c)
                self.assertIn(("transport-belt", ("calcite",)), out, c)
                [plant] = {to for to, _ in out} & {"advanced-thruster-fuel", "advanced-thruster-oxidizer"}
                fed.append(plant)
            else:
                plant = {"carbonic": "advanced-thruster-fuel", "metallic": "advanced-thruster-oxidizer"}[chunk.split("-")[0]]
                self.assertIn((plant, ()), out, c)
        self.assertEqual(sorted(fed), ["advanced-thruster-fuel", "advanced-thruster-oxidizer"])

    def test_fuel_and_oxidizer_reach_the_thruster_on_their_own_lines(self):
        nets = pipes.networks(self.bp)
        touch = {}
        for e in self.ents:
            for tile, box in fluid_ends(e):
                if tile in nets:
                    kind = box if e["name"] == "thruster" else e["recipe"]
                    touch.setdefault(nets[tile], set()).add((kind, box if e["name"] != "thruster" else "input"))
        lines = sorted(touch.values(), key=sorted)
        self.assertEqual(lines, sorted([{("fuel", "input"), ("advanced-thruster-fuel", "output")},
                                        {("oxidizer", "input"), ("advanced-thruster-oxidizer", "output")}], key=sorted))
        plants = {(e["position"]["x"], e["position"]["y"]): e["recipe"] for e in self.named("chemical-plant")}
        for (x, y), recipe in plants.items():
            if recipe.startswith("advanced-thruster"):
                self.assertEqual(plants.get((x, y - 3)), "ice-melting", recipe)  # its water, straight from above

    def test_flight_makes_its_own_fuel(self):
        [flight] = platform.flight_tests(fuel="advanced", research={"railgun-damage": 2})
        self.assertFalse(flight.fuel)  # no fuel by script
        self.assertEqual(flight.research, {"railgun-damage": 2, "space-platform": 1, "space-platform-thruster": 1,
                                           "advanced-asteroid-processing": 1})
        self.assertTrue(flight.primed)

    def test_refuses_a_fuel_it_doesnt_make(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaisesRegex(ValueError, "fuel"):
                platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel="nuclear")

    def test_the_filed_design_says_what_to_research(self):
        from tools.plan import PROMETHIUM_PLATFORM

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            bp = platform.build(**{**PROMETHIUM_PLATFORM, "fuel": "advanced"})
        self.assertIn("advanced-asteroid-processing", bp.description)
        self.assertLessEqual(len(bp.description.encode()), 500)  # the game cuts the rest
        self.assertLessEqual(len(bp.label.encode()), 200)

    def test_the_full_design_fits(self):
        # With 24 bays, the reserve, the plants, the hub feed and promethium, nothing overlaps,
        # everything stands on foundation, and the strip behind the thruster stays empty.
        from tools.plan import PROMETHIUM_PLATFORM

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            bp = platform.build(**{**PROMETHIUM_PLATFORM, "fuel": "advanced"}).to_dict()["blueprint"]
        self.assertEqual(errors({"blueprint": bp}), [])
        floor = {(t["position"]["x"], t["position"]["y"]) for t in bp["tiles"]}
        seen = {}
        for e in bp["entities"]:
            for t in tiles_of(e):
                self.assertNotIn(t, seen, (e, seen.get(t)))
                seen[t] = e
                if e["name"] != "asteroid-collector":
                    self.assertIn(t, floor, e)
        [t] = [e for e in bp["entities"] if e["name"] == "thruster"]
        back = math.floor(t["position"]["y"] + 2.5)
        self.assertFalse({(x, y) for x in range(-2, 2) for y in range(back, back + 5)} & floor)


class PlatformPromethium(unittest.TestCase):
    """promethium=True: the fuel module's collectors take promethium chunks too, and they go to the hub."""

    def setUp(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.bp = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True, reserve=True,
                                     power=2, promethium=True).to_dict()["blueprint"]
        self.ents = self.bp["entities"]

    def test_check_clean_and_nothing_overlaps(self):
        self.assertEqual(errors({"blueprint": self.bp}), [])
        seen = {}
        floor = {(t["position"]["x"], t["position"]["y"]) for t in self.bp["tiles"]}
        for e in self.ents:
            for t in tiles_of(e):
                self.assertNotIn(t, seen, (e, seen.get(t)))
                seen[t] = e
                if e["name"] != "asteroid-collector":
                    self.assertIn(t, floor, e)

    def test_bays_fit_the_narrow_design_up_to_its_width(self):
        # On 16/16 (74 tiles wide) the bays push the collectors' slot east of them, and
        # the fuel module east of the belt with it: 24 bays still fit on the foundation,
        # 28 would stand its chemical plants off the east edge, so the build refuses.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            full = dict(railguns=16, guns=16, thrusters=1, fuel=True, reserve=True, power=2, promethium=True)
            bp = platform.build(**full, cargo_bays=24).to_dict()["blueprint"]
            plain = platform.build(**full, cargo_bays=8).to_dict()["blueprint"]
            with self.assertRaisesRegex(ValueError, "off the foundation"):
                platform.build(**full, cargo_bays=28)
        floor = {(t["position"]["x"], t["position"]["y"]) for t in bp["tiles"]}
        xs = [x for x, _ in floor]
        self.assertEqual((min(xs), max(xs)), (min(t["position"]["x"] for t in plain["tiles"]),
                                              max(t["position"]["x"] for t in plain["tiles"])))
        self.assertEqual(sum(e["name"] == "cargo-bay" for e in bp["entities"]), 24)
        seen = {}
        for e in bp["entities"]:
            for t in tiles_of(e):
                self.assertNotIn(t, seen, (e, seen.get(t)))
                seen[t] = e
                if e["name"] != "asteroid-collector":
                    self.assertIn(t, floor, e)

    def test_collectors_take_promethium_too(self):
        collectors = [e for e in self.ents if e["name"] == "asteroid-collector"]
        self.assertEqual(len(collectors), 2)
        for c in collectors:
            self.assertEqual({f["name"] for f in c["chunk-filter"]}, set(platform.CHUNKS) | {"promethium-asteroid-chunk"})

    def test_promethium_leaves_the_chunk_belt_for_the_hub(self):
        # A filter inserter takes promethium off the chunk belt onto a belt west along
        # the row above the hub, and an inserter drops it into the hub's north face
        # (tiles -4..3). A chunk stacks to 1, so each takes a hub slot (NOTES.md).
        belts = {(math.floor(e["position"]["x"]), math.floor(e["position"]["y"])): e.get("direction", 0)
                 for e in self.ents if e["name"] == "transport-belt"}
        ins = {(math.floor(e["position"]["x"]), math.floor(e["position"]["y"])): e
               for e in self.ents if e["name"].endswith("inserter")}
        [f] = [i for i in ins.values()
               if i.get("use_filters") and [x["name"] for x in i["filters"]] == ["promethium-asteroid-chunk"]]
        fx, fy = math.floor(f["position"]["x"]), math.floor(f["position"]["y"])
        dx, dy = pipes.VEC[f.get("direction", 0)]  # an inserter's direction is where it picks up
        self.assertIn((fx + dx, fy + dy), belts)  # the chunk belt
        tile = (fx - dx, fy - dy)
        path = [tile]
        while True:
            vx, vy = pipes.VEC[belts[path[-1]]]
            nxt = (path[-1][0] + vx, path[-1][1] + vy)
            if nxt not in belts:
                break
            path.append(nxt)
        ex, ey = path[-1]
        into = ins[(ex, ey + 1)]
        self.assertEqual(into.get("direction", 0), 0)  # picks from the belt's end, north of it
        self.assertTrue(-platform.HUB <= ex < platform.HUB and ey + 2 == -platform.HUB, (ex, ey))  # drops into the hub

    def test_default_is_unchanged_and_needs_the_fuel_module(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plain = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True, reserve=True, power=2)
            off = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True, reserve=True, power=2,
                                 promethium=False)
            self.assertEqual(plain.to_dict(), off.to_dict())
            with self.assertRaisesRegex(ValueError, "promethium"):
                platform.build(railguns=32, guns=32, thrusters=1, promethium=True)

    def test_flight_can_fly_back_and_take_what_it_collects(self):
        # reverse: the same stretch of route, flown back toward the edge; start is still
        # the share from the edge. take: the script empties the hub of these each second
        # and counts them, so a full hub doesn't cap what's measured.
        [back] = platform.flight_tests(start=0.4, reverse=True)
        self.assertEqual((back.origin, back.destination), ("shattered-planet", "solar-system-edge"))
        self.assertAlmostEqual(back.start, 0.6)
        [took] = platform.flight_tests(take=["promethium-asteroid-chunk"])
        self.assertEqual(took.take, ["promethium-asteroid-chunk"])
        [plain] = platform.flight_tests(start=0.4)
        self.assertEqual((plain.origin, plain.start, plain.take), ("solar-system-edge", 0.4, []))
        with self.assertRaisesRegex(ValueError, "back"):
            platform.flight_tests(reverse=True)


class PlatformFeed(unittest.TestCase):
    """ammo_feed=True: the hub feeds every railgun and gun turret by belt and inserter."""

    def setUp(self):
        from tools.studies import BAYS_PLATFORM

        self.params = BAYS_PLATFORM
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.bp = platform.build(**BAYS_PLATFORM, ammo_feed=True).to_dict()["blueprint"]
        self.ents = self.bp["entities"]

    def test_check_clean_and_nothing_overlaps(self):
        self.assertEqual(errors({"blueprint": self.bp}), [])
        seen = {}
        floor = {(t["position"]["x"], t["position"]["y"]) for t in self.bp["tiles"]}
        for e in self.ents:
            for t in tiles_of(e):
                self.assertNotIn(t, seen, (e, seen.get(t)))
                seen[t] = e
                if e["name"] != "asteroid-collector":
                    self.assertIn(t, floor, e)

    def test_every_turret_is_fed_from_the_hub(self):
        # Follow the belts from where the hub's inserters drop: every railgun and gun turret
        # has an inserter taking from one of them and dropping into it. A start belt takes a
        # belt pointing in from each side onto a lane each (NOTES.md): one railgun ammo, one
        # magazines, so neither backs up the other.
        hub = {(x, y) for x in range(-platform.HUB, platform.HUB) for y in range(-platform.HUB, platform.HUB)}
        belts = {(math.floor(e["position"]["x"]), math.floor(e["position"]["y"])): e for e in self.ents
                 if e["name"] in ("transport-belt", "underground-belt")}
        ins = [e for e in self.ents if e["name"].endswith("inserter")]

        def ends(i):  # (picks from, drops into): an inserter's direction is where it picks up
            x, y = math.floor(i["position"]["x"]), math.floor(i["position"]["y"])
            dx, dy = pipes.VEC[i.get("direction", 0)]
            return (x + dx, y + dy), (x - dx, y - dy)

        def downstream(tile):
            seen = []
            while tile in belts and tile not in seen:
                seen.append(tile)
                b = belts[tile]
                dx, dy = pipes.VEC[b.get("direction", 0)]
                if b["name"] == "underground-belt" and b.get("type", "input") == "input":  # the default is left out
                    tile = next(t for k in range(1, 6) if (t := (tile[0] + dx * k, tile[1] + dy * k)) in belts
                                and belts[t]["name"] == "underground-belt")
                else:
                    tile = (tile[0] + dx, tile[1] + dy)
            return seen

        feeders = [i for i in ins if ends(i)[0] in hub and ends(i)[1] in belts and i.get("use_filters")
                   and i["filters"][0]["name"] in platform.AMMO.values()]  # not the fusion cells' inserter
        ammo = Counter(f["filters"][0]["name"] for f in feeders)
        self.assertEqual(ammo, {platform.AMMO["railgun-turret"]: 2, platform.AMMO["gun-turret"]: 2})
        fed = set()
        for f in feeders:
            fed.update(downstream(ends(f)[1]))
        for t in self.ents:
            if t["name"] in ("railgun-turret", "gun-turret"):
                into = [i for i in ins if ends(i)[1] in tiles_of(t) and ends(i)[0] in fed]
                self.assertEqual(len(into), 1, t)
        for f in feeders:  # each start belt: one ammo from the west, the other from the east
            side = belts[ends(f)[1]]
            start = downstream(ends(f)[1])[1]
            self.assertEqual(pipes.VEC[side["direction"]], (start[0] - ends(f)[1][0], 0))

    def test_default_is_unchanged_and_refuses_what_it_cant_feed(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertEqual(platform.build(**self.params).to_dict(),
                             platform.build(**self.params, ammo_feed=False).to_dict())
            for extra in ({"rockets": 4}, {"side_guns": 2}):
                with self.assertRaisesRegex(ValueError, "ammo_feed"):
                    platform.build(**{**self.params, **extra}, ammo_feed=True)
            with self.assertRaisesRegex(ValueError, "ammo_feed"):
                platform.build(railguns=4, guns=6, layout="front", ammo_feed=True)
            small = platform.build(railguns=4, guns=6, thrusters=1, ammo_feed=True).to_dict()["blueprint"]
        self.assertEqual(errors({"blueprint": small}), [])

    def test_description_says_to_stock_the_hub(self):
        self.assertIn("feeds the turrets", self.bp["description"])
        self.assertTrue(self.bp["label"].endswith(", feeds its turrets"), self.bp["label"])
        self.assertNotIn("Supply railgun ammo", self.bp["description"])
        for tech, level in platform.FEED_RESEARCH.items():  # its hub inserters keep up 0.1 out only with it
            self.assertIn(f"research {tech}-{level}", self.bp["description"])
        self.assertLessEqual(len(self.bp["description"].encode()), 500)
        self.assertLessEqual(len(self.bp["label"].encode()), 200)

    def test_flight_feeds_from_the_hub_only(self):
        # ammo_feed: no script top-up; the turrets are loaded once from the hub, as they
        # would be in orbit, and what leaves the hub counts as used.
        [fed] = platform.flight_tests(ammo_feed=True)
        self.assertEqual(fed.ammo, {})
        self.assertEqual(fed.loaded, {"railgun-turret": "railgun-ammo", "gun-turret": "uranium-rounds-magazine"})
        self.assertEqual(sorted(fed.feed), ["railgun-ammo", "uranium-rounds-magazine"])
        [plain] = platform.flight_tests()
        self.assertEqual((plain.loaded, plain.feed), ({}, []))
        self.assertTrue(plain.ammo)
        with self.assertRaisesRegex(ValueError, "ammo_feed"):
            platform.flight_tests(ammo_feed=True, magazine="piercing-rounds-magazine")


def connections(e: dict, box: str | None, spec: dict | None = None) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """(the tile a connection sits on, the tile it points into) for a fluid box of a prototype
    (by key, or the box itself as spec), turned by the entity's direction."""
    from draftsman.data import entities as protos

    turn = {0: lambda x, y: (x, y), 4: lambda x, y: (-y, x), 8: lambda x, y: (-x, -y), 12: lambda x, y: (y, -x)}
    d = e.get("direction", 0)
    out = []
    for c in (spec or protos.raw[e["name"]][box])["pipe_connections"]:
        px, py = turn[d](*c["position"])
        dx, dy = pipes.VEC[(c["direction"] + d) % 16]
        at = (math.floor(e["position"]["x"] + px), math.floor(e["position"]["y"] + py))
        out.append((at, (at[0] + dx, at[1] + dy)))
    return out


class PlatformPower(unittest.TestCase):
    """power=N: N fusion plants on board, the first fed fusion cells from the hub."""

    def setUp(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.bp = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True, reserve=True,
                                     power=2).to_dict()["blueprint"]
        self.ents = self.bp["entities"]

    def named(self, name):
        return [e for e in self.ents if e["name"] == name]

    def test_check_clean_on_foundation_and_clear_of_the_exhaust(self):
        self.assertEqual(errors({"blueprint": self.bp}), [])
        self.assertLessEqual(len(self.bp["description"].encode()), 500)
        floor = {(t["position"]["x"], t["position"]["y"]) for t in self.bp["tiles"]}
        self.assertEqual(len(floor), len(self.bp["tiles"]))  # no tile laid twice
        seen = {}
        for e in self.ents:
            for t in tiles_of(e):
                self.assertNotIn(t, seen, (e, seen.get(t)))
                seen[t] = e
                if e["name"] != "asteroid-collector":
                    self.assertIn(t, floor, e)
        [t] = self.named("thruster")
        tx, ty = math.floor(t["position"]["x"]), math.floor(t["position"]["y"])
        self.assertFalse({(x, y) for x in range(tx - 2, tx + 2) for y in range(ty + 3, ty + 30)} & floor)

    def test_each_reactor_has_two_generators_and_a_cooler(self):
        self.assertEqual(len(self.named("fusion-reactor")), 2)
        self.assertEqual(len(self.named("fusion-generator")), 4)
        self.assertEqual([c["recipe"] for c in self.named("cryogenic-plant")], ["fluoroketone-cooling"] * 2)
        self.assertEqual(len(self.named("accumulator")), 1)  # charged before leaving, it starts the reactors
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            one = platform.build(railguns=32, guns=32, thrusters=1, power=True).to_dict()["blueprint"]
        self.assertEqual(sum(e["name"] == "fusion-reactor" for e in one["entities"]), 1)

    def test_each_generator_takes_plasma_from_a_reactor(self):
        out = [c for r in self.named("fusion-reactor") for c in connections(r, "output_fluid_box")]
        for g in self.named("fusion-generator"):
            joined = [(a, b) for a, b in connections(g, "input_fluid_box") for c, d in out if b == c and d == a]
            self.assertEqual(len(joined), 1, g)

    def test_hot_and_cold_coolant_run_on_separate_lines(self):
        # Generators send hot fluoroketone to the cooler; it sends it back cold to the reactor.
        nets = pipes.networks(self.bp)
        reactors, coolers = self.named("fusion-reactor"), self.named("cryogenic-plant")
        hot = {nets[t] for g in self.named("fusion-generator") for _, t in connections(g, "output_fluid_box") if t in nets}
        hot_in = {nets[t] for c in coolers for _, t in connections_of_boxes(c, "input") if t in nets}
        cold = {nets[t] for c in coolers for _, t in connections_of_boxes(c, "output") if t in nets}
        cold_in = {nets[t] for r in reactors for _, t in connections(r, "input_fluid_box") if t in nets}
        self.assertEqual(len(hot), 2)  # a line each way for each plant
        self.assertEqual(hot, hot_in)
        self.assertEqual(len(cold), 2)
        self.assertEqual(cold, cold_in)
        self.assertFalse(hot & cold)

    def test_cells_go_from_the_hub_to_every_reactor(self):
        # A rebuilt reactor starts with no cells, and the hub fills no fuel slot itself
        # (NOTES.md): every reactor needs the path, the far ones under the near ones.
        from draftsman.data import entities

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            three = platform.build(railguns=32, guns=32, thrusters=1, cargo_bays=8, fuel=True, reserve=True,
                                   power=3).to_dict()["blueprint"]
        self.assertEqual(errors({"blueprint": three}), [])
        for bp in (self.bp, three):
            ents = bp["entities"]
            at = {(math.floor(e["position"]["x"]), math.floor(e["position"]["y"])): e for e in ents
                  if e["name"].endswith(("transport-belt", "underground-belt", "inserter"))}

            def ends(i):
                dx, dy = pipes.VEC[at[i].get("direction", 0)]  # an inserter's direction is where it picks up
                return (i[0] + dx, i[1] + dy), (i[0] - dx, i[1] - dy)

            [start] = [i for i, e in at.items() if e.get("use_filters")
                       and [f["name"] for f in e["filters"]] == ["fusion-power-cell"]]
            take, tile = ends(start)
            self.assertTrue(-4 <= take[0] <= 3 and -4 <= take[1] <= 3)  # from the hub
            line = set()
            while tile in at and not at[tile]["name"].endswith("inserter"):
                e = at[tile]
                line.add(tile)
                dx, dy = pipes.VEC[e.get("direction", 0)]
                if e["name"].endswith("underground-belt") and e.get("type", "input") == "input":
                    reach = entities.raw[e["name"]]["max_distance"]
                    [tile] = [(tile[0] + dx * k, tile[1] + dy * k) for k in range(1, reach + 1)
                              if at.get((tile[0] + dx * k, tile[1] + dy * k), {}).get("type") == "output"][:1]
                    line.add(tile)
                tile = (tile[0] + dx, tile[1] + dy)
            for reactor in [e for e in ents if e["name"] == "fusion-reactor"]:
                fed = [i for i in at if at[i]["name"].endswith("inserter") and i != start
                       and ends(i)[0] in line and ends(i)[1] in tiles_of(reactor)]
                self.assertEqual(len(fed), 1, reactor["position"])

    def test_refuses_what_it_doesnt_do(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaisesRegex(ValueError, "one thruster"):
                platform.build(railguns=8, guns=8, thrusters=2, power=True)
            plain = platform.build(railguns=8, guns=8, thrusters=1, power=True).to_dict()["blueprint"]
        self.assertEqual(errors({"blueprint": plain}), [])  # without fuel=True too

    def test_flight_runs_on_its_own_power(self):
        [flight] = platform.flight_tests(power=True, fuel=True, reserve=True, research={"railgun-damage": 2})
        self.assertFalse(flight.power)  # no stand-in source
        self.assertTrue(flight.charged)
        self.assertGreater(flight.coolant, 0)
        self.assertEqual(flight.research["cryogenic-plant"], 1)  # the cooler's recipe
        self.assertGreater(flight.supplies["fusion-power-cell"], 0)
        [kept] = platform.flight_tests(power=True, supplies={"fusion-power-cell": 3})
        self.assertEqual(kept.supplies["fusion-power-cell"], 3)
        [plain] = platform.flight_tests()
        self.assertEqual((plain.power, plain.charged, plain.coolant), (True, False, 0))


def connections_of_boxes(e: dict, kind: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """connections() over every fluid box of a crafting machine of one production type."""
    from draftsman.data import entities as protos

    out = []
    for box in protos.raw[e["name"]]["fluid_boxes"]:
        if box["production_type"] == kind:
            out += connections(e, None, box)
    return out


class Check(unittest.TestCase):
    def test_real_2_1_exports_have_no_errors(self):
        self.assertTrue(GAME_21)
        for path in GAME_21:
            with self.subTest(path.stem):
                self.assertEqual(errors(decode(path.read_text())), [])

    def test_handoff_example_has_no_errors(self):
        self.assertEqual(errors(decode(HANDOFF)), [])

    def test_dangling_wire(self):
        data = generated()
        data["blueprint"]["wires"].append([3, 1, 9, 1])
        self.assertTrue(any("no entity 9" in p for p in errors(data)))

    def test_output_connector_on_chest(self):
        data = generated()
        data["blueprint"]["wires"].append([1, 3, 2, 2])
        self.assertTrue(any("has none" in p for p in errors(data)))

    def test_bad_connector_id(self):
        data = generated()
        data["blueprint"]["wires"].append([3, 7, 2, 1])
        self.assertTrue(any("connector 7" in p for p in errors(data)))

    def test_unknown_names_are_errors(self):
        data = generated()
        data["blueprint"]["entities"][2]["name"] = "constant-combinatorr"
        self.assertTrue(any("UnknownEntityWarning" in p for p in errors(data)))

    def test_misspelled_key_is_only_a_warning(self):
        # Draftsman can't tell a typo from a 2.1 key it doesn't model.
        data = generated()
        cond = data["blueprint"]["entities"][1]["control_behavior"]["decider_conditions"]["conditions"][0]
        cond["first_signal_network"] = cond.pop("first_signal_networks")
        self.assertEqual(errors(data), [])
        self.assertTrue(any("first_signal_network" in p for p in check(data)))

    def test_unknown_signal_is_error(self):
        data = generated()
        data["blueprint"]["entities"][2]["control_behavior"]["sections"]["sections"][0]["filters"][0]["name"] = "iron-plates"
        self.assertTrue(any("iron-plates" in p for p in errors(data)))

    def test_text_the_game_would_cut(self):
        data = generated()
        data["blueprint"]["description"] = "é" * 251  # 502 bytes
        data["blueprint"]["label"] = "x" * 201
        self.assertEqual(sorted(e.split(" is ")[0] for e in errors(data)), ["error: description", "error: label"])

    def test_wire_reach(self):
        data = generated()
        data["blueprint"]["entities"][2]["position"] = {"x": 40.5, "y": 2.5}
        self.assertTrue(any("spans" in p for p in check(data)))


def make_book() -> dict:
    """A nested book with both planner kinds, built through Draftsman."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        inner = BlueprintBook(label="Inner")
        inner.blueprints.append(build(item="copper-plate"))
        outer = BlueprintBook(label="Outer")
        outer.blueprints.append(build())
        outer.blueprints.append(inner)
        outer.blueprints.append(DeconstructionPlanner(label="Trees"))
        outer.blueprints.append(UpgradePlanner(label="Belts"))
        return outer.to_dict()


class GameSettings(unittest.TestCase):
    def machine(self):
        from draftsman.entity import new_entity

        return new_entity("assembling-machine-2", position=(1.5, 1.5))

    def test_registry_is_generated(self):
        reg = registry()
        self.assertTrue(reg["game_version"].startswith("2.1"))
        self.assertIn("read_ingredients", known("assembling-machine"))

    def test_sets_registry_keys_into_draftsman_output(self):
        bp = Blueprint()
        machine = self.machine()
        game_settings(machine, {"read_ingredients": True})
        bp.entities.append(machine)
        data = bp.to_dict()
        self.assertEqual(data["blueprint"]["entities"][0]["control_behavior"], {"read_ingredients": True})
        self.assertEqual(check(data), [])  # a registry key is a known game key

    def test_refuses_typos_and_wrong_kinds(self):
        with self.assertRaisesRegex(ValueError, "Did you mean 'read_ingredients'"):
            game_settings(self.machine(), {"read_ingredient": True})
        with self.assertRaisesRegex(ValueError, "takes a bool"):
            game_settings(self.machine(), {"read_ingredients": 1})

    def test_check_warns_on_unknown_control_behavior_key(self):
        data = generated()
        data["blueprint"]["entities"][0]["control_behavior"]["set_request"] = True
        self.assertTrue(any("set_request is not a known game setting" in p for p in check(data)))


LIBRARY = Path(__file__).parent.parent / "library"


class LibraryTests(unittest.TestCase):
    """Tests files parse and name real entities and connectors (no game needed)."""

    def write(self, folder: Path, tests: str) -> Path:
        save(generated(), folder)
        path = folder / "gated-requester.tests.toml"
        path.write_text(tests)
        return path

    def test_library_tests_parse(self):
        found = {label: tests for label, _, tests in library_tests(LIBRARY)}
        self.assertEqual(len(found["logistics/gated-requester.json"].cases), 5)
        [flow] = found["smelting/smelting-column-48-stone-furnace-iron-plate.json"].flows
        self.assertEqual(flow.expect, {"iron-plate": 15})

    def test_flow_typos_fail_statically(self):
        base = ('[ids]\nchest = 1\n[[flow]]\nname = "x"\n'
                'feed = [{ entity = "chest", lane = "left", item = "iron-ore" }]\n'
                'drain = ["chest"]\nexpect = { iron-plate = 1 }\n')
        with tempfile.TemporaryDirectory() as tmp:
            self.write(Path(tmp), base)
            self.assertEqual(len(library_tests(Path(tmp))[0][2].flows), 1)  # the base itself parses
        bad = {
            "unknown lane": ('lane = "left"', 'lane = "middle"'),
            "unknown item": ('item = "iron-ore"', 'item = "iron-ore-"'),
            "unknown expected item": ("iron-plate = 1", "iron-plates = 1"),
            "unknown drain": ('drain = ["chest"]', 'drain = ["chset"]'),
            "unknown key": ("expect =", "expects ="),
        }
        for what, (old, new) in bad.items():
            with self.subTest(what), tempfile.TemporaryDirectory() as tmp:
                self.write(Path(tmp), base.replace(old, new))
                with self.assertRaises(ValueError):
                    library_tests(Path(tmp))

    def test_typos_fail_statically(self):
        bad = {
            "unknown entity": 'entity = "chset"',
            "unknown connector": 'connector = "combinator_ouput_red"',
            "unknown key": 'requets = {}',
        }
        base = ('[ids]\nchest = 1\n[[case]]\nname = "x"\n'
                'expect = [{ entity = "chest", connector = "circuit_red", requests = {} }]\n')
        for what, typo in bad.items():
            with self.subTest(what), tempfile.TemporaryDirectory() as tmp:
                text = (base.replace('entity = "chest"', typo) if "entity" in typo
                        else base.replace('connector = "circuit_red"', typo) if "connector" in typo
                        else base.replace("requests = {}", typo))
                self.write(Path(tmp), text)
                with self.assertRaises(ValueError):
                    library_tests(Path(tmp))

    def test_orphan_tests_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "nothing.tests.toml").write_text("")
            with self.assertRaisesRegex(ValueError, "no nothing.json next to it"):
                library_tests(Path(tmp))


class GenSave(unittest.TestCase):
    """bp gen --validate --save DIR files the blueprint with its generator's tests (the game stubbed out)."""

    def save(self, *argv) -> list[tuple[str, dict, object]]:
        from unittest import mock

        from tools import bp

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(bp, "LIBRARY", Path(tmp)), \
                mock.patch.object(bp, "_validate", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            bp.main(["gen", *argv, "--validate", "--save", "filed"])
            return library_tests(Path(tmp))

    def expected(self, module, **params):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return (module.circuit_tests(**params) if hasattr(module, "circuit_tests") else [],
                    module.flow_tests(**params) if hasattr(module, "flow_tests") else [])

    def test_written_tests_load_back_as_the_generators(self):
        from generators import gated_requester

        for module, params in ((smelting_column, {"furnace": "electric-furnace"}),
                               (gated_requester, {"count": 50}),
                               (fluid_block, {"recipe": "basic-oil-processing", "machines": 2})):
            with self.subTest(module.__name__):
                argv = [module.__name__.split(".")[-1], *(f"{k}={v}" for k, v in params.items())]
                [(label, _, tests)] = self.save(*argv)
                self.assertTrue(label.startswith("filed/"))
                self.assertEqual((tests.cases, tests.flows), self.expected(module, **params))

    def test_a_books_rows_are_filed_with_their_tests(self):
        params = {"item": "iron-gear-wheel", "rate": 1}
        filed = self.save("production", *(f"{k}={v}" for k, v in params.items()))
        rows = {(name, tuple(sorted(p.items()))): p for name, p in production.parts(**params)}
        self.assertEqual(len(filed), len(rows))
        for (label, _, tests), ((name, _), p) in zip(filed, rows.items()):
            self.assertEqual(tests.flows, self.expected(production.GENERATORS[name], **p)[1], label)

    def test_save_needs_validate(self):
        from tools import bp

        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            bp.main(["gen", "smelting_column", "--save", "smelting"])


class Library(unittest.TestCase):
    def test_library_files_check_clean(self):
        for path in sorted(LIBRARY.rglob("*.json")):
            if is_entry(path):
                with self.subTest(str(path.relative_to(LIBRARY))):
                    data = decode(path.read_text())
                    data.pop("index", None)
                    self.assertEqual(errors(data), [])

    def test_book_round_trip(self):
        book = make_book()
        with tempfile.TemporaryDirectory() as tmp:
            folder = save(copy.deepcopy(book), Path(tmp))
            self.assertEqual(
                sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*.json")),
                [
                    "00-gated-requester.json",
                    "01-inner/00-gated-requester.json",
                    "01-inner/_book.json",
                    "02-trees.json",
                    "03-belts.json",
                    "_book.json",
                ],
            )
            self.assertEqual(load_book(folder), book)
            self.assertEqual(errors(load_book(folder)), [])

    def test_entries_include_loose_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            save(generated(), lib)              # loose top-level file
            save(generated(), lib / "a-book")   # folder book
            got = {name: root_key(data) for name, data in entries(lib)}
            self.assertEqual(got, {"gated-requester.json": "blueprint", "a-book": "blueprint_book"})

    def test_a_plan_beside_a_blueprint_is_not_an_entry(self):
        # NAME.plan.json is NAME.json's trip plan (tools.plan), not a blueprint of its book.
        book = make_book()
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            folder = save(copy.deepcopy(book), lib)
            plan_path(folder / "02-trees.json").write_text("{}")
            loose = save(generated(), lib)
            plan_path(loose).write_text("{}")
            self.assertEqual(load_book(folder), book)
            self.assertEqual(sorted(name for name, _ in entries(lib)), sorted([folder.name, loose.name]))
            self.assertEqual(sorted(p.name for p in lib.rglob("*") if is_entry(p)),
                             sorted(["00-gated-requester.json", "00-gated-requester.json", "02-trees.json",
                                     "03-belts.json", loose.name]))

    def test_plain_folder_becomes_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "my-book"
            save(generated(), folder)
            save(generated(), folder)
            book = load_book(folder)["blueprint_book"]
            self.assertEqual(book["item"], "blueprint-book")  # the game's item name
            self.assertEqual(book["label"], "my-book")
            self.assertEqual([c["index"] for c in book["blueprints"]], [0, 1])


class FactorioInstall(unittest.TestCase):
    def test_data_dir_follows_the_install_layout(self):
        layouts = {
            "linux": ("factorio/bin/x64/factorio", "factorio/data"),
            "mac": ("factorio.app/Contents/MacOS/factorio", "factorio.app/Contents/data"),
        }
        for name, (exe, data) in layouts.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / data).mkdir(parents=True)
                self.assertEqual(data_dir(Path(tmp) / exe), Path(tmp) / data)


class Trip(unittest.TestCase):
    """tools.trip: where a promethium trip should turn round, from measured per-1,000-km rates."""

    FOUNDATION, CHUNK = "space-platform-foundation", "promethium-asteroid-chunk"

    def flat(self, chunks=10.0):
        # The same everywhere: 100 foundation (a stack) and `chunks` chunks per 1,000 km, at 40 km/s.
        row = {self.FOUNDATION: 100.0, self.CHUNK: chunks, "km/s": 40.0}
        return {0.0: dict(row), 0.4: dict(row)}

    def test_rates_come_from_the_route_studys_outward_flights(self):
        from tools import trip

        rates = {"rebuilt space-platform-foundation/1000 km": 20.0, "rebuilt railgun-turret/1000 km": 0.5,
                 "railgun-ammo/1000 km": 5.0, "uranium-rounds-magazine/1000 km": 30.0,
                 "thruster-fuel/1000 km": 9.0, "railgun-ammo/1000 km lived": 4.0, "fusion cells/1000 km": 0.01,
                 "taken promethium-asteroid-chunk/1000 km": 2.0, "cruise km/s": 40.0, "km_mean": 20000.0,
                 "survived": 0.75}
        result = {"trials": [{"start": 0.0, "mode": "out", "passed": True, "rates": rates},
                             {"start": 0.4, "mode": "back", "passed": True, "rates": rates},
                             {"start": 0.4, "mode": "out", "passed": False, "rates": {}}]}
        # Fluids aren't cargo. Deaths per 1,000 km: a quarter of the flights died, over 20,000 km each.
        self.assertEqual(trip.table(result), {0.0: {
            self.FOUNDATION: 20.0, "railgun-turret": 0.5, "railgun-ammo": 5.0, "uranium-rounds-magazine": 30.0,
            "fusion-power-cell": 0.01, self.CHUNK: 2.0, "km/s": 40.0, "deaths": 0.0125}})
        self.assertEqual(set(trip.table(result, mode="back")), {0.4})

    def test_rates_between_measured_places_are_linear(self):
        from tools import trip

        rates = {0.0: {self.FOUNDATION: 10.0, "km/s": 40.0}, 0.4: {self.FOUNDATION: 50.0, self.CHUNK: 8.0, "km/s": 60.0}}
        self.assertEqual(trip.at(rates, 0.1), {self.FOUNDATION: 20.0, self.CHUNK: 2.0, "km/s": 45.0})
        self.assertEqual(trip.at(rates, 0.4)[self.FOUNDATION], 50.0)

    def test_a_trip_loads_what_it_uses_and_fills_the_hub_with_chunks(self):
        # Out 100,000 km and back: 200 stacks of foundation, so 800 of 1,000 slots are free
        # for 2,000 chunks (one a slot), and the slots the foundation frees as it goes.
        from tools import trip

        t = trip.trip(self.flat(), 0.1, slots=1000, length=1e6)
        self.assertTrue(t["fits"])
        self.assertEqual((t["km"], t["loaded slots"]), (200000.0, 200))
        self.assertAlmostEqual(t["used"][self.FOUNDATION], 20000.0)
        self.assertAlmostEqual(t["hours"], 200000 / 40 / 3600)
        self.assertAlmostEqual(t["chunks"], 1000.0, delta=1)  # the whole hub, at the end
        self.assertAlmostEqual(t["lost"], 1000.0, delta=1)  # no room when they came
        self.assertIsNone(t["ran out"])
        self.assertEqual(t["comes back"], 1.0)  # no deaths measured

    def test_deaths_per_1000_km_set_the_chance_of_coming_back(self):
        from tools import trip

        rates = self.flat()
        for row in rates.values():
            row["deaths"] = 0.005
        t = trip.trip(rates, 0.1, slots=1000, length=1e6)
        self.assertAlmostEqual(t["comes back"], math.exp(-0.005 * 200))

    def test_what_is_made_aboard_isnt_cargo(self):
        # aboard: supplies the platform makes for itself, so it loads none.
        from tools import trip

        rates = self.flat(chunks=0.0)
        for row in rates.values():
            row["railgun-ammo"] = 100.0  # 10 slots per 1,000 km at 10 a stack
        loaded = trip.trip(rates, 0.1, slots=10000, length=1e6)
        made = trip.trip(rates, 0.1, slots=10000, length=1e6, aboard={"railgun-ammo"})
        self.assertEqual((loaded["loaded slots"], made["loaded slots"]), (2200, 200))
        self.assertNotIn("railgun-ammo", made["used"])

    def test_spares_set_a_floor_under_the_load_and_take_their_slots(self):
        # least: a floor under the load, spares for a bad trip the rates don't show. They're loaded
        # and fill their slots the whole way, so they take room from the chunks; they aren't use.
        from tools import trip

        plain = trip.trip(self.flat(), 0.1, slots=1000, length=1e6)
        spared = trip.trip(self.flat(), 0.1, slots=1000, length=1e6, least={"railgun-turret": 20})
        self.assertEqual(spared["loaded"]["railgun-turret"], 20)
        self.assertEqual(spared["loaded slots"], plain["loaded slots"] + 2)
        self.assertAlmostEqual(spared["chunks"], plain["chunks"] - 2, delta=0.5)
        self.assertNotIn("railgun-turret", spared["used"])
        self.assertIsNone(spared["ran out"])
        # A floor under what's used too: the larger of the two is loaded.
        floor = trip.trip(self.flat(), 0.1, slots=1000, length=1e6, least={self.FOUNDATION: 100})
        self.assertEqual(floor["loaded"][self.FOUNDATION], 20000)
        # scale: what's used times a margin, for a trip that uses more than the average.
        scaled = trip.trip(self.flat(), 0.1, slots=1000, length=1e6, scale={self.FOUNDATION: 1.5})
        self.assertEqual(scaled["loaded"][self.FOUNDATION], 30000)
        self.assertAlmostEqual(scaled["used"][self.FOUNDATION], 20000.0)
        self.assertEqual(scaled["loaded slots"], 300)

    def test_legs_to_and_from_the_route_use_stock_before_and_after_it(self):
        # before and after: legs flown at their own rates, in order, before the route and after it
        # (Nauvis to the edge and back). Their use is loaded and counted, and their time and deaths,
        # and nothing comes in on them.
        from tools import trip

        leg = {self.FOUNDATION: 200.0, "km/s": 50.0, "deaths": 0.001}
        plain = trip.trip(self.flat(), 0.1, slots=1000, length=1e6)
        legs = trip.trip(self.flat(), 0.1, slots=1000, length=1e6, before=[(10000, leg)], after=[(10000, leg)])
        self.assertEqual(legs["km"], plain["km"] + 20000)
        self.assertAlmostEqual(legs["used"][self.FOUNDATION], plain["used"][self.FOUNDATION] + 4000)
        self.assertAlmostEqual(legs["hours"], plain["hours"] + 20000 / 50 / 3600)
        self.assertAlmostEqual(legs["comes back"], math.exp(-0.001 * 20))
        self.assertEqual(legs["loaded slots"], plain["loaded slots"] + 40)
        # A load that covers the route alone runs out on it: the leg out took its share first.
        short = trip.trip(self.flat(), 0.1, slots=1000, length=1e6, stock={self.FOUNDATION: 20000},
                          before=[(10000, leg)], after=[(10000, leg)])
        item, km, share = short["ran out"]
        self.assertEqual(item, self.FOUNDATION)
        self.assertAlmostEqual(km, 10000 + 180000, delta=1000)
        self.assertGreater(share, 0)

    def test_legs_come_from_a_legs_result_before_and_after_the_route(self):
        # trip.legs: a platform-legs result's leg rates, the ones out before the route and the ones
        # home after it, as (km, row) in the order flown; the route itself is the model's own.
        from tools import trip

        rates = [{"part": "out", "from": "nauvis", "to": "aquilo", "km": 45000, "row": {"km/s": 50.0}},
                 {"part": "route", "from": "solar-system-edge", "to": "solar-system-edge", "km": 160000, "row": {}},
                 {"part": "home", "from": "solar-system-edge", "to": "aquilo", "km": 100000, "row": {"km/s": 70.0}},
                 {"part": "home", "from": "aquilo", "to": "nauvis", "km": 45000, "row": {"km/s": 60.0}}]
        before, after = trip.legs({"leg rates": rates})
        self.assertEqual(before, [(45000, {"km/s": 50.0})])
        self.assertEqual(after, [(100000, {"km/s": 70.0}), (45000, {"km/s": 60.0})])

    def test_a_trip_that_needs_more_than_the_hub_holds_does_not_fit(self):
        from tools import trip

        t = trip.trip(self.flat(), 0.1, slots=150, length=1e6)
        self.assertFalse(t["fits"])
        self.assertEqual((t["loaded slots"], t["largest"]), (200, self.FOUNDATION))

    def test_an_item_used_only_further_out_is_loaded_for_there(self):
        # A part the hub rebuilt only in some flights (a cryogenic plant at 0.4): nothing
        # of it between starts where none was used.
        from tools import trip

        rates = {0.0: {self.FOUNDATION: 100.0, "km/s": 40.0}, 0.2: {self.FOUNDATION: 100.0, "km/s": 40.0},
                 0.4: {self.FOUNDATION: 100.0, "cryogenic-plant": 1.0, "km/s": 40.0}}
        t = trip.trip(rates, 0.4, slots=10000, length=1e6)
        self.assertAlmostEqual(t["used"]["cryogenic-plant"], 2 * 200 * 0.5, delta=1)  # both ways, rising 0 to 1 from 0.2

    def test_a_given_stock_runs_out_where_it_runs_out(self):
        from tools import trip

        t = trip.trip(self.flat(chunks=0.0), 0.1, slots=1000, stock={self.FOUNDATION: 5000}, length=1e6)
        item, km, share = t["ran out"]
        self.assertEqual((item, km), (self.FOUNDATION, 51000.0))  # 50 stacks last 50,000 km
        self.assertAlmostEqual(share, 0.0505)

    def test_best_turns_round_where_the_most_chunks_come_back_and_fit(self):
        # Chunks only past 0.2, foundation dearer further out: 0.3 brings more than 0.2,
        # and 0.4 needs more slots than the hub has.
        from tools import trip

        rates = {0.0: {self.FOUNDATION: 100.0, self.CHUNK: 0.0, "km/s": 40.0},
                 0.2: {self.FOUNDATION: 100.0, self.CHUNK: 0.0, "km/s": 40.0},
                 0.4: {self.FOUNDATION: 300.0, self.CHUNK: 40.0, "km/s": 40.0}}
        best, rows = trip.best(rates, 1000, [0.1, 0.2, 0.3, 0.4], length=1e6)
        self.assertEqual([r["turn"] for r in rows], [0.1, 0.2, 0.3, 0.4])
        self.assertFalse(rows[-1]["fits"])
        self.assertEqual(best["turn"], 0.3)
        self.assertGreater(best["chunks"], rows[1]["chunks"])

    def test_the_command_reads_a_route_result_and_names_the_best_trip(self):
        import contextlib
        import io

        from tools import trip

        rates = {"rebuilt space-platform-foundation/1000 km": 100.0, "taken promethium-asteroid-chunk/1000 km": 5.0,
                 "cruise km/s": 40.0, "km_mean": 20000.0, "survived": 1.0}
        result = {"trials": [{"start": s, "mode": "out", "passed": True, "rates": rates} for s in (0.0, 0.1)]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "route.json"
            path.write_text(json.dumps(result))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(trip.main([str(path), "--bays", "8"]), 0)
        self.assertIn("8 cargo bays (219 slots)", out.getvalue())
        self.assertIn("best: turn", out.getvalue())

    def test_slots_per_1000_km_are_each_item_over_its_stack(self):
        # What the platform fills the hub with per 1,000 km: foundation at 100 a stack, railgun
        # ammo at 10 (dump). Chunks are what it brings in, not what it uses.
        from tools import trip

        row = {self.FOUNDATION: 250.0, "railgun-ammo": 15.0, self.CHUNK: 9.0, "km/s": 40.0, "deaths": 0.01}
        self.assertEqual(trip.slots(row), {self.FOUNDATION: 2.5, "railgun-ammo": 1.5})

    def test_the_command_plans_from_any_studys_mode(self):
        # A study comparing designs (platform-mix) names its rows by design: --mode picks one.
        import contextlib
        import io

        from tools import trip

        rates = {"rebuilt space-platform-foundation/1000 km": 100.0, "taken promethium-asteroid-chunk/1000 km": 5.0,
                 "cruise km/s": 40.0, "km_mean": 20000.0, "survived": 1.0}
        result = {"trials": [{"start": s, "mode": "narrow", "passed": True, "rates": rates} for s in (0.0, 0.1)]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mix.json"
            path.write_text(json.dumps(result))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(trip.main([str(path), "--mode", "narrow"]), 0)
        self.assertIn("best: turn", out.getvalue())

    def whole_trip(self):
        # platform-whole-trip: two flights out to 0.02 and back; one came back with 300 chunks, one
        # never did (stranded, its hub alive) with 100 aboard. 200,000 km and 4,000 s in all.
        flight = {"back": True, "died at": None, "km": 160_000, "seconds": 3_000, "chunks aboard": 300,
                  "left": {self.FOUNDATION: 1_400, "railgun-ammo": 0}}
        died = {"back": False, "died at": None, "km": 40_000, "seconds": 1_000, "chunks aboard": 100,
                "left": {self.FOUNDATION: 1_800, "railgun-ammo": 3_000}}
        return {"turn": 0.02, "supplies": {self.FOUNDATION: 2_000, "railgun-ammo": 4_000}, "flights": [flight, died]}

    def test_a_whole_trip_flown_is_one_more_measured_row(self):
        # Out to turn and back, it flew as many km at each share of the route up to the turn, so
        # its rates stand at turn / 2: what the hub gave per 1,000 km over every flight, the chunks
        # brought in, km over seconds, and trips that didn't come back per 1,000 km.
        from tools import trip

        share, row = trip.measured(self.whole_trip())
        self.assertEqual(share, 0.01)
        self.assertEqual(row, {self.FOUNDATION: 4.0, "railgun-ammo": 25.0, self.CHUNK: 2.0, "km/s": 50.0,
                               "deaths": 0.005})  # (600 + 200), (4,000 + 1,000), 400 chunks, 1 hub per 200,000 km

    def test_the_command_folds_in_a_whole_trip(self):
        import contextlib
        import io

        from tools import trip

        rates = {"rebuilt space-platform-foundation/1000 km": 100.0, "taken promethium-asteroid-chunk/1000 km": 5.0,
                 "cruise km/s": 40.0, "km_mean": 20000.0, "survived": 1.0}
        result = {"trials": [{"start": s, "mode": "out", "passed": True, "rates": rates} for s in (0.0, 0.1)]}
        with tempfile.TemporaryDirectory() as tmp:
            path, whole = Path(tmp) / "route.json", Path(tmp) / "whole.json"
            path.write_text(json.dumps(result))
            whole.write_text(json.dumps(self.whole_trip()))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(trip.main([str(path), "--whole-trip", str(whole)]), 0)
        self.assertIn("with a whole trip measured at 0.01", out.getvalue())
        self.assertIn("best: turn", out.getvalue())

    def test_the_command_plans_with_the_legs_to_the_route_and_home(self):
        import contextlib
        import io

        from tools import trip

        rates = {"rebuilt space-platform-foundation/1000 km": 100.0, "taken promethium-asteroid-chunk/1000 km": 5.0,
                 "cruise km/s": 40.0, "km_mean": 20000.0, "survived": 1.0}
        result = {"trials": [{"start": s, "mode": "out", "passed": True, "rates": rates} for s in (0.0, 0.1)]}
        leg = {self.FOUNDATION: 50.0, "km/s": 50.0, "deaths": 0.0}
        legs = {"leg rates": [{"part": "out", "from": "nauvis", "to": "solar-system-edge", "km": 145000, "row": leg},
                              {"part": "home", "from": "solar-system-edge", "to": "nauvis", "km": 145000, "row": leg}]}
        with tempfile.TemporaryDirectory() as tmp:
            path, legs_path = Path(tmp) / "route.json", Path(tmp) / "legs.json"
            path.write_text(json.dumps(result))
            legs_path.write_text(json.dumps(legs))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(trip.main([str(path), "--legs", str(legs_path)]), 0)
        self.assertIn("with 290,000 km of legs to the route and home", out.getvalue())
        self.assertIn("best: turn", out.getvalue())


class Observe(unittest.TestCase):
    """The observer's report over two hand-made snapshots a minute apart."""

    @staticmethod
    def machines(first, recipe, n, speed, crafts, machine="assembling-machine-2", energy=0.5, modules=(),
                 beacons=(), productivity=0, surface="nauvis", quality="normal", research=0):
        """n machines from unit `first`, each finishing `crafts` crafts in the minute; modules are
        (name, count) or (name, count, quality)."""
        mods = [{"name": m[0], "quality": m[2] if len(m) > 2 else "normal", "count": m[1]} for m in modules]
        return [({"unit": u, "surface": surface, "name": machine, "quality": quality, "recipe": recipe,
                  "energy": energy, "x": u, "y": 0, "speed": speed, "productivity": productivity,
                  "research": research, "finished": 0, "modules": mods, "beacons": list(beacons)},
                 crafts) for u in range(first, first + n)]

    @staticmethod
    def beacon(module="speed-module-3", count=2, quality="normal", module_quality="normal", status="working"):
        return {"name": "beacon", "quality": quality, "status": status,
                "modules": [{"name": module, "quality": module_quality, "count": count}] if count else {}}

    @staticmethod
    def report(groups, statuses, area=None):
        from tools import observe

        made = [m for g in groups for m in g]
        first = {"tick": 0, "machines": [m for m, _ in made]}
        second = {"tick": 3600, "machines": [dict(m, finished=c) for m, c in made]}
        samples = [{"tick": t * 60, "statuses": {str(m["unit"]): statuses(m, t) for m, _ in made}} for t in range(10)]
        return observe.report(first, second, samples, area)

    def test_a_starved_group_says_how_many_machines_its_inputs_feed(self):
        # 12 machines rated 1.5 crafts/s each make 5/s between them: the inputs feed about 4.
        rows = self.machines(1, "electronic-circuit", 12, 0.75, 25)
        [g] = self.report([rows], lambda m, t: "working" if t < 3 else "item_ingredient_shortage")
        self.assertEqual(g["count"], 12)
        self.assertAlmostEqual(g["products"]["electronic-circuit"]["actual"], 5)
        self.assertAlmostEqual(g["products"]["electronic-circuit"]["rated"], 18)
        self.assertAlmostEqual(g["share"], 5 / 18)
        self.assertAlmostEqual(g["statuses"]["item_ingredient_shortage"], 0.7)
        self.assertEqual(g["mismatch"], [])
        self.assertIn("feed about 4 of 12", g["diagnosis"])

    def test_a_group_at_its_rate_is_working(self):
        rows = self.machines(1, "iron-gear-wheel", 2, 0.75, 90)
        [g] = self.report([rows], lambda m, t: "working")
        self.assertAlmostEqual(g["share"], 1)
        self.assertAlmostEqual(g["products"]["iron-gear-wheel"]["actual"], 3)
        self.assertEqual(g["diagnosis"], "at rate")

    def test_two_groups_making_the_same_item_are_kept_apart(self):
        slow = self.machines(1, "copper-cable", 2, 0.75, 45)
        fast = self.machines(10, "copper-cable", 2, 1.25, 75, machine="assembling-machine-3")
        a, b = sorted(self.report([slow, fast], lambda m, t: "working"), key=lambda g: g["machine"])
        self.assertEqual((a["machine"], b["machine"]), ("assembling-machine-2", "assembling-machine-3"))
        self.assertAlmostEqual(a["products"]["copper-cable"]["actual"], 3)
        self.assertAlmostEqual(b["products"]["copper-cable"]["actual"], 5)

    def test_an_area_keeps_only_the_machines_in_it(self):
        rows = self.machines(1, "copper-cable", 6, 0.75, 45)
        [g] = self.report([rows], lambda m, t: "working", area=(0, -1, 3, 1))
        self.assertEqual(g["count"], 3)

    def test_a_crafting_speed_the_model_doesnt_predict_is_a_mismatch(self):
        # Two speed module 3 make an assembling machine 2 craft at 0.75 * 2; the game says 1.2.
        rows = self.machines(1, "iron-gear-wheel", 3, 1.2, 90, modules=[("speed-module-3", 2)])
        [g] = self.report([rows], lambda m, t: "working")
        self.assertEqual(len(g["mismatch"]), 1)
        self.assertIn("crafting_speed 1.2 in game, model 1.5", g["mismatch"][0])
        self.assertAlmostEqual(g["model_crafting_speed"], 1.5)

    def test_beacons_count_in_the_model(self):
        beacon = {"name": "beacon", "modules": [{"name": "speed-module-3", "quality": "normal", "count": 2}]}
        speed = 0.75 * (1 + 2 * 0.5 + 2 * 2 * 0.5 * 1.5 * 2 ** -0.5)
        rows = self.machines(1, "automation-science-pack", 2, speed, 30, energy=5, modules=[("speed-module-3", 2)],
                             beacons=[beacon, beacon])
        [g] = self.report([rows], lambda m, t: "working")
        self.assertEqual(g["mismatch"], [])
        self.assertAlmostEqual(g["model_crafting_speed"], speed, places=4)  # the profile is 0.7071

    def test_base_effects_are_modelled(self):
        rows = self.machines(1, "casting-iron", 2, 4, 30, machine="foundry", energy=3.2, productivity=0.5)
        [g] = self.report([rows], lambda m, t: "working")
        self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None))

    def test_mixed_partial_and_quality_modules_are_modelled(self):
        # Read off machines in a real game: their crafting_speed and productivity_bonus.
        cases = [
            self.machines(1, "rocket-fuel-from-jelly", 1, 1.6, 5, machine="biochamber", energy=10, productivity=0.62,
                          modules=[("efficiency-module-2", 2), ("productivity-module-2", 2)]),
            self.machines(2, "iron-gear-wheel", 1, 3.65, 5, machine="assembling-machine-3",
                          modules=[("speed-module-2", 4, "rare")]),
            self.machines(3, "iron-gear-wheel", 1, 1.25 * 1.85, 5, machine="assembling-machine-3", productivity=0.1,
                          modules=[("speed-module-3", 2), ("productivity-module-3", 1)]),
            self.machines(4, "plastic-bar", 1, 1.75, 5, machine="chemical-plant", energy=1, productivity=0.288,
                          quality="legendary", modules=[("productivity-module-2", 3, "rare")]),
            self.machines(5, "iron-gear-wheel", 1, 1.25 * 3.2966, 5, machine="assembling-machine-3",
                          beacons=[self.beacon("speed-module-2", 2, "uncommon", "uncommon")] * 3),
            # An unpowered beacon passes on nothing but still counts.
            self.machines(6, "copper-cable", 1, 2.5759, 5, machine="assembling-machine-3",
                          beacons=[self.beacon(), self.beacon(status="no_power")]),
        ]
        groups = self.report(cases, lambda m, t: "working")
        self.assertEqual(len(groups), 6)
        for g in groups:
            self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None), g)
        self.assertEqual({g["quality"] for g in groups}, {"normal", "legendary"})

    def test_research_productivity_counts_in_the_rate_up_to_the_cap(self):
        # The force's recipe bonus isn't in a machine's productivity_bonus but does make bonus crafts.
        gears = self.machines(1, "iron-gear-wheel", 1, 1.25, 225, machine="assembling-machine-3", research=0.5)
        capped = self.machines(5, "electronic-circuit", 1, 0.5, 240, machine="electromagnetic-plant",
                               productivity=1.75, research=2.5, modules=[("productivity-module-3", 5, "legendary")])
        a, b = self.report([gears, capped], lambda m, t: "working")
        self.assertAlmostEqual(a["rated_crafts_per_second"], 1.25 * 1.5 / 0.5)
        self.assertAlmostEqual(b["rated_crafts_per_second"], 0.5 * 4 / 0.5)
        self.assertEqual((a["mismatch"], b["mismatch"]), ([], []))
        self.assertEqual((a["diagnosis"], b["diagnosis"]), ("at rate", "at rate"))

    def test_a_full_output_is_demand_limited_and_only_problems_are_listed(self):
        from tools import observe

        full = self.machines(1, "iron-gear-wheel", 2, 0.75, 20)  # rated 1.5 crafts/s each
        starved = self.machines(10, "copper-cable", 4, 0.75, 30)  # 2 cables a craft: 12/s rated, 4/s made
        short = self.machines(20, "electronic-circuit", 2, 0.75, 60)  # 3/s rated, 2/s made
        fine = self.machines(30, "iron-chest", 1, 0.75, 90)
        groups = self.report([full, starved, short, fine], lambda m, t: {
            1: "full_output", 10: "item_ingredient_shortage", 20: "no_power"}.get(m["unit"] // 10 * 10 or 1, "working")
            if t > 2 else "working")
        by = {g["recipe"]: g for g in groups}
        self.assertEqual(by["iron-gear-wheel"]["diagnosis"], "demand-limited (output full)")
        self.assertAlmostEqual(by["copper-cable"]["lost"], 8)
        self.assertAlmostEqual(by["electronic-circuit"]["lost"], 1)
        # A fluid counts by the barrel: 50 units an item. One plant melts 1 ice into 20 water a second.
        [melt] = self.report([self.machines(40, "ice-melting", 1, 1, 0, machine="chemical-plant", energy=1)],
                             lambda m, t: "item_ingredient_shortage")
        self.assertAlmostEqual(melt["lost"], 20 / 50)
        out = observe.lines(groups)
        listed = [line for line in out if not line.startswith("     ") and " on " in line]
        self.assertEqual([line.split()[2] for line in listed[:2]], ["copper-cable", "electronic-circuit"])
        self.assertFalse(any("iron-gear-wheel" in line or "iron-chest" in line for line in listed))
        self.assertTrue(any(line.startswith("summary:") for line in out), out)
        text = "\n".join(out)
        self.assertIn("4 groups", text)
        self.assertIn("demand-limited (output full) 1", text)
        self.assertIn("0 with a model mismatch", text)
        every = observe.lines(groups, every=True)
        self.assertTrue(any("iron-gear-wheel" in line for line in every))
        self.assertTrue(any("iron-chest" in line for line in every))

    def test_variable_amounts_count_at_their_mean(self):
        scrap = rates.recipe_any("scrap-recycling", means=True)
        self.assertAlmostEqual(scrap.results["iron-gear-wheel"], 0.2)
        self.assertAlmostEqual(scrap.results["holmium-ore"], 0.01)
        self.assertEqual(rates.recipe_any("iron-gear-wheel-recycling", means=True).results, {"iron-plate": 0.5})
        self.assertEqual(rates.recipe_any("iron-plate-recycling", means=True).results, {"iron-plate": 0.25})
        with self.assertRaisesRegex(ValueError, "variable amount"):
            rates.recipe_any("scrap-recycling")
        rows = self.machines(1, "advanced-carbonic-asteroid-crushing", 2, 1, 6, machine="crusher", energy=5)
        [g] = self.report([rows], lambda m, t: "working")
        self.assertEqual((g["mismatch"], g["unmodelled"]), ([], None))
        self.assertAlmostEqual(g["products"]["carbonic-asteroid-chunk"]["actual"], 0.2 * 0.1)

    def test_a_recipe_the_model_cant_parse_is_reported_unmodelled(self):
        odd = self.machines(1, "uranium-processing", 2, 0.75, 3, machine="modded-centrifuge", energy=12)
        modded = self.machines(5, "modded-widget", 1, 1, 6, machine="modded-assembler", energy=1)
        groups = self.report([odd, modded], lambda m, t: "working")
        self.assertEqual(len(groups), 2)
        for g in groups:
            self.assertTrue(g["unmodelled"], g)
            self.assertEqual(g["products"], {})
            self.assertAlmostEqual(g["crafts_per_second"], g["count"] * (3 if g["count"] == 2 else 6) / 60)


class Suggest(unittest.TestCase):
    """What the observer would build instead of a problem group, over hand-made snapshots."""

    def test_suggestions_use_the_most_inserter_research_measured_that_the_game_has(self):
        from tools import observe

        for level, research in ((0, ""), (1, ""), (2, "inserter-capacity-bonus=2"),
                                (6, "inserter-capacity-bonus=2"), (7, "inserter-capacity-bonus=7")):
            with self.subTest(level):
                self.assertEqual(observe.measured_research(level), research)

    @staticmethod
    def suggested(rows, status="item_ingredient_shortage", **kw):
        from tools import observe

        [g] = observe.suggest(Observe.report([rows], lambda m, t: "working" if t < 3 else status), **kw)
        return g

    @staticmethod
    def made(command: str) -> float:
        """What the command line's rows rate at, from the generator's plan (and the row builds)."""
        from generators import production
        from tools.bp import _param

        name, *params = command.split(" gen ", 1)[1].split()
        params = dict(map(_param, params))
        if name == "production":
            steps, _ = production.solve(**params)
            return steps[-1].rows * steps[-1].rate
        production.GENERATORS[name].build(**params)
        p = production.GENERATORS[name].plan(**params)
        return p.sides * p.per_side

    def test_a_starved_cable_group_gets_a_row_making_what_it_makes(self):
        # 8 assembling machine 3s rated 5 cables/s each make 12/s between them.
        g = self.suggested(Observe.machines(1, "copper-cable", 8, 1.25, 45, machine="assembling-machine-3"))
        s = g["suggestion"]
        self.assertEqual((s["kind"], s["generator"]), ("build", "assembly_row"), s)
        self.assertAlmostEqual(s["target"], 12)
        self.assertEqual(s["params"]["machine"], "assembling-machine-3")
        self.assertEqual(s["params"]["belt"], "turbo-transport-belt")
        self.assertLess(s["machines"], 8)
        self.assertGreater(s["tiles"], 0)
        self.assertGreater(s["watts"], 0)
        self.assertIn("python -m tools.bp gen assembly_row recipe=copper-cable machine=assembling-machine-3",
                      s["command"])
        self.assertGreaterEqual(self.made(s["command"]), 12)
        # Aiming for the rated output instead: 40/s.
        rated = self.suggested(Observe.machines(1, "copper-cable", 8, 1.25, 45, machine="assembling-machine-3"),
                               target="rated")["suggestion"]
        self.assertAlmostEqual(rated["target"], 40)
        self.assertGreaterEqual(self.made(rated["command"]), 40)

    def test_a_furnace_group_gets_a_smelting_column(self):
        # 10 electric furnaces rated 0.625 plates/s each make 3/s.
        g = self.suggested(Observe.machines(1, "iron-plate", 10, 2, 18, machine="electric-furnace", energy=3.2),
                           status="no_ingredients")
        s = g["suggestion"]
        self.assertEqual((s["kind"], s["generator"]), ("build", "smelting_column"), s)
        self.assertEqual(s["params"]["furnace"], "electric-furnace")
        self.assertGreaterEqual(self.made(s["command"]), 3)

    def test_more_than_a_row_carries_is_a_production_book(self):
        # 200 electric furnaces making 100 plates/s: more than one turbo column carries.
        g = self.suggested(Observe.machines(1, "iron-plate", 200, 2, 30, machine="electric-furnace", energy=3.2))
        s = g["suggestion"]
        self.assertEqual(s["kind"], "build", s)
        self.assertGreater(s["rows"], 1)
        self.assertIn("gen production item=iron-plate rate=100", s["command"])
        self.assertGreaterEqual(self.made(s["command"]), 100)

    def test_a_suggestion_carries_what_its_command_builds(self):
        s = self.suggested(Observe.machines(1, "copper-cable", 8, 1.25, 45, machine="assembling-machine-3"))["suggestion"]
        self.assertEqual(s["build"], {"generator": "assembly_row", "params": s["params"]})
        self.assertEqual(s["command"], "python -m tools.bp gen assembly_row " + " ".join(f"{k}={v}" for k, v in s["params"].items()))

    def test_a_book_suggestion_carries_the_books_params(self):
        s = self.suggested(Observe.machines(1, "iron-plate", 200, 2, 30, machine="electric-furnace", energy=3.2))["suggestion"]
        self.assertEqual(s["build"]["generator"], "production")
        self.assertEqual(s["command"], "python -m tools.bp gen production " + " ".join(f"{k}={v}" for k, v in s["build"]["params"].items()))

    def test_modules_and_beacons_carry_over_only_when_uniform(self):
        beacon = Observe.beacon()
        full = self.suggested(Observe.machines(1, "automation-science-pack", 4, 1.25 * 3.5, 15, energy=5,
                                               machine="assembling-machine-3", modules=[("speed-module-3", 4)],
                                               beacons=[beacon, beacon]))
        self.assertEqual(full["suggestion"]["params"].get("modules"), "speed-module-3", full["suggestion"])
        self.assertEqual(full["suggestion"]["params"].get("beacons"), "speed-module-3")
        mixed = self.suggested(Observe.machines(1, "copper-cable", 4, 1.25, 60, machine="assembling-machine-3",
                                                modules=[("speed-module-3", 2), ("efficiency-module", 2)]))
        self.assertNotIn("modules", mixed["suggestion"]["params"])
        self.assertNotIn("beacons", mixed["suggestion"]["params"])

    def test_a_starved_recycler_group_gets_a_recycler_row(self):
        # 4 recyclers making 1 plate/s between them (2 gears/s in), with quality modules.
        g = self.suggested(Observe.machines(1, "iron-gear-wheel-recycling", 4, 0.5 * 0.9, 30, machine="recycler",
                                            energy=0.03125, modules=[("quality-module", 4)]))
        s = g["suggestion"]
        self.assertEqual((s["kind"], s["generator"]), ("build", "recycler_row"), s)
        self.assertAlmostEqual(s["target"], 1)
        self.assertEqual(s["params"].get("modules"), "quality-module")
        self.assertNotIn("machine", s["params"])
        self.assertIn("python -m tools.bp gen recycler_row recipe=iron-gear-wheel-recycling", s["command"])
        self.assertGreaterEqual(self.made(s["command"]), 1)

    def test_a_recycler_past_its_lane_gets_rows_at_the_lane_rate(self):
        # An iron chest gives back 2 plates: one recycler's inserters feed more than a yellow lane takes,
        # so each crafts at the lane's 3.75 chests/s, one recycler a side.
        g = self.suggested(Observe.machines(1, "iron-chest-recycling", 4, 0.5, 30, machine="recycler",
                                            energy=0.03125), belt="transport-belt")
        s = g["suggestion"]
        self.assertEqual((s["kind"], s["generator"]), ("build", "recycler_row"), s)
        self.assertEqual(s["params"]["machines"], 1)
        self.assertGreaterEqual(s["rate"], s["target"])

    def test_a_starved_crusher_group_gets_a_crusher_row_with_its_research_productivity(self):
        # 2 crushers at +30% research productivity making 6 crushes a minute between them.
        rows = Observe.machines(1, "metallic-asteroid-crushing", 2, 1, 6, machine="crusher", energy=2, research=0.3)
        s = self.suggested(rows)["suggestion"]
        self.assertEqual((s["kind"], s["generator"]), ("build", "crusher_row"), s)
        self.assertEqual(s["item"], "iron-ore")
        self.assertEqual(s["params"]["productivity"], 0.3)
        self.assertNotIn("machine", s["params"])
        self.assertIn("python -m tools.bp gen crusher_row recipe=metallic-asteroid-crushing", s["command"])
        self.assertGreaterEqual(self.made(s["command"]), s["target"])
        # Reprocessing makes chunks only, at research's none.
        rows = Observe.machines(1, "carbonic-asteroid-reprocessing", 2, 1, 6, machine="crusher", energy=2)
        s = self.suggested(rows)["suggestion"]
        self.assertEqual((s["kind"], s["generator"]), ("build", "crusher_row"), s)
        self.assertNotIn("productivity", s["params"])
        # Beaconed crushers get a beaconed row.
        beacon = Observe.beacon()
        rows = Observe.machines(1, "carbonic-asteroid-reprocessing", 2, 1, 6, machine="crusher", energy=2,
                                beacons=[beacon, beacon, beacon])
        s = self.suggested(rows)["suggestion"]
        self.assertEqual((s["kind"], s["generator"], s["params"].get("beacons")),
                         ("build", "crusher_row", "speed-module-3"), s)
        self.assertGreaterEqual(self.made(s["command"]), s["target"])

    def test_problems_a_layout_cant_fix_get_no_build(self):
        from tools import observe

        full = Observe.machines(1, "iron-gear-wheel", 2, 0.75, 20)
        dark = Observe.machines(10, "copper-cable", 4, 0.75, 30)
        groups = observe.suggest(Observe.report([full, dark], lambda m, t: {1: "full_output", 10: "no_power"}[
            m["unit"] // 10 * 10 or 1] if t > 2 else "working"))
        by = {g["recipe"]: g for g in groups}
        self.assertNotIn("suggestion", by["iron-gear-wheel"])  # demand-limited: not a problem
        self.assertNotIn("suggestion", by["copper-cable"])  # no power: not a layout's
        self.assertNotIn("suggest:", "\n".join(observe.lines(groups)))
        # Nor does a group that makes nothing, unless aiming for its rated output.
        none = Observe.machines(1, "copper-cable", 4, 0.75, 0)
        [g] = observe.suggest(Observe.report([none], lambda m, t: "no_ingredients"))
        self.assertNotIn("suggestion", g)
        [g] = observe.suggest(Observe.report([none], lambda m, t: "no_ingredients"), target="rated")
        self.assertEqual(g["suggestion"]["kind"], "build")

    def test_only_the_top_problems_are_suggested(self):
        from tools import observe

        rows = [Observe.machines(10 * k + 1, "copper-cable", 4, 0.75, 30 + k, surface=f"s{k}") for k in range(3)]
        groups = observe.suggest(Observe.report(rows, lambda m, t: "working" if t < 3 else "no_ingredients"), top=1)
        self.assertEqual(sum("suggestion" in g for g in groups), 1)
        self.assertIn("suggestions: 1 to build, 0 with no generator fitting; 0 problems a layout can't fix, 2 more "
                      "not tried", "\n".join(observe.lines(groups)))


class FakeRcon:
    """An Rcon that answers each command with reply(text), and keeps what was sent."""

    def __init__(self, host, port, password, reply):
        self.host, self.port, self.reply, self.sent, self.closed = host, port, reply, [], False

    def command(self, text: str) -> str:
        self.sent.append(text)
        return self.reply(text)

    def close(self):
        self.closed = True

    @staticmethod
    def game(machines, statuses):
        """A reply for a game of Observe.machines data: the first snapshot finished nothing, later
        ones their crafts; statuses(m, tick) as Observe.report; each TICK 30 ticks on; research 0."""
        tick, snapshots = [0], [0]

        def reply(text):
            if "machines = {}" in text:
                snapshots[0] += 1
                return json.dumps({"tick": tick[0], "machines": [
                    dict(m, finished=c if snapshots[0] > 1 else 0) for m, c in machines]})
            if "statuses = {}" in text:
                return json.dumps({"tick": tick[0], "statuses": {str(m["unit"]): statuses(m, tick[0])
                                                                 for m, _ in machines}})
            if text.endswith("rcon.print(game.tick)"):
                tick[0] += 30
                return str(tick[0])
            return "0"
        return reply


def _warning() -> str:
    """The reply a plain save gives its first /sc, as recorded in game."""
    path = FIXTURES / "rcon_achievements.json"
    if not path.exists():
        raise unittest.SkipTest("no recorded achievements fixture")
    return json.loads(path.read_text())["warning"]


class AchievementsPrompt(unittest.TestCase):
    def test_a_refused_first_query_is_sent_again_once(self):
        from tools import observe

        replies = iter(["", '{"tick": 1, "machines": []}'])
        fake = FakeRcon("127.0.0.1", 27015, "pw", lambda t: next(replies))
        self.assertEqual(observe._query(fake, observe.SNAPSHOT), {"tick": 1, "machines": []})
        self.assertEqual(len([m for m in fake.sent if m.startswith("/sc")]), 2)

    def test_two_empty_replies_are_not_retried_forever(self):
        from tools import observe

        fake = FakeRcon("127.0.0.1", 27015, "pw", lambda t: "")
        with self.assertRaises(observe.NotRun):
            observe._query(fake, observe.SNAPSHOT)
        self.assertEqual(len([m for m in fake.sent if m.startswith("/sc")]), 2)

    def test_the_recorded_prompt_is_an_empty_reply(self):
        # The retry rests on this; Task 1's probe re-checks it against the game.
        path = FIXTURES / "rcon_achievements.json"
        if not path.exists():
            self.skipTest("no recorded achievements prompt")
        self.assertEqual(json.loads(path.read_text())["warning"], "")


class ObserveReplies(unittest.TestCase):
    """The observer sends nothing more after a reply it doesn't expect, and says why in plain words."""

    def test_the_warning_is_not_run(self):
        from tools import observe

        warning = _warning()
        rcon = FakeRcon("h", 1, "p", lambda t: warning)
        with self.assertRaises(observe.NotRun) as e:
            observe.observe(rcon, 1)
        self.assertEqual((e.exception.reply, sum(t.startswith("/sc") for t in rcon.sent)), (warning, 2))

    def test_replies_of_the_wrong_shape_are_not_run(self):
        from tools import observe

        for query, kind, reply in ((observe.SNAPSHOT, dict, "[]"), (observe.SNAPSHOT, dict, "5"),
                                   (observe.TICK, int, "abc"), (observe.TICK, int, "true"), (observe.TICK, int, ""),
                                   (observe.TICK, int, "1.5")):
            with self.subTest(reply=reply), self.assertRaises(observe.NotRun):
                observe._query(FakeRcon("h", 1, "p", lambda t: reply), query, kind)

    def test_a_target_that_refuses_says_so_in_plain_words(self):
        from tools import observe

        warning = _warning()
        with mock.patch.object(observe, "Rcon", lambda h, p, pw: FakeRcon(h, p, pw, lambda t: warning)), \
                self.assertRaisesRegex(observe.ObserveError, "doesn't expect"):
            observe.observe_target("127.0.0.1", 27015, "pw", seconds=1)

    def test_a_game_that_answers_is_observed(self):
        from tools import observe

        reply = FakeRcon.game(Observe.machines(1, "electronic-circuit", 4, 0.75, 1), lambda m, t: "working")
        with mock.patch.object(observe, "Rcon", lambda h, p, pw: FakeRcon(h, p, pw, reply)):
            got = observe.observe_target("127.0.0.1", 27015, "pw", seconds=1)
        self.assertEqual(got["state"], "done")
        self.assertEqual(got["groups"][0]["recipe"], "electronic-circuit")

    def test_nothing_listening_says_which_launch_options(self):
        from tools import observe

        with self.assertRaisesRegex(observe.ObserveError, "--rcon-port"):
            observe.observe_target("127.0.0.1", _free_port(socket.SOCK_STREAM), "pw", seconds=1)

    def test_nothing_more_is_sent_after_an_unexpected_reply(self):
        from tools import observe

        rcon = FakeRcon("h", 1, "p", lambda t: "Unknown command")
        with self.assertRaises(observe.NotRun):
            observe.observe(rcon, 1)
        self.assertEqual(len(rcon.sent), 1)

    def test_the_connection_is_closed_whatever_the_game_answers(self):
        from tools import observe

        game = FakeRcon.game(Observe.machines(1, "electronic-circuit", 4, 0.75, 1), lambda m, t: "working")
        for reply, ends in ((game, contextlib.nullcontext()),
                            (lambda t: "Unknown command", self.assertRaises(observe.ObserveError))):
            rcon = FakeRcon("127.0.0.1", 27015, "pw", reply)
            with mock.patch.object(observe, "Rcon", lambda *a: rcon), ends:
                observe.observe_target("127.0.0.1", 27015, "pw", seconds=1)
            self.assertTrue(rcon.closed)

    def answering(self, reply: bytes) -> int:
        """The port of a server that answers its one client's first bytes with `reply`, then hangs up."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def serve():
            peer, _ = server.accept()
            with peer:
                peer.recv(4096)
                peer.sendall(reply)
        threading.Thread(target=serve, daemon=True).start()
        return server.getsockname()[1]

    def test_a_wrong_password_says_so(self):
        from tools import observe

        port = self.answering(struct.pack("<iii", 10, -1, 2) + b"\0\0")  # RCON's refusal: id -1
        with self.assertRaisesRegex(observe.ObserveError, "refused the RCON password"):
            observe.observe_target("127.0.0.1", port, "pw")

    def test_a_target_that_cannot_be_reached_is_named(self):
        from tools import observe

        port = self.answering(b"")
        with self.assertRaisesRegex(observe.ObserveError, f"127.0.0.1:{port}.*closed"):
            observe.observe_target("127.0.0.1", port, "pw")
        with mock.patch.object(socket, "create_connection", side_effect=TimeoutError("timed out")), \
                self.assertRaisesRegex(observe.ObserveError, "far.example:27015.*timed out"):
            observe.observe_target("far.example", 27015, "pw")

    def test_the_cli_tells_the_player_what_to_do(self):
        from tools import observe

        warning, err = _warning(), io.StringIO()
        with mock.patch.object(observe, "Rcon", lambda h, p, pw: FakeRcon(h, p, pw, lambda t: warning)), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(observe.main(["--password", "pw", "--seconds", "1"]), 1)
        self.assertIn("doesn't expect", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
