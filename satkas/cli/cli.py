# satkas/cli/cli.py
"""Console entry point for the SatKas GUI and the headless daemon.

Supports:
  satkas
  satkas --peer <onion>
  MAKER_ENDPOINT=<onion> satkas
  satkas --server          (SATKAS_API_PORT, default 8765)
  satkas --connect [URL]   GUI against a running daemon (default ws://127.0.0.1:$SATKAS_API_PORT/ws)
"""
import os
import sys

# Before logging.basicConfig and before importing satkas.main / Kivy.
os.environ["KIVY_NO_CONSOLELOG"] = "1"
os.environ["KCFG_KIVY_LOG_LEVEL"] = "error"

import argparse
import logging

logging.basicConfig(level=logging.INFO)


def main():
    # Must run before importing satkas.main — Kivy parses sys.argv at
    # import time and rejects unknown options like --peer.
    parser = argparse.ArgumentParser(prog="satkas")
    parser.add_argument(
        "--peer",
        default=None,
        help="Force a maker onion endpoint (sets MAKER_ENDPOINT)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--server",
        action="store_true",
        help="Run the headless daemon on 127.0.0.1:$SATKAS_API_PORT (no GUI)",
    )
    mode.add_argument(
        "--connect",
        nargs="?",
        const=f"ws://127.0.0.1:{os.getenv('SATKAS_API_PORT', 8765)}/ws",
        default=None,
        metavar="URL",
        help="Run the GUI against a running daemon instead of in-process services",
    )
    args, remaining = parser.parse_known_args()
    if args.peer:
        os.environ["MAKER_ENDPOINT"] = args.peer
    sys.argv = [sys.argv[0]] + remaining

    if args.server:
        from satkas.remote.server import main as server_main
        server_main()
        return
    if args.connect:
        # Before satkas.core.db.models is imported: the client's tables are a replica.
        os.environ["SATKAS_API_URL"] = args.connect
        os.environ["SATKAS_DB_PATH"] = ":memory:"

    from satkas.main import main as satkas_main
    satkas_main()


if __name__ == "__main__":
    main()
