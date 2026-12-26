"""The one RCON target the service observes, and its password, kept on the player's machine.
Module functions only: nothing is cached, so every call reads the file as it is."""
import contextlib
import json
import os
import tempfile
from pathlib import Path

DEFAULT = {"host": "127.0.0.1", "port": 27015}
ENV_PASSWORD = ("GHOSTWRITER_RCON_PASSWORD is set and goes with the current target: "
                "restart the service without it to change the target or password")


def config_path() -> Path:
    if os.environ.get("GHOSTWRITER_CONFIG"):
        return Path(os.environ["GHOSTWRITER_CONFIG"])
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "ghostwriter" / "service.json"


def load() -> dict:
    try:
        stored = json.loads(config_path().read_text())
    except (OSError, ValueError):  # missing or corrupt: start from the defaults, a save repairs it
        return dict(DEFAULT)
    return {**DEFAULT, **stored} if isinstance(stored, dict) else dict(DEFAULT)


def save(cfg: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # shortcut: on Windows the file relies on the user profile's default ACL; set one explicitly if the service runs on shared Windows machines.
    # Write beside it and replace, so a crash mid-write never leaves a half file; mkstemp is 0600 and exclusive.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="service.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(cfg))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def password(cfg: dict) -> str | None:
    return os.environ.get("GHOSTWRITER_RCON_PASSWORD") or cfg.get("password")


def set_target(host: str, port: int) -> dict:
    """A new host or port drops the stored password: it was set for the old target. The environment's can't be
    dropped, so while it is set the target stays."""
    if not isinstance(host, str) or not host or isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("the target is a host (text) and a port from 1 to 65535")
    cfg = load()
    if (host, port) != (cfg["host"], cfg["port"]):
        if os.environ.get("GHOSTWRITER_RCON_PASSWORD"):
            raise ValueError(ENV_PASSWORD)
        cfg.pop("password", None)
    cfg.update(host=host, port=port)
    save(cfg)
    return cfg


def set_password(pw: str) -> dict:
    if not isinstance(pw, str) or not pw:
        raise ValueError("the password is non-empty text")
    if os.environ.get("GHOSTWRITER_RCON_PASSWORD"):  # it wins, so this one would never be used
        raise ValueError(ENV_PASSWORD)
    cfg = {**load(), "password": pw}
    save(cfg)
    return cfg


def public(cfg: dict) -> dict:
    return {"host": cfg["host"], "port": cfg["port"], "password_set": password(cfg) is not None,
            "launch": f"--rcon-port {cfg['port']} --rcon-password <your password>"}
