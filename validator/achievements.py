"""Record how a plain save answers Lua before its achievements are off.

    python -m validator.achievements --write tests/fixtures/rcon_achievements.json

Factorio warns on the first /sc and runs it only when the same command is sent again.
The RCON gate in tools/observe.py must never be the one that sends that repeat.
"""

import argparse
import json
import tempfile
from pathlib import Path

from validator.rcon import Rcon
from validator.server import PASSWORD, Server, plain_save

A, B, NON_LUA = "/sc rcon.print('ghostwriter-a')", "/sc rcon.print('ghostwriter-b')", "/version"


def probe(factorio: str | None = None) -> dict:
    with tempfile.TemporaryDirectory(prefix="ghostwriter-achievements-") as tmp:
        save = plain_save(Path(tmp) / "plain.zip", factorio)

        def run(scenario):
            with Server(factorio, save=save) as server:
                return server.version, scenario(server)

        def reconnect(server):
            server.command(A)
            server.rcon.close()
            server.rcon = Rcon(server.rcon.host, server.rcon.port, PASSWORD)
            return server.command(A)

        ran = lambda reply, text: reply.strip() == text  # noqa: E731  the command ran, not the warning
        version, warning = run(lambda s: s.command(A))
        return {
            "factorio": version,
            "warning": warning,
            "repeat": {
                "same_command": ran(run(lambda s: (s.command(A), s.command(A))[1])[1], "ghostwriter-a"),
                "different_command": ran(run(lambda s: (s.command(A), s.command(B))[1])[1], "ghostwriter-b"),
                "same_command_new_connection": ran(run(reconnect)[1], "ghostwriter-a"),
                "non_lua_between_resets": not ran(run(lambda s: (s.command(A), s.command(NON_LUA), s.command(A))[2])[1], "ghostwriter-a"),
            },
            "non_lua": NON_LUA,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", type=Path)
    args = parser.parse_args()
    result = probe()
    print(json.dumps(result, indent=2))
    if args.write:
        if not result["repeat"]["same_command"]:
            raise SystemExit(f"not writing {args.write}: the same /sc did not run on the repeat, "
                             "which contradicts the game's prompt")
        args.write.write_text(json.dumps(result, indent=2) + "\n")
