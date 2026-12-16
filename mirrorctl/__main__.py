import argparse
import sys

from . import PROJECT_ROOT
from .config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mirrorctl", description="Manage the offline MirrorSite repositories."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="print the MirrorSite version")
    init = commands.add_parser("init", help="populate an isolated runtime directory")
    init.add_argument(
        "--config", default=PROJECT_ROOT / "config/mirror.json",
        help="path to the JSON settings file",
    )

    args = parser.parse_args(argv)
    if args.command == "version":
        try:
            print((PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip())
        except OSError as error:
            parser.exit(1, f"mirrorctl: {error}\n")
    elif args.command == "init":
        if sys.platform != "linux":
            init.exit(1, "mirrorctl: runtime initialization requires Linux\n")
        from .instance import InstanceError, initialize_instance

        try:
            config = load_config(args.config)
            initialize_instance(config)
        except (ConfigError, InstanceError, OSError) as error:
            init.exit(1, f"mirrorctl: {error}\n")
        print(f"MirrorSite runtime directory ready: {config.root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
