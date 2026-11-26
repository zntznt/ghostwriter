# Local Service Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `python -m tools.serve`, one long-running localhost process that offers estimates, build jobs, validation and observing over HTTP + JSON (for the UI) and MCP over streamable HTTP (for AI clients) on one port. The CLI stays as it is and uses the same core functions.

**Architecture:** A core layer (`tools/core.py`, plus `generators/production.py` and `tools/observe.py`) of plain functions with JSON-ready inputs and outputs. It is extracted from `tools/bp.py` or new. A `tools/serve/` package holds the adapters and the process state: one Starlette app, built by the MCP SDK's `MCPServer.streamable_http_app()`, with the HTTP routes added through `custom_route` and an ASGI guard wrapped around everything. Estimates run on one estimate thread in the service, where the newest request wins. Builds and validation run in one long-lived `spawn` worker process, which is killed on cancel. Observe jobs run on threads in the service, so that the per-target RCON gate lives in the service's memory.

**Tech Stack:** Python 3.13 (CI) and 3.14 (venv), Draftsman 4.0.1, scipy, `mcp==2.3.0` (brings starlette, uvicorn, anyio), unittest, the headless Factorio validator.

**Spec:** `docs/superpowers/specs/2026-11-26-local-service-design.md`

## Global Constraints

- One process, `python -m tools.serve [--port N]` (default port 8765). It binds `127.0.0.1` only, with no option to bind anywhere else.
- HTTP and MCP use the same port and the same `Service` object (caches, jobs). MCP is served at `/mcp` over streamable HTTP. No stdio server.
- The CLI keeps running on its own and never calls the service. Its output stays byte-for-byte the same, except in three places: `rate` below `production.MIN_RATE` raises `ValueError` (it used to be a `ZeroDivisionError`); `observe` prints plain words instead of "unexpected reply"; a `ValueError` from a book's rows during `bp gen` now prints `error: ...` instead of a traceback.
- ghostwriter never writes to the game. Lua is sent only as the fixed queries in `tools/observe.py` (`SNAPSHOT`, `STATUSES`, `TICK`, `RESEARCH`, plus the fixed probe and preamble from Task 11). No route or MCP tool takes Lua, console commands, free-form RCON text, or an RCON host, port or password.
- The RCON password comes from `$GHOSTWRITER_RCON_PASSWORD` (which wins) or the service config. It is never logged and never returned. The config file is mode 0600.
- These requests must carry the UI token (header `X-Ghostwriter-Token`): build, cancel, validate, observe, clearing the achievements gate, and changing the RCON target or password.
- Every request, `/mcp` included, passes the Host check (`127.0.0.1:<port>` or `localhost:<port>`) and the Origin check (no Origin, or `http://127.0.0.1:<port>`, or `http://localhost:<port>`).
- Adapters never run a core call on the event loop. They go through `anyio.to_thread.run_sync`, the estimate thread, or the worker process.
- Planning, sizing and rate math stay in core modules. Adapters only translate.
- `tests/fixtures/default_builds.json` stays unchanged (`tests/test_research.py::DefaultBuilds`). If it changes, stop and report it.
- `requirements.txt` gains exactly `mcp==2.3.0`, with a comment. Nothing else.
- Tests use unittest in `tests/`, in the existing style. Run one with `.venv/bin/python -m unittest tests.MODULE.Class.test -v` and the whole suite with `.venv/bin/python -m unittest discover tests`. Tests that need a game use `@unittest.skipUnless(locate() or os.environ.get("GHOSTWRITER_REQUIRE_FACTORIO"), ...)`.
- Conventional commits. No AI attribution and no Co-Authored-By lines.

## Review Focus

1. **UI and MCP observe one target at the same moment** on a save whose achievements are still on. Only one Lua query may reach the game before the block takes hold. The gate holds a per-target lock across send and reply check. Pinned in Task 11 (`test_two_observes_at_once_send_one_query`).
2. **The memo serves stale ratings after `inserter_rates.json` or draftsman data change**, or after a test patches data. The key carries `production.data_key()`, and `production.clear_memo()` resets everything. Pinned in Task 6 (`test_the_key_follows_the_data_files`).
3. **Build params arrive from JSON or MCP as strings** (`"rate": "5"`, `"oil": ""`). They must build exactly what the CLI builds from `rate=5 oil=` and hit the same remembered build. Pinned in Task 7 (`test_build_key_fills_defaults_and_casts`).
4. **`validate` with a library entry like `../README.md` or an absolute path** must be refused before anything reads it. Pinned in Task 7 (`test_an_entry_outside_the_library_is_refused`).
5. **A browser page sends `Origin: null`** (sandboxed iframe, `file://`), or uses the right host with a different port. It must be refused like any foreign origin. Pinned in Task 5 (`test_foreign_origins_are_refused`).

---

### Task 1: Verify the achievements "repeat" semantics on a plain save (automated)

The validator scenario skips the warning (validator/README.md:202), so this task probes a plain save. The gate in Task 11 is built from what this task records.

**Files:**
- Modify: `validator/server.py` (`Server.__init__`, `Server.__enter__`, new `plain_save`)
- Modify: `validator/rcon.py` (`Rcon.__init__` keeps `self.host`, `self.port`)
- Create: `validator/achievements.py`
- Create: `tests/fixtures/rcon_achievements.json`
- Modify: `docs/superpowers/specs/2026-11-26-local-service-design.md` (the first TO VERIFY bullet under "Achievements")
- Test: `tests/test_validator.py` new class `AchievementsRepeat`

**Interfaces:**
- Produces: `Server(factorio: str | None = None, startup_timeout: float = 180, save: Path | None = None)`. With `save`, the server copies the save into its temp dir and starts it with `--start-server <copy>` instead of the scenario. It sets `self.version` from the non-Lua `/version` reply and sends no `/sc` at startup.
- Produces: `plain_save(dest: Path, factorio: str | None = None) -> Path`. It runs `<exe> --config <temp config.ini> --create <dest>` and returns `dest`.
- Produces: `validator.achievements.probe(factorio: str | None = None) -> dict`, in the fixture's shape. `python -m validator.achievements --write tests/fixtures/rcon_achievements.json` writes it.
- Produces: the fixture shape that Tasks 10 and 11 read:
  ```json
  {"factorio": "<server.version>", "warning": "<exact reply to the first /sc>",
   "repeat": {"same_command": true, "different_command": false,
              "same_command_new_connection": false, "non_lua_between_resets": false},
   "non_lua": "/version"}
  ```
- Produces: `Rcon.host: str`, `Rcon.port: int`.

- [ ] **Step 1: Write the probe**

`probe()` makes one plain save with `plain_save` and runs each scenario on a fresh copy, one `Server(save=...)` each. A command "counted as the repeat" when its reply is its own output (`rcon.print('ghostwriter-a')` answers `ghostwriter-a`) and not the warning:
  1. `warning`: the exact reply to the first `/sc rcon.print('ghostwriter-a')`.
  2. `same_command`: the same text again on the same connection (the baseline; expected `true`).
  3. `different_command`: first `...('ghostwriter-a')`, then `/sc rcon.print('ghostwriter-b')` on the same connection.
  4. `same_command_new_connection`: first command on one `Rcon`, `close()`, then the same text on a new `Rcon`.
  5. `non_lua_between_resets`: first command, then `/version`, then the same text. `true` if it gets the warning again (the non-Lua command reset the pending repeat).

- [ ] **Step 2: Write the test**

```python
@unittest.skipUnless(locate() or os.environ.get("GHOSTWRITER_REQUIRE_FACTORIO"),
                     "no Factorio executable (run `python -m validator.fetch`)")
class AchievementsRepeat(unittest.TestCase):
    def test_the_game_still_answers_as_recorded(self):
        # The RCON gate (tools/observe.py) is built on this; a new game version must re-record it.
        recorded = json.loads((FIXTURES / "rcon_achievements.json").read_text())
        from validator.achievements import probe
        self.assertEqual(probe(), recorded)
```
(`FIXTURES` is `tests.test_tools.FIXTURES`. Import it next to `GAME_21`.)

- [ ] **Step 3: Run the probe and record it**

Run: `.venv/bin/python -m validator.achievements --write tests/fixtures/rcon_achievements.json && cat tests/fixtures/rcon_achievements.json`
Expected: a non-empty `warning` and `"same_command": true`.
- **No warning** (the first `/sc` simply runs on a headless plain save): do not write the fixture. Record that in the spec and go to Task 2 Step 4, where the owner records the reply from a client-hosted save. Task 11 then treats the semantics as unverified (outcome A without a reset: STOP).
- **`same_command` is false:** stop and report it. That contradicts the game's documented prompt.

- [ ] **Step 4: Run the test**

Run: `.venv/bin/python -m unittest tests.test_validator.AchievementsRepeat -v`
Expected: PASS (about 5 server starts).

- [ ] **Step 5: Write the findings into the spec**

Replace the first TO VERIFY bullet with "**Verified (Factorio <version>, plain headless save):**", the four booleans in words, the exact warning text, and the line "Recorded in tests/fixtures/rcon_achievements.json; re-checked by tests.test_validator.AchievementsRepeat."

- [ ] **Step 6: Commit**

```bash
git add validator/server.py validator/rcon.py validator/achievements.py tests/fixtures/rcon_achievements.json tests/test_validator.py docs/superpowers/specs/2026-11-26-local-service-design.md
git commit -m "test(validator): record how a plain save answers Lua before achievements are off"
```

---

### Task 2: RCON from a normal game client (manual, owner)

A headless binary can't answer this. The copy in Tasks 10 and 12 depends on the result.

**Files:**
- Modify: `docs/superpowers/specs/2026-11-26-local-service-design.md` (the TO VERIFY bullet under "RCON needs a hosted game")
- Modify (only if Task 1 found no warning): `tests/fixtures/rcon_achievements.json`

- [ ] **Step 1: Launch the client with RCON options**

Use Steam (Factorio > Properties > Launch options) or the command line. Set: `--rcon-port 27015 --rcon-password ghostwriter-test`. Start Factorio 2.1.23 normally (not `--start-server`).

- [ ] **Step 2: Host a game from the client**

Multiplayer > Host new game (or Host saved game), using a throwaway save. Let it run unpaused.

- [ ] **Step 3: Observe it from a terminal**

Run: `GHOSTWRITER_RCON_PASSWORD=ghostwriter-test .venv/bin/python -m tools.observe --port 27015 --seconds 5`
Possible results:
- `connection refused`: RCON doesn't listen when the client hosts.
- `RCON authentication failed`.
- A reply: RCON works, and on a save with achievements the reply is "unexpected reply: <warning>".

**Run it only once on a save you care about:** with the CLI as it is now, a second run could be the repeat that turns achievements off.

- [ ] **Step 4 (only if Task 1 recorded no warning): Record the reply**

Copy the exact text after "unexpected reply: " into a new `tests/fixtures/rcon_achievements.json` with `"factorio": "2.1.23 client"` and `repeat` set to `null`.

- [ ] **Step 5: Record the result in the spec**

Replace the RCON TO VERIFY bullet with "**Verified (owner, <date>, Factorio <version> client):** `--rcon-port` works / does not work when hosting from the normal client". Add the exact menu path used.

- [ ] **Step 6: Commit**

```bash
git add docs/superpowers/specs/2026-11-26-local-service-design.md tests/fixtures/rcon_achievements.json
git commit -m "docs(spec): record whether RCON works when hosting from the game client"
```

---

### Task 3: Core extraction from the CLI (gen, validate, library items)

**Files:**
- Create: `tools/core.py`
- Modify: `tools/bp.py` (`cmd_gen`, `cmd_validate`, `_validate`, `_report`, `_param`; move `_generator_tests` and `_measured_text` into core)
- Test: `tests/test_service.py` (new) class `Core`

**Interfaces:**
- Produces, in `tools/core.py`:
  - `cast(value)`: `_param`'s casting (int, then float, else str) applied to a str; other values pass through unchanged. `param(text: str) -> tuple[str, object]`. `bp._param = core.param`, so the name `tools.bp._param` stays, because `tests/test_tools.py::Suggest.made` imports it.
  - `has_errors(problems: list[str]) -> bool` (the test inside `_report`).
  - `@dataclass Generated(data: dict, problems: list[str], items: list[tuple], tested: dict)`. `items` holds `(label, data, circuit, flow)` as `_validate` takes them. `tested` maps a child index (`None` for the blueprint) to `(circuit, flow)`, as `file_tested` takes it.
  - `gen(name: str, params: dict, chain: bool = False) -> Generated`. It is `cmd_gen`'s build, check, per-row tests and optional `chain_tests`, without printing or `sys.exit`. With error problems it returns `items=[]` and `tested={}`. A `ValueError` from the generator propagates.
  - `validate(items: list[tuple], factorio: str | None = None) -> Iterator[dict]`. It first yields `{"version": str}`, then one item report per item: `{"label": str, "ok": bool, "tests": [{"kind": "circuit"|"flow", "cases": [str]}], "lines": list[str]}`. `cases` holds `_measured_text` strings. A kind appears only where the CLI printed its "N cases pass" line.
  - `library_items(srcs: list[str]) -> list[tuple]`. It is `cmd_validate`'s loop and raises `ValueError` where that loop called `sys.exit`.
- Consumes: `validator.validate.validate` (imported as `validate_blueprint`), `validator.server.Server`.

- [ ] **Step 1: Write the failing tests**

```python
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
        ...  # mock.patch.object(core, "Server", fake context manager with .version = "2.1.23")
             # mock.patch.object(core, "validate_blueprint", lambda s, d: Report("2.1.23"))
        self.assertEqual(list(core.validate([("a", {}, None, None)])),
                         [{"version": "2.1.23"}, {"label": "a", "ok": True, "tests": [], "lines": []}])
        # and under the same stubs bp._validate prints exactly:
        self.assertEqual(err.getvalue(), "validating in Factorio 2.1.23\na: pass\n")

    def test_cast_matches_the_cli(self):
        self.assertEqual([core.cast(v) for v in ("5", "0.5", "", "x", 3)], [5, 0.5, "", "x", 3])
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_service.Core -v`
Expected: FAIL (`ModuleNotFoundError: tools.core`).

- [ ] **Step 3: Implement `tools/core.py` and switch `tools/bp.py` onto it**

`cmd_gen` keeps its argument checks and its `--save` and output code, and calls `core.gen(args.name, params, chain=args.validate)` inside `try/except ValueError` → `sys.exit(f"error: {e}")`. `_validate(items, factorio) -> bool` stays in `bp` (`GenSave` mocks it). It formats each yielded report into the current lines, including `f"{label + ': ' if label else ''}{kind}: {len(cases)} cases pass ({'; '.join(cases)})"`. `cmd_validate` calls `core.library_items(args.src)`.

- [ ] **Step 4: Run them and the CLI's own tests**

Run: `.venv/bin/python -m unittest tests.test_service.Core tests.test_tools.GenSave tests.test_tools.LibraryTests tests.test_research -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/core.py tools/bp.py tests/test_service.py
git commit -m "refactor(bp): move gen and validate into tools/core for the service to share"
```

---

### Task 4: Estimates, plannable items, the rate floor and breakpoints

**Files:**
- Modify: `generators/production.py` (`Step.full`, `MIN_RATE`, `solve` check, `_size` and `_cell_step` set `full`, new `machines`, new `breakpoints`)
- Modify: `tools/core.py` (`estimate`, `items`, `step_json`, `SETTINGS`)
- Test: `tests/test_service.py` class `Estimate`

**Interfaces:**
- Produces: `Step.full: float | None = None`, the rate of one full row (`_rated(kind, {**base, "sides": 2})`, which `_size` already computes as `full`). `None` for `fluid_block` and oil steps.
- Produces: `production.MIN_RATE = 0.01`. `solve` raises `ValueError(f"rate is at least {MIN_RATE:g}/s, not {rate!r}")` when `float(rate) < MIN_RATE`. (Below about 1e-9 times a row's rate, `_size`'s `ceil(... - 1e-9)` gives 0 rows, which is today's `ZeroDivisionError`.)
- Produces: `production.machines(s: Step) -> int`. For `fluid_block` it is `rows * machines`; otherwise `rows * sides * (machines | furnaces | consumers)`. `# shortcut: a cell counts its consumers only; count producers when the UI shows cell steps.`
- Produces: `production.breakpoints(steps: list[Step], rate: float) -> list[dict]`. Each entry is `{"item", "machines_at": float | None, "rows_at": float | None}`, computed as follows:
  ```
  need = s.demand * SLACK            # None for both when s.demand == 0
  machines_at = rate * s.rows * s.rate / need     # past it, this step needs more machines or rows
  rows_at     = rate * s.rows * s.full / need if s.full else None
  ```
- Produces: `core.SETTINGS = ("item", "rate", "machine", "belt", "smelt", "furnace", "raw", "oil", "research", "modules", "beacons", "casting")`. Any other key raises `ValueError(f"unknown setting {k}")`.
- Produces: `core.estimate(params: dict) -> dict` (values cast with `cast`). It returns `{"steps": [step_json], "inputs": {item: per s}, "power": power_lines(steps), "watts": float, "range": {"min": MIN_RATE, "max": None}, "breakpoints": [...], "next": {"rate", "item"} | None}`, where `next` is the entry with the smallest `machines_at`. This is plain `solve`, with no cells.
- Produces: `core.step_json(s: Step) -> dict` with keys `item, demand, generator, params, rows, rate, full, machines, watts, note, tradeoff`.
- Produces: `core.items() -> list[str]` (`functools.cache`, sorted). It lists the names in draftsman `items.raw` and `fluids.raw` for which `production._how(name, production.MACHINES, 1, "steel-furnace", set(), oil=1)` is not `None` (a `ValueError` excludes the name).

- [ ] **Step 1: Write the failing tests**

```python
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
        e = core.estimate({"item": "electronic-circuit", "rate": rate})
        for b, s in zip(e["breakpoints"], e["steps"]):
            with self.subTest(b["item"]):
                self.assertGreater(b["machines_at"], rate)
                before = {x.item: x for x in production.solve("electronic-circuit", b["machines_at"] * 0.999)[0]}
                after = {x.item: x for x in production.solve("electronic-circuit", b["machines_at"] * 1.001)[0]}
                self.assertEqual((before[s["item"]].rows, before[s["item"]].params), (s["rows"], s["params"]))
                self.assertNotEqual((after[s["item"]].rows, after[s["item"]].params), (s["rows"], s["params"]))
        self.assertEqual(e["next"]["rate"], min(b["machines_at"] for b in e["breakpoints"]))

    def test_full_rows_rate_at_least_the_built_ones(self):
        steps, _ = production.solve("plastic-bar", 5, oil=1)
        for s in steps:
            self.assertTrue(s.full is None if s.generator == "fluid_block" else s.full >= s.rate, s)

    def test_items_lists_what_can_be_planned(self):
        names = core.items()
        for name in ("electronic-circuit", "iron-plate", "petroleum-gas", "utility-science-pack"):
            self.assertIn(name, names)
        for name in ("iron-ore", "wood", "crude-oil"):
            self.assertNotIn(name, names)
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_service.Estimate -v`
Expected: FAIL (`AttributeError: ... estimate`).

- [ ] **Step 3: Implement it in `generators/production.py` and `tools/core.py`**

- [ ] **Step 4: Run them plus the planner's tests**

Run: `.venv/bin/python -m unittest tests.test_service.Estimate tests.test_tools.Production tests.test_research -v`
Expected: PASS, with `DefaultBuilds` unchanged.

- [ ] **Step 5: Commit**

```bash
git add generators/production.py tools/core.py tests/test_service.py
git commit -m "feat(core): estimates with breakpoints, plannable items, a rate floor"
```

---

### Task 5: The HTTP adapter with Host, Origin and token checks (estimates end to end)

After this task, `python -m tools.serve` answers estimates in a browser or with curl.

**Files:**
- Modify: `requirements.txt` (add `mcp==2.3.0` with the comment `# The local service (tools/serve): MCP over streamable HTTP; brings starlette, uvicorn, anyio.`)
- Create: `tools/serve/__init__.py` (empty), `tools/serve/__main__.py`, `tools/serve/app.py`, `tools/serve/estimates.py`
- Modify: `README.md` (one line in the commands block: `.venv/bin/python -m tools.serve   # the local service for the UI and AI clients: http://127.0.0.1:8765/`)
- Test: `tests/test_service.py` classes `Estimator`, `Http`

**Interfaces:**
- Produces: `tools/serve/estimates.py`:
  - `class Superseded(Exception)`.
  - `class Estimator(fn=core.estimate)` runs one daemon thread over a `queue.PriorityQueue` ordered by (priority, sequence number). `submit(params: dict, client: str | None = None, low: bool = False) -> concurrent.futures.Future`. A newer submit with the same non-`None` `client` makes that client's still-queued future raise `Superseded`. A running call is never interrupted. `low=True` goes after every normal request (used in Task 14). `close() -> None`.
- Produces: `tools/serve/app.py`:
  - `class Service` with attributes `token: str` (`secrets.token_urlsafe(32)`) and `estimator: Estimator`. Later tasks add `jobs` and `config`.
  - `make_app(service: Service, port: int)`, which returns the ASGI app: `Guard(mcp.streamable_http_app(stateless_http=True, json_response=True), port)`. In this task the MCPServer has no tools yet; HTTP routes go in through `mcp.custom_route`.
  - `class Guard(app, port)`, a pure ASGI wrapper. For `http` scopes it answers 403 `{"error": ...}` when Host is not `127.0.0.1:<port>` or `localhost:<port>`, or when an Origin header is present and is not `http://127.0.0.1:<port>` or `http://localhost:<port>`. Other scopes (lifespan) pass through.
  - `require_token(request, service) -> None`: it compares `X-Ghostwriter-Token` with `hmac.compare_digest` and raises a 403 response. Used from Task 7 on.
  - Routes: `GET /` returns a stub HTML page with `<meta name="ghostwriter-token" content="...">` (project 2 replaces the page). `GET /api/items`. `POST /api/estimate` with body `{"params": {...}, "client": str?}` returns 200 with the estimate, 400 `{"error": str}` on `ValueError`, or 409 `{"error": "superseded"}`.
- Produces: `python -m tools.serve [--port 8765]`, which runs `uvicorn.run(make_app(Service(), port), host="127.0.0.1", port=port)`. It prints `ghostwriter service on http://127.0.0.1:PORT/ (MCP at /mcp)` and never prints the token.
- Test helper (module level in `tests/test_service.py`): `serve(service) -> tuple[port, stop]`. It starts `uvicorn.Server(uvicorn.Config(make_app(service, port), host="127.0.0.1", port=port, log_level="warning"))` on a thread (port from `validator.server._free_port(socket.SOCK_STREAM)`) and waits for `.started`. `request(port, method, path, body=None, headers=None) -> tuple[int, dict | str]` uses `http.client`, so that a test can set `Host`.

- [ ] **Step 1: Install and pin the SDK**

Run: `.venv/bin/pip install mcp==2.3.0 && .venv/bin/python -c "from mcp.server.mcpserver import MCPServer"`
Expected: no error.

- [ ] **Step 2: Write the failing tests**

```python
class Estimator(unittest.TestCase):
    def test_a_newer_request_supersedes_the_clients_queued_one(self):
        gate, ran = threading.Event(), []
        e = estimates.Estimator(lambda p: gate.wait() or ran.append(p["n"]) or p["n"])
        first, second, third = (e.submit({"n": n}, client="slider") for n in (1, 2, 3))
        gate.set()
        self.assertEqual((first.result(5), third.result(5)), (1, 3))
        with self.assertRaises(estimates.Superseded):
            second.result(5)
        self.assertEqual(ran, [1, 3])

    def test_requests_without_a_client_all_run(self):
        e = estimates.Estimator(lambda p: p["n"])
        self.assertEqual([f.result(5) for f in [e.submit({"n": n}) for n in range(3)]], [0, 1, 2])

class Http(unittest.TestCase):  # setUpClass: cls.service = Service(); cls.port, cls.stop = serve(cls.service)
    def test_an_estimate_over_http_is_the_cores(self):
        status, body = request(self.port, "POST", "/api/estimate", {"params": {"item": "electronic-circuit", "rate": 5}})
        self.assertEqual((status, body["power"]), (200, core.estimate({"item": "electronic-circuit", "rate": 5})["power"]))

    def test_a_bad_rate_is_a_400_with_the_reason(self):
        status, body = request(self.port, "POST", "/api/estimate", {"params": {"item": "electronic-circuit", "rate": 0}})
        self.assertEqual(status, 400)
        self.assertIn("rate is at least", body["error"])

    def test_only_the_services_own_host_is_served(self):
        self.assertEqual(request(self.port, "GET", "/api/items", headers={"Host": f"localhost:{self.port}"})[0], 200)
        for host in ("evil.example", f"evil.example:{self.port}", f"127.0.0.1:{self.port + 1}"):
            with self.subTest(host):
                self.assertEqual(request(self.port, "GET", "/api/items", headers={"Host": host})[0], 403)

    def test_foreign_origins_are_refused(self):
        self.assertEqual(request(self.port, "GET", "/api/items", headers={"Origin": f"http://127.0.0.1:{self.port}"})[0], 200)
        for origin in ("http://evil.example", "null", f"http://127.0.0.1:{self.port + 1}", f"https://localhost:{self.port}"):
            with self.subTest(origin):
                self.assertEqual(request(self.port, "GET", "/api/items", headers={"Origin": origin})[0], 403)
                self.assertEqual(request(self.port, "POST", "/mcp", {}, headers={"Origin": origin})[0], 403)

    def test_the_page_carries_the_token(self):
        self.assertIn(self.service.token, request(self.port, "GET", "/")[1])
```

- [ ] **Step 3: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_service.Estimator tests.test_service.Http -v`
Expected: FAIL (`ModuleNotFoundError: tools.serve`).

- [ ] **Step 4: Implement `tools/serve/`**

Route handlers `await asyncio.wrap_future(service.estimator.submit(...))` for estimates and `await anyio.to_thread.run_sync(core.items)` for items. If `uvicorn.Server.run` fails off the main thread because of signal handlers, override `install_signal_handlers` (or `capture_signals`) in the test helper. Never do it in the service.

- [ ] **Step 5: Run them**

Run: `.venv/bin/python -m unittest tests.test_service.Estimator tests.test_service.Http -v`
Expected: PASS.

- [ ] **Step 6: Try it by hand**

Run: `.venv/bin/python -m tools.serve &` then `curl -s -X POST localhost:8765/api/estimate -d '{"params":{"item":"logistic-science-pack","rate":1}}'`
Expected: JSON with `steps` and `power`.

- [ ] **Step 7: Commit**

```bash
git add requirements.txt README.md tools/serve tests/test_service.py
git commit -m "feat(serve): localhost service answering estimates over HTTP"
```

---

### Task 6: Rating memo (plan, `_rated`, row area), shared by production and observe

**Files:**
- Modify: `generators/production.py` (new `plan_of`, `row_area`, `data_key`, `clear_memo`, `_MEMO`; `_rated`, `watts`, `_row_area` and `_size`'s two `fluid_block.plan` calls go through `plan_of`)
- Modify: `tools/observe.py` (delete `_key`, `_plan`, `_rated`, `_area` at lines 400-417 and the `functools` import; `_sized` uses `production.plan_of`, `production._rated`, `production.row_area`)
- Test: `tests/test_service.py` class `Memo`

**Interfaces:**
- Produces: `production.plan_of(kind: str, params: dict) -> Plan`. It is memoized by `("plan", kind, tuple(sorted(params.items())), data_key())`. On a miss that raises `ValueError`, it stores the exception and re-raises it on every hit. Callers must not mutate the returned Plan.
- Produces: `production.row_area(kind: str, params: dict) -> int`: bounding-box tiles of one row (observe's `_area`), memoized the same way, failures included. `_row_area(s)` becomes `s.rows * row_area(s.generator, s.params)`.
- Produces: `production.data_key() -> str` (`functools.cache`). It is the sha256 of the bytes of `rates.INSERTER_RATES`, `importlib.metadata.version("factorio-draftsman")`, and the bytes of every `draftsman/data/*.pkl` in sorted order.
- Produces: `production.clear_memo() -> None`. It clears `_MEMO`, `data_key`'s cache and `rates._inserter_file`'s cache.
- The memo is in memory only. No disk persistence in this project.

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_service.Memo -v`
Expected: FAIL (`AttributeError: ... clear_memo`).

- [ ] **Step 3: Implement it in `generators/production.py` and switch `tools/observe.py`**

- [ ] **Step 4: Run them plus everything that plans**

Run: `.venv/bin/python -m unittest tests.test_service tests.test_tools.Production tests.test_tools.Suggest tests.test_tools.Power tests.test_research -v`
Expected: PASS, with `DefaultBuilds` unchanged.

- [ ] **Step 5: Measure the slider sweep**

Run a short throwaway script (not committed) that times `core.estimate({"item": "utility-science-pack", "rate": r, "smelt": 1, "oil": 1})` for r in 0.5, 0.75, 1, 1.25, 1.5, 2, 3 in one process.
Expected: the first call takes seconds and each later one takes under about 1 s, in line with the spec's 0.39-0.83 s. Write the numbers in the commit body.

- [ ] **Step 6: Commit**

```bash
git add generators/production.py tools/observe.py tests/test_service.py
git commit -m "perf(production): remember row plans, ratings and areas, failures too"
```

---

### Task 7: Build worker process, jobs, remembered builds and validation jobs

**Files:**
- Create: `tools/serve/worker.py`, `tools/serve/jobs.py`
- Modify: `tools/core.py` (`BUILDABLE`, `build_key`, `entry_path`, `built_steps`, `run_build`, `run_validate`)
- Modify: `generators/factory.py` (new `kept_steps`)
- Modify: `tools/serve/app.py` (`Service.jobs`; routes `POST /api/build`, `GET /api/jobs/{id}`, `POST /api/jobs/{id}/cancel`, `POST /api/validate`)
- Test: `tests/test_service.py` classes `Builds`, plus new tests in `Http`

**Interfaces:**
- Produces: `core.BUILDABLE = ("production", "factory")`. Task 8 adds the rows. Any other name raises `ValueError(f"build takes one of {BUILDABLE}")` before `importlib`.
- Produces: `core.build_key(name: str, params: dict) -> tuple`. It is `(name, *sorted({**defaults, **cast_params}.items()))`, where `defaults` comes from `inspect.signature(module.build)`, as `factory._compact` does at generators/factory.py:536-537. A cast `""` whose default is not `""` becomes the default, so `oil=""` and `oil=0` give the same key.
- Produces: `factory.kept_steps(layout="compact", budget=None, cells=1, effort=1, **params) -> list[production.Step]`. It returns the steps of the layout `build` kept: `_compact(...)[0]["steps"]`, otherwise `plan(**params)["steps"]`. It hits `_COMPACT` after a build in the same process.
- Produces: `core.built_steps(name: str, params: dict) -> list[Step] | None`. For `factory` it is `kept_steps`, for `production` the `solve` steps, otherwise `None`.
- Produces: `core.entry_path(entry: str) -> Path`. It resolves `LIBRARY / entry` and raises `ValueError` unless the result is inside `LIBRARY` and exists.
- Produces (run in the worker): `core.run_build(name: str, params: dict, validate: bool, phase: Callable[[str], None]) -> dict`. It calls `gen` with `sys.stderr` redirected into a `StringIO` (whose lines become `summary`) and returns:
  `{"generator", "params", "blueprint": str, "problems": list, "summary": list[str], "steps": [step_json] | None, "power": list[str] | None, "check": dict | None, "_items": list, "_tested": dict}`.
  `check` is `None` when `tools.factorio.locate()` returns nothing or a path that isn't a file; otherwise it is `{"version", "ok", "items": [...]}` from `core.validate`. Phases are `"building"`, `"tests"` and `"validating"`. Keys starting with `_` never leave the service.
- Produces: `core.run_validate(items: list | None = None, entry: str | None = None) -> dict` → `{"check": ...}`. Without a game it raises `ValueError("no Factorio executable: run python -m validator.fetch or set $FACTORIO")`.
- Produces: `class BuildWorker` (`tools/serve/worker.py`), one `multiprocessing.get_context("spawn")` process started lazily. `call(task: dict, phase: Callable[[str], None]) -> dict` blocks; `task` is `{"op": "build"|"validate", ...}`. It raises `Cancelled` after `kill()`, and `JobFailed(str)` for an error in the child (`ValueError` text, or `"worker crashed"`). The next `call` restarts the process.
- Produces: `class Jobs(worker=None)` (`tools/serve/jobs.py`). One dispatcher thread takes build and validate jobs FIFO, one at a time. Its methods:
  - `build(name: str, params: dict, validate: bool = False) -> str`. A remembered key creates a job that is `done` at once, with `result["remembered"] = True`. Failed and cancelled builds are not remembered.
  - `validate(job: str | None = None, entry: str | None = None) -> str`.
  - `get(id: str) -> dict`, returning `{"id", "kind", "state", "phase", "result", "error"}` without `_` keys. It raises `KeyError` for an unknown id.
  - `cancel(id: str) -> dict`.
  States are `queued`, `running`, `done`, `failed` and `cancelled` (Task 13 adds `achievements_at_risk`).
- Routes (all but GET need the token): `POST /api/build {"generator", "params", "validate"?}` → `{"job": id}`; `GET /api/jobs/{id}`; `POST /api/jobs/{id}/cancel`; `POST /api/validate {"job"? | "entry"?}` → `{"job": id}`. A `KeyError` gives 404 and a `ValueError` gives 400.

- [ ] **Step 1: Write the failing tests**

```python
def wait(jobs, job_id, until=("done", "failed", "cancelled"), timeout=180) -> dict: ...  # polls jobs.get

class Builds(unittest.TestCase):  # setUpClass: cls.jobs = Jobs()
    def test_build_key_fills_defaults_and_casts(self):
        a = core.build_key("factory", {"item": "electronic-circuit", "rate": "5", "oil": ""})
        self.assertEqual(a, core.build_key("factory", {"item": "electronic-circuit", "rate": 5, "oil": 0}))
        self.assertTrue({("effort", 1), ("cells", 1), ("layout", "compact"), ("budget", None)} <= set(a[1:]))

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

    def test_cancel_stops_a_running_build(self):
        job_id = self.jobs.build("factory", {"item": "logistic-science-pack", "rate": 1})  # about 69 s
        wait(self.jobs, job_id, until=("running",))
        self.jobs.cancel(job_id)
        self.assertEqual(wait(self.jobs, job_id, timeout=10)["state"], "cancelled")
        # the next build starts a fresh worker and finishes
        self.assertEqual(wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 2}))["state"], "done")

    def test_only_service_generators_build(self):
        for name in ("platform", "gated_requester", "../tools/bp"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "build takes one of"):
                self.jobs.build(name, {})

    def test_an_entry_outside_the_library_is_refused(self):
        for entry in ("../README.md", "/etc/passwd", "science/../../tools/bp.py", "nope.json"):
            with self.subTest(entry), self.assertRaises(ValueError):
                core.entry_path(entry)

    def test_a_build_without_a_game_has_no_check(self):
        with mock.patch.dict(os.environ, {"FACTORIO": "/nonexistent/factorio"}):
            jobs = Jobs()  # a fresh worker spawned with that environment
            job = wait(jobs, jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}, validate=True))
        self.assertEqual(job["state"], "done", job)
        self.assertIsNone(job["result"]["check"])

# in Http:
    def test_starting_and_cancelling_need_the_token(self):
        body = {"generator": "production", "params": {"item": "iron-gear-wheel", "rate": 1}}
        self.assertEqual(request(self.port, "POST", "/api/build", body)[0], 403)
        status, started = request(self.port, "POST", "/api/build", body, headers={"X-Ghostwriter-Token": self.service.token})
        self.assertEqual(status, 200)
        self.assertEqual(request(self.port, "POST", f"/api/jobs/{started['job']}/cancel")[0], 403)
        self.assertEqual(request(self.port, "GET", f"/api/jobs/{started['job']}")[0], 200)
        self.assertEqual(request(self.port, "GET", "/api/jobs/nope")[0], 404)
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_service.Builds -v`
Expected: FAIL (`ModuleNotFoundError: tools.serve.jobs`).

- [ ] **Step 3: Implement `factory.kept_steps`, the core functions, `BuildWorker`, `Jobs` and the routes**

- [ ] **Step 4: Run them**

Run: `.venv/bin/python -m unittest tests.test_service -v`
Expected: PASS.

- [ ] **Step 5: Validate a build in the game**

Run: `.venv/bin/python -m unittest tests.test_service.Builds -v` with this test added under the `Validator` skip decorator:
```python
    def test_a_build_asked_to_validate_passes_in_game(self):
        job = wait(self.jobs, self.jobs.build("production", {"item": "iron-gear-wheel", "rate": 1}, validate=True), timeout=600)
        self.assertTrue(job["result"]["check"]["ok"], job)
        again = wait(self.jobs, self.jobs.validate(job=job["id"]), timeout=600)
        self.assertTrue(again["result"]["check"]["ok"], again)
```
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add tools/core.py tools/serve generators/factory.py tests/test_service.py
git commit -m "feat(serve): build and validate jobs in a worker process, remembered by settings"
```

---

### Task 8: Single-row generator builds and structured suggestion params

**Files:**
- Modify: `tools/core.py` (`BUILDABLE` gains the rows)
- Modify: `tools/observe.py` (`_book` returns params; `_sized` adds `"build"`)
- Test: `tests/test_tools.py` class `Suggest` (two tests), `tests/test_service.py` class `Builds` (one test)

**Interfaces:**
- Produces: `core.BUILDABLE = ("production", "factory", "assembly_row", "fluid_row", "fluid_block", "smelting_column", "recycler_row", "crusher_row")`. Row kinds build through `production.GENERATORS[kind].build(**params)`, which is the module that `core.gen` imports for those names.
- Produces: `observe._book(kind, base, item, rate, r) -> dict | None`, the production params (`None` where it returned `""`). The command string is built from these params, unchanged.
- Produces: every `"kind": "build"` suggestion gains `"build": {"generator": str, "params": dict}`, which is exactly what its `command` builds. For one row, that is the row's kind and params. When `rows > 1` and a book exists, it is `"production"` with the book's params. When `rows > 1` without a book, it is the row's kind and params, and the existing `rows` says how many.

- [ ] **Step 1: Write the failing tests**

```python
# Suggest
    def test_a_suggestion_carries_what_its_command_builds(self):
        s = self.suggested(Observe.machines(1, "copper-cable", 8, 1.25, 45, machine="assembling-machine-3"))["suggestion"]
        self.assertEqual(s["build"], {"generator": "assembly_row", "params": s["params"]})
        self.assertEqual(s["command"], "python -m tools.bp gen assembly_row " + " ".join(f"{k}={v}" for k, v in s["params"].items()))

    def test_a_book_suggestion_carries_the_books_params(self):
        # the same group as test_more_than_a_row_carries_is_a_production_book
        s = ...["suggestion"]
        self.assertEqual(s["build"]["generator"], "production")
        self.assertEqual(s["command"], "python -m tools.bp gen production " + " ".join(f"{k}={v}" for k, v in s["build"]["params"].items()))

# Builds
    def test_a_suggested_row_builds_through_the_service(self):
        g = Suggest.suggested(Observe.machines(1, "copper-cable", 8, 1.25, 45, machine="assembling-machine-3"))
        b = g["suggestion"]["build"]
        job = wait(self.jobs, self.jobs.build(b["generator"], b["params"]))
        self.assertEqual(job["result"]["blueprint"], encode(core.gen(b["generator"], b["params"]).data))
        self.assertIsNone(job["result"]["steps"])
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_tools.Suggest tests.test_service.Builds -v`
Expected: FAIL (`KeyError: 'build'`).

- [ ] **Step 3: Implement it**

- [ ] **Step 4: Run them**

Run: `.venv/bin/python -m unittest tests.test_tools.Suggest tests.test_service.Builds -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/core.py tools/observe.py tests/test_tools.py tests/test_service.py
git commit -m "feat(serve): build the single rows that observe suggests, from their params"
```

---

### Task 9: MCP tools on the same port

**Files:**
- Modify: `tools/serve/app.py` (register tools on the `MCPServer`)
- Modify: `README.md` (one line: `claude mcp add --transport http ghostwriter http://127.0.0.1:8765/mcp   # AI clients use the running service`)
- Test: `tests/test_service.py` class `Mcp`

**Interfaces:**
- Consumes: `Service.estimator`, `Service.jobs`, `core.items`.
- Produces: MCP tools (`@mcp.tool()`, all async; core calls go through `anyio.to_thread.run_sync` or `asyncio.wrap_future`). Each returns the same dict the matching HTTP route returns:
  - `items() -> list[str]`
  - `estimate(params: dict) -> dict` (submitted with `client=None`, so it is never superseded)
  - `build(generator: str, params: dict, validate: bool = False) -> dict` (`{"job": id}`)
  - `job(id: str) -> dict`
  - `cancel(id: str) -> dict`
  - `validate(job: str | None = None, entry: str | None = None) -> dict`
  Errors become MCP tool errors carrying the `ValueError` text. Tool descriptions say that an estimate is "before layout", that a `factory` build can differ, and that builds are jobs to poll with `job`.
- Test helper: `mcp_call(port, method, params, id=1) -> dict`. It POSTs JSON-RPC to `/mcp` with `Content-Type: application/json` and `Accept: application/json, text/event-stream`, and sends `initialize` first with the SDK's latest protocol version constant.

- [ ] **Step 1: Write the failing test**

```python
class Mcp(unittest.TestCase):  # setUpClass like Http
    def test_the_tools_answer_like_the_http_routes(self):
        tools = {t["name"] for t in mcp_call(self.port, "tools/list", {})["result"]["tools"]}
        self.assertEqual(tools, {"items", "estimate", "build", "job", "cancel", "validate"})
        got = mcp_call(self.port, "tools/call", {"name": "estimate",
                       "arguments": {"params": {"item": "electronic-circuit", "rate": 5}}})["result"]
        self.assertEqual(got["structuredContent"]["power"], core.estimate({"item": "electronic-circuit", "rate": 5})["power"])
```

- [ ] **Step 2: Run and see it fail**

Run: `.venv/bin/python -m unittest tests.test_service.Mcp -v`
Expected: FAIL (empty tool list).

- [ ] **Step 3: Implement the tools**

- [ ] **Step 4: Run them, the `Http` origin tests included**

Run: `.venv/bin/python -m unittest tests.test_service.Mcp tests.test_service.Http -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/serve/app.py README.md tests/test_service.py
git commit -m "feat(serve): MCP tools over streamable HTTP on the service's port"
```

---

### Task 10: Fail-closed reply parsing and plain-word RCON errors (core, used by the CLI)

**Depends on:** Task 1 (the recorded warning) and Task 2 (the walkthrough copy).

**Files:**
- Modify: `tools/observe.py` (`_query`, `observe`, the `RESEARCH` read, new `NotRun`, `ObserveError`, `observe_target`, message constants; `main` uses `observe_target`)
- Test: `tests/test_tools.py` new classes `FakeRcon` (helper, not a TestCase) and `ObserveReplies`

**Interfaces:**
- Produces: `observe._query(rcon, lua: str, kind: type = dict)`. A reply that isn't JSON, or whose value isn't `kind` (for `int`, a `bool` doesn't count), raises `NotRun(reply)`. `observe()` reads the tick with `_query(rcon, TICK, int)` instead of `int(rcon.command(TICK))` (tools/observe.py:130). `RESEARCH` is read with `int` as well.
- Produces: `class NotRun(RuntimeError)` with attribute `reply: str`. `class ObserveError(RuntimeError)`, raised with plain words.
- Produces: `WARNING_PREFIX: str`, the first 40 characters of the fixture's `warning`, written in as a literal.
- Produces: the message constants (exact copy):
  - `ACHIEVEMENTS = "Observing needs achievements off for this save: ghostwriter reads the game with Lua commands, and the game turns achievements off for a save the first time one runs. ghostwriter never does that for you. To allow it, type a harmless Lua command twice in the game console, for example /c game.print('ok')."`
  - `UNEXPECTED = "The game at {target} answered with something ghostwriter doesn't expect, so it sent nothing more. If the game warned about achievements: {achievements} The reply began: {reply}"` (`reply[:200]`).
  - `NOT_LISTENING`: if Task 2 found that hosting from the client works, `"Nothing is listening for RCON at {target}. Start Factorio with the launch options --rcon-port {port} --rcon-password <your password>, then host a game (Multiplayer > Host new game or Host saved game) or run a dedicated server."`. If it doesn't work, `"Nothing is listening for RCON at {target}. RCON only works on a dedicated server: run factorio --start-server <your save> --rcon-port {port} --rcon-password <your password>, and join it from the game."`.
  - `WRONG_PASSWORD = "The game at {target} refused the RCON password. Use the same password as its --rcon-password launch option (set GHOSTWRITER_RCON_PASSWORD, or the service's password)."`
- Produces: `observe_target(host: str, port: int, password: str, seconds: float = 30, area=None, suggest: int = 0, target: str = "actual", belt: str = "turbo-transport-belt", research: str = "auto", opened: Callable[[Rcon], None] | None = None) -> dict`. It returns `{"state": "done", "groups": [...]}` or `{"state": "achievements_at_risk", "warning": bool, "message": str, "reply": str}`, where `warning` is `reply.startswith(WARNING_PREFIX)` and `message` is `ACHIEVEMENTS` or `UNEXPECTED`. `ConnectionRefusedError` and `RconError("RCON authentication failed")` become `ObserveError(NOT_LISTENING | WRONG_PASSWORD)`. `opened(rcon)` runs right after connecting (used for cancel in Task 13).
- `main` calls `observe_target`. On `achievements_at_risk` it prints `message + " Then run this again."` to stderr and returns 1. On `ObserveError` it prints the text and returns 1.
- Test helper `tests/test_tools.py::FakeRcon(host, port, password, reply: Callable[[str], str])`. It has `.sent: list[str]`, `.command(text)` and `.close()`, plus `FakeRcon.game(machines, statuses)`, a `reply` function that answers `SNAPSHOT` (`"machines = {}" in text`), `STATUSES` (`"statuses = {}" in text`), `TICK` (ending in `rcon.print(game.tick)`; 30 more each call) and `RESEARCH` (`"0"`), built from `Observe.machines` data.

- [ ] **Step 1: Write the failing tests**

```python
WARNING = json.loads((FIXTURES / "rcon_achievements.json").read_text())["warning"]

class ObserveReplies(unittest.TestCase):
    def test_the_warning_is_not_run(self):
        rcon = FakeRcon("h", 1, "p", lambda t: WARNING)
        with self.assertRaises(observe.NotRun) as e:
            observe.observe(rcon, 1)
        self.assertEqual((e.exception.reply, len(rcon.sent)), (WARNING, 1))

    def test_replies_of_the_wrong_shape_are_not_run(self):
        for query, kind, reply in ((observe.SNAPSHOT, dict, "[]"), (observe.SNAPSHOT, dict, "5"),
                                   (observe.TICK, int, "abc"), (observe.TICK, int, "true"), (observe.TICK, int, "")):
            with self.subTest(reply=reply), self.assertRaises(observe.NotRun):
                observe._query(FakeRcon("h", 1, "p", lambda t: reply), query, kind)

    def test_a_target_answering_the_warning_is_at_risk(self):
        with mock.patch.object(observe, "Rcon", lambda h, p, pw: FakeRcon(h, p, pw, lambda t: WARNING)):
            got = observe.observe_target("127.0.0.1", 27015, "pw", seconds=1)
        self.assertEqual((got["state"], got["warning"]), ("achievements_at_risk", True))
        self.assertIn("/c game.print('ok')", got["message"])

    def test_a_game_that_answers_is_observed(self):
        # one group of Observe.machines, statuses all "working", through FakeRcon.game
        ...
        self.assertEqual(got["state"], "done")
        self.assertEqual(got["groups"][0]["recipe"], "electronic-circuit")

    def test_nothing_listening_says_which_launch_options(self):
        with self.assertRaisesRegex(observe.ObserveError, "--rcon-port"):
            observe.observe_target("127.0.0.1", _free_port(socket.SOCK_STREAM), "pw", seconds=1)

    def test_a_wrong_password_says_so(self):
        def refuse(*a):
            raise RconError("RCON authentication failed")
        with mock.patch.object(observe, "Rcon", refuse), self.assertRaisesRegex(observe.ObserveError, "refused the RCON password"):
            observe.observe_target("127.0.0.1", 27015, "pw")

    def test_the_cli_tells_the_player_what_to_do(self):
        err = io.StringIO()
        with mock.patch.object(observe, "Rcon", lambda h, p, pw: FakeRcon(h, p, pw, lambda t: WARNING)), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(observe.main(["--password", "pw", "--seconds", "1"]), 1)
        self.assertIn("Then run this again.", err.getvalue())
        self.assertNotIn("unexpected reply", err.getvalue())
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_tools.ObserveReplies -v`
Expected: FAIL (`AttributeError: ... NotRun`).

- [ ] **Step 3: Implement it in `tools/observe.py`**

- [ ] **Step 4: Run them, the observer's tests, and the in-game observer tests**

Run: `.venv/bin/python -m unittest tests.test_tools.ObserveReplies tests.test_tools.Observe tests.test_tools.Suggest -v && .venv/bin/python -m unittest tests.test_validator -k observer -v`
Expected: PASS (the scenario's `/sc` replies are well-formed).

- [ ] **Step 5: Commit**

```bash
git add tools/observe.py tests/test_tools.py
git commit -m "fix(observe): treat any unexpected reply as not run and say what to do in plain words"
```

---

### Task 11: The RCON gate, one per target

**Depends on:** Task 1's fixture. Read `repeat` first. The procedure this task builds is chosen from it as follows:

| Outcome (fixture `repeat`) | What the gate does before the first Lua on each new connection | Constants |
|---|---|---|
| **C**: `different_command` false, `same_command_new_connection` false | Nothing. Every observe opens a new connection, and nothing is sent after a warning. | `PREAMBLE = None`, `NONCE_FIRST = False` |
| **B**: `different_command` false, `same_command_new_connection` true | The first Lua on a connection gets a random block comment after `/sc ` (`/sc --[[<8 hex>]] ...`), so it never has the same text as a warned command, whether that came from this process, a re-run CLI, or the service. | `PREAMBLE = None`, `NONCE_FIRST = True` |
| **A + reset**: `different_command` true, `non_lua_between_resets` true | Sends `fixture["non_lua"]` (`/version`, no Lua) on the connection before the first Lua, so that Lua is never the repeat. If achievements are still on, it gets the warning again and the gate blocks again. | `PREAMBLE = "/version"`, `NONCE_FIRST = False` |
| **A without reset**, or `repeat` is `null` (Task 2 Step 4) | **STOP.** Any Lua after a warning could turn achievements off, and the CLI can't know about an earlier warning. Do not build clearing. Report to the owner with the fixture. The gate still blocks, but `clear` is not offered. | none |

**Files:**
- Modify: `tools/observe.py` (`Gate`, `gate`, `GATES`, `PREAMBLE`, `NONCE_FIRST`; `_query` goes through the gate; `observe_target` checks the gate before connecting and blocks it on `NotRun`)
- Test: `tests/test_tools.py` class `Gate`

**Interfaces:**
- Consumes: `Rcon.host`, `Rcon.port` (Task 1), `NotRun`, `observe_target` (Task 10).
- Produces: `class Gate` with `lock: threading.Lock`, `blocked: str | None` (the reply that blocked it), `_started: weakref.WeakSet`, and `clear() -> None`, which sets `blocked = None`.
- Produces: `gate(host: str, port: int) -> Gate` (module-level `GATES: dict[tuple[str, int], Gate]`, created on first use).
- `_query` holds `gate(rcon.host, rcon.port).lock` across: refuse if `blocked` (raise `NotRun(blocked)` without sending) → preamble or nonce on the connection's first Lua → send → parse. On `NotRun` it sets `blocked = reply` before releasing the lock.
- `observe_target` returns `achievements_at_risk` straight from a blocked gate, before it opens any connection.

- [ ] **Step 1: Write the failing tests**

```python
class Gate(unittest.TestCase):
    def setUp(self):
        observe.GATES.clear()

    def test_after_a_warning_the_target_is_refused_without_connecting(self):
        made = []
        def rcon(h, p, pw):
            made.append(FakeRcon(h, p, pw, lambda t: WARNING))
            return made[-1]
        with mock.patch.object(observe, "Rcon", rcon):
            self.assertEqual(observe.observe_target("127.0.0.1", 27015, "pw", 1)["state"], "achievements_at_risk")
            self.assertEqual(observe.observe_target("127.0.0.1", 27015, "pw", 1)["state"], "achievements_at_risk")
        self.assertEqual(len(made), 1)

    def test_two_observes_at_once_send_one_query(self):
        go, sent = threading.Event(), []
        def reply(t):
            sent.append(t)
            go.wait(5)
            return WARNING
        with mock.patch.object(observe, "Rcon", lambda h, p, pw: FakeRcon(h, p, pw, reply)):
            threads = [threading.Thread(target=observe.observe_target, args=("127.0.0.1", 27015, "pw", 1)) for _ in range(2)]
            for t in threads: t.start()
            time.sleep(0.2); go.set()
            for t in threads: t.join(5)
        self.assertEqual(len([t for t in sent if t.startswith("/sc")]), 1)

    def test_another_target_is_not_blocked(self):
        observe.gate("127.0.0.1", 27015).blocked = WARNING
        self.assertIsNone(observe.gate("127.0.0.1", 27016).blocked)

    def test_clearing_sends_the_next_query_once_and_a_new_warning_blocks_again(self):
        observe.gate("127.0.0.1", 27015).blocked = WARNING
        observe.gate("127.0.0.1", 27015).clear()
        fakes = []
        with mock.patch.object(observe, "Rcon", lambda h, p, pw: fakes.append(FakeRcon(h, p, pw, lambda t: WARNING)) or fakes[-1]):
            self.assertEqual(observe.observe_target("127.0.0.1", 27015, "pw", 1)["state"], "achievements_at_risk")
        self.assertEqual(len([t for t in fakes[0].sent if t.startswith("/sc")]), 1)
        self.assertIsNotNone(observe.gate("127.0.0.1", 27015).blocked)

    def test_the_gate_follows_the_recorded_repeat_semantics(self):
        repeat = json.loads((FIXTURES / "rcon_achievements.json").read_text())["repeat"]
        expected = ((None, False) if not repeat["different_command"] and not repeat["same_command_new_connection"]
                    else (None, True) if not repeat["different_command"]
                    else ("/version", False))
        self.assertEqual((observe.PREAMBLE, observe.NONCE_FIRST), expected)
        # and on a fresh FakeRcon: the first message is PREAMBLE when set; with NONCE_FIRST two
        # connections' first Lua texts differ; later Lua on a connection is the plain query.
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_tools.Gate -v`
Expected: FAIL (`AttributeError: ... GATES`).

- [ ] **Step 3: Implement the gate for the outcome the fixture recorded**

- [ ] **Step 4: Run them and the observer's tests**

Run: `.venv/bin/python -m unittest tests.test_tools.Gate tests.test_tools.ObserveReplies tests.test_tools.Observe -v && .venv/bin/python -m unittest tests.test_validator -k observer -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/observe.py tests/test_tools.py
git commit -m "feat(observe): one RCON gate per target that blocks Lua after an achievements warning"
```

---

### Task 12: The configured RCON target and password

**Depends on:** Task 2 (the `launch` copy).

**Files:**
- Create: `tools/serve/config.py`
- Modify: `tools/serve/app.py` (`Service.config`; routes `GET /api/target`, `PUT /api/target`, `PUT /api/target/password`)
- Test: `tests/test_service.py` class `Config`, plus a test in `Http`

**Interfaces:**
- Produces: `config_path() -> Path`, which is `$GHOSTWRITER_CONFIG`, else `$XDG_CONFIG_HOME` (or `~/.config`) `/ghostwriter/service.json`.
- Produces: `load() -> dict` (default `{"host": "127.0.0.1", "port": 27015}`) and `save(cfg: dict) -> None`. `save` writes through `os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)` and then `os.chmod(path, 0o600)`. `# shortcut: on Windows the file relies on the user profile's default ACL; set one explicitly if the service runs on shared Windows machines.`
- Produces: `password(cfg: dict) -> str | None` (`$GHOSTWRITER_RCON_PASSWORD` first, then `cfg["password"]`).
- Produces: `set_target(host: str, port: int) -> dict` (it drops a stored password when host or port changes) and `set_password(pw: str) -> dict`.
- Produces: `public(cfg: dict) -> dict`, which is `{"host", "port", "password_set": bool, "launch": f"--rcon-port {port} --rcon-password <your password>"}` and never holds the password.
- Routes: `GET /api/target` → `public(...)`. `PUT /api/target {"host", "port"}` and `PUT /api/target/password {"password"}` need the token and return `public(...)`. A bad body gives 400 with a message that doesn't echo the body.

- [ ] **Step 1: Write the failing tests**

```python
class Config(unittest.TestCase):  # setUp: GHOSTWRITER_CONFIG -> temp file; GHOSTWRITER_RCON_PASSWORD removed
    def test_the_file_is_the_players_only(self):
        config.set_password("s3cret")
        if os.name != "nt":
            self.assertEqual(config.config_path().stat().st_mode & 0o777, 0o600)

    def test_changing_the_target_forgets_the_password(self):
        config.set_password("s3cret")
        config.set_target("127.0.0.1", 27016)
        self.assertIsNone(config.password(config.load()))

    def test_the_environment_wins(self):
        config.set_password("stored")
        with mock.patch.dict(os.environ, {"GHOSTWRITER_RCON_PASSWORD": "env"}):
            self.assertEqual(config.password(config.load()), "env")

    def test_public_never_holds_the_password(self):
        config.set_password("s3cret")
        self.assertNotIn("s3cret", json.dumps(config.public(config.load())))

# Http
    def test_the_password_goes_in_with_the_token_and_never_comes_out(self):
        self.assertEqual(request(self.port, "PUT", "/api/target/password", {"password": "s3cret"})[0], 403)
        status, body = request(self.port, "PUT", "/api/target/password", {"password": "s3cret"},
                               headers={"X-Ghostwriter-Token": self.service.token})
        self.assertEqual((status, body["password_set"]), (200, True))
        self.assertNotIn("s3cret", json.dumps(request(self.port, "GET", "/api/target")[1]))
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_service.Config -v`
Expected: FAIL (`ModuleNotFoundError: tools.serve.config`).

- [ ] **Step 3: Implement `tools/serve/config.py` and the routes**

- [ ] **Step 4: Run them**

Run: `.venv/bin/python -m unittest tests.test_service.Config tests.test_service.Http -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/serve/config.py tools/serve/app.py tests/test_service.py
git commit -m "feat(serve): one configured RCON target, its password kept to the player"
```

---

### Task 13: Observe as a job (HTTP and MCP), and clearing the gate (HTTP only)

**Depends on:** Tasks 10-12. If Task 11 stopped at "A without reset", leave out the clear route and its test, and say so in the commit.

**Files:**
- Modify: `tools/serve/jobs.py` (`Jobs.observe`)
- Modify: `tools/serve/app.py` (route `POST /api/observe`, route `POST /api/achievements/clear`, MCP tool `observe`)
- Test: `tests/test_service.py` class `Observing`, plus extensions to `Http` and `Mcp`

**Interfaces:**
- Consumes: `observe.observe_target`, `observe.gate`, `config.load/password`.
- Produces: `Jobs.observe(host: str, port: int, password: str, seconds: float = 30, area=None, suggest: int = 0, target: str = "actual", belt: str = "turbo-transport-belt", research: str = "auto") -> str`. Each job runs on its own daemon thread. Cancel closes the `Rcon` handed over by `opened`, and the job ends `cancelled`. `achievements_at_risk` becomes the job state, with `result = {"warning", "message", "reply"}`. `ObserveError` gives `failed` with its text.
- Routes (token): `POST /api/observe {"seconds"?, "area"?, "suggest"?, "target"?, "belt"?, "research"?}` uses the configured target and password and returns `{"job": id}`. It gives 400 `"no RCON password set: set GHOSTWRITER_RCON_PASSWORD or the service's password"` when there is none. A body key `host`, `port` or `password` gives 400. `POST /api/achievements/clear` → `observe.gate(host, port).clear()` for the configured target, which returns `{"cleared": true}`.
- MCP tool `observe(seconds: float = 30, suggest: int = 10, target: str = "actual", belt: str = "turbo-transport-belt", research: str = "auto") -> dict` takes no host, port or password. Its `job` results in state `achievements_at_risk` add `"note": "Ask the player to do this in the game console. This tool cannot do it or lift the block; the player does that in ghostwriter's UI or by re-running the CLI."`.

- [ ] **Step 1: Write the failing tests**

```python
class Observing(unittest.TestCase):  # setUp: observe.GATES.clear(); observe.Rcon patched to FakeRcon
    def test_an_observe_job_finds_the_groups(self):
        # FakeRcon.game with one starved electronic-circuit group; suggest=1
        job = wait(self.jobs, self.jobs.observe("127.0.0.1", 27015, "pw", seconds=1, suggest=1))
        self.assertEqual(job["state"], "done")
        self.assertIn("build", job["result"]["groups"][0]["suggestion"])

    def test_the_warning_is_a_job_state(self):
        job = wait(self.jobs, self.jobs.observe("127.0.0.1", 27015, "pw", seconds=1), until=("achievements_at_risk", "done", "failed"))
        self.assertEqual(job["state"], "achievements_at_risk")

    def test_cancel_stops_an_observe(self):
        # FakeRcon whose TICK never advances past the start: the job runs until cancelled
        ...
        self.assertEqual(wait(self.jobs, job_id, timeout=5)["state"], "cancelled")

# Http
    def test_observe_and_clear_need_the_token_and_take_no_target(self):
        self.assertEqual(request(self.port, "POST", "/api/observe", {})[0], 403)
        self.assertEqual(request(self.port, "POST", "/api/achievements/clear", {})[0], 403)
        self.assertEqual(request(self.port, "POST", "/api/observe", {"host": "evil.example"},
                                 headers={"X-Ghostwriter-Token": self.service.token})[0], 400)

# Mcp
    def test_mcp_observe_takes_no_target_and_cannot_clear(self):
        tools = {t["name"]: t for t in mcp_call(self.port, "tools/list", {})["result"]["tools"]}
        self.assertNotIn("clear", " ".join(tools))
        self.assertFalse({"host", "port", "password"} & set(tools["observe"]["inputSchema"]["properties"]))
```
Update `Mcp.test_the_tools_answer_like_the_http_routes` so the expected tool set includes `"observe"`.

- [ ] **Step 2: Run and see them fail**

Run: `.venv/bin/python -m unittest tests.test_service.Observing -v`
Expected: FAIL (`AttributeError: ... observe`).

- [ ] **Step 3: Implement it**

- [ ] **Step 4: Run the whole service suite**

Run: `.venv/bin/python -m unittest tests.test_service tests.test_tools.Gate -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/serve tests/test_service.py
git commit -m "feat(serve): observe the configured game as a job; the player clears the gate in the UI"
```

---

### Task 14: Background warm-up

**Files:**
- Modify: `tools/core.py` (`WARM`)
- Modify: `tools/serve/app.py` (`Service.__init__` submits the warm-up)
- Test: `tests/test_service.py` class `Estimator` (one test)

**Interfaces:**
- Produces: `core.WARM = [{"item": i, "rate": 1} for i in ("automation-science-pack", "logistic-science-pack", "military-science-pack", "chemical-science-pack", "production-science-pack", "utility-science-pack")]`.
- `Service(warm: bool = True)` submits each entry with `low=True` and `client=None` and ignores its errors. Tests construct `Service(warm=False)` where timing matters.

- [ ] **Step 1: Write the failing test**

```python
    def test_low_priority_work_waits_for_requests(self):
        gate, ran = threading.Event(), []
        e = estimates.Estimator(lambda p: gate.wait() or ran.append(p["n"]))
        e.submit({"n": "warm-1"}, low=True)          # starts at once, blocks on gate
        e.submit({"n": "warm-2"}, low=True)
        e.submit({"n": "asked"}).add_done_callback(lambda f: None)
        gate.set()
        time.sleep(0.5)
        self.assertEqual(ran, ["warm-1", "asked", "warm-2"])
```

- [ ] **Step 2: Run and see it fail, then implement**

Run: `.venv/bin/python -m unittest tests.test_service.Estimator -v`
Expected: FAIL first. After implementing, PASS.

- [ ] **Step 3: Check by hand that warm-up yields**

Run: `.venv/bin/python -m tools.serve &`. Right away, run `time curl -s -X POST localhost:8765/api/estimate -d '{"params":{"item":"electronic-circuit","rate":5}}' >/dev/null`.
Expected: the answer comes after at most one warm-up item (a few seconds), not after the whole warm-up.

- [ ] **Step 4: Run the full suite**

Run: `.venv/bin/python -m unittest discover tests`
Expected: PASS (validator tests skip without a game; with `.factorio-headless` they run).

- [ ] **Step 5: Commit**

```bash
git add tools/core.py tools/serve/app.py tests/test_service.py
git commit -m "feat(serve): warm the estimate cache for the science packs at startup"
```
