import argparse

from . import PROJECT_ROOT


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mirrorctl", description="Manage the offline MirrorSite repositories."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="print the MirrorSite version")

    args = parser.parse_args(argv)
    if args.command == "version":
        try:
            print((PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip())
        except OSError as error:
            parser.exit(1, f"mirrorctl: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
