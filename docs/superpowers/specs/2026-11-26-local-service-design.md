# Local service: one process for the UI, an AI and the terminal

Status: design approved by the owner (2026-11-26), approach A. Project 1 of 3; the UI (2) and recipe choice (3) get their own designs.

## Why

ghostwriter should give a player value while they play. The player keeps it running in the
background. A UI lets them create, configure and see blueprints. An AI can use the same
abilities to observe their game and suggest improvements when they ask. Today all of this
exists only as CLI commands (`tools/bp.py`, `tools/observe.py`) that start fresh each time.
This project adds the long-running process that the UI and the AI talk to.

## Goals

- One local process, `python -m tools.serve` (the name is the builder's call), that holds the
  existing code in memory and offers it three ways:
  - **HTTP + JSON** on localhost, for the UI (project 2).
  - **MCP tools**, for AI clients (Claude Desktop, Claude Code and others), served over
    HTTP (the MCP streamable HTTP transport) from the same process and port. The AI then
    uses the same running service, caches and jobs as the UI; a stdio server would be a
    separate copy started by the AI client.
  - **The existing CLI**, unchanged in behaviour. It keeps running on its own and does
    not call the service. Where it shares code with the service, it moves onto the shared
    core functions. *(My call: no client mode, no fallback.)*
- **Scope of planning (my call):** `estimate` and `build` cover item-and-rate requests
  through `production` and `factory` (both via `production.solve`), and `items` lists what
  those can plan. `items` is new code: no existing function lists plannable items today.
  **`build` also takes the single-row generators that `observe --suggest` returns**
  (`assembly_row`, `fluid_row`, `fluid_block`, `smelting_column`, `recycler_row`,
  `crusher_row`; tools/observe.py:297-327), through `GENERATORS[kind].build(**params)`, so
  observe, suggest, build works end to end. *(Owner's decision.)* `gated_requester` and
  `platform` stay on the CLI.
- **Rate range (owner's decision):** no maximum, because `solve` just adds rows
  (production.py:338-341) and a made-up cap would hide real options. The minimum is a small
  positive rate checked in the core; rate 0 is refused with a `ValueError` instead of
  today's `ZeroDivisionError`. Instead of a maximum, each estimate returns its
  breakpoints: for each step, the rate at which its rows or machines change, from a
  `full` capacity kept on `Step`, and which step limits the next one. That tells the player
  which rates use the build efficiently.
- **An estimate is not the built blueprint (my call).** An estimate is the plain
  `production.solve` with the research asked for and no fused cells (cells=0). A `factory`
  build tries fused cells (2/1/0) and, when research is asked for, rows sized without it,
  and keeps the smallest (generators/factory.py:551-589). So its steps, rows, machine
  counts and power can differ. The build result returns its own final steps and power from
  the kept `p["steps"]` (as `production.power_lines` already does, factory.py:509). The UI
  marks an estimate as "before layout" and shows the built numbers once the build
  finishes. Estimating through `rows_and_lines` with each cells variant was the other
  option; it costs more.
- **Estimates:** answers for an item, a rate and settings (machine tier, belt,
  modules, beacons, research, oil=, casting=). They give the planner's steps, machine
  counts, inputs, power, and the rate range the chosen generator can build, so a UI slider
  can take its limits from the real math and update the other numbers as it moves. See
  "Estimate speed" below for how fast that can be.
- **Builds as jobs:** start a build, poll its state and progress, get the blueprint string
  and the generator's stderr summary (tiles, gap, power). Optionally run the headless
  Factorio check when the validator is installed (`validator.fetch`). Builds can take over
  a minute (logistic science 1/s `factory`: 69 s measured), so they never block a request.
  - **Finished builds are remembered** in memory by their settings, so asking again
    returns the same result without building. Lost when the service stops.
    *(My call.)* The key is the generator plus its params sorted, with signature defaults
    filled in (for `factory` also layout, effort, cells, budget and fill) and values cast
    the way the CLI casts them (`tools/bp.py` `_param`), so `oil=''` and `oil=0` match.
    Copy the key construction in `factory._compact` (generators/factory.py:536-537).
  - **Builds run in a child worker process, not a thread.** *(My call.)* The reasons are
    that cancel can kill a process, so cancel really stops the work, and that generators
    write to the process-global `sys.stderr` and module caches. (Not the GIL: a CPU-bound
    thread does not stall other threads, the GIL switches every 5 ms.)
  - **One long-lived build worker (my call).** On the venv's Python 3.14 the default start
    method is forkserver, even on Linux, so a worker inherits neither the parent's
    imports nor its rating memo. The service keeps one worker process with its own memo,
    reuses it across jobs, and restarts it only on cancel or crash. Build-side caches are
    separate from estimate-side caches. A first build after a cancel pays about 1.5 s of
    imports plus cold solves (utility science about 8 s, and `factory` solves once per
    cells and research variant).
  - **Tests are worked out in the build worker (my call).** Factory flow tests are not a
    function of the blueprint: `flow_tests(**params)` re-runs `_compact`, whose result
    lives only in the per-process `_COMPACT` dict (generators/factory.py:519, 1024-1027),
    and the test ids need the draftsman `Blueprint` object, not the JSON
    (tools/bp.py:182-188). So right after building, in the same process, the worker works
    out each blueprint's circuit and flow tests and ids and stores them with the job
    result, in the shape `file_tested` writes. `validate` takes a job id or a library
    entry and runs those stored tests. A build asked to validate runs it inside the job.
- **Observe:** read a running game over RCON and return problem groups and suggestions,
  as `tools/observe.py` does (`observe`, `suggest`, `--json` output shape).
  *(My call.)* Observe is a job like build (id, poll, cancel), because `observe()` waits
  `seconds` of real game time (30 s by default) and `suggest()` builds rows through
  `_area`. `achievements_at_risk` is a job state.
- **Off the event loop (my call).** The MCP SDK's HTTP stack is async (Starlette/uvicorn).
  Adapters never run a core call on the event loop; they hand it to a thread pool (for
  example `anyio.to_thread`) or a worker process, so a cold estimate, the warm-up or
  observe cannot block other requests, job polls or MCP calls.

## Non-goals

- The UI itself (project 2). This service only has to give it what it needs.
- Recipe choice (project 3).
- Packaging into an installer or a single executable. Running from the venv is enough for now.
- Remote or multi-user access. The service is localhost-only and serves one player.

## Anti-goals (fail even if it works)

- **Changing the game.** ghostwriter never writes to the game. The service only sends
  its own fixed, read-only Lua queries (the ones in `tools/observe.py`). No API or MCP tool
  takes Lua, console commands or free-form RCON text from a caller. An AI that misbehaves
  still cannot change a save.
- **A second copy of the logic.** HTTP, MCP and CLI are thin adapters over the same
  functions. No planning, sizing or rate math lives in an adapter.
- **Surprising the player:** silently disabling achievements, or exposing the RCON
  password.
- **Letting a web page drive the service.** Any page open in the player's browser can send
  requests to localhost. See "HTTP safety" below.

## Constraints and facts

- **Achievements.** Any Lua console command (`/sc`, also over RCON) permanently disables
  achievements for that save. On a save that still has them, the game refuses the first
  `/sc` and answers with an "achievements disabled, repeat the command" warning
  (validator/README.md:202). `observe._query` currently raises "unexpected reply" on it,
  and `observe()` reads the tick with `int(rcon.command(TICK))`, which would fail on it
  too. The game itself remembers which saves are already off, so the service stores no
  state. *(My call.)*
  - **The service recognizes that warning reply** on every query. It never repeats the
    command on its own; instead it returns a distinct `achievements_at_risk` result.
  - **Fail closed (my call).** Over RCON the warning has no reply text (see the Verified
    bullet below): the refused `/sc` answers the empty string. So any reply to a Lua query that is not the
    expected format (not JSON, or not an integer for `TICK`) means "not run, block this
    target", not only the exact warning text. `TICK` goes through the same check instead
    of a bare `int()` (tools/observe.py:130). The fixture holds `""` as the warning reply; the
    warning text appears only in the server log.
  - **One RCON gate per target (my call).** The game runs the next `/sc` it gets after
    the warning, whoever sends it: an AI retrying `observe`, a second UI click, UI and MCP
    observing at once, or the CLI run again would turn achievements off with no
    confirmation. So every RCON message to a host:port goes through one core gate shared
    by HTTP, MCP and the CLI. After an `achievements_at_risk` reply the gate refuses all
    Lua to that target, from any adapter, without sending it, until the gate is cleared (below).
    This short-lived block in memory is the one piece of state "the service stores no
    state" has to allow.
  - **Verified (Factorio 2.1.23, plain headless save):** the first `/sc` is not run and its
    RCON reply is empty (`""`). The warning text appears only in the server log; as observed
    there (not recorded in the fixture): "Using Lua console commands will disable
    achievements. Please repeat the command to proceed." So an empty reply to a `/sc` is the
    only signal, and it is ambiguous with Lua that prints nothing: every gate query must
    print something. Any second
    `/sc` counts as the repeat: the same text, a different `/sc`, and the same text on a new
    connection all run. A non-Lua command (`/version`) between them does not reset it.
    Recorded in tests/fixtures/rcon_achievements.json; re-checked by tests.test_validator.AchievementsRepeat.
  - **ghostwriter never turns achievements off; the player does (owner's decision).** There
    is no confirm route. On `achievements_at_risk`, every adapter (UI, MCP, CLI) tells the
    player in plain words that observing needs achievements off for this save, and that
    they turn them off themselves by typing a harmless Lua command twice in the game
    console (for example `/c game.print('ok')`). After that the game no longer warns, and
    the service's `/sc` runs directly. The CLI says this instead of "unexpected reply".
  - **Clearing the gate.** The block lifts only when the player says, in the UI or by
    re-running the CLI, that they have done the console step. The next query is then sent
    once; if it gets the warning again, the gate blocks again. Whether that query could
    itself count as the repeat on a save the player didn't actually switch off depends on
    the TO VERIFY above; the plan must settle it before the gate is built.
  - **The MCP `observe` tool cannot clear the gate.** On that result, it tells the AI to ask
    the player to do the console step.

  A Lua-free companion mod was considered and dropped, because any non-vanilla mod also
  takes a save off the vanilla achievement list.
- **RCON needs a hosted game.** A normal single-player game has no RCON. The player starts
  Factorio with `--rcon-port` and `--rcon-password`, or hosts a game. Errors for "nothing
  listening" and "wrong password" must say this in plain words.
  - **The UI shows a connection walkthrough** with the exact launch options to add (for
    example `--rcon-port 27015 --rcon-password <password>`) and how to check that it works.
  - **TO VERIFY:** whether `--rcon-port` works when the player hosts from the normal game
    client, or only on a dedicated server (`--start-server`). The walkthrough depends on it.
- **The password** comes from `$GHOSTWRITER_RCON_PASSWORD` or the service's config. It is
  never logged and never returned in a response. The config file holding it is readable
  only by the player (mode 0600 on Linux and macOS, or the equivalent).
  - **The password is tied to one configured host:port (my call).** RCON sends the
    password in clear text as the AUTH body (validator/rcon.py:24), so a caller that could
    pick the host could collect it (for example a prompt-injected AI). The HTTP and MCP
    `observe` take no host, port or password; they use the configured target. Changing
    the target or password goes through a route that needs the UI token, and changing the
    target clears the stored password. The CLI keeps `--host`, `--port` and `--password`.
- **Localhost only:** bind to 127.0.0.1 by default, and don't add a way to bind elsewhere in
  this project.
- **HTTP safety.** Localhost is not private from the browser: any web page the player has
  open can send requests to 127.0.0.1. So:
  - **Host header check:** only `127.0.0.1:<port>` and `localhost:<port>` are accepted
    (stops DNS rebinding).
  - **Origin check:** requests with an `Origin` that is not the service's own are refused.
  - **UI token:** the service makes a random token at start and gives it to the UI it
    serves; every request that starts a build, cancels, observes, clears the achievements
    gate or changes the RCON target must carry it.
    *(My call: which requests need it.)*
  - The MCP endpoint on the same port gets the same Host and Origin checks.
- **Dependencies** are pinned in `requirements.txt` (draftsman 4.0.1, scipy). Adding the MCP
  Python SDK is expected. Anything else needs a reason.
- **Operating systems:** anywhere Python and a Factorio executable exist. The validator
  finds the executable with `--factorio` or `$FACTORIO` (`validator.fetch` downloads a
  Linux headless one), and runs it with a temporary write-data directory, so it never
  touches the player's saves, mods or lock file (validator/server.py). Validation is
  optional: without an executable, builds return no check result rather than failing.
- **Speed:** Python start-up and imports take about 1.5 s, which is why the process stays
  running.

## Estimate speed (measured)

- **Estimates do build rows.** `production.solve` sizes each step with `_size`, which
  calls `_rated` (generators/production.py:444). `_rated` calls the row generator's
  `plan()`; `assembly_row.plan` (generators/assembly_row.py:190) runs `_build` on each
  candidate only to check that poles fit. The rate itself is just `p.sides * p.per_side`
  from `plans()`. Draftsman entity insertion and validation dominate the time;
  `ValidationMode.DISABLED` only cuts 7.1 s to 5.0 s.
- **Warm `production.solve` today:** electronic-circuit 5/s 0.08 s; logistic science 1/s
  1.0 s; plastic 5/s with oil 1.9 s; utility science 1/s with smelting and oil 7.9-10.9 s.
- **Approach:** memoize row ratings (`_rated`) by their params in memory. Measured with a
  test-only patch: a utility science slider sweep over 0.5/0.75/1/1.25/1.5/2/3 per s took
  8.2 s cold, then 0.42/0.59/0.41/0.39/0.47/0.83 s; logistic science afterwards 0.05-0.78 s.
  New misses grow by about 6 per new rate.
- **The memo also stores failures (my call).** Many `_size` options are expected to raise
  `ValueError` (tiers that don't fit, beaconed tries; production.py:336-353), and in
  `assembly_row.plan` a failure is the worst case: every candidate `_build` times 3
  gap/lead variants. `functools.cache` does not store exceptions, so the memo stores
  `ValueError` results and re-raises them on a hit.
- **The memo key covers the data files too (my call).** `_rated` is pure in (kind, params)
  only given `tools/inserter_rates.json` (read once through `@cache _inserter_file`,
  tools/rates.py:353-355) and draftsman's prototype data. The key, in memory and on disk,
  includes a hash of `inserter_rates.json` and the draftsman version and data
  (`draftsman-update` can rewrite it for mods). Re-running `validator.measure` needs a
  service restart, or clearing `_inserter_file` and the memo.
- **Memoize `plan()` and `_row_area` too (my call).** An estimate returns power, and
  `power_lines` -> `watts()` calls `GENERATORS[kind].plan()` again uncached
  (production.py:375-378); with beacons `_size` also calls `_row_area`, a full `build()`
  plus density (401-405). Measured with only `_rated` memoized: utility science 1/s
  power took 1.22-1.31 s against a warm solve of 0.45 s; logistic 1/s am3 with
  speed-module beacons 0.30 s, about 0.2 s of it `_row_area`. So `plan()` is memoized by
  (kind, sorted params) and `_row_area` by (kind, params), in one shared spot that both
  `production` and `observe` use, replacing the copy at tools/observe.py:400-417
  (`_plan`, `_area`). `assembly_row.plan` mutates `p.gap`/`p.lead` (assembly_row.py:195),
  so callers must not mutate cached `Plan` objects.
- **Estimates run on one dedicated executor, latest wins (my call).** A cold estimate is
  CPU-bound work in the service process, and a running thread cannot be cancelled. A
  slider drag sends many requests, so queued requests from a client are dropped when a
  newer one supersedes them. The other option is one long-lived estimate worker process
  that owns the memo: it can be killed on a superseded cold request, at the cost of its
  cache.
- **Warm the cache in the background at startup** for the common science packs, through
  the same executor at low priority, so it yields to requests.
- **Optionally persist the cache to disk**, keyed by code version so a change to the
  generators never serves stale ratings.
- **Cold calls of 1-8 s remain** for setting combinations not seen yet (a new machine tier,
  belt, modules, beacons or research). The UI has to show that an estimate is pending.

## Approaches considered

- **A. One local service with HTTP, MCP and CLI adapters over the existing code (chosen).**
  It reuses the generators, planner, RCON and validator code, RCON and the headless check
  work because everything is local, and the UI and the AI get identical abilities. The
  build/validate pipeline still has to be pulled out of the CLI (see "Shape"). Cost: players install Python (or a
  bundle later).
- **B. The planner in the browser (Pyodide) plus a small local helper for RCON and AI.**
  Nothing to install for planning, but two runtimes to keep in step, no in-game check in a
  browser, and draftsman/scipy under Pyodide unproven. Dropped.
- **C. A Factorio mod as the interface.** Lua can't run the Python, so everything would go
  through bridges. Dropped as the main interface.

## Shape (decided)

```
 UI (HTTP) ─┐
 AI (MCP)  ─┼─► service core: estimate · build jobs · observe ─► generators/, tools/, validator/
 CLI       ─┘                                       └─ RCON (fixed read-only queries) ─► game
```

- The core is plain Python functions with JSON-ready inputs and outputs. The adapters only
  translate.
- **Most of the core is extracted or new code (my call).** The build, check, tests,
  validate and save sequence exists only inside `cmd_gen` and `_validate`
  (tools/bp.py:100-151, 213-232), which print to stderr and call `sys.exit`. The stderr
  summary (tiles, gap, power) exists only as `print()` calls inside generators
  (generators/factory.py:507-515, 599-610; production.py:573-575), so the core captures it
  by redirecting stderr, which works in the worker process but not in threads. Functions
  to extract, with the CLI calling them:
  - `gen(name, params)` -> data, problems, tests, summary lines (captured in the worker).
  - `validate(items)` -> a structured report per item; the CLI formats it.
  - `estimate(params)` -> steps, inputs and power lines from `solve` and `power_lines`.
  - New: `items` and the rate range with its breakpoints.

  The plan has to size this refactor.
- Jobs live in memory and are lost when the service stops. That is acceptable.
- MCP tools and HTTP routes map one to one onto core functions. Suggested set: `items`
  (what can be planned), `estimate`, `build` / `job` / `cancel`, `validate`, `observe`.
  Clearing the achievements gate is an HTTP route only, with no MCP tool. MCP `observe`
  results carry each suggestion's structured params (generator and params), not only the
  CLI command string, so the AI can pass them straight to `build`.

## Left to the builder

- The HTTP framework. Prefer what the MCP SDK already brings in, or the standard library.
- How the HTTP and MCP adapters share one process and port.
- Job concurrency. One build at a time, queued, is acceptable.
- How a build reports progress. Phase names are enough; percentages are not required.
- Whether to persist the estimate cache to disk in this project.
- Tests: the core functions get unit tests in `tests/`. Each adapter gets one smoke test.
  RCON is tested against the existing fake or recorded replies, if any. Otherwise add a
  small fake.

## Decided by the owner

- **No confirm route.** ghostwriter never turns achievements off; the player does it in the
  game console (see "Achievements").
- **Rate range:** no maximum; breakpoints instead (see "Rate range").
- **Library first:** dropped from this project. With 7 factory entries and matching on a
  comment line it would rarely hit, and a wrong match is worse than none. Remembered builds
  cover repeat requests. Revisit once library entries store their full params.
- **Build covers what `observe --suggest` returns** (see "Scope of planning").
- **Observe keeps its current queries** (assembling machines, furnaces, research;
  tools/observe.py:72-98). Labs, drills and power network queries are a follow-up project.
