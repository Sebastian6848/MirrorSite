#!/usr/bin/env bash
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1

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
REQUIRE_PORTS_FREE=0
ALLOW_NON_KYLIN=0
ALLOW_HOST_ARCH=0
MIN_DISK_KIB=1048576

NODE_ARM64_TAR="node-v22.23.3-linux-arm64.tar.xz"

usage() {
  cat <<'EOF'
Usage: scripts/preflight.sh [options]

Read-only target environment and bundle preflight check for MirrorSite.
Makes zero filesystem, service, or configuration changes.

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
  --min-disk-kib <kib>     Minimum free disk space in KiB (default: 1048576 = 1 GiB)
  --require-ports-free     Fail even if Mirror-PoC or MirrorSite occupies target ports
  --allow-non-kylin        Allow non-Kylin Linux OS (for development testing)
  --allow-host-arch        Allow non-aarch64 Linux architecture (for development testing)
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
    --min-disk-kib) MIN_DISK_KIB=${2:?missing --min-disk-kib value}; shift 2 ;;
    --require-ports-free) REQUIRE_PORTS_FREE=1; shift ;;
    --allow-non-kylin) ALLOW_NON_KYLIN=1; shift ;;
    --allow-host-arch) ALLOW_HOST_ARCH=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

BUNDLE_DIR=$(cd "$BUNDLE_DIR" && pwd)
[[ -n "$CONFIG_PATH" ]] || CONFIG_PATH="$BUNDLE_DIR/config/mirror.json"

FAILURES=0
WARNINGS=0

pass() { echo "[PASS] $*"; }
warn() { echo "[WARN] $*"; WARNINGS=$((WARNINGS + 1)); }
fail() { echo "[FAIL] $*" >&2; FAILURES=$((FAILURES + 1)); }
info() { echo "[INFO] $*"; }

# 1. Verify bundle checksums strictly read-only.
if [[ -f "$BUNDLE_DIR/manifests/SHA256SUMS" ]]; then
  if (cd "$BUNDLE_DIR" && sha256sum -c manifests/SHA256SUMS --status); then
    pass "Bundle manifests/SHA256SUMS verified"
  else
    fail "Bundle manifests/SHA256SUMS checksum mismatch"
  fi
else
  fail "Missing manifests/SHA256SUMS in $BUNDLE_DIR"
fi

if [[ -f "$BUNDLE_DIR/runtime/SHASUMS256.txt" && -f "$BUNDLE_DIR/runtime/$NODE_ARM64_TAR" ]]; then
  if (cd "$BUNDLE_DIR/runtime" && grep "  $NODE_ARM64_TAR$" SHASUMS256.txt | sha256sum -c --status); then
    pass "Node.js ARM64 archive matches runtime/SHASUMS256.txt"
  else
    fail "Node.js ARM64 archive checksum mismatch against runtime/SHASUMS256.txt"
  fi
else
  fail "Missing Node.js ARM64 archive or SHASUMS256.txt in $BUNDLE_DIR/runtime"
fi

# 2. Check Python 3.11+ and validate effective configuration in memory (zero writes).
if ! command -v python3 >/dev/null; then
  fail "python3 is missing"
  exit 1
fi

PY_VER=$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')
if python3 -c 'import sys, venv; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
  pass "Python $PY_VER with venv support available"
else
  fail "Python 3.11+ with venv module is required (found $PY_VER)"
fi

RESOLVED_LINES=$(PYTHONPATH="$BUNDLE_DIR" python3 -P - "$CONFIG_PATH" \
  "$OPT_ROOT" "$OPT_SITE_NAME" "$OPT_PUBLIC_URL" \
  "$OPT_LISTEN_PORT" "$OPT_PYPI_PORT" "$OPT_NPM_PORT" "$OPT_NGINX_BIN" <<'PY'
import json
import sys
from mirrorctl.config import ConfigError, validate_config

config_path, root, site_name, public_url, listen_port, pypi_port, npm_port, nginx_bin = sys.argv[1:]
try:
    base = json.loads(open(config_path, encoding="utf-8").read())
    if not isinstance(base, dict):
        raise ConfigError("configuration must be a JSON object")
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
except (OSError, ValueError, ConfigError) as exc:
    print(f"CONFIG_ERROR:{exc}", file=sys.stderr)
    raise SystemExit(1)

print(cfg.root)
print(cfg.public_url)
print(cfg.listen_port)
print(cfg.pypi_port)
print(cfg.npm_port)
print(cfg.nginx_binary)
print(cfg.site_name)
PY
) || {
  fail "Invalid MirrorSite configuration"
  exit 1
}

mapfile -t CFG <<< "$RESOLVED_LINES"
TARGET_ROOT="${CFG[0]}"
PUBLIC_URL="${CFG[1]}"
LISTEN_PORT="${CFG[2]}"
PYPI_PORT="${CFG[3]}"
NPM_PORT="${CFG[4]}"
NGINX_BIN="${CFG[5]}"
SITE_NAME="${CFG[6]}"
pass "Configuration valid (site=$SITE_NAME root=$TARGET_ROOT public_url=$PUBLIC_URL)"

# 3. Host identity & network summary for operator confirmation.
HOST_NAME=$(hostname 2>/dev/null || uname -n || echo "unknown")
HOST_IPS=$(python3 - <<'PY'
import subprocess
ips = []
for cmd in (["hostname", "-I"], ["ip", "-o", "-4", "addr", "show"]):
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()
        if cmd[0] == "hostname":
            ips = out.split()
        else:
            for line in out.splitlines():
                parts = line.split()
                if "inet" in parts:
                    ips.append(parts[parts.index("inet") + 1].split("/")[0])
        if ips:
            break
    except Exception:
        pass
print(", ".join(ips) if ips else "unavailable")
PY
)
info "Host identity: hostname=$HOST_NAME, local_ips=[$HOST_IPS], configured public_url=$PUBLIC_URL"

# 4. OS, Architecture, glibc, OpenSSL, Nginx, Disk, Target directory.
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  source /etc/os-release
  OS_ID="${ID:-unknown}"
  OS_VER="${VERSION_ID:-unknown}"
  if [[ "$OS_ID" == "kylin" && "$OS_VER" == v10* ]]; then
    pass "OS verified: $OS_ID $OS_VER"
  elif [[ "$ALLOW_NON_KYLIN" -eq 1 ]]; then
    info "Non-Kylin OS allowed for testing: $OS_ID $OS_VER"
  else
    fail "Expected Kylin V10 (ID=kylin VERSION_ID=v10), got ID=$OS_ID VERSION_ID=$OS_VER"
  fi
else
  if [[ "$ALLOW_NON_KYLIN" -eq 1 ]]; then
    info "Skipping missing /etc/os-release check (--allow-non-kylin)"
  else
    fail "Cannot read /etc/os-release"
  fi
fi

ARCH=$(uname -m)
if [[ "$ARCH" == "aarch64" ]]; then
  pass "Architecture verified: aarch64"
elif [[ "$ALLOW_HOST_ARCH" -eq 1 ]]; then
  info "Host architecture $ARCH allowed for testing (--allow-host-arch)"
else
  fail "Expected aarch64 architecture, got $ARCH"
fi

GLIBC_VER=$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}' || true)
if [[ -n "$GLIBC_VER" ]] && python3 - "$GLIBC_VER" <<'PY'
import sys
parts = tuple(int(x) for x in sys.argv[1].split(".")[:2])
raise SystemExit(0 if parts >= (2, 28) else 1)
PY
then
  pass "glibc verified: $GLIBC_VER (>= 2.28)"
else
  fail "glibc >= 2.28 required (detected: ${GLIBC_VER:-unknown})"
fi

if command -v openssl >/dev/null && printf 'preflight-check\n' | openssl passwd -apr1 -stdin >/dev/null 2>&1; then
  pass "openssl passwd -apr1 available"
else
  fail "openssl with APR1 password hashing support is required"
fi

if [[ -x "$NGINX_BIN" ]]; then
  NGINX_VER=$("$NGINX_BIN" -v 2>&1 | head -n 1 || true)
  pass "Nginx binary executable: $NGINX_BIN ($NGINX_VER)"
else
  fail "Nginx binary missing or not executable: $NGINX_BIN"
fi

DISK_CHECK=$(python3 - "$TARGET_ROOT" "$MIN_DISK_KIB" <<'PY'
import pathlib, subprocess, sys
target = pathlib.Path(sys.argv[1])
min_kib = int(sys.argv[2])
probe = target
while not probe.exists() and probe != probe.parent:
    probe = probe.parent
out = subprocess.check_output(["df", "-Pk", str(probe)], text=True).splitlines()
avail = int(out[1].split()[3])
print(f"{avail}|{1 if avail >= min_kib else 0}|{probe}")
PY
)
IFS='|' read -r DISK_AVAIL DISK_OK DISK_MOUNT <<< "$DISK_CHECK"
if [[ "$DISK_OK" -eq 1 ]]; then
  pass "Disk space sufficient on $DISK_MOUNT: ${DISK_AVAIL} KiB free (>= ${MIN_DISK_KIB} KiB)"
else
  fail "Insufficient disk space on $DISK_MOUNT: ${DISK_AVAIL} KiB free (< ${MIN_DISK_KIB} KiB)"
fi

TARGET_STATUS=$(PYTHONPATH="$BUNDLE_DIR" python3 -P - "$TARGET_ROOT" "$BUNDLE_DIR" <<'PY'
import json, pathlib, sys
from mirrorctl.config import load_config

target = pathlib.Path(sys.argv[1])
bundle = pathlib.Path(sys.argv[2])
if target.is_symlink() or any(p.is_symlink() for p in target.parents):
    print("FAIL:target root or parent contains a symbolic link")
    raise SystemExit(0)
if target.resolve(strict=False).is_relative_to(bundle.resolve(strict=False)):
    print("FAIL:target root must be outside the release bundle")
    raise SystemExit(0)
if not target.exists():
    print("PASS:target root does not exist yet (fresh install)")
    raise SystemExit(0)
if not target.is_dir():
    print("FAIL:target root exists but is not a directory")
    raise SystemExit(0)
entries = list(target.iterdir())
if not entries:
    print("PASS:target root exists and is empty")
    raise SystemExit(0)
marker = target / ".mirrorsite-install.json"
cfg_file = target / "config/mirror.json"
if marker.is_file() and not marker.is_symlink():
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        print(f"PASS:existing MirrorSite install marker detected (status={data.get('status')}, version={data.get('version')})")
        raise SystemExit(0)
    except Exception:
        print("FAIL:corrupted .mirrorsite-install.json marker in non-empty target")
        raise SystemExit(0)
if cfg_file.is_file() and not cfg_file.is_symlink():
    try:
        cfg = load_config(cfg_file)
        if str(cfg.root) == str(target):
            print("PASS:existing initialized MirrorSite instance detected")
            raise SystemExit(0)
    except Exception:
        pass
print("FAIL:target root is an unknown non-empty directory")
PY
)
case "$TARGET_STATUS" in
  PASS:*) pass "${TARGET_STATUS#PASS:}" ;;
  *) fail "${TARGET_STATUS#FAIL:}" ;;
esac

# 5. Read-only port ownership inspection (8082, 18080, 14873).
PORT_REPORT=$(python3 - "$TARGET_ROOT" "$LISTEN_PORT" "$PYPI_PORT" "$NPM_PORT" <<'PY'
import os, pathlib, re, sys

target_root = sys.argv[1]
ports = [("gateway", int(sys.argv[2])), ("pypi", int(sys.argv[3])), ("npm", int(sys.argv[4]))]
proc_root = pathlib.Path(os.environ.get("MIRRORSITE_PROC_ROOT", "/proc"))

def listen_inodes(port):
    inodes = set()
    for table in ("tcp", "tcp6"):
        path = proc_root / "net" / table
        if not path.exists():
            continue
        for line in path.read_text(encoding="ascii", errors="ignore").splitlines()[1:]:
            fields = line.split()
            if len(fields) < 10:
                continue
            _, _, hex_port = fields[1].partition(":")
            if fields[3] == "0A" and int(hex_port, 16) == port:
                inodes.add(fields[9])
    return inodes

def socket_owners(inodes):
    owners = []
    unreadable = False
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except PermissionError:
            unreadable = True
            continue
        except OSError:
            continue
        matched = False
        for fd in fds:
            try:
                link = os.readlink(fd)
            except OSError:
                continue
            m = re.fullmatch(r"socket:\[(\d+)\]", link)
            if m and m.group(1) in inodes:
                matched = True
                break
        if matched:
            try:
                cmd = " ".join((entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")).strip()
            except OSError:
                cmd = ""
            try:
                exe = os.readlink(entry / "exe")
            except OSError:
                exe = ""
            try:
                cwd = os.readlink(entry / "cwd")
            except OSError:
                cwd = ""
            owners.append((int(entry.name), cmd, exe, cwd))
    return owners, unreadable

for label, port in ports:
    inodes = listen_inodes(port)
    if not inodes:
        print(f"FREE|{label}|{port}|free")
        continue
    owners, unreadable = socket_owners(inodes)
    if not owners:
        if unreadable:
            print(f"UNPRIVILEGED|{label}|{port}|occupied but process inspection requires elevated privileges")
        else:
            print(f"UNKNOWN|{label}|{port}|occupied by unidentified socket inode")
        continue
    summary = "; ".join(f"pid={pid} cmd={cmd or exe}" for pid, cmd, exe, _ in owners)
    joined = " ".join(f"{cmd} {exe} {cwd}" for _, cmd, exe, cwd in owners)
    if "/data/mirror-poc" in joined or "mirror-poc" in joined:
        print(f"POC|{label}|{port}|{summary}")
    elif target_root in joined:
        print(f"MIRRORSITE|{label}|{port}|{summary}")
    else:
        print(f"UNKNOWN|{label}|{port}|{summary}")
PY
)

while IFS='|' read -r status label port detail; do
  case "$status" in
    FREE)
      pass "Port $port ($label) is free"
      ;;
    POC)
      if [[ "$REQUIRE_PORTS_FREE" -eq 1 ]]; then
        fail "Port $port ($label) is still occupied by Mirror-PoC ($detail)"
      else
        warn "Port $port ($label) is occupied by Mirror-PoC ($detail); stop PoC in maintenance window before starting MirrorSite"
      fi
      ;;
    MIRRORSITE)
      if [[ "$REQUIRE_PORTS_FREE" -eq 1 ]]; then
        fail "Port $port ($label) is currently occupied by MirrorSite ($detail)"
      else
        warn "Port $port ($label) is occupied by this MirrorSite instance ($detail)"
      fi
      ;;
    UNPRIVILEGED)
      fail "Port $port ($label): $detail"
      ;;
    *)
      fail "Port $port ($label) is occupied by an unknown process ($detail)"
      ;;
  esac
done <<< "$PORT_REPORT"

echo "---"
echo "Preflight summary: failures=$FAILURES warnings=$WARNINGS"
if [[ "$FAILURES" -gt 0 ]]; then
  exit 1
fi
exit 0
