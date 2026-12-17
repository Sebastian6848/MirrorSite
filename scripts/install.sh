#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BUNDLE_DIR=$(cd "$SCRIPT_DIR/.." && pwd)
CONFIG_PATH=""
OPT_ROOT=""
OPT_SITE_NAME=""
OPT_PUBLIC_URL=""
OPT_LISTEN_PORT=""
OPT_PYPI_PORT=""
OPT_NPM_PORT=""
OPT_NGINX_BIN=""
ENABLE_SYSTEMD=0
START_SERVICES=0
START_MODE="auto"
SYSTEMD_DIR="/etc/systemd/system"
ALLOW_NON_KYLIN=0
ALLOW_HOST_ARCH=0
HOST_NODE_BIN=""

NODE_VERSION="22.23.3"
NODE_ARM64_TAR="node-v${NODE_VERSION}-linux-arm64.tar.xz"

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

Idempotent, resumable, non-destructive offline installer for MirrorSite.
By default this installs runtime artifacts, portal UI, and configuration only;
it does not stop any running Mirror-PoC processes or start MirrorSite services.

Options:
  --bundle-dir <dir>       Extracted MirrorSite release bundle directory
  --config <path>          Base mirror.json file (default: <bundle>/config/mirror.json)
  --root <dir>             Override installation root directory (default: /data/mirror-site)
  --site-name <name>       Override site_name
  --public-url <url>       Override public_url
  --listen-port <port>     Override listen_port
  --pypi-port <port>       Override pypi_port
  --npm-port <port>        Override npm_port
  --nginx-binary <path>    Override nginx_binary (default: /data/nginx/sbin/nginx)
  --enable-systemd         Register and enable systemd units (requires free ports)
  --start                  Also start services after installation (requires free ports)
  --mode <mode>            Service manager for --start: auto (default), systemd, or background
  --systemd-dir <dir>      Target systemd unit directory (default: /etc/systemd/system)
  --allow-non-kylin        Allow non-Kylin Linux OS (for development testing)
  --allow-host-arch        Allow non-aarch64 Linux architecture (for development testing)
  --host-node-bin <dir>    Dev-test only (with --allow-host-arch): host Node 22 bin/ dir
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle-dir) BUNDLE_DIR=${2:?missing --bundle-dir value}; shift 2 ;;
    --config) CONFIG_PATH=${2:?missing --config value}; shift 2 ;;
    --root) OPT_ROOT=${2:?missing --root value}; shift 2 ;;
    --site-name) OPT_SITE_NAME=${2:?missing --site-name value}; shift 2 ;;
    --public-url) OPT_PUBLIC_URL=${2:?missing --public-url value}; shift 2 ;;
    --listen-port) OPT_LISTEN_PORT=${2:?missing --listen-port value}; shift 2 ;;
    --pypi-port) OPT_PYPI_PORT=${2:?missing --pypi-port value}; shift 2 ;;
    --npm-port) OPT_NPM_PORT=${2:?missing --npm-port value}; shift 2 ;;
    --nginx-binary) OPT_NGINX_BIN=${2:?missing --nginx-binary value}; shift 2 ;;
    --enable-systemd) ENABLE_SYSTEMD=1; shift ;;
    --start) START_SERVICES=1; shift ;;
    --mode) START_MODE=${2:?missing --mode value}; shift 2 ;;
    --systemd-dir) SYSTEMD_DIR=${2:?missing --systemd-dir value}; shift 2 ;;
    --allow-non-kylin) ALLOW_NON_KYLIN=1; shift ;;
    --allow-host-arch) ALLOW_HOST_ARCH=1; shift ;;
    --host-node-bin) HOST_NODE_BIN=${2:?missing --host-node-bin value}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

case "$START_MODE" in
  auto|systemd|background) ;;
  *) echo "install.sh: invalid --mode: $START_MODE (expected auto, systemd, or background)" >&2; exit 1 ;;
esac

BUNDLE_DIR=$(cd "$BUNDLE_DIR" && pwd)
[[ -n "$CONFIG_PATH" ]] || CONFIG_PATH="$BUNDLE_DIR/config/mirror.json"
VERSION=$(tr -d '[:space:]' < "$BUNDLE_DIR/VERSION")

if [[ -n "$HOST_NODE_BIN" && "$ALLOW_HOST_ARCH" -ne 1 ]]; then
  echo "install.sh: --host-node-bin requires --allow-host-arch" >&2
  exit 1
fi

# Run read-only bundle and host environment checks (allow PoC port occupancy by default).
PREFLIGHT_ARGS=(
  --bundle-dir "$BUNDLE_DIR"
  --config "$CONFIG_PATH"
)
[[ -n "$OPT_ROOT" ]] && PREFLIGHT_ARGS+=(--root "$OPT_ROOT")
[[ -n "$OPT_SITE_NAME" ]] && PREFLIGHT_ARGS+=(--site-name "$OPT_SITE_NAME")
[[ -n "$OPT_PUBLIC_URL" ]] && PREFLIGHT_ARGS+=(--public-url "$OPT_PUBLIC_URL")
[[ -n "$OPT_LISTEN_PORT" ]] && PREFLIGHT_ARGS+=(--listen-port "$OPT_LISTEN_PORT")
[[ -n "$OPT_PYPI_PORT" ]] && PREFLIGHT_ARGS+=(--pypi-port "$OPT_PYPI_PORT")
[[ -n "$OPT_NPM_PORT" ]] && PREFLIGHT_ARGS+=(--npm-port "$OPT_NPM_PORT")
[[ -n "$OPT_NGINX_BIN" ]] && PREFLIGHT_ARGS+=(--nginx-binary "$OPT_NGINX_BIN")
[[ "$ALLOW_NON_KYLIN" -eq 1 ]] && PREFLIGHT_ARGS+=(--allow-non-kylin)
[[ "$ALLOW_HOST_ARCH" -eq 1 ]] && PREFLIGHT_ARGS+=(--allow-host-arch)
if [[ "$ENABLE_SYSTEMD" -eq 1 || "$START_SERVICES" -eq 1 ]]; then
  PREFLIGHT_ARGS+=(--require-ports-free)
fi

bash "$SCRIPT_DIR/preflight.sh" "${PREFLIGHT_ARGS[@]}"

WORK=$(mktemp -d)
cleanup() {
  rm -rf "$WORK"
}
trap cleanup EXIT

EFFECTIVE_CFG="$WORK/mirror.json"
TARGET_ROOT=$(PYTHONPATH="$BUNDLE_DIR" python3 -B -P - "$CONFIG_PATH" "$EFFECTIVE_CFG" \
  "$OPT_ROOT" "$OPT_SITE_NAME" "$OPT_PUBLIC_URL" \
  "$OPT_LISTEN_PORT" "$OPT_PYPI_PORT" "$OPT_NPM_PORT" "$OPT_NGINX_BIN" <<'PY'
from dataclasses import asdict
import json
import sys
from mirrorctl.config import validate_config

config_path, out_path, root, site_name, public_url, listen_port, pypi_port, npm_port, nginx_bin = sys.argv[1:]
base = json.loads(open(config_path, encoding="utf-8").read())
if root:
    base["root"] = root
if site_name:
    base["site_name"] = site_name
if public_url:
    base["public_url"] = public_url
elif listen_port:
    from urllib.parse import urlsplit
    parsed = urlsplit(str(base.get("public_url", "")))
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if host:
        base["public_url"] = f"http://{host}:{int(listen_port)}"
if listen_port:
    base["listen_port"] = int(listen_port)
elif public_url:
    base.pop("listen_port", None)
if pypi_port:
    base["pypi_port"] = int(pypi_port)
if npm_port:
    base["npm_port"] = int(npm_port)
if nginx_bin:
    base["nginx_binary"] = nginx_bin

cfg = validate_config(base)
with open(out_path, "w", encoding="utf-8") as handle:
    json.dump(asdict(cfg), handle, default=str, ensure_ascii=False, indent=2)
    handle.write("\n")
print(cfg.root)
PY
)

# Use the same instance-directory lock as mirrorctl. Creating the directory is
# the only target operation that has to happen before opening its descriptor.
PYTHONPATH="$BUNDLE_DIR" python3 -B -P - "$TARGET_ROOT" <<'PY'
from pathlib import Path
import sys
from mirrorctl.instance import _make_root

try:
    _make_root(Path(sys.argv[1]))
except (OSError, ValueError) as exc:
    raise SystemExit(f"install.sh: {exc}") from None
PY
exec 9< "$TARGET_ROOT"
flock -n 9 || {
  echo "install.sh: another installer or mirrorctl operation holds the lock on $TARGET_ROOT" >&2
  exit 1
}

# Recheck admission under the lock before changing the marker or other files.
PYTHONPATH="$BUNDLE_DIR" python3 -B -P - "$TARGET_ROOT" "$EFFECTIVE_CFG" "$VERSION" <<'PY'
import json
import os
import pathlib
import sys
from mirrorctl.config import load_config
from mirrorctl.instance import INSTANCE_CONFIG, _replace_managed_file

root = pathlib.Path(sys.argv[1])
effective_cfg = load_config(sys.argv[2])
version = sys.argv[3]

if not os.path.samestat(root.lstat(), os.fstat(9)):
    raise SystemExit(f"install.sh: target root changed while acquiring the lock: {root}")
marker = root / ".mirrorsite-install.json"
cfg_file = root / INSTANCE_CONFIG
if marker.is_symlink():
    raise SystemExit(f"install.sh: {marker} must not be a symbolic link")
if marker.exists() and not marker.is_file():
    raise SystemExit(f"install.sh: {marker} must be a regular file")
if cfg_file.is_symlink() or cfg_file.parent.is_symlink():
    raise SystemExit(f"install.sh: {cfg_file} must not traverse a symbolic link")
if cfg_file.is_file():
    if load_config(cfg_file) != effective_cfg:
        raise SystemExit(f"install.sh: {cfg_file} differs from requested settings")
elif cfg_file.exists():
    raise SystemExit(f"install.sh: {cfg_file} must be a regular file")
elif not marker.is_file() and any(root.iterdir()):
    raise SystemExit(f"install.sh: refusing to take over unknown non-empty directory: {root}")

data = {"version": version, "status": "in_progress", "steps": {}}
if marker.exists():
    prev = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(prev, dict):
        raise SystemExit(f"install.sh: invalid install marker: {marker}")
    if isinstance(prev.get("steps"), dict):
        data["steps"] = prev["steps"]
_replace_managed_file(marker, (json.dumps(data, indent=2) + "\n").encode("utf-8"), 0o640)
PY

update_marker() {
  local step=$1 state=$2 overall=${3:-in_progress}
  python3 - "$TARGET_ROOT/.mirrorsite-install.json" "$VERSION" "$step" "$state" "$overall" <<'PY'
import json, os, pathlib, sys
from tempfile import NamedTemporaryFile

marker = pathlib.Path(sys.argv[1])
version, step, state, overall = sys.argv[2:]
data = json.loads(marker.read_text(encoding="utf-8"))
data["version"] = version
data["status"] = overall
data.setdefault("steps", {})[step] = state
payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
with NamedTemporaryFile(dir=marker.parent, prefix=".mirrorsite-mark-", delete=False) as tmp:
    try:
        tmp.write(payload)
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o640)
        os.fsync(tmp.fileno())
        os.replace(tmp.name, marker)
    finally:
        pathlib.Path(tmp.name).unlink(missing_ok=True)
PY
}

# Step 1: Deploy controlled application source, templates, portal assets, and bin/mirrorctl.
update_marker "code" "in_progress"
APP_STAGING="$TARGET_ROOT/.app-staging-$$"
APP_PREV="$TARGET_ROOT/.app-prev-$$"
rm -rf "$APP_STAGING" "$APP_PREV"
mkdir -p "$APP_STAGING/mirrorctl" "$APP_STAGING/config" "$APP_STAGING/deploy/systemd" \
  "$APP_STAGING/web" "$APP_STAGING/scripts" "$APP_STAGING/docs"
chmod 0750 "$APP_STAGING"
cp "$BUNDLE_DIR/VERSION" "$APP_STAGING/VERSION"
cp "$BUNDLE_DIR/mirrorctl/"*.py "$APP_STAGING/mirrorctl/"
cp "$BUNDLE_DIR/config/mirror.json" "$BUNDLE_DIR/config/nginx.conf.template" "$BUNDLE_DIR/config/verdaccio.yaml.template" "$APP_STAGING/config/"
cp "$BUNDLE_DIR/deploy/systemd/"*.service.template "$APP_STAGING/deploy/systemd/"
cp "$BUNDLE_DIR/web/"* "$APP_STAGING/web/"
cp "$BUNDLE_DIR/scripts/"* "$APP_STAGING/scripts/"
if compgen -G "$BUNDLE_DIR/docs/*.md" >/dev/null; then
  cp "$BUNDLE_DIR/docs/"*.md "$APP_STAGING/docs/"
fi
chmod 0755 "$APP_STAGING/web"
chmod 0644 "$APP_STAGING/web/"*

if [[ -e "$TARGET_ROOT/app" ]]; then
  mv "$TARGET_ROOT/app" "$APP_PREV"
fi
mv "$APP_STAGING" "$TARGET_ROOT/app"
rm -rf "$APP_PREV"

mkdir -p "$TARGET_ROOT/bin"
chmod 0750 "$TARGET_ROOT/bin"
cat > "$TARGET_ROOT/bin/.mirrorctl.tmp.$$" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="${ROOT}/app${PYTHONPATH:+:$PYTHONPATH}"
exec "${ROOT}/python/venv/bin/python" -P -m mirrorctl "$@"
EOF
chmod 0755 "$TARGET_ROOT/bin/.mirrorctl.tmp.$$"
mv -f "$TARGET_ROOT/bin/.mirrorctl.tmp.$$" "$TARGET_ROOT/bin/mirrorctl"
update_marker "code" "done"

# Step 2: Install Node.js 22 runtime (resumable if interrupted).
NODE_DIR="$TARGET_ROOT/runtime/node22"
NODE_READY="$NODE_DIR/.mirrorsite-node-ready"
node_ok() {
  [[ -f "$NODE_READY" && -x "$NODE_DIR/bin/node" && -x "$NODE_DIR/bin/npm" ]] &&
    [[ "$("$NODE_DIR/bin/node" --version 2>/dev/null || true)" == "v${NODE_VERSION}" ]]
}

if ! node_ok; then
  update_marker "node" "in_progress"
  mkdir -p "$TARGET_ROOT/runtime"
  chmod 0750 "$TARGET_ROOT/runtime"
  rm -rf "$NODE_DIR"
  mkdir -p "$NODE_DIR"
  chmod 0750 "$NODE_DIR"
  if [[ -n "$HOST_NODE_BIN" ]]; then
    [[ -x "$HOST_NODE_BIN/node" && -x "$HOST_NODE_BIN/npm" ]] || {
      echo "install.sh: invalid --host-node-bin $HOST_NODE_BIN" >&2
      exit 1
    }
    mkdir -p "$NODE_DIR/bin"
    ln -s "$(readlink -f "$HOST_NODE_BIN/node")" "$NODE_DIR/bin/node"
    ln -s "$(readlink -f "$HOST_NODE_BIN/npm")" "$NODE_DIR/bin/npm"
  else
    tar -xJf "$BUNDLE_DIR/runtime/$NODE_ARM64_TAR" -C "$NODE_DIR" --strip-components=1
  fi
  ACTUAL_NODE=$("$NODE_DIR/bin/node" --version)
  [[ "$ACTUAL_NODE" == "v${NODE_VERSION}" ]] || {
    echo "install.sh: unexpected Node version $ACTUAL_NODE (expected v${NODE_VERSION})" >&2
    exit 1
  }
  printf '%s\n' "$NODE_VERSION" > "$NODE_READY"
fi
update_marker "node" "done"

# Step 3: Install private Python 3.11+ venv offline (resumable; never touches python/packages).
VENV_DIR="$TARGET_ROOT/python/venv"
VENV_READY="$VENV_DIR/.mirrorsite-venv-ready"
venv_ok() {
  [[ -f "$VENV_READY" && -x "$VENV_DIR/bin/python" ]] &&
    "$VENV_DIR/bin/python" -c "import pip, pypiserver, packaging, importlib_resources, defusedxml" >/dev/null 2>&1
}

if ! venv_ok; then
  update_marker "python" "in_progress"
  mkdir -p "$TARGET_ROOT/python"
  chmod 0750 "$TARGET_ROOT/python"
  rm -rf "$VENV_DIR"
  python3 -m venv --without-pip "$VENV_DIR"
  PIP_WHL=$(find "$BUNDLE_DIR/pypiserver/wheelhouse" -maxdepth 1 -name 'pip-*.whl' | head -n 1)
  [[ -n "$PIP_WHL" ]] || { echo "install.sh: missing pip wheel in wheelhouse" >&2; exit 1; }
  PYTHONPATH="$PIP_WHL" "$VENV_DIR/bin/python" -m pip install \
    --ignore-installed --no-index --find-links="$BUNDLE_DIR/pypiserver/wheelhouse" \
    pip==26.0.1 pypiserver==2.4.2 packaging==26.3 importlib_resources==6.5.2 defusedxml==0.7.1 >/dev/null
  "$VENV_DIR/bin/python" -c "import pip, pypiserver, packaging, importlib_resources, defusedxml"
  printf '%s\n' "$VERSION" > "$VENV_READY"
fi
update_marker "python" "done"

# Step 4: Install Verdaccio 6.10.4 offline (resumable; never touches npm/storage or htpasswd).
NPM_APP="$TARGET_ROOT/npm/app"
NPM_READY="$NPM_APP/.mirrorsite-verdaccio-ready"
verdaccio_ok() {
  [[ -f "$NPM_READY" && -f "$NPM_APP/node_modules/verdaccio/bin/verdaccio" ]] &&
    "$NODE_DIR/bin/node" "$NPM_APP/node_modules/verdaccio/bin/verdaccio" --version >/dev/null 2>&1
}

if ! verdaccio_ok; then
  update_marker "verdaccio" "in_progress"
  mkdir -p "$TARGET_ROOT/npm" "$NPM_APP"
  chmod 0750 "$TARGET_ROOT/npm" "$NPM_APP"
  rm -rf "$NPM_APP/node_modules"
  cp "$BUNDLE_DIR/verdaccio/project/package.json" "$NPM_APP/package.json"
  cp "$BUNDLE_DIR/verdaccio/project/package-lock.json" "$NPM_APP/package-lock.json"
  NPM_ARCH_FLAGS=(--os=linux --cpu=arm64 --libc=glibc)
  if [[ "$ALLOW_HOST_ARCH" -eq 1 ]]; then
    HOST_MACHINE=$(uname -m)
    case "$HOST_MACHINE" in
      x86_64) NPM_ARCH_FLAGS=(--os=linux --cpu=x64 --libc=glibc) ;;
      aarch64) NPM_ARCH_FLAGS=(--os=linux --cpu=arm64 --libc=glibc) ;;
      *) NPM_ARCH_FLAGS=() ;;
    esac
  fi
  (
    cd "$NPM_APP"
    PATH="$NODE_DIR/bin:$PATH" "$NODE_DIR/bin/npm" ci \
      --offline --ignore-scripts --omit=dev "${NPM_ARCH_FLAGS[@]}" \
      --cache="$BUNDLE_DIR/verdaccio/npm-cache" --no-audit --no-fund >/dev/null
  )
  "$NODE_DIR/bin/node" "$NPM_APP/node_modules/verdaccio/bin/verdaccio" --version >/dev/null
  printf '%s\n' "$VERSION" > "$NPM_READY"
fi
update_marker "verdaccio" "done"

# Step 5: Initialize isolated instance directories, credentials, templates, and portal UI.
update_marker "init" "in_progress"
# Both entry points use the same population code, under the lock already held here.
PYTHONPATH="$TARGET_ROOT/app" "$VENV_DIR/bin/python" -B -P - "$EFFECTIVE_CFG" <<'PY'
from pathlib import Path
import sys
from mirrorctl.config import load_config
from mirrorctl.instance import _populate_instance, _replace_managed_file
from mirrorctl.templates import NGINX_UNIT, legacy_nginx_unit, render_templates

try:
    config = load_config(sys.argv[1])
    root = Path(config.root)
    _populate_instance(root, config, refresh_web=True)
    gateway = root / NGINX_UNIT
    current = render_templates(config)[NGINX_UNIT]
    legacy = legacy_nginx_unit(current)
    if current != legacy and gateway.read_bytes() == legacy.encode("utf-8"):
        _replace_managed_file(gateway, current.encode("utf-8"), 0o640)
except (OSError, ValueError) as exc:
    raise SystemExit(f"install.sh: {exc}") from None
print(f"MirrorSite runtime directory ready: {config.root}")
PY
update_marker "init" "done" "completed"

# Step 6: Register units only when requested, using the still-locked instance.
if [[ "$ENABLE_SYSTEMD" -eq 1 ]]; then
  PYTHONPATH="$TARGET_ROOT/app" "$VENV_DIR/bin/python" -B -P - "$EFFECTIVE_CFG" "$SYSTEMD_DIR" <<'PY'
from pathlib import Path
import sys
from mirrorctl.config import load_config
from mirrorctl.instance import _inspect, _replace_managed_file, _write_new
from mirrorctl.templates import NGINX_UNIT, legacy_nginx_unit, render_templates

try:
    config = load_config(sys.argv[1])
    root, unit_dir = Path(config.root), Path(sys.argv[2]).absolute()
    pending = []
    for relative, text in render_templates(config).items():
        if not relative.startswith("deploy/systemd/"):
            continue
        contents = text.encode("utf-8")
        source = root / relative
        if source.read_bytes() != contents:
            raise ValueError(f"{source} differs from this instance's rendered definition")
        target = unit_dir / source.name
        if _inspect(target) is None:
            pending.append((target, contents, None))
        else:
            installed = target.read_bytes()
            if installed == contents:
                continue
            if relative != NGINX_UNIT or installed != legacy_nginx_unit(text).encode("utf-8"):
                raise ValueError(f"refusing to replace systemd unit with a different definition: {target}")
            pending.append((target, contents, installed))

    unit_dir.mkdir(parents=True, exist_ok=True)
    for target, contents, previous in pending:
        if previous is None:
            _write_new(target, contents, 0o644)
        elif target.read_bytes() == previous:
            _replace_managed_file(target, contents, 0o644)
        else:
            raise ValueError(f"systemd unit changed during registration: {target}")
except (OSError, ValueError) as exc:
    raise SystemExit(f"install.sh: {exc}") from None
PY
  if [[ "$SYSTEMD_DIR" == "/etc/systemd/system" ]]; then
    systemctl daemon-reload
    systemctl enable mirror-site-pypi.service mirror-site-npm.service mirror-site-nginx.service
  fi
fi

if [[ "$START_SERVICES" -eq 1 ]]; then
  # mirrorctl start acquires the instance lock itself.
  exec 9<&-
  "$TARGET_ROOT/bin/mirrorctl" start --root "$TARGET_ROOT" --mode "$START_MODE"
  "$TARGET_ROOT/bin/mirrorctl" health --root "$TARGET_ROOT"
fi

echo "MirrorSite v${VERSION} installed successfully into: $TARGET_ROOT"
echo "CLI wrapper: $TARGET_ROOT/bin/mirrorctl"

if [[ "$ENABLE_SYSTEMD" -eq 0 && "$START_SERVICES" -eq 0 ]]; then
  echo "Services were NOT started (default safe mode; existing PoC processes untouched)."
  echo "Next steps in maintenance window:"
  printf '  1. Stop Mirror-PoC if running and verify ports free: bash %q --config %q --require-ports-free\n' \
    "$BUNDLE_DIR/scripts/preflight.sh" "$TARGET_ROOT/config/mirror.json"
  echo "  2. Install systemd units & start MirrorSite (see docs/03-poc-cutover-and-rollback.md)"
fi
