#!/usr/bin/env bash
set -euo pipefail

ROOT="/data/mirror-site"
PUBLIC_URL_OVERRIDE=""
SMOKE_CLIENT=0
PIP_PYTHON=""
NODE_BIN=""

usage() {
  cat <<'EOF'
Usage: scripts/verify_deployment.sh [options]

Non-destructive deployment verification for a running MirrorSite instance.

Options:
  --root <dir>         Installed MirrorSite root directory (default: /data/mirror-site)
  --public-url <url>   Override public URL (defaults to <root>/config/mirror.json)
  --smoke-client       Run isolated empty-cache pip and npm smoke installs (requires minimal test batch imported)
  --pip-python <path>  Python executable with pip for --smoke-client (defaults to <root>/python/venv/bin/python)
  --node-bin <dir>     Directory with node and npm for --smoke-client (defaults to <root>/runtime/node22/bin)
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) ROOT=${2:?missing --root value}; shift 2 ;;
    --public-url) PUBLIC_URL_OVERRIDE=${2:?missing --public-url value}; shift 2 ;;
    --smoke-client) SMOKE_CLIENT=1; shift ;;
    --pip-python) PIP_PYTHON=${2:?missing --pip-python value}; shift 2 ;;
    --node-bin) NODE_BIN=${2:?missing --node-bin value}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

ROOT=$(cd "$ROOT" && pwd)
MIRRORCTL="$ROOT/bin/mirrorctl"
[[ -x "$MIRRORCTL" ]] || { echo "Missing executable CLI wrapper: $MIRRORCTL" >&2; exit 1; }
[[ -n "$PIP_PYTHON" ]] || PIP_PYTHON="$ROOT/python/venv/bin/python"
[[ -n "$NODE_BIN" ]] || NODE_BIN="$ROOT/runtime/node22/bin"
PY_APP="$ROOT/python/venv/bin/python"

for cmd in curl "$PY_APP"; do
  command -v "$cmd" >/dev/null || { echo "Missing required command: $cmd" >&2; exit 1; }
done

CFG_LINES=$(PYTHONPATH="$ROOT/app" "$PY_APP" -B - "$ROOT/config/mirror.json" "$PUBLIC_URL_OVERRIDE" <<'PY'
import sys
from urllib.parse import urlsplit
from mirrorctl.config import load_config

cfg = load_config(sys.argv[1])
origin = (sys.argv[2] or cfg.public_url).rstrip("/")
host = urlsplit(origin).hostname or ""
print(origin)
print(host)
print(cfg.pypi_prefix)
print(cfg.npm_prefix)
PY
)
mapfile -t CFG <<< "$CFG_LINES"
ORIGIN="${CFG[0]}"
TRUSTED_HOST="${CFG[1]}"
PYPI_PREFIX="${CFG[2]}"
NPM_PREFIX="${CFG[3]}"

echo "[1/5] Checking service status and health..."
"$MIRRORCTL" status --root "$ROOT" >/dev/null
"$MIRRORCTL" health --root "$ROOT" >/dev/null
echo "[PASS] mirrorctl status and health OK"

echo "[2/5] Checking static portal and sanitized inventory..."
CURL=(curl --noproxy '*' --max-time 15 -sS)
for path in "/" "/styles.css" "/app.js"; do
  code=$("${CURL[@]}" -o /dev/null -w '%{http_code}' "${ORIGIN}${path}")
  [[ "$code" == "200" ]] || { echo "Expected 200 for ${path}, got ${code}" >&2; exit 1; }
done

WORK=$(mktemp -d)
cleanup() {
  rm -rf "$WORK"
}
trap cleanup EXIT

code=$("${CURL[@]}" -o "$WORK/site.json" -w '%{http_code}' "${ORIGIN}/site.json")
[[ "$code" == "200" ]] || { echo "Expected 200 for /site.json, got $code" >&2; exit 1; }
PYTHONPATH="$ROOT/app" "$PY_APP" -B - "$WORK/site.json" "$ROOT/config/mirror.json" <<'PY'
import json, pathlib, sys
from mirrorctl.config import load_config

config = load_config(sys.argv[2])
expected = {key: getattr(config, key) for key in ("site_name", "public_url", "pypi_prefix", "npm_prefix")}
if json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")) != expected:
    raise SystemExit("/site.json differs from the instance's public settings or contains extra fields")
PY

inv_code=$("${CURL[@]}" -o "$WORK/inventory.json" -w '%{http_code}' "${ORIGIN}/inventory.json")
if [[ "$inv_code" == "200" ]]; then
  "$PY_APP" - "$WORK/inventory.json" "$ROOT" <<'PY'
import json, pathlib, sys
raw = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
root = sys.argv[2]
for forbidden in (root, "127.0.0.1", "private/", "htpasswd", "mirror-import"):
    if forbidden in raw:
        raise SystemExit(f"Forbidden sensitive string leaked in /inventory.json: {forbidden}")
data = json.loads(raw)
py_counts = data["repositories"]["python"]["counts"]
npm_counts = data["repositories"]["npm"]["counts"]
print(f"[PASS] /inventory.json sanitized OK (python={py_counts}, npm={npm_counts})")
PY
elif [[ "$inv_code" == "404" && "$SMOKE_CLIENT" -eq 0 ]]; then
  echo "[WARN] /inventory.json returned HTTP $inv_code (run '$MIRRORCTL rebuild-index --root $ROOT' after importing packages)"
else
  echo "Expected 200 for /inventory.json, got $inv_code. Run mirrorctl rebuild-index after importing packages." >&2
  exit 1
fi

echo "[3/5] Checking offline 404 and read-only 405 boundaries..."
for missing in "${PYPI_PREFIX}/simple/mirror-site-absent/" "${NPM_PREFIX}/mirror-site-absent"; do
  code=$("${CURL[@]}" -o /dev/null -w '%{http_code}' "${ORIGIN}${missing}")
  [[ "$code" == "404" ]] || { echo "Expected 404 for ${missing}, got ${code}" >&2; exit 1; }
done
for method in POST PUT DELETE PATCH; do
  for route in "/" "${PYPI_PREFIX}/" "${NPM_PREFIX}/mirror-site-absent"; do
    code=$("${CURL[@]}" -o /dev/null -w '%{http_code}' -X "$method" "${ORIGIN}${route}")
    [[ "$code" == "405" ]] || { echo "Expected 405 for ${method} ${route}, got ${code}" >&2; exit 1; }
  done
done
echo "[PASS] Offline 404 and public write-guard 405 verified"

echo "[4/5] Checking real repository inventory and import history..."
"$MIRRORCTL" inventory --root "$ROOT" >/dev/null
"$MIRRORCTL" history --root "$ROOT" >/dev/null
echo "[PASS] mirrorctl inventory and history OK"

if [[ "$SMOKE_CLIENT" -eq 1 ]]; then
  echo "[5/5] Running isolated empty-cache client smoke installs..."
  mkdir -p "$WORK/py-target" "$WORK/npm-client" "$WORK/npm-cache" "$WORK/client-home"
  env -i PATH="$PATH" HOME="$WORK/client-home" LC_ALL=C PIP_CONFIG_FILE=/dev/null \
    "$PIP_PYTHON" -m pip --isolated --disable-pip-version-check install \
    --no-cache-dir --only-binary=:all: --ignore-installed --report "$WORK/pip-report.json" \
    --target "$WORK/py-target" --index-url "${ORIGIN}${PYPI_PREFIX}/simple/" \
    --trusted-host "$TRUSTED_HOST" mirror-smoke-cli==1.2.0 >/dev/null
  "$PY_APP" - "$WORK/pip-report.json" "${ORIGIN}${PYPI_PREFIX}/packages/" <<'PY'
import json, pathlib, sys

report = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
expected = {"mirror-smoke-cli", "mirror-smoke-app", "mirror-smoke-core"}
installed = {item["metadata"]["name"] for item in report["install"]}
if installed != expected or not all(
    item["download_info"]["url"].startswith(sys.argv[2]) for item in report["install"]
):
    raise SystemExit("pip smoke install did not fetch the complete dependency chain from MirrorSite")
PY
  PY_VAL=$(PYTHONPATH="$WORK/py-target" "$PY_APP" -S -c 'import mirror_smoke_cli; print(mirror_smoke_cli.VALUE)')
  [[ "$PY_VAL" == "core-1.0.0+app-1.0.0+cli-1.2.0" ]] || {
    echo "Unexpected mirror-smoke-cli output: $PY_VAL" >&2
    exit 1
  }

  (
    cd "$WORK/npm-client"
    printf '{"name":"smoke-verify","version":"1.0.0","private":true}\n' > package.json
    env -i PATH="$NODE_BIN:$PATH" HOME="$WORK/client-home" LC_ALL=C "$NODE_BIN/npm" install \
      --globalconfig /dev/null --no-update-notifier \
      --cache "$WORK/npm-cache" --fetch-retries=0 \
      --registry "${ORIGIN}${NPM_PREFIX}/" --ignore-scripts --no-fund --no-audit \
      @mirrorsite/smoke-scoped@1.0.0 >/dev/null
    NPM_VAL=$(env -i PATH="$NODE_BIN:$PATH" HOME="$WORK/client-home" LC_ALL=C \
      "$NODE_BIN/node" -e 'console.log(JSON.stringify(require("@mirrorsite/smoke-scoped")))')
    [[ "$NPM_VAL" == '{"base":"1.0.0","kit":"1.1.0","scoped":"1.0.0"}' ]] || {
      echo "Unexpected @mirrorsite/smoke-scoped output: $NPM_VAL" >&2
      exit 1
    }
    "$PY_APP" - "$WORK/npm-client/package-lock.json" "${ORIGIN}${NPM_PREFIX}/" <<'PY'
import json, sys
lock = json.loads(open(sys.argv[1], encoding="utf-8").read())
prefix = sys.argv[2]
for pkg_path, entry in lock.get("packages", {}).items():
    if pkg_path and not entry.get("resolved", "").startswith(prefix):
        raise SystemExit(f"Unexpected resolved source for {pkg_path}: {entry.get('resolved')}")
PY
  )
  echo "[PASS] Isolated pip and npm smoke client verification succeeded"
else
  echo "[5/5] Skipped client smoke install (pass --smoke-client after importing minimal test batch)"
fi

echo "Deployment verification completed successfully for $ROOT ($ORIGIN)"
