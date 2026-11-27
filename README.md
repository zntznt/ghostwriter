# ghostwriter

**Tell it what you want per second; get a Factorio blueprint that has been
tested in the real game.**

Most blueprints are fixed designs someone else sized. ghostwriter builds one for
your numbers: the item, the rate, your machines, belts, modules, beacons and
inserter research (Factorio 2.x and Space Age). Before you see it, it runs in a
headless Factorio server and must make what it claims and draw the power it
claims, within a few percent.

**Just want blueprints?** Browse the tested library at
https://zntznt.com/ghostwriter/ and copy a string. Nothing to install.

**Your own numbers:**

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m validator.fetch 2.1.23
.venv/bin/python -m tools.bp gen factory item=electronic-circuit rate=5 --validate
```

prints the blueprint string to paste into the game, and on stderr what it
takes and whether the game agreed:

```
factory: compact, 486 tiles, optimal on shelves; ...
factory power: 1.7 MW in all
```

**Already have a base?** Point `tools.observe` at your server and it lists what
underperforms and why (starved, backed up, short of power), and for what a
layout can fix, the exact command that builds a better one. See
[Watching your own game](#watching-your-own-game).

## Reference

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m validator.fetch 2.1.23      # headless server for validation (Linux; elsewhere the installed game is found)
.venv/bin/python -m tools.serve   # the local service for the UI and AI clients: http://127.0.0.1:8765/
claude mcp add --transport http ghostwriter http://127.0.0.1:8765/mcp   # AI clients use the running service
.venv/bin/python -m tools.bp gen gated_requester item=iron-plate count=100 --validate
.venv/bin/python -m tools.bp gen factory item=electronic-circuit rate=5 --validate      # rows on shelves, all connected, products handed straight over (the same layout on any machine; effort=N spends N times the search's steps for a smaller big factory, effort=5 for one you'll build once; budget=SECONDS only as a safety, default 300 times effort; stderr says how close it is to a proven lower bound, and "optimal on shelves" where an exact pass tried every layout on shelves under it)
.venv/bin/python -m tools.bp gen factory item=electronic-circuit rate=5 layout=bus --validate   # the same rows on a main bus
.venv/bin/python -m tools.bp gen production item=electronic-circuit rate=5 --validate   # the same rows as a book
.venv/bin/python -m tools.bp gen fluid_row recipe=processing-unit machine=assembling-machine-3 research=inserter-capacity-bonus=7 --validate   # inserters sized for researched hands: refused without it
.venv/bin/python -m tools.bp gen production item=processing-unit rate=1 machine=electromagnetic-plant belt=turbo-transport-belt research=inserter-capacity-bonus=7 --validate   # electromagnetic plants (4x4, +50% productivity) where they craft and are fed, bulk inserters where they need fewer; stderr says why a step fell back to an assembler (a belt or research= to pass)
.venv/bin/python -m tools.bp gen factory item=automation-science-pack rate=1 modules=speed-module-3 --validate   # every machine with slots filled, rows sized for the speed (productivity modules too, in machines on recipes that allow it, making more per craft; a row whose faster machines outrun their inserters runs without)
.venv/bin/python -m tools.bp gen factory item=automation-science-pack rate=2 machine=assembling-machine-3 modules=productivity-module-3 beacons=speed-module-3 --validate   # beacons between assembly and fluid rows' machines and electric furnaces (smelt=1), two per machine (four in a fluid row, whose columns share them; a row they'd outrun, or that lays out larger, runs without)
.venv/bin/python -m tools.bp gen production item=automation-science-pack rate=2 machine=assembling-machine-3 modules=productivity-module-3 beacons=speed-module-3   # stderr gives each step's average electric draw and the total, and where beacons were weighed the tiles and MW they add; every row's description says what it draws (within 5% in game)
.venv/bin/python -m tools.bp gen crusher_row recipe=metallic-asteroid-crushing belt=turbo-transport-belt research=inserter-capacity-bonus=7 productivity=0.3 --validate   # crushers fed chunks, results (the returned chunk too) out by inserter at their means, with asteroid productivity research; validated on a zero-gravity surface
.venv/bin/python -m tools.bp gen cell recipe=electronic-circuit producer=copper-cable --validate   # cable machines handing cable straight to circuit machines
.venv/bin/python -m tools.bp gen cell recipe=advanced-circuit producer=copper-cable belts=2 --validate   # circuits and plastic on a second input belt, by long-handed inserter
.venv/bin/python -m tools.bp gen factory item=electronic-circuit rate=5 | .venv/bin/python -m tools.bp density - --rate 5   # how it spends its tiles
.venv/bin/python -m tools.bp gen factory item=automation-science-pack rate=1 --validate --save science   # file it in library/science/ once it passes, with its circuit and flow tests beside it (NAME.tests.toml; a book's rows each with theirs, the whole-book chain test not) so CI re-runs them and the site shows "Throughput measured in game"
.venv/bin/python -m tools.bp plan platform railguns=16 guns=16 thrusters=1 cargo_bays=24 fuel=1 reserve=1 power=2 promethium=1 ammo_feed=1   # a platform's promethium trip: where to turn, what to load
.venv/bin/python -m tools.bp plan platform ... --verify 8 --shock 8   # fly the plan whole 8 times, 8 railguns killed as each turns
.venv/bin/python -m tools.bp plan platform ... --save   # file that plan beside the platform's blueprint in library/ (the site shows it)
.venv/bin/python -m tools.site                  # library browser -> site/dist/index.html (open it from disk)
.venv/bin/python -m unittest discover tests
```

| Path | |
|---|---|
| `.claude/skills/blueprint/` | Claude Code skill: how to generate, check, file |
| `tools/` | codec, checks, library/book builder, CLI (`python -m tools.bp`), data dump; `rates.py` (recipes, machines, belts, measured inserters) and `layout.py` (inserter facing, pole placement) for generators; `compact.py` (the compact factory layout) with `shelves.py`, `belts.py` and `route.py` (a grid belt router); `observe.py` (watch your own game over RCON) |
| `generators/` | parametric designs, `build(**params)`: `factory` (ITEM at RATE/s, every row connected: packed on shelves, or `layout=bus` on a main bus; with each producer only one row uses, then each shared one, tried as cells with the rows that take them, `cells=0` to skip), `production` (the same rows as a book), `assembly_row` (item recipes in assemblers), `cell` (producers handing their product straight to consumers by inserter), `fluid_row` (recipes with one fluid: chemical plants, fluid assemblers), `fluid_block` (several fluids: oil processing, cracking, sulfur, acid, lubricant), `smelting_column`, `recycler_row` (recyclers dropping their results straight onto one belt, sized by the mean results: scrap, item recycling; a recycler whose results pass a lane crafts at what the lane takes, one a side), `crusher_row` (crushers fed asteroid chunks by inserter, their results out onto one belt at their means: crushing, advanced crushing, reprocessing; `productivity=` the force's research bonus; `beacons=` a beacon column outside each input belt, three beacons a crusher; a crusher whose results outrun three inserters crafts at what they take), `gated_requester`. Those that size inserters (`factory`, `production`, `assembly_row`, `cell`, `fluid_row`, `fluid_block`, `recycler_row`, `crusher_row`) take `research=inserter-capacity-bonus=N`, measured at 2 and 7 |
| `library/` | decoded JSON, one file per blueprint; folders are books; a platform's `NAME.plan.json` is its trip plan |
| `validator/` | in-game validation: headless server, RCON, Lua harness, diff (`bp validate`) |
| `site/` | library browser: `template.html`, built by `python -m tools.site` into `site/dist/` (gitignored) |
| `data/` | `data-raw-dump.json` from `python -m tools.dump_data` (gitignored) |
| `NOTES.md` | format facts and how each was verified |
| `docs/` | design notes: `layout-optimizer.md` (where the generators spend their tiles, and how to optimise it) |

## Watching your own game

`tools.observe` connects to a running game over RCON and reports, per group of
crafting machines (surface, machine, recipe, modules), what they really make
against their rated output, their status mix over the window, a one-line
diagnosis, and anywhere the game's crafting speed or productivity differs from
ghostwriter's model.

Observing a game sends Lua console commands, which turns that save's achievements off for good (a Factorio rule).

```
GHOSTWRITER_RCON_PASSWORD=secret .venv/bin/python -m tools.observe --port 27015 --seconds 30
.venv/bin/python -m tools.observe --port 27015 --area -50,-50,50,50 --json   # one area, for a script or an AI
.venv/bin/python -m tools.observe --port 27015 --suggest   # what to build instead, at the game's inserter research
```

`--suggest N` (default 10) adds, for the top N problems a layout can fix (an
ingredient shortage, or below rated with no stall seen), the `tools.bp gen`
command line ghostwriter would build to make what the group makes now (`--target
rated`: its rated output), in the same machine with its modules and beacons
where they're uniform, with the machines, tiles and MW it takes; or the
generators' reason none fits. `--belt` (default turbo-transport-belt) and
`--research` (default: the most inserter research measured that the game has; `none` for none) set what it builds with.

- RCON needs a game started with `--rcon-port N --rcon-password P` (the
  [command line parameters](https://wiki.factorio.com/Command_line_parameters)),
  as a headless/dedicated server is. Those docs don't say whether a game hosted
  from the GUI (Multiplayer → Host) honours them; that's untested here.
- It runs `/sc` Lua, and the [wiki](https://wiki.factorio.com/Console) says
  any script command permanently disables achievements for that save. Use it on
  a save whose achievements you don't care about.
- It only reads: fixed Lua queries, no game speed change, nothing built or set.

## Library site (GitHub Pages)

`.github/workflows/pages.yml` builds and publishes the library browser to
https://zntznt.com/ghostwriter/ on every push to `main`. The account's Pages
custom domain is `zntznt.com`, so zntznt.github.io/ghostwriter/ redirects there. Pull requests
run the same build without deploying. Each build runs the full test suite,
including in-game validation of `library/` in a Factorio headless server
(cached between runs), as 4 shards on separate runners at once
(`python -m tests.shard INDEX 4`; together they're every test, each once). A failing blueprint blocks the deploy, so only passing
strings are published.

One-time setup: **Settings → Pages → Build and deployment → Source: GitHub
Actions**. GitHub also recommends a deployment protection rule so that only
`main` can deploy to the `github-pages` environment (Settings → Environments).
