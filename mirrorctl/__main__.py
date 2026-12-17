import argparse
import json
from pathlib import Path
import shlex
import sys

from . import PROJECT_ROOT
from .config import ConfigError, load_config


DEFAULT_CONFIG = PROJECT_ROOT / "config/mirror.json"


def _instance_options(parser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--config", type=Path, help="settings file (defaults to config/mirror.json)")
    source.add_argument("--root", type=Path, help="initialized MirrorSite instance directory")


def _instance_config(args):
    from .instance import INSTANCE_CONFIG
    from .state import managed_directory, regular_file

    if args.root is not None:
        root = managed_directory(args.root.absolute())
        config_file = root / INSTANCE_CONFIG
        managed_directory(config_file.parent)
        if not regular_file(config_file):
            raise ConfigError(f"{root}: initialized instance settings are missing")
        config = load_config(config_file)
        if config.root != root:
            raise ConfigError(f"{root}: instance settings point to a different runtime directory")
        return config

    config = load_config(args.config or DEFAULT_CONFIG)
    root = managed_directory(Path(config.root))
    config_file = root / INSTANCE_CONFIG
    managed_directory(config_file.parent)
    if not regular_file(config_file) or load_config(config_file) != config:
        raise ConfigError(f"{root}: run init with the matching instance settings first")
    return config


def _output(value) -> None:
    print(json.dumps(value, ensure_ascii=True, indent=2))


def _import_retry(root: Path, source: Path) -> str:
    arguments = ["import", "--root", str(root), "--", str(source.absolute())]
    wrapper = root / "bin/mirrorctl"
    if PROJECT_ROOT == root / "app" and wrapper.is_file():
        return shlex.join([str(wrapper), *arguments])
    # Preserve an offline wheelhouse already available through PYTHONPATH.
    pythonpath = f'PYTHONPATH={shlex.quote(str(PROJECT_ROOT))}${{PYTHONPATH:+:"$PYTHONPATH"}}'
    invocation = shlex.join([sys.executable, "-P", "-m", "mirrorctl", *arguments])
    return f"{pythonpath} {invocation}"


def _operate(args, config) -> int:
    from .state import operation_lock, read_history

    command = args.command
    root = Path(config.root)
    if command == "import":
        from .batch import open_batch
        from .importer import import_batch

        with open_batch(args.source) as batch:
            report, exit_code = import_batch(config, batch, dry_run=args.dry_run)
        if report["status"] == "partial_failed":
            report["retry"] = _import_retry(root, args.source)
        _output(report)
        return exit_code
    if command == "history":
        with operation_lock(root, shared=True):
            data = read_history(root, args.batch_id)
        if data is None:
            raise ConfigError(f"unknown batch_id: {args.batch_id}")
    elif command in ("inventory", "rebuild-index"):
        from .inventory import inventory, rebuild_index

        if command == "inventory":
            with operation_lock(root, shared=True):
                data = inventory(config)
        else:
            data = rebuild_index(config)
    else:
        from . import services

        if command == "health":
            data = services.health(config)
        elif command == "status":
            with operation_lock(root, shared=True):
                data = services.status(config, args.mode)
        else:
            with operation_lock(root):
                data = getattr(services, command)(config, args.mode)
        _output(data)
        return 0 if data["ok"] else 1
    _output(data)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mirrorctl", description="Manage the offline MirrorSite repositories."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="print the MirrorSite version")
    init = commands.add_parser("init", help="populate an isolated runtime directory")
    init.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="path to the JSON settings file")
    init.add_argument(
        "--refresh-web", action="store_true",
        help="refresh managed static portal UI files without touching inventory or packages",
    )

    descriptions = {
        "start": "start the backends and then the gateway",
        "stop": "stop the gateway and then the backends",
        "restart": "restart the service stack in order",
        "status": "show service ownership and running state",
        "health": "probe the backends, gateway and read-only boundary",
        "import": "validate and import an offline increment",
        "inventory": "read both package stores",
        "history": "list or inspect import attempts",
        "rebuild-index": "regenerate the public inventory JSON",
    }
    for name, help_text in descriptions.items():
        subparser = commands.add_parser(name, help=help_text)
        _instance_options(subparser)
        if name in ("start", "stop", "restart", "status"):
            subparser.add_argument("--mode", choices=("auto", "systemd", "background"), default="auto")
        elif name == "import":
            subparser.add_argument("source", type=Path, help="incremental .tar.gz or unpacked directory")
            subparser.add_argument("--dry-run", action="store_true", help="preflight without recording or writing")
        elif name == "history":
            subparser.add_argument("batch_id", nargs="?", help="show attempts and artifact results for a batch")

    args = parser.parse_args(argv)
    try:
        if args.command == "version":
            print((PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip())
        elif sys.platform != "linux":
            raise ConfigError("runtime operations require Linux")
        elif args.command == "init":
            from .instance import initialize_instance

            config = load_config(args.config)
            initialize_instance(config, refresh_web=args.refresh_web)
            print(f"MirrorSite runtime directory ready: {config.root}")
        else:
            return _operate(args, _instance_config(args))
    except (ValueError, OSError) as error:
        parser.exit(1, f"mirrorctl: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "mirrorctl: interrupted\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
