"""python -m tools.serve [--port N]: the local service, on 127.0.0.1 only."""
import argparse

import uvicorn

from tools.serve.app import Service, make_app


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.serve")
    ap.add_argument("--port", type=int, default=8765)
    port = ap.parse_args(argv).port
    print(f"ghostwriter service on http://127.0.0.1:{port}/ (MCP at /mcp)", flush=True)
    uvicorn.run(make_app(Service(), port), host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
