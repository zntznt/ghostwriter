import contextlib
import http.client
import io
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import uvicorn
from starlette.requests import Request

from generators import assembly_row, fluid_row, production, smelting_column
from tools import bp, core, rates
from tools.serve import estimates
from tools.serve.app import Service, make_app, require_token
from validator.server import _free_port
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
        cls.service = Service()
        cls.port, cls.stop = serve(cls.service)

    @classmethod
    def tearDownClass(cls):
        cls.stop()
        cls.service.estimator.close()

    def test_an_estimate_over_http_is_the_cores(self):
        status, body = request(self.port, "POST", "/api/estimate", {"params": {"item": "electronic-circuit", "rate": 5}})
        self.assertEqual((status, body["power"]), (200, core.estimate({"item": "electronic-circuit", "rate": 5})["power"]))

    def test_a_bad_rate_is_a_400_with_the_reason(self):
        status, body = request(self.port, "POST", "/api/estimate", {"params": {"item": "electronic-circuit", "rate": 0}})
        self.assertEqual(status, 400)
        self.assertIn("rate is at least", body["error"])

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
