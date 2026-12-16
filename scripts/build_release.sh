#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
VERSION=$(tr -d '[:space:]' < "$ROOT/VERSION")
OUT="$ROOT/dist"
BOOTSTRAP_ARCHIVE=""
BOOTSTRAP_DIR=""
BUILD_NODE_BIN=""
SKIP_MINIMAL_BATCH=0

NODE_VERSION="22.23.3"
VERDACCIO_VERSION="6.10.4"
PYPISERVER_VERSION="2.4.2"
PIP_VERSION="26.0.1"
PACKAGING_VERSION="26.3"
IMPORTLIB_RESOURCES_VERSION="6.5.2"
DEFUSEDXML_VERSION="0.7.1"
NODE_ARM64_TAR="node-v${NODE_VERSION}-linux-arm64.tar.xz"

usage() {
  cat <<'EOF'
Usage: scripts/build_release.sh [options]

Build the MirrorSite offline server release bundle and minimal test incremental batch.

Options:
  --output-dir <dir>         Output directory (default: dist/)
  --bootstrap-archive <tar>  Reuse a verified mirror-bootstrap-v1.tar.gz offline archive
  --bootstrap-dir <dir>      Reuse a verified unpacked bootstrap directory
  --build-node-bin <dir>     Host bin/ directory containing node & npm for offline verification
  --skip-minimal-batch       Skip building mirror-test-minimal-v<VERSION>.tar.gz
  -h, --help                 Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output-dir)
      OUT=${2:?missing --output-dir value}
      shift 2
      ;;
    --bootstrap-archive)
      BOOTSTRAP_ARCHIVE=${2:?missing --bootstrap-archive value}
      shift 2
      ;;
    --bootstrap-dir)
      BOOTSTRAP_DIR=${2:?missing --bootstrap-dir value}
      shift 2
      ;;
    --build-node-bin)
      BUILD_NODE_BIN=${2:?missing --build-node-bin value}
      shift 2
      ;;
    --skip-minimal-batch)
      SKIP_MINIMAL_BATCH=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -n "$BOOTSTRAP_ARCHIVE" && -n "$BOOTSTRAP_DIR" ]]; then
  echo "Use only one of --bootstrap-archive or --bootstrap-dir" >&2
  exit 1
fi

for cmd in tar sha256sum python3 xz; do
  command -v "$cmd" >/dev/null || { echo "Missing required command: $cmd" >&2; exit 1; }
done

RELEASE_NAME="mirror-server-v${VERSION}"
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
STAGE="$OUT/$RELEASE_NAME"
ARCHIVE="$OUT/$RELEASE_NAME.tar.gz"
SIDECAR="$ARCHIVE.sha256"

if [[ -e "$STAGE" || -e "$ARCHIVE" || -e "$SIDECAR" ]]; then
  echo "Output already exists in $OUT ($RELEASE_NAME); move or remove existing artifacts before rebuilding" >&2
  exit 1
fi

WORK=$(mktemp -d "$OUT/.build-release-XXXXXX")
cleanup() {
  rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$STAGE"
mkdir -p \
  "$STAGE/mirrorctl" \
  "$STAGE/config" \
  "$STAGE/deploy/systemd" \
  "$STAGE/web" \
  "$STAGE/scripts" \
  "$STAGE/docs" \
  "$STAGE/runtime" \
  "$STAGE/pypiserver/wheelhouse" \
  "$STAGE/verdaccio/project" \
  "$STAGE/verdaccio/npm-cache" \
  "$STAGE/manifests"

# Copy tracked source, templates, portal UI, scripts, and docs without test artifacts or secrets.
cp "$ROOT/VERSION" "$STAGE/VERSION"
find "$ROOT/mirrorctl" -maxdepth 1 -type f -name '*.py' -exec cp {} "$STAGE/mirrorctl/" \;
cp "$ROOT/config/mirror.json" "$ROOT/config/nginx.conf.template" "$ROOT/config/verdaccio.yaml.template" "$STAGE/config/"
cp "$ROOT/deploy/systemd/"*.service.template "$STAGE/deploy/systemd/"
cp "$ROOT/web/index.html" "$ROOT/web/styles.css" "$ROOT/web/app.js" "$STAGE/web/"
cp \
  "$ROOT/scripts/preflight.sh" \
  "$ROOT/scripts/install.sh" \
  "$ROOT/scripts/verify_deployment.sh" \
  "$ROOT/scripts/convert_poc.py" \
  "$ROOT/scripts/build_minimal_test_batch.py" \
  "$ROOT/scripts/README.md" \
  "$STAGE/scripts/"
chmod 0755 "$STAGE/scripts/preflight.sh" "$STAGE/scripts/install.sh" "$STAGE/scripts/verify_deployment.sh"
if compgen -G "$ROOT/docs/*.md" >/dev/null; then
  cp "$ROOT/docs/"*.md "$STAGE/docs/"
fi

resolve_build_node() {
  if [[ -n "$BUILD_NODE_BIN" ]]; then
    [[ -x "$BUILD_NODE_BIN/node" && -x "$BUILD_NODE_BIN/npm" ]] || {
      echo "Invalid --build-node-bin: $BUILD_NODE_BIN" >&2
      exit 1
    }
    echo "$BUILD_NODE_BIN"
    return
  fi
  local poc_node="$ROOT/../Mirror-PoC/dist/.build-tools/node/bin"
  if [[ -x "$poc_node/node" && -x "$poc_node/npm" ]]; then
    echo "$poc_node"
    return
  fi
  if command -v node >/dev/null && command -v npm >/dev/null; then
    dirname "$(command -v node)"
    return
  fi
  echo ""
}

verify_bootstrap_dir() {
  local dir=$1
  [[ -f "$dir/manifests/SHA256SUMS" ]] || { echo "Bootstrap missing manifests/SHA256SUMS: $dir" >&2; exit 1; }
  (cd "$dir" && sha256sum -c manifests/SHA256SUMS --status) || {
    echo "Bootstrap manifests/SHA256SUMS verification failed in $dir" >&2
    exit 1
  }
  [[ -f "$dir/node/$NODE_ARM64_TAR" && -f "$dir/node/SHASUMS256.txt" ]] || {
    echo "Bootstrap missing Node ARM64 artifacts in $dir/node" >&2
    exit 1
  }
  (cd "$dir/node" && grep "  $NODE_ARM64_TAR$" SHASUMS256.txt | sha256sum -c --status) || {
    echo "Node SHASUMS256.txt verification failed in $dir/node" >&2
    exit 1
  }
}

populate_from_bootstrap() {
  local dir=$1
  verify_bootstrap_dir "$dir"
  cp "$dir/node/$NODE_ARM64_TAR" "$STAGE/runtime/$NODE_ARM64_TAR"
  cp "$dir/node/SHASUMS256.txt" "$STAGE/runtime/SHASUMS256.txt"

  for whl in \
    "pip-${PIP_VERSION}-py3-none-any.whl" \
    "pypiserver-${PYPISERVER_VERSION}-py3-none-any.whl" \
    "packaging-${PACKAGING_VERSION}-py3-none-any.whl" \
    "importlib_resources-${IMPORTLIB_RESOURCES_VERSION}-py3-none-any.whl" \
    "defusedxml-${DEFUSEDXML_VERSION}-py2.py3-none-any.whl"; do
    [[ -f "$dir/pypiserver/wheelhouse/$whl" ]] || {
      echo "Bootstrap missing required wheel: $whl" >&2
      exit 1
    }
    cp "$dir/pypiserver/wheelhouse/$whl" "$STAGE/pypiserver/wheelhouse/$whl"
  done

  cp "$dir/verdaccio/project/package.json" "$STAGE/verdaccio/project/package.json"
  cp "$dir/verdaccio/project/package-lock.json" "$STAGE/verdaccio/project/package-lock.json"
  cp -a "$dir/verdaccio/npm-cache/." "$STAGE/verdaccio/npm-cache/"
  rm -rf "$STAGE/verdaccio/npm-cache/_logs"
  if [[ -f "$dir/manifests/verdaccio-dependency-tree.json" ]]; then
    cp "$dir/manifests/verdaccio-dependency-tree.json" "$STAGE/manifests/verdaccio-dependency-tree.json"
  fi
}

populate_online() {
  command -v curl >/dev/null || { echo "Online build requires curl" >&2; exit 1; }
  local host_arch
  host_arch=$(uname -m)
  local base_url="https://nodejs.org/download/release/v${NODE_VERSION}"
  local build_tools="$WORK/build-tools"
  mkdir -p "$build_tools"

  curl -fL --retry 3 "$base_url/SHASUMS256.txt" -o "$STAGE/runtime/SHASUMS256.txt"
  curl -fL --retry 3 "$base_url/$NODE_ARM64_TAR" -o "$STAGE/runtime/$NODE_ARM64_TAR"
  (cd "$STAGE/runtime" && grep "  $NODE_ARM64_TAR$" SHASUMS256.txt | sha256sum -c --status)

  local node_bin
  node_bin=$(resolve_build_node)
  if [[ -z "$node_bin" ]]; then
    local host_node_arch="x64"
    [[ "$host_arch" == "aarch64" ]] && host_node_arch="arm64"
    local host_tar="node-v${NODE_VERSION}-linux-${host_node_arch}.tar.xz"
    curl -fL --retry 3 "$base_url/$host_tar" -o "$build_tools/$host_tar"
    (cd "$STAGE/runtime" && grep "  $host_tar$" SHASUMS256.txt > "$build_tools/$host_tar.sha256")
    (cd "$build_tools" && sha256sum -c "$host_tar.sha256" --status)
    mkdir -p "$build_tools/node"
    tar -xJf "$build_tools/$host_tar" -C "$build_tools/node" --strip-components=1
    node_bin="$build_tools/node/bin"
  fi

  if python3 -m pip --version >/dev/null 2>&1; then
    python3 -m pip download --only-binary=:all: --dest "$build_tools" "pip==${PIP_VERSION}"
  else
    python3 - "$PIP_VERSION" "$build_tools" <<'PY'
import hashlib, json, pathlib, sys, urllib.request
version, dest = sys.argv[1], pathlib.Path(sys.argv[2])
with urllib.request.urlopen(f"https://pypi.org/pypi/pip/{version}/json", timeout=30) as resp:
    meta = json.load(resp)
for entry in meta["urls"]:
    if entry["packagetype"] == "bdist_wheel" and entry["filename"].endswith("-py3-none-any.whl"):
        target = dest / entry["filename"]
        with urllib.request.urlopen(entry["url"], timeout=60) as dl:
            data = dl.read()
        if hashlib.sha256(data).hexdigest() != entry["digests"]["sha256"]:
            raise SystemExit("Downloaded pip wheel SHA256 mismatch")
        target.write_bytes(data)
        break
else:
    raise SystemExit("No matching pip wheel found on PyPI")
PY
  fi
  local resolved_pip
  resolved_pip=$(find "$build_tools" -maxdepth 1 -name 'pip-*.whl' | head -n 1)
  PYTHONPATH="$resolved_pip" python3 -m pip download \
    --only-binary=:all: --platform any --implementation py --python-version 3.11 --abi none \
    --dest "$STAGE/pypiserver/wheelhouse" \
    "pypiserver==${PYPISERVER_VERSION}" \
    "pip==${PIP_VERSION}" \
    "packaging==${PACKAGING_VERSION}" \
    "importlib-resources==${IMPORTLIB_RESOURCES_VERSION}" \
    "defusedxml==${DEFUSEDXML_VERSION}"

  printf '{"name":"mirrorsite-verdaccio","version":"%s","private":true,"dependencies":{"verdaccio":"%s"}}\n' \
    "$VERSION" "$VERDACCIO_VERSION" > "$STAGE/verdaccio/project/package.json"
  (
    export PATH="$node_bin:$PATH"
    export npm_config_cache="$STAGE/verdaccio/npm-cache"
    export npm_config_audit=false npm_config_fund=false npm_config_update_notifier=false
    cd "$STAGE/verdaccio/project"
    npm install --package-lock-only --ignore-scripts --omit=dev --os=linux --cpu=arm64 --libc=glibc
    npm ci --ignore-scripts --omit=dev --os=linux --cpu=arm64 --libc=glibc
    npm ls --omit=dev --all --json > "$STAGE/manifests/verdaccio-dependency-tree.json"
    rm -rf node_modules
  )
  rm -rf "$STAGE/verdaccio/npm-cache/_logs"
  BUILD_NODE_BIN="$node_bin"
}

if [[ -n "$BOOTSTRAP_ARCHIVE" ]]; then
  BOOTSTRAP_ARCHIVE=$(cd "$(dirname "$BOOTSTRAP_ARCHIVE")" && pwd)/$(basename "$BOOTSTRAP_ARCHIVE")
  if [[ -f "${BOOTSTRAP_ARCHIVE}.sha256" ]]; then
    (cd "$(dirname "$BOOTSTRAP_ARCHIVE")" && sha256sum -c "$(basename "${BOOTSTRAP_ARCHIVE}.sha256")" --status)
  fi
  tar -xzf "$BOOTSTRAP_ARCHIVE" -C "$WORK"
  extracted=$(find "$WORK" -mindepth 1 -maxdepth 1 -type d | head -n 1)
  [[ -n "$extracted" ]] || { echo "Failed to extract bootstrap archive" >&2; exit 1; }
  populate_from_bootstrap "$extracted"
elif [[ -n "$BOOTSTRAP_DIR" ]]; then
  BOOTSTRAP_DIR=$(cd "$BOOTSTRAP_DIR" && pwd)
  populate_from_bootstrap "$BOOTSTRAP_DIR"
else
  populate_online
fi

# Verify Node ARM64 checksum inside the staged release.
(cd "$STAGE/runtime" && grep "  $NODE_ARM64_TAR$" SHASUMS256.txt | sha256sum -c --status)

# Verify Verdaccio offline npm ci works strictly offline from the staged npm-cache.
NODE_BIN=$(resolve_build_node)
[[ -n "$NODE_BIN" ]] || {
  echo "No build-host node/npm found to verify Verdaccio offline cache (pass --build-node-bin)" >&2
  exit 1
}
VERIFY_NPM="$WORK/verify-verdaccio"
mkdir -p "$VERIFY_NPM"
cp "$STAGE/verdaccio/project/package.json" "$STAGE/verdaccio/project/package-lock.json" "$VERIFY_NPM/"
(
  export PATH="$NODE_BIN:$PATH"
  export npm_config_audit=false npm_config_fund=false npm_config_update_notifier=false
  cd "$VERIFY_NPM"
  npm ci --offline --ignore-scripts --omit=dev --os=linux --cpu=arm64 --libc=glibc --cache="$STAGE/verdaccio/npm-cache" >/dev/null
  npm ls verdaccio --depth=0 >/dev/null
)
rm -rf "$STAGE/verdaccio/npm-cache/_logs"

# Verify wheelhouse offline contents include all required wheels.
for prefix in pip pypiserver packaging importlib_resources defusedxml; do
  compgen -G "$STAGE/pypiserver/wheelhouse/${prefix}-*.whl" >/dev/null || {
    echo "Missing wheelhouse package: $prefix" >&2
    exit 1
  }
done

cat > "$STAGE/manifests/versions.txt" <<EOF
MirrorSite ${VERSION}
Node.js ${NODE_VERSION} (linux-arm64)
Verdaccio ${VERDACCIO_VERSION}
pypiserver ${PYPISERVER_VERSION}
pip ${PIP_VERSION}
packaging ${PACKAGING_VERSION}
importlib_resources ${IMPORTLIB_RESOURCES_VERSION}
defusedxml ${DEFUSEDXML_VERSION}
EOF

cat > "$STAGE/manifests/sources.txt" <<EOF
Node.js: https://nodejs.org/download/release/v${NODE_VERSION}/${NODE_ARM64_TAR}
Verdaccio: https://registry.npmjs.org/verdaccio/-/verdaccio-${VERDACCIO_VERSION}.tgz
pypiserver: https://pypi.org/project/pypiserver/${PYPISERVER_VERSION}/
EOF

# Generate and verify full-bundle SHA256SUMS.
(
  cd "$STAGE"
  find . -type f ! -path './manifests/SHA256SUMS' | sed 's|^\./||' | LC_ALL=C sort | xargs -d '\n' sha256sum > manifests/SHA256SUMS
  sha256sum -c manifests/SHA256SUMS --status
)

tar -C "$OUT" -czf "$ARCHIVE" "$RELEASE_NAME"
(cd "$OUT" && sha256sum "$RELEASE_NAME.tar.gz" > "$RELEASE_NAME.tar.gz.sha256")

if [[ "$SKIP_MINIMAL_BATCH" -eq 0 ]]; then
  PACKAGING_WHL=$(find "$STAGE/pypiserver/wheelhouse" -maxdepth 1 -name 'packaging-*.whl' | head -n 1)
  PYTHONPATH="$PACKAGING_WHL${PYTHONPATH:+:$PYTHONPATH}" \
    python3 "$ROOT/scripts/build_minimal_test_batch.py" --output-dir "$OUT"
fi

rm -rf "$STAGE"

echo "Built release bundle: $ARCHIVE"
echo "Checksum sidecar:     $SIDECAR"
