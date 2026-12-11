#!/usr/bin/env python3
"""Print the paper workbench OpenAPI document without running its lifespan."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from galley.app import create_app
from galley.config import Config, Paper, Paths, Server, load


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="optional Galley TOML file")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    config = (
        load(args.config, notices=False, create_state=False) if args.config else
        Config(Paths(root, root / ".galley"), Paper(), Server(), root / "galley.local.toml")
    )
    print(json.dumps(create_app(config).openapi(), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
