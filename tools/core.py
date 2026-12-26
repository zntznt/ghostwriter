"""The CLI's build, check and validate sequences, without printing or exiting:
shared by tools.bp and the service."""

import contextlib
import functools
import importlib
import inspect
import io
import math
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from draftsman.data import entities, fluids, items as item_data

from generators import production
from tools.check import check
from tools.codec import decode, encode, read_input
from tools.factorio import locate
from tools.library import load_book
from validator.circuit import run_circuit_tests
from validator.flow import run_flow_tests
from validator.server import Server
from validator.tests_file import Tests, library_tests, load_tests, tests_path
from validator.validate import validate as validate_blueprint

ROOT = Path(__file__).resolve().parent.parent
LIBRARY = ROOT / "library"
# The generators the service builds.
BUILDABLE = ("production", "factory", "assembly_row", "fluid_row", "fluid_block", "smelting_column", "recycler_row",
             "crusher_row")
# production.solve's settings an estimate takes.
SETTINGS = ("item", "rate", "machine", "belt", "smelt", "furnace", "raw", "oil", "research", "modules", "beacons",
            "casting")


# Settings that name an entity, and what that entity is: a wrong name is otherwise a KeyError deep in a solve or build.
NAMED = {"belt": lambda e: e["type"] == "transport-belt",
         "furnace": lambda e: e["type"] == "furnace" and "smelting" in e.get("crafting_categories", ())}


def check_names(params: dict) -> None:
    """Refuse (ValueError) a belt or furnace that isn't one."""
    for key, kind in NAMED.items():
        if key in params:
            known = sorted(n for n, e in entities.raw.items() if kind(e))
            if params[key] not in known:
                raise ValueError(f"{key} is one of {', '.join(known)}, not {params[key]!r}")


@contextlib.contextmanager
def refused():
    """A KeyError, TypeError or OverflowError from settings a solve or generator can't take becomes a ValueError
    saying so."""
    try:
        yield
    except (KeyError, TypeError) as e:
        raise ValueError(f"a setting has the wrong name or type: {type(e).__name__}: {e}") from None
    except OverflowError:
        raise ValueError("the rate is too large to plan") from None


def cast(value):
    """A str param as int, else float, else itself; other values unchanged."""
    if not isinstance(value, str):
        return value
    for to in (int, float):
        try:
            return to(value)
        except ValueError:
            pass
    return value


def param(text: str) -> tuple[str, object]:
    key, _, value = text.partition("=")
    return key, cast(value)


def has_errors(problems: list[str]) -> bool:
    return any(p.split("] ")[-1].startswith("error") for p in problems)


@dataclass
class Generated:
    data: dict
    problems: list[str]
    items: list[tuple]  # (label, data, circuit, flow), as bp._validate takes them
    tested: dict  # child index (None: the blueprint) -> (circuit, flow), as file_tested takes it


def generator_tests(module, params, blueprint, data) -> tuple:
    """(circuit, flow) for validate from a generator's circuit_tests() and flow_tests()."""
    if "blueprint" not in data:
        return None, None
    ids = {e.id: n for n, e in enumerate(blueprint.entities, start=1) if e.id}
    circuit = (module.circuit_tests(**params), ids) if hasattr(module, "circuit_tests") else None
    flow = (module.flow_tests(**params), ids) if hasattr(module, "flow_tests") else None
    return circuit, flow


def gen(name: str, params: dict, chain: bool = False, phase: Callable[[str], None] = lambda _: None) -> Generated:
    """Build generators.NAME, check it and collect its tests (and, with chain, the
    book's chain test), calling phase("tests") between. A ValueError from the generator propagates."""
    module = importlib.import_module(f"generators.{name}")
    params = {k: cast(v) for k, v in params.items()}
    if name in production.GENERATORS:
        production.limited_row(name, params)
    with warnings.catch_warnings():
        # check() below re-detects these from the output and reports them once.
        warnings.simplefilter("ignore")
        blueprint = module.build(**params)
        data = blueprint.to_dict()
    problems = check(data)
    if has_errors(problems):
        return Generated(data, problems, [], {})
    phase("tests")
    items = [("", data, *generator_tests(module, params, blueprint, data))]
    tested = {None: items[0][2:]}
    if hasattr(module, "parts"):
        # A book of other generators' blueprints: each child runs its own tests.
        # Identical rows are tested once; validating the book builds them all.
        children = {c["index"]: c for c in data["blueprint_book"]["blueprints"]}
        seen = set()
        for i, (part_name, part_params) in enumerate(module.parts(**params)):
            key = (part_name, tuple(sorted(part_params.items())))
            if key in seen:
                continue
            seen.add(key)
            part = importlib.import_module(f"generators.{part_name}")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                part_bp = part.build(**part_params)
            child = {k: v for k, v in children[i].items() if k != "index"}
            label = f"{i}: {child['blueprint'].get('label', part_name)}"
            items.append((label, child, *generator_tests(part, part_params, part_bp, child)))
            tested[i] = items[-1][2:]
    if chain and hasattr(module, "chain_tests"):
        # The whole book run as one: each row's products feed the rows that use them.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            chain_data, flows = module.chain_tests(**params)
        items.append(("chain", chain_data, None, (flows, {})))
    return Generated(data, problems, items, tested)


def measured_text(case, measured) -> str:
    """A case's name, and for flow cases what its passing window measured."""
    if measured is None or not measured.windows:
        return case.name
    window = measured.windows[(measured.passed or len(measured.windows)) - 1]
    rates = ", ".join(f"{window.get(k, 0):.3g} {k}/s" for k in case.expect)
    return f"{case.name}: measured {rates}" + (f" in window {measured.passed}" if (measured.passed or 1) > 1 else "")


def validate(items: list[tuple], factorio: str | None = None) -> Iterator[dict]:
    """In one server session, yield {"version"}, then a report per (label, data,
    circuit, flow) item, circuit and flow being None or (cases, ids)."""
    with Server(factorio) as server:
        yield {"version": server.version}
        for label, data, circuit, flow in items:
            report = validate_blueprint(server, data)
            tests = []
            for kind, spec, run in (("circuit", circuit, run_circuit_tests), ("flow", flow, run_flow_tests)):
                if spec and report.ok:
                    cases, ids = spec
                    measured = run(server, data, cases, ids, report)
                    if report.ok:
                        tests.append({"kind": kind, "cases": [
                            measured_text(c, m) for c, m in zip(cases, measured or [None] * len(cases))]})
            yield {"label": label, "ok": report.ok, "tests": tests, "lines": report.lines()}


def _split(tests: Tests) -> tuple:
    """(circuit, flow) arguments for validate."""
    return ((tests.cases, tests.ids) if tests.cases else None,
            (tests.flows, tests.ids) if tests.flows else None)


def library_items(srcs: list[str]) -> list[tuple]:
    """(label, data, circuit, flow) for each src: a library folder (the book and
    each tested child), a blueprint file with its sibling tests, or a string.
    ValueError for bad tests files."""
    items = []
    for i, src in enumerate(srcs):
        path = Path(src)
        if path.is_dir():
            items.append((src, load_book(path), None, None))
            # Circuit and flow tests run on single blueprints: each tested child on its own.
            for label, data, tests in library_tests(path):
                items.append((f"{src}/{label}", data, *_split(tests)))
        else:
            label = src if path.is_file() else f"#{i + 1}"
            data = decode(read_input(src))
            tests = Tests()
            if path.is_file() and tests_path(path).is_file():
                tests = load_tests(tests_path(path), data)
            items.append((label if len(srcs) > 1 else "", data, *_split(tests)))
    return items


def entry_path(entry: str) -> Path:
    """LIBRARY / entry, refused (ValueError) unless it is an existing entry inside LIBRARY."""
    library = LIBRARY.resolve()
    path = (library / entry).resolve()
    if path == library or not path.is_relative_to(library) or not path.exists():
        raise ValueError(f"{entry!r} is not an entry in library/")
    return path


def build_key(name: str, params: dict) -> tuple:
    """What a remembered build is found by: the generator and its params cast as the CLI
    casts them, with its signature's defaults filled in ("" for a non-"" default is the default)."""
    if name not in BUILDABLE:
        raise ValueError(f"build takes one of {BUILDABLE}")
    # Built as generators/factory.py _compact builds its key.
    defaults = {k: v.default for k, v in inspect.signature(importlib.import_module(f"generators.{name}").build)
                .parameters.items()}
    cast_params = {}
    for k, v in params.items():
        if k not in defaults:
            raise ValueError(f"unknown setting {k}")
        v = cast(v)
        cast_params[k] = defaults[k] if v == "" and defaults[k] != "" else v
    key = (name, *sorted({**defaults, **cast_params}.items()))
    try:
        hash(key)
    except TypeError:
        raise ValueError("settings are strings or numbers") from None
    return key


def built_steps(name: str, params: dict) -> list | None:
    """The planner's steps of what generators.NAME built with params, None for one without steps."""
    if name == "factory":
        from generators import factory

        return factory.kept_steps(**params)
    if name == "production":
        return production.solve(**dict(build_key(name, params)[1:]))[0]  # solve has no default item or rate
    return None


def _check(reports: list[dict]) -> dict:
    return {"version": reports[0]["version"], "ok": all(r["ok"] for r in reports[1:]), "items": reports[1:]}


def _game() -> Path | None:
    exe = locate()
    return exe if exe and exe.is_file() else None


def run_build(name: str, params: dict, validate: bool, phase: Callable[[str], None]) -> dict:
    """Build (and with validate and a game, validate) as the service's worker does: the
    generator's stderr becomes summary. Keys starting with _ stay in the service."""
    settings = dict(build_key(name, params)[1:])  # refuses what isn't buildable
    params = {k: settings[k] for k in params}
    check_names(params)
    phase("building")
    err = io.StringIO()
    with refused():
        with contextlib.redirect_stderr(err):
            # The chain test always: a later validate of this build checks what validate=True does.
            g = gen(name, params, chain=True, phase=phase)
        if has_errors(g.problems):
            raise ValueError("; ".join(g.problems))
        steps = built_steps(name, params)
    check = None
    if validate and _game():
        phase("validating")
        check = run_validate(g.items)["check"]
    return {"generator": name, "params": params, "blueprint": encode(g.data), "problems": g.problems,
            "summary": err.getvalue().splitlines(), "steps": None if steps is None else [step_json(s) for s in steps],
            "power": None if steps is None else production.power_lines(steps), "check": check,
            "_items": g.items, "_tested": g.tested}


def run_validate(items: list | None = None, entry: str | None = None) -> dict:
    """Validate items (as validate takes them) or a library entry in the game."""
    exe = _game()
    if exe is None:
        raise ValueError("no Factorio executable: run python -m validator.fetch or set $FACTORIO")
    if entry is not None:
        items = library_items([str(entry_path(entry))])
    return {"check": _check(list(validate(items, str(exe))))}


def step_json(s: production.Step) -> dict:
    return {"item": s.item, "demand": s.demand, "generator": s.generator, "params": s.params, "rows": s.rows,
            "rate": s.rate, "full": s.full, "machines": production.machines(s), "watts": production.watts(s),
            "note": s.note, "tradeoff": s.tradeoff}


WARM = [{"item": i, "rate": 1} for i in (
    "automation-science-pack", "logistic-science-pack", "military-science-pack",
    "chemical-science-pack", "production-science-pack", "utility-science-pack")]


def estimate(params: dict) -> dict:
    """What production.solve plans for the settings (no fused cells), its power, and the
    rates at which each step grows (breakpoints); next is the nearest of those."""
    for k in params:
        if k not in SETTINGS:
            raise ValueError(f"unknown setting {k}")
    params = {k: cast(v) for k, v in params.items()}
    # JSON from the service: anything solve can't take is a ValueError here.
    if not isinstance(params.get("item"), str):
        raise ValueError(f"item is an item's name, not {params.get('item')!r}")
    rate = params.get("rate")
    try:
        if isinstance(rate, bool):
            raise TypeError
        params["rate"] = float(rate)
    except (TypeError, ValueError):
        raise ValueError(f"rate is a number, not {rate!r}") from None
    except OverflowError:  # an int past float's range
        raise ValueError("rate is a finite number, not one that large") from None
    if not math.isfinite(params["rate"]):
        raise ValueError(f"rate is a finite number, not {rate!r}")
    check_names(params)
    with refused():
        steps, inputs = production.solve(**params)
    marks = production.breakpoints(steps, params["rate"])
    nearest = min((b for b in marks if b["machines_at"] is not None), key=lambda b: b["machines_at"], default=None)
    return {"steps": [step_json(s) for s in steps], "inputs": inputs, "power": production.power_lines(steps),
            "watts": sum(map(production.watts, steps)), "range": {"min": production.MIN_RATE, "max": None},
            "breakpoints": marks, "next": nearest and {"rate": nearest["machines_at"], "item": nearest["item"]}}


@functools.cache
def items() -> tuple[str, ...]:
    """Every item and fluid with a recipe and a machine production.solve plans with, sorted. A few
    (a rocket silo) have too many ingredients for any row: solve says so."""
    def plannable(name):
        try:
            return production._how(name, production.MACHINES, 1, "steel-furnace", set(), oil=1) is not None
        except ValueError:
            return False

    return tuple(sorted(n for n in {*item_data.raw, *fluids.raw} if plannable(n)))
