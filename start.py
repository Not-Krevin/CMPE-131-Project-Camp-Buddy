"""Launch Camp Buddy on the local machine with the QA fixtures available."""

from __future__ import annotations

import os
import sys

from backend.server import run_server


def main():
    host = os.environ.get("CAMPBUDDY_HOST", "127.0.0.1")
    if host != "127.0.0.1":
        print("Camp Buddy only runs on 127.0.0.1.", file=sys.stderr)
        return 2

    try:
        port = int(os.environ.get("CAMPBUDDY_PORT", "8000"))
    except ValueError:
        print("CAMPBUDDY_PORT must be a number from 1 to 65535.", file=sys.stderr)
        return 2
    if not 1 <= port <= 65535:
        print("CAMPBUDDY_PORT must be a number from 1 to 65535.", file=sys.stderr)
        return 2

    # This explicitly enables the local-only reset UI. The server still checks
    # the Host, Origin, JSON content type, and its per-process reset token.
    os.environ["CAMPBUDDY_QA_MODE"] = "1"
    try:
        server = run_server(host, port)
    except OSError as exc:
        print("Could not start Camp Buddy on http://127.0.0.1:{}: {}".format(port, exc),
              file=sys.stderr)
        return 1

    print("Camp Buddy running at http://127.0.0.1:{}".format(port), flush=True)
    print("Table 1 test accounts: Alex Morgan, Sam Lee, and Mia Chen.", flush=True)
    print("QA fixture password: TrailTest!2026", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Camp Buddy.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
