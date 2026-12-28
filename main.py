#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-forex-week-01.

Copies the bind receipt PREDICTED.json, byte for byte, from beside this
file to the output directory (MAKEFUN_OUTPUT_DIR, else /output). Reads
nothing else, writes nothing else, needs no network and no secrets.
"""
import os
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(here, "PREDICTED.json")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, "PREDICTED.json")
    with open(source, "rb") as fh:
        payload = fh.read()
    with open(target, "wb") as fh:
        fh.write(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
