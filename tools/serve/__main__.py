"""python -m tools.serve [--port N]: the local service, on 127.0.0.1 only."""
import argparse
import signal
import sys

import uvicorn

from tools.serve.app import Service, make_app


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.serve")
    ap.add_argument("--port", type=int, default=8765)
    port = ap.parse_args(argv).port
    print(f"ghostwriter service on http://127.0.0.1:{port}/ (MCP at /mcp)", flush=True)
    # Their default action ends the process without unwinding to the close below. uvicorn stops on SIGTERM and hands
    # it back once stopped, but leaves SIGHUP (a closed terminal) alone: exiting on that one directly would raise
    # inside whatever its event loop is running, which can swallow it, so it's passed on as a SIGTERM.
    # One already ignored (nohup) stays ignored.
    stopped_by = []

    def stop(signum, _):
        stopped_by.append(signum)
        if signum != signal.SIGTERM:
            signal.raise_signal(signal.SIGTERM)
        else:
            sys.exit(128 + stopped_by[0])

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) is signal.SIG_DFL:
            signal.signal(getattr(signal, name), stop)
    service = Service()
    try:
        uvicorn.run(make_app(service, port), host="127.0.0.1", port=port)
    finally:  # uvicorn re-raises the stopping signal; close still stops the worker's game
        service.close()


if __name__ == "__main__":
    main()
