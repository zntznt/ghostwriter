import contextlib
import functools
import http.client
import io
import json
import multiprocessing.process
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

import uvicorn
from mcp_types import LATEST_PROTOCOL_VERSION
from starlette.requests import Request

from generators import assembly_row, factory, fluid_row, production, smelting_column
from tools import bp, compact, core, rates
from tools.serve import config, estimates
from tools.factorio import locate
from tools.serve.app import Service, make_app, require_token
from tools.serve.jobs import Jobs
from tools.serve.worker import BuildWorker
from validator.server import _free_port
from tools.codec import encode
from validator.validate import Report
from tests import test_tools  # the module, so its TestCases aren't collected here too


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

@contextlib.contextmanager
def time_limit(seconds):
    """Fail a test still running after this long, where it is: a loop that never ends would hold CI for hours."""
    if not hasattr(signal, "SIGALRM"):  # Windows
        yield
        return

    def stop(*_):
        raise AssertionError(f"still running after {seconds} s")
    before = signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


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

    def test_a_slow_rate_plans_one_row_a_step(self):
        steps, _ = production.solve("electric-furnace", 0.005)  # one every 200 s
        self.assertEqual({s.rows for s in steps}, {1})

    def test_the_floor_plans_what_takes_the_least(self):
        """At a lower floor these planned 0 rows of iron plate, or no refinery."""
        steps, _ = production.solve("thruster-fuel", production.MIN_RATE, smelt=1, belt="turbo-transport-belt",
                                    modules="productivity-module-3")
        self.assertEqual({s.rows for s in steps}, {1})
        for item, oil in (("sulfuric-acid", "advanced"), ("thruster-fuel", 1)):
            with self.subTest(item):
                self.assertGreater(production.solve(item, production.MIN_RATE, oil=oil)[1].get("crude-oil", 0), 0)

    @time_limit(60)  # takes a few seconds
    def test_a_factory_at_the_floor_gives_every_input_a_belt(self):
        """Calcite takes under 1e-9 of a belt here: planned no belt, it was packed forever."""
        p = factory.rows_and_lines(item="thruster-fuel", rate=production.MIN_RATE, casting="ore",
                                   belt="turbo-transport-belt", modules="productivity-module-3")
        self.assertIn("calcite", p["lines"])
        self.assertGreater(compact.lower_bound(p)["rows"], 0)  # it packs them again, two items to a line

    @time_limit(60)  # takes a few seconds
    def test_a_factory_at_the_floor_builds(self):
        with contextlib.redirect_stderr(io.StringIO()):  # which layout it took
            bp = factory.build(item="thruster-fuel", rate=production.MIN_RATE, casting="ore", budget=30,
                               belt="turbo-transport-belt", modules="productivity-module-3")
        self.assertIn("foundry", {e["name"] for e in bp.to_dict()["blueprint"]["entities"]})

    def test_a_plan_over_the_limit_is_refused_before_a_row_is_built(self):
        gears = {"item": "iron-gear-wheel", "rate": 5}
        planned = sum(map(production.machines, production.solve(**gears)[0]))
        ways = {"parts": production.parts, "build": production.build, "chain test": production.chain_tests,
                "factory": factory.rows_and_lines,
                "service": lambda **params: core.run_build("production", params, False, lambda _: None)}
        with mock.patch.object(assembly_row, "build", side_effect=AssertionError("built a row")):
            for name, way in ways.items():
                with self.subTest(name), mock.patch.object(production, "MAX_MACHINES", planned - 1):
                    with self.assertRaisesRegex(ValueError, f"takes {planned} machines.*{planned - 1}"):
                        way(**gears)
            with mock.patch.object(production, "MAX_MACHINES", planned):  # at the limit; parts builds nothing
                self.assertTrue(production.parts(**gears))
            with mock.patch.object(production, "MAX_MACHINES", 1):  # an estimate builds nothing either
                self.assertEqual(core.estimate(gears)["range"]["max"], None)

    def test_a_row_asked_for_over_the_limit_is_refused_before_it_is_built(self):
        four = {"smelting_column": {"furnaces": "2"}, "fluid_block": {"machines": "4"}, "cell": {"consumers": "2"}}
        service = functools.partial(core.run_build, validate=False, phase=lambda _: None)
        for name, module in production.GENERATORS.items():
            params = four.get(name, {"machines": "2"})  # a side, of two
            with mock.patch.object(module, "build", autospec=True, side_effect=AssertionError("built a row")):
                for way in (core.gen, *([service] if name in core.BUILDABLE else [])):
                    with self.subTest(name, way=way):
                        with mock.patch.object(production, "MAX_MACHINES", 3):
                            with self.assertRaisesRegex(ValueError, "takes 4 machines.* 3"):
                                way(name, params)
                        # At the limit, or without a number of machines, it goes on to be built.
                        for limit, asked in ((4, params), (1, {})):
                            with mock.patch.object(production, "MAX_MACHINES", limit):
                                with self.assertRaisesRegex(AssertionError, "built a row"):
                                    way(name, asked)

    def test_the_limit_leaves_wrong_settings_to_the_generator(self):
        with mock.patch.object(production, "MAX_MACHINES", 3), self.assertRaisesRegex(ValueError, "sides is 1 or 2"):
            core.gen("assembly_row", {"machines": 1, "sides": "x"})
        for count in ("x", "", None, float("nan")):
            with self.subTest(count), mock.patch.object(production, "MAX_MACHINES", 3):
                production.limited_row("assembly_row", {"machines": count})

    def test_a_factorys_plan_without_research_may_be_over_the_limit(self):
        """It is only an alternative: the plan asked for is laid out without it."""
        def over(research):
            def plan(**params):
                if params["research"] == research:
                    raise production.TooLarge("over the limit")
                return {"rows": [], "steps": []}
            return mock.patch.object(factory, "rows_and_lines", autospec=True, side_effect=plan)

        asked = {"research": "inserter-capacity-bonus=7"}
        with mock.patch.dict(factory._COMPACT), \
                mock.patch.object(compact, "lower_bound", side_effect=compact.CompactError("none")) as laid_out:
            with over(""):
                self.assertIsNone(factory._compact("compact", asked, cells=0))
            self.assertEqual(laid_out.call_count, 1)
            with over(asked["research"]), self.assertRaises(production.TooLarge):
                factory._compact("compact", {**asked, "rate": 6}, cells=0)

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
                       {"item": "electronic-circuit", "rate": 1, "belt": "nope"},
                       {"item": "iron-plate", "rate": 1, "furnace": "nope", "smelt": 1},
                       {"item": "electronic-circuit", "rate": 1, "beacons": [1]},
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


def serve(service):
    port = _free_port(socket.SOCK_STREAM)
    server = uvicorn.Server(uvicorn.Config(make_app(service, port), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("the test service did not start")
        time.sleep(0.01)

    def stop():
        server.should_exit = True
        thread.join(10)

    return port, stop


def request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request(method, path, body=None if body is None else json.dumps(body),
                     headers={"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        text = response.read().decode()
        if response.getheader("Content-Type", "").startswith("application/json"):
            return response.status, json.loads(text)
        return response.status, text
    finally:
        conn.close()


def mcp_call(port, method, params, id=1):
    """One JSON-RPC call to /mcp. The latest protocol has no initialize: each request carries its version and capabilities."""
    meta = {"io.modelcontextprotocol/protocolVersion": LATEST_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {}}
    status, body = request(port, "POST", "/mcp", {
        "jsonrpc": "2.0", "id": id, "method": method, "params": {**params, "_meta": meta}},
        headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": LATEST_PROTOCOL_VERSION,
                 "Mcp-Method": method, **({"Mcp-Name": params["name"]} if method == "tools/call" else {})})
    assert status == 200, (status, body)
    return body


def isolate_config():
    """Point the config at a temp file and drop the password variable; returns the stop function.
    Tests never touch the developer's real ~/.config."""
    tmp = tempfile.TemporaryDirectory()
    patch = mock.patch.dict(os.environ, {"GHOSTWRITER_CONFIG": str(Path(tmp.name) / "service.json")})
    patch.start()
    os.environ.pop("GHOSTWRITER_RCON_PASSWORD", None)

    def stop():
        patch.stop()
        tmp.cleanup()

    return stop


class Recorder:
    """An estimate function that records what ran and holds each call until the gate opens."""

    def __init__(self):
        self.started, self.gate, self.ran = threading.Event(), threading.Event(), []

    def __call__(self, params):
        self.started.set()
        self.gate.wait(5)
        self.ran.append(params["n"])
        return params["n"]


class Estimator(unittest.TestCase):
    def test_a_newer_request_supersedes_the_clients_queued_one(self):
        fn = Recorder()
        e = estimates.Estimator(fn)
        self.addCleanup(e.close)
        first = e.submit({"n": 1}, client="slider")
        self.assertTrue(fn.started.wait(5))  # 1 is running: it must not be interrupted
        second, third = (e.submit({"n": n}, client="slider") for n in (2, 3))
        fn.gate.set()
        self.assertEqual((first.result(5), third.result(5)), (1, 3))
        with self.assertRaises(estimates.Superseded):
            second.result(5)
        self.assertEqual(fn.ran, [1, 3])

    def test_low_priority_work_waits_for_requests(self):
        fn = Recorder()
        e = estimates.Estimator(fn)
        self.addCleanup(e.close)
        first = e.submit({"n": "warm-1"}, low=True)
        self.assertTrue(fn.started.wait(5))  # warm-1 runs at once and blocks on the gate
        rest = [e.submit({"n": "warm-2"}, low=True), e.submit({"n": "asked"})]
        fn.gate.set()
        for f in [first, *rest]:
            f.result(5)
        self.assertEqual(fn.ran, ["warm-1", "asked", "warm-2"])

    def test_close_resolves_what_is_still_queued(self):
        fn = Recorder()
        e = estimates.Estimator(fn)
        running = e.submit({"n": 0})
        self.assertTrue(fn.started.wait(5))
        queued = e.submit({"n": 1})
        e.close()
        fn.gate.set()
        self.assertEqual(running.result(5), 0)
        self.assertTrue(queued.cancelled())
        self.assertEqual(fn.ran, [0])

    def test_requests_without_a_client_all_run(self):
        e = estimates.Estimator(lambda p: p["n"])
        self.addCleanup(e.close)
        self.assertEqual([f.result(5) for f in [e.submit({"n": n}) for n in range(3)]], [0, 1, 2])

    def test_other_clients_are_not_superseded(self):
        fn = Recorder()
        e = estimates.Estimator(fn)
        self.addCleanup(e.close)
        e.submit({"n": 0})
        self.assertTrue(fn.started.wait(5))
        a, b = e.submit({"n": 1}, client="a"), e.submit({"n": 2}, client="b")
        fn.gate.set()
        self.assertEqual((a.result(5), b.result(5)), (1, 2))

    def test_low_priority_runs_after_every_normal_request(self):
        fn = Recorder()
        e = estimates.Estimator(fn)
        self.addCleanup(e.close)
        e.submit({"n": 0})
        self.assertTrue(fn.started.wait(5))
        low = e.submit({"n": 1}, low=True)
        normal = [e.submit({"n": n}) for n in (2, 3)]
        fn.gate.set()
        low.result(5)
        self.assertEqual([f.result(5) for f in normal], [2, 3])
        self.assertEqual(fn.ran, [0, 2, 3, 1])

    def test_errors_reach_the_caller(self):
        e = estimates.Estimator(core.estimate)
        self.addCleanup(e.close)
        with self.assertRaisesRegex(ValueError, "rate is at least"):
            e.submit({"item": "electronic-circuit", "rate": 0}).result(30)


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.restore_config = isolate_config()
        cls.service = Service(warm=False)
        cls.port, cls.stop = serve(cls.service)

    @classmethod
    def tearDownClass(cls):
        cls.stop()
        cls.service.close()
        cls.restore_config()

    def test_an_estimate_over_http_is_the_cores(self):
        status, body = request(self.port, "POST", "/api/estimate", {"params": {"item": "electronic-circuit", "rate": 5}})
        self.assertEqual((status, body["power"]), (200, core.estimate({"item": "electronic-circuit", "rate": 5})["power"]))

    def test_a_bad_rate_is_a_400_with_the_reason(self):
        status, body = request(self.port, "POST", "/api/estimate", {"params": {"item": "electronic-circuit", "rate": 0}})
        self.assertEqual(status, 400)
        self.assertIn("rate is at least", body["error"])

    def test_a_bad_belt_is_a_400_with_the_reason(self):
        status, body = request(self.port, "POST", "/api/estimate",
                               {"params": {"item": "electronic-circuit", "rate": 1, "belt": "nope"}})
        self.assertEqual(status, 400)
        self.assertIn("belt is one of", body["error"])

    def test_a_malformed_body_is_a_400(self):
        for body in ([], {"params": ["item"]}, {"params": {}, "client": 5}):
            with self.subTest(body):
                status, answer = request(self.port, "POST", "/api/estimate", body)
                self.assertEqual(status, 400)
                self.assertIn("error", answer)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("POST", "/api/estimate", body="{not json")
        self.assertEqual(conn.getresponse().status, 400)
        conn.close()

    def test_the_items_are_the_cores(self):
        self.assertEqual(request(self.port, "GET", "/api/items"), (200, list(core.items())))

    def test_only_the_services_own_host_is_served(self):
        self.assertEqual(request(self.port, "GET", "/api/items", headers={"Host": f"localhost:{self.port}"})[0], 200)
        for host in ("evil.example", f"evil.example:{self.port}", f"127.0.0.1:{self.port + 1}", "127.0.0.1"):
            with self.subTest(host):
                self.assertEqual(request(self.port, "GET", "/api/items", headers={"Host": host})[0], 403)
                self.assertEqual(request(self.port, "POST", "/mcp", {}, headers={"Host": host})[0], 403)

    def test_foreign_origins_are_refused(self):
        self.assertEqual(request(self.port, "GET", "/api/items", headers={"Origin": f"http://127.0.0.1:{self.port}"})[0], 200)
        for origin in ("http://evil.example", "null", f"http://127.0.0.1:{self.port + 1}", f"https://localhost:{self.port}"):
            with self.subTest(origin):
                self.assertEqual(request(self.port, "GET", "/api/items", headers={"Origin": origin})[0], 403)
                self.assertEqual(request(self.port, "POST", "/mcp", {}, headers={"Origin": origin})[0], 403)

    def test_the_page_carries_the_token(self):
        self.assertIn(self.service.token, request(self.port, "GET", "/")[1])

    def test_the_token_is_required_where_asked(self):
        def req(headers):
            return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})

        require_token(req([(b"x-ghostwriter-token", self.service.token.encode())]), self.service)
        for headers in ([], [(b"x-ghostwriter-token", b"wrong")], [(b"x-ghostwriter-token", "é".encode())]):
            with self.subTest(headers), self.assertRaises(Exception) as caught:
                require_token(req(headers), self.service)
            self.assertEqual(caught.exception.status_code, 403)

    def test_starting_and_cancelling_need_the_token(self):
        body = {"generator": "production", "params": {"item": "iron-gear-wheel", "rate": 1}}
        self.assertEqual(request(self.port, "POST", "/api/build", body)[0], 403)
        status, started = request(self.port, "POST", "/api/build", body, headers={"X-Ghostwriter-Token": self.service.token})
        self.assertEqual(status, 200)
        self.assertEqual(request(self.port, "POST", f"/api/jobs/{started['job']}/cancel")[0], 403)
        self.assertEqual(request(self.port, "GET", f"/api/jobs/{started['job']}")[0], 200)
        self.assertEqual(request(self.port, "GET", "/api/jobs/nope")[0], 404)

    def test_bad_builds_and_entries_are_400s(self):
        token = {"X-Ghostwriter-Token": self.service.token}
        for path, body in (("/api/build", {"generator": "platform", "params": {}}),
                           ("/api/build", {"generator": "production", "params": []}),
                           ("/api/validate", {"entry": "../README.md"}),
                           ("/api/validate", {})):
            with self.subTest(path=path, body=body):
                self.assertEqual(request(self.port, "POST", path, body, headers=token)[0], 400)
        self.assertEqual(request(self.port, "POST", "/api/validate", {"job": "nope"}, headers=token)[0], 404)
        self.assertEqual(request(self.port, "POST", "/api/validate", {"entry": "x"})[0], 403)

    def test_the_password_goes_in_with_the_token_and_never_comes_out(self):
        self.assertEqual(request(self.port, "PUT", "/api/target/password", {"password": "s3cret"})[0], 403)
        status, body = request(self.port, "PUT", "/api/target/password", {"password": "s3cret"},
                               headers={"X-Ghostwriter-Token": self.service.token})
        self.assertEqual((status, body["password_set"]), (200, True))
        self.assertNotIn("s3cret", json.dumps(request(self.port, "GET", "/api/target")[1]))

    def test_the_target_changes_with_the_token(self):
        token = {"X-Ghostwriter-Token": self.service.token}
        self.assertEqual(request(self.port, "PUT", "/api/target", {"host": "h", "port": 1})[0], 403)
        status, body = request(self.port, "PUT", "/api/target", {"host": "10.0.0.2", "port": 27016}, headers=token)
        self.assertEqual((status, body["host"], body["port"], body["password_set"]), (200, "10.0.0.2", 27016, False))
        self.assertEqual(request(self.port, "GET", "/api/target")[1], body)

    def test_a_bad_target_or_password_is_a_400_that_does_not_echo_it(self):
        token = {"X-Ghostwriter-Token": self.service.token}
        for path, body in (("/api/target", {"host": "h", "port": "hunter2-port"}),
                           ("/api/target", {"host": "h", "port": 70000}),
                           ("/api/target", {"host": "h", "port": 0}),
                           ("/api/target", {"host": "h", "port": True}),
                           ("/api/target", {"host": "", "port": 1}),
                           ("/api/target", {"host": ["hunter2-host"], "port": 1}),
                           ("/api/target/password", {"password": 12345678}),
                           ("/api/target/password", {})):
            with self.subTest(body=body):
                status, answer = request(self.port, "PUT", path, body, headers=token)
                self.assertEqual(status, 400)
                self.assertNotIn("hunter2", json.dumps(answer))
                self.assertNotIn("70000", json.dumps(answer))
                self.assertNotIn("12345678", json.dumps(answer))

    def test_observe_needs_the_token_and_takes_no_target(self):
        self.assertEqual(request(self.port, "POST", "/api/observe", {})[0], 403)
        with mock.patch.dict(os.environ, {"GHOSTWRITER_RCON_PASSWORD": "pw"}):
            status, body = request(self.port, "POST", "/api/observe", {"host": "evil.example"},
                                   headers={"X-Ghostwriter-Token": self.service.token})
        self.assertEqual(status, 400)
        self.assertIn("host", body["error"])

    def test_a_rate_too_large_to_plan_is_a_400(self):
        status, body = request(self.port, "POST", "/api/estimate", {"params": {"item": "electronic-circuit", "rate": 1e308}})
        self.assertEqual(status, 400, body)
        self.assertIn("rate", body["error"])

    def test_observe_watches_the_configured_target_with_the_callers_settings(self):
        from tools import observe

        config.save({"host": "10.0.0.2", "port": 27016, "password": "pw"})
        self.addCleanup(lambda: config.save(dict(config.DEFAULT)))
        with mock.patch.object(observe, "observe_target", return_value={"state": "done", "groups": []}) as watch:
            status, body = request(self.port, "POST", "/api/observe", {"seconds": 7, "suggest": 3, "target": "rated"},
                                   headers={"X-Ghostwriter-Token": self.service.token})
            self.assertEqual(status, 200, body)
            self.assertEqual(wait(self.service.jobs, body["job"], timeout=10)["state"], "done")
        self.assertEqual(watch.call_args.args, ("10.0.0.2", 27016, "pw"))
        self.assertLessEqual({"seconds": 7, "suggest": 3, "target": "rated"}.items(), watch.call_args.kwargs.items())

    def test_observe_without_a_password_says_how_to_set_one(self):
        config.save(dict(config.DEFAULT))
        status, body = request(self.port, "POST", "/api/observe", {}, headers={"X-Ghostwriter-Token": self.service.token})
        self.assertEqual((status, body["error"]),
                         (400, "no RCON password set: set GHOSTWRITER_RCON_PASSWORD or the service's password"))


class Mcp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.restore_config = isolate_config()
        cls.service = Service(warm=False)
        cls.port, cls.stop = serve(cls.service)

    @classmethod
    def tearDownClass(cls):
        cls.stop()
        cls.service.close()
        cls.restore_config()

    def call(self, name, **arguments):
        return mcp_call(self.port, "tools/call", {"name": name, "arguments": arguments})["result"]

    def test_the_tools_answer_like_the_http_routes(self):
        tools = {t["name"] for t in mcp_call(self.port, "tools/list", {})["result"]["tools"]}
        self.assertEqual(tools, {"items", "estimate", "build", "job", "cancel", "validate", "observe"})
        got = self.call("estimate", params={"item": "electronic-circuit", "rate": 5})
        self.assertEqual(got["structuredContent"]["power"], core.estimate({"item": "electronic-circuit", "rate": 5})["power"])
        self.assertEqual(self.call("items")["structuredContent"]["result"], list(core.items()))

    def test_a_core_error_is_a_tool_error_with_its_text(self):
        got = self.call("estimate", params={"item": "electronic-circuit", "rate": 0})
        self.assertTrue(got["isError"])
        self.assertIn("rate is at least", got["content"][0]["text"])
        got = self.call("estimate", params={"item": "electronic-circuit", "rate": 1, "belt": "nope"})
        self.assertTrue(got["isError"])
        self.assertIn("belt is one of", got["content"][0]["text"])
        got = self.call("job", id="nope")
        self.assertTrue(got["isError"])
        self.assertIn("no such job", got["content"][0]["text"])

    def test_an_older_client_initializes_first(self):
        old = {"Accept": "application/json, text/event-stream"}
        status, body = request(self.port, "POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "old", "version": "0"}}}, headers=old)
        self.assertEqual((status, body["result"]["protocolVersion"]), (200, "2025-06-18"))
        status, body = request(self.port, "POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                               headers={**old, "MCP-Protocol-Version": "2025-06-18"})
        self.assertEqual(status, 200)
        self.assertEqual({t["name"] for t in body["result"]["tools"]}, {"items", "estimate", "build", "job", "cancel", "validate", "observe"})

    def test_a_build_runs_as_a_job_without_a_token(self):
        started = self.call("build", generator="production", params={"item": "iron-gear-wheel", "rate": 1})
        self.assertFalse(started["isError"])
        id = started["structuredContent"]["job"]
        job = wait(self.service.jobs, id)
        self.assertEqual(job["state"], "done")
        self.assertEqual(self.call("job", id=id)["structuredContent"]["state"], "done")
        self.assertEqual(self.call("cancel", id=id)["structuredContent"]["state"], "done")

    def test_a_queued_job_is_cancelled_through_mcp(self):
        id = self.call("build", generator="production", params={"item": "iron-gear-wheel", "rate": 3})["structuredContent"]["job"]
        got = self.call("cancel", id=id)["structuredContent"]
        self.assertIn(got["state"], ("cancelled", "done"))

    def test_validate_wants_a_job_or_an_entry(self):
        got = self.call("validate")
        self.assertTrue(got["isError"])
        self.assertIn("validate takes a job or a library entry", got["content"][0]["text"])
        done = wait(self.service.jobs, self.call("build", generator="production", params={"item": "iron-gear-wheel", "rate": 1})["structuredContent"]["job"])
        got = self.call("validate", job=done["id"])
        self.assertIn("job", got["structuredContent"])
        self.call("cancel", id=got["structuredContent"]["job"])

    def test_mcp_observe_takes_no_target_and_cannot_clear(self):
        tools = {t["name"]: t for t in mcp_call(self.port, "tools/list", {})["result"]["tools"]}
        self.assertNotIn("clear", " ".join(tools))
        self.assertFalse({"host", "port", "password"} & set(tools["observe"]["inputSchema"]["properties"]))
        self.assertIn("achievements off", tools["observe"]["description"])
        config.save(dict(config.DEFAULT))
        got = self.call("observe")
        self.assertTrue(got["isError"])
        self.assertIn("no RCON password set", got["content"][0]["text"])

    def test_the_descriptions_say_what_an_estimate_is(self):
        tools = {t["name"]: t["description"] for t in mcp_call(self.port, "tools/list", {})["result"]["tools"]}
        self.assertIn("before layout", tools["estimate"])
        self.assertIn("factory", tools["estimate"])
        self.assertIn("job", tools["build"])



# The service as `python -m tools.serve` runs it, saying when it closes.
CLOSING = """
import sys
from tools.serve import __main__ as main

class Service(main.Service):
    def __init__(self):
        super().__init__(warm=False)

    def close(self):
        super().close()
        print("closed", flush=True)

main.Service = Service
main.main(["--port", sys.argv[1]])
"""


class Main(unittest.TestCase):
    def setUp(self):
        self.addCleanup(isolate_config())
        for name in ("SIGTERM", "SIGHUP"):  # main() sets them for the whole process
            if hasattr(signal, name):
                self.addCleanup(signal.signal, getattr(signal, name), signal.getsignal(getattr(signal, name)))

    def stopped_by(self, signum, **popen):
        """What the service printed, and its exit code, once `signum` stopped it (or 5 s after, when it didn't)."""
        port = _free_port(socket.SOCK_STREAM)
        with subprocess.Popen([sys.executable, "-c", CLOSING, str(port)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, **popen) as proc:
            try:
                deadline = time.monotonic() + 30
                while True:
                    try:
                        request(port, "GET", "/")
                        break
                    except OSError:
                        self.assertLess(time.monotonic(), deadline, "the service did not start")
                        time.sleep(0.05)
                proc.send_signal(signum)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(5)
                running = proc.poll() is None
            finally:
                proc.kill()
            return proc.stdout.read(), None if running else proc.returncode

    @unittest.skipIf(os.name == "nt", "Windows has no signal to ask a process to stop")
    def test_a_stopping_signal_closes_the_service(self):
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signum):
                out, code = self.stopped_by(signum)
                self.assertIn("closed", out)
                self.assertEqual(code, 128 + signum)

    @unittest.skipIf(os.name == "nt", "Windows has no SIGHUP")
    def test_nohup_keeps_the_service_running(self):
        out, code = self.stopped_by(signal.SIGHUP, preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        self.assertEqual((code, "closed" in out), (None, False))

    def test_a_stopped_service_is_closed(self):
        from tools.serve import __main__ as serve_main

        with mock.patch.object(serve_main, "Service") as service, mock.patch.object(serve_main, "make_app"), \
                mock.patch.object(serve_main.uvicorn, "run", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            serve_main.main(["--port", "1"])
        service.return_value.close.assert_called_once_with()


class Config(unittest.TestCase):
    def setUp(self):
        self.addCleanup(isolate_config())

    def test_the_file_is_the_players_only(self):
        config.set_password("s3cret")
        if os.name != "nt":
            self.assertEqual(config.config_path().stat().st_mode & 0o777, 0o600)

    def test_changing_the_target_forgets_the_password(self):
        config.set_password("s3cret")
        config.set_target("127.0.0.1", 27016)
        self.assertIsNone(config.password(config.load()))

    def test_the_same_target_keeps_the_password(self):
        config.set_password("s3cret")
        config.set_target("127.0.0.1", 27015)
        self.assertEqual(config.password(config.load()), "s3cret")

    def test_the_environment_wins(self):
        config.set_password("stored")
        with mock.patch.dict(os.environ, {"GHOSTWRITER_RCON_PASSWORD": "env"}):
            self.assertEqual(config.password(config.load()), "env")

    def test_the_environments_password_stays_with_its_target(self):
        config.set_target("127.0.0.1", 27016)
        with mock.patch.dict(os.environ, {"GHOSTWRITER_RCON_PASSWORD": "env"}):
            for change in (lambda: config.set_target("10.0.0.2", 27016), lambda: config.set_target("127.0.0.1", 27017),
                           lambda: config.set_password("other")):  # it would be stored, and never used
                with self.assertRaisesRegex(ValueError, "GHOSTWRITER_RCON_PASSWORD"):
                    change()
            self.assertEqual(config.set_target("127.0.0.1", 27016)["port"], 27016)  # the same target: no change
        self.assertEqual(config.load(), {"host": "127.0.0.1", "port": 27016})

    def test_public_never_holds_the_password(self):
        config.set_password("s3cret")
        self.assertNotIn("s3cret", json.dumps(config.public(config.load())))

    def test_a_corrupt_file_loads_as_the_defaults_and_a_save_repairs_it(self):
        path = config.config_path()
        for garbage in ("{not json", "[1, 2]", ""):
            with self.subTest(garbage):
                path.write_text(garbage)
                self.assertEqual(config.load(), config.DEFAULT)
                config.set_target("127.0.0.1", 27016)
                self.assertEqual(config.load()["port"], 27016)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600) if os.name != "nt" else None
                self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_a_failed_save_leaves_no_temp_file(self):
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            config.set_password("s3cret")
        self.assertEqual(list(config.config_path().parent.glob("*.tmp")), [])

    def test_the_default_target_and_the_launch_words(self):
        self.assertEqual(config.public(config.load()), {
            "host": "127.0.0.1", "port": 27015, "password_set": False,
            "launch": "--rcon-port 27015 --rcon-password <your password>"})


class Memo(unittest.TestCase):
    def setUp(self):
        production.clear_memo()

    def test_a_rating_is_planned_once(self):
        params = {"recipe": "electronic-circuit", "sides": 2}
        with mock.patch.object(assembly_row, "plan", wraps=assembly_row.plan) as plan:
            self.assertEqual(production._rated("assembly_row", params), production._rated("assembly_row", dict(params)))
        self.assertEqual(plan.call_count, 1)

    def test_a_failure_is_remembered_and_raised_again(self):
        params = {"recipe": "processing-unit", "machine": "assembling-machine-3"}
        with mock.patch.object(fluid_row, "plan", wraps=fluid_row.plan) as plan:
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "no layout fits"):
                    production.plan_of("fluid_row", params)
        self.assertEqual(plan.call_count, 1)

    def test_a_remembered_failure_does_not_grow(self):
        def frames():
            try:
                production.plan_of("fluid_row", {"recipe": "processing-unit", "machine": "assembling-machine-3"})
            except ValueError as e:
                return len(list(traceback.walk_tb(e.__traceback__)))

        frames()  # planned here; from now on it comes from the memo
        self.assertEqual([frames() for _ in range(5)], [frames()] * 5)

    def test_the_key_follows_the_data_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "inserter_rates.json"
            copy.write_bytes(rates.INSERTER_RATES.read_bytes())
            with mock.patch.object(rates, "INSERTER_RATES", copy):
                production.clear_memo()
                before = production.data_key()
                copy.write_bytes(copy.read_bytes() + b"\n")
                production.clear_memo()
                self.assertNotEqual(production.data_key(), before)
        production.clear_memo()

    def test_power_after_a_solve_plans_nothing_new(self):
        steps, _ = production.solve("logistic-science-pack", 1)
        with mock.patch.object(assembly_row, "plan", wraps=assembly_row.plan) as plan:
            production.power_lines(steps)
        self.assertEqual(plan.call_count, 0)

    def test_a_row_is_measured_once(self):
        params = {"recipe": "iron-gear-wheel", "sides": 2, "machines": 2}
        with mock.patch.object(assembly_row, "build", wraps=assembly_row.build) as build:
            self.assertEqual(production.row_area("assembly_row", params), production.row_area("assembly_row", params))
        self.assertEqual(build.call_count, 1)


def wait(jobs, job_id, until=("done", "failed", "cancelled"), timeout=180) -> dict:
    deadline = time.monotonic() + timeout
    while (job := jobs.get(job_id))["state"] not in until:
        if time.monotonic() > deadline:
            raise AssertionError(f"job still {job['state']} after {timeout} s: {job}")
        time.sleep(0.05)
    return job


class ClosableRcon(test_tools.FakeRcon):
    """A FakeRcon that fails once closed, as a socket does."""

    def command(self, text):
        if getattr(self, "closed", False):
            raise OSError("closed")
        return super().command(text)

    def close(self):
        self.closed = True


def observe_threads():
    return [t for t in threading.enumerate() if t.name == "ghostwriter-observe"]


class Observing(unittest.TestCase):
    def setUp(self):
        self.jobs = Jobs()
        self.addCleanup(self.jobs.close)

    def game(self, reply):
        from tools import observe

        made = []
        patch = mock.patch.object(observe, "Rcon", lambda h, p, pw: made.append(ClosableRcon(h, p, pw, reply)) or made[-1])
        patch.start()
        self.addCleanup(patch.stop)
        return made

    def test_an_observe_job_finds_the_groups(self):
        self.game(test_tools.FakeRcon.game(test_tools.Observe.machines(1, "electronic-circuit", 4, 0.75, 1), lambda m, t: "item_ingredient_shortage"))
        job = wait(self.jobs, self.jobs.observe("127.0.0.1", 27015, "pw", seconds=1, suggest=1))
        self.assertEqual(job["state"], "done", job)
        self.assertIn("build", job["result"]["groups"][0]["suggestion"])

    def test_a_game_that_cannot_be_observed_fails_the_job_in_plain_words(self):
        self.game(lambda t: "not json")
        job = wait(self.jobs, self.jobs.observe("127.0.0.1", 27015, "pw", seconds=1))
        self.assertEqual(job["state"], "failed")
        self.assertIn("doesn't expect", job["error"])

    def test_bad_arguments_are_refused_before_a_job(self):
        for kw in ({"seconds": 0}, {"seconds": "5"}, {"suggest": -1}, {"suggest": True}, {"target": 5}, {"area": [1, 2]}):
            with self.subTest(kw), self.assertRaises(ValueError):
                self.jobs.observe("127.0.0.1", 27015, "pw", **kw)

    def test_settings_no_suggestion_can_take_are_refused_before_a_job(self):
        made = self.game(lambda t: self.fail("sent to the game"))
        for kw, why in (({"target": "127.0.0.1"}, "actual or rated"), ({"belt": "turbo"}, "isn't a belt"),
                        ({"belt": "iron-plate"}, "isn't a belt"), ({"research": "junk"}, "name=level")):
            with self.subTest(kw), self.assertRaisesRegex(ValueError, why):
                self.jobs.observe("127.0.0.1", 27015, "pw", suggest=1, **kw)
        self.assertEqual(made, [])

    def test_research_none_suggests_for_no_research(self):
        self.game(test_tools.FakeRcon.game(test_tools.Observe.machines(1, "electronic-circuit", 4, 0.75, 1), lambda m, t: "item_ingredient_shortage"))
        job = wait(self.jobs, self.jobs.observe("127.0.0.1", 27015, "pw", seconds=1, suggest=1, research="none"))
        self.assertIn("build", job["result"]["groups"][0]["suggestion"])

    def test_cancel_stops_an_observe(self):
        made = self.game(lambda t: "0" if t.endswith("rcon.print(game.tick)")  # never ticks
                         else '{"tick": 0, "machines": [], "statuses": {}}')
        job_id = self.jobs.observe("127.0.0.1", 27015, "pw", seconds=1)
        deadline = time.monotonic() + 5
        while not (made and made[0].sent):  # sent: past opened, so cancel has the connection to close
            self.assertLess(time.monotonic(), deadline, "never observed")
            time.sleep(0.01)
        self.jobs.cancel(job_id)
        self.assertEqual(wait(self.jobs, job_id, timeout=5)["state"], "cancelled")
        self.assertTrue(made[0].closed)
        deadline = time.monotonic() + 5
        while observe_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(observe_threads(), [])
        self.assertEqual(self.jobs.get(job_id)["state"], "cancelled")


class Builds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = Jobs()

    @classmethod
    def tearDownClass(cls):
        cls.jobs.close()

    def test_a_suggested_row_builds_through_the_service(self):
        from tests.test_tools import Observe, Suggest

        g = Suggest.suggested(Observe.machines(1, "copper-cable", 8, 1.25, 45, machine="assembling-machine-3"))
        b = g["suggestion"]["build"]
        job = wait(self.jobs, self.jobs.build(b["generator"], b["params"]))
        self.assertEqual(job["result"]["blueprint"], encode(core.gen(b["generator"], b["params"]).data))
        self.assertIsNone(job["result"]["steps"])

    def test_build_key_fills_defaults_and_casts(self):
        a = core.build_key("factory", {"item": "electronic-circuit", "rate": "5", "oil": ""})
        self.assertEqual(a, core.build_key("factory", {"item": "electronic-circuit", "rate": 5, "oil": 0}))
        self.assertTrue({("effort", 1), ("cells", 1), ("layout", "compact"), ("budget", None)} <= set(a[1:]))

    def test_a_build_key_refuses_what_build_cannot_take(self):
        for params in ({"item": "iron-gear-wheel", "speed": 2}, {"item": ["iron-gear-wheel"]}):
            with self.subTest(params), self.assertRaises(ValueError):
                core.build_key("production", params)

    def test_kept_steps_are_the_built_layouts(self):
        params = {"item": "iron-gear-wheel", "rate": 1, "layout": "bus"}
        self.assertEqual([(s.item, s.rows) for s in factory.kept_steps(**params)],
                         [(s.item, s.rows) for s in factory.plan(item="iron-gear-wheel", rate=1)["steps"]])

    def test_a_build_job_gives_the_blueprint_its_summary_and_steps(self):
        job = wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}))
        self.assertEqual(job["state"], "done", job)
        r = job["result"]
        self.assertEqual(r["blueprint"], encode(core.gen("production", {"item": "iron-gear-wheel", "rate": 1}).data))
        self.assertTrue(any(l.startswith("production power:") for l in r["summary"]))
        self.assertEqual(r["power"], production.power_lines(production.solve("iron-gear-wheel", 1)[0]))
        self.assertNotIn("_items", r)

    def test_asking_again_returns_the_remembered_build(self):
        first = wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}))
        again = self.jobs.get(self.jobs.build("production", {"item": "iron-gear-wheel", "rate": "1", "oil": ""}))
        self.assertEqual((again["state"], again["result"]["remembered"]), ("done", True))
        self.assertEqual(again["result"]["blueprint"], first["result"]["blueprint"])

    def test_a_generators_reason_fails_the_job(self):
        job = wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 0}))
        self.assertEqual(job["state"], "failed", job)
        self.assertIn("rate is at least", job["error"])

    def test_a_bad_name_or_type_fails_the_job_and_keeps_the_worker(self):
        wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 3}))
        worker = self.jobs._worker._proc
        for params, reason in (({"belt": "nope"}, "belt is one of"), ({"machines": "abc"}, "wrong name or type")):
            with self.subTest(params):
                job = wait(self.jobs, self.jobs.build("assembly_row", params))
                self.assertEqual(job["state"], "failed", job)
                self.assertIn(reason, job["error"])
        self.assertIs(self.jobs._worker._proc, worker)
        self.assertTrue(worker.is_alive())

    def test_cancel_stops_a_running_build(self):
        job_id = self.jobs.build("factory", {"item": "logistic-science-pack", "rate": 1})  # about 69 s
        wait(self.jobs, job_id, until=("running",))
        self.jobs.cancel(job_id)
        self.assertEqual(wait(self.jobs, job_id, timeout=10)["state"], "cancelled")
        # the next build starts a fresh worker and finishes
        self.assertEqual(wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 2}))["state"], "done")

    def test_a_worker_that_cannot_start_fails_its_job_only(self):
        jobs = Jobs()
        self.addCleanup(jobs.close)
        with mock.patch.object(multiprocessing.process.BaseProcess, "start", side_effect=OSError("out of processes")):
            job = wait(jobs, jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}), timeout=10)
        self.assertEqual(job["state"], "failed")
        self.assertIn("out of processes", job["error"])
        job = wait(jobs, jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}))
        self.assertEqual(job["state"], "done", job)

    def test_an_answer_left_unread_is_not_the_next_jobs(self):
        ends, answers = [], iter(("first", "second"))

        def start(w):  # a worker that has answered already
            w._conn, child = multiprocessing.Pipe()
            w._proc = mock.Mock()
            ends.append(child)
            child.send(("phase", "building"))
            child.send(("done", next(answers)))

        def stop(w):
            w._conn.close()
            w._proc = w._conn = None

        with mock.patch.multiple(BuildWorker, _start=start, _stop=stop):
            w = BuildWorker()
            with self.assertRaises(MemoryError):
                w.call({}, mock.Mock(side_effect=MemoryError))
            self.assertEqual(w.call({}, mock.Mock()), "second")
            stop(w)
        for child in ends:
            child.close()

    def test_settings_left_out_or_empty_are_the_generators_defaults(self):
        # An item each: the same one would be answered from the first build.
        for params in ({"item": "iron-gear-wheel"}, {"item": "copper-cable", "rate": "", "belt": ""}):
            with self.subTest(params):
                job = wait(self.jobs, self.jobs.build("production", params))
                self.assertEqual(job["state"], "done", job)
                self.assertEqual(job["result"]["blueprint"], encode(core.gen("production", {"item": params["item"]}).data))
                self.assertEqual(job["result"]["steps"][-1]["demand"], 5)

    @unittest.skipIf(os.name == "nt", "the stand-in game is a shell script")
    def test_cancel_while_the_game_starts_leaves_no_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe, temp = Path(tmp, "factorio/bin/x64/factorio"), Path(tmp, "temp")
            for d in (exe.parent, Path(tmp, "factorio/data"), temp):
                d.mkdir(parents=True)
            Path(tmp, "factorio/data/server-settings.example.json").write_text("{}")
            exe.write_text("#!/bin/sh\nexec sleep 60\n")  # a game that never gets ready
            exe.chmod(0o755)
            with mock.patch.dict(os.environ, {"FACTORIO": str(exe), "TMPDIR": str(temp)}):
                jobs = Jobs()  # a fresh worker spawned with that environment
                self.addCleanup(jobs.close)
                job_id = jobs.validate(entry="logistics/gated-requester.json")
                deadline = time.monotonic() + 30
                while not list(temp.glob("ghostwriter-validator-*/server.log")):
                    self.assertLess(time.monotonic(), deadline, "the game never started")
                    time.sleep(0.05)
            jobs.cancel(job_id)
            self.assertEqual(list(temp.glob("ghostwriter-validator-*")), [])

    def test_only_service_generators_build(self):
        for name in ("platform", "gated_requester", "../tools/bp"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "build takes one of"):
                self.jobs.build(name, {})

    def test_an_entry_outside_the_library_is_refused(self):
        for entry in ("../README.md", "/etc/passwd", "science/../../tools/bp.py", "nope.json", "", "."):
            with self.subTest(entry), self.assertRaises(ValueError):
                core.entry_path(entry)

    def test_unknown_jobs_are_key_errors(self):
        for call in (self.jobs.get, self.jobs.cancel, lambda j: self.jobs.validate(job=j)):
            with self.assertRaises(KeyError):
                call("nope")

    def test_a_build_without_a_game_has_no_check(self):
        with mock.patch.dict(os.environ, {"FACTORIO": "/nonexistent/factorio"}):
            jobs = Jobs()  # a fresh worker spawned with that environment
            self.addCleanup(jobs.close)
            job = wait(jobs, jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}, validate=True))
        self.assertEqual(job["state"], "done", job)
        self.assertIsNone(job["result"]["check"])

    @unittest.skipUnless(locate() or os.environ.get("GHOSTWRITER_REQUIRE_FACTORIO"), "needs a Factorio executable")
    def test_a_build_asked_to_validate_passes_in_game(self):
        job = wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}, validate=True), timeout=600)
        self.assertTrue(job["result"]["check"]["ok"], job)
        again = wait(self.jobs, self.jobs.validate(job=job["id"]), timeout=600)
        self.assertTrue(again["result"]["check"]["ok"], again)

    @unittest.skipUnless(locate() or os.environ.get("GHOSTWRITER_REQUIRE_FACTORIO"), "needs a Factorio executable")
    def test_validating_a_job_runs_the_chain_test(self):
        job = wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 3}))
        check = wait(self.jobs, self.jobs.validate(job=job["id"]), timeout=600)["result"]["check"]
        self.assertIn("chain", [r["label"] for r in check["items"]])

    @unittest.skipUnless(locate() or os.environ.get("GHOSTWRITER_REQUIRE_FACTORIO"), "needs a Factorio executable")
    def test_cancel_while_validating_stops_the_game(self):
        def games():
            return set(subprocess.run(["pgrep", "-x", "factorio"], capture_output=True, text=True).stdout.split())

        before = games()
        job_id = self.jobs.build("production", {"item": "logistic-science-pack", "rate": 1}, validate=True)
        deadline = time.monotonic() + 120
        while not games() - before:
            self.assertLess(time.monotonic(), deadline, "the game server never started")
            self.assertNotIn(self.jobs.get(job_id)["state"], ("done", "failed"))
            time.sleep(0.1)
        self.jobs.cancel(job_id)
        self.assertEqual(wait(self.jobs, job_id, timeout=10)["state"], "cancelled")
        deadline = time.monotonic() + 10
        while games() - before and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(games() - before, set())
