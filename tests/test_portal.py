"""Tests for the pure-offline ES5 portal, initialization sync, and live gateway behavior."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mirrorctl.config import validate_config
from tests.gateway_fixture import DIST, NODE, PROJECT, request, runtime
from tests.test_phase3_integration import ManagedGateway


WEB_DIR = PROJECT / "web"

FORBIDDEN_ES6_PATTERNS = (
    (r"\b(?:let|const|class|async|await)\b", "ES6+ keyword"),
    (r"=>", "arrow function"),
    (r"`", "template literal"),
    (r"\bfetch\s*\(", "fetch API"),
    (r"\bPromise\b", "Promise API"),
    (r"\bURLSearchParams\b", "URLSearchParams API"),
    (r"\.\s*(?:includes|startsWith|endsWith|find|findIndex)\s*\(", "ES6+ Array/String method"),
    (r"\bObject\.(?:assign|entries|values)\b", "ES6+ Object helper"),
)


def _node_bin() -> Path:
    return runtime("NODE", NODE / "bin/node", "node")


class PortalStaticComplianceTests(unittest.TestCase):
    def test_portal_has_no_external_network_assets(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

        self.assertNotRegex(html, r'(?i)<(?:script|link|img|iframe)[^>]+(?:src|href)\s*=\s*["\']https?://')
        self.assertNotRegex(html, r'(?i)favicon\.ico')
        self.assertNotRegex(css, r'(?i)@import|https?://')
        self.assertNotIn("MirrorSite", "")
        self.assertIn("MirrorSite", html)
        self.assertIn("--trusted-host", html)
        self.assertIn("缺包反馈指引", html)
        self.assertIn("包项目数", html)
        self.assertIn("版本数", html)
        self.assertIn("文件数", html)
        # Only allowed http:// literal in app.js is the offline default origin constant.
        urls = re.findall(r"https?://[^\s\"']+", js)
        self.assertEqual(urls, ["http://10.113.108.211:8082"])

    def test_portal_javascript_is_strict_es5_and_ie11_safe(self):
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        for pattern, description in FORBIDDEN_ES6_PATTERNS:
            with self.subTest(feature=description):
                self.assertNotRegex(js, pattern, f"Disallowed non-ES5 construct ({description})")

        node = _node_bin()
        result = subprocess.run([str(node), "--check", str(WEB_DIR / "app.js")],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_portal_js_runtime_search_stats_copy_fallback_and_degradation(self):
        node = _node_bin()
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

class TextNode {
  constructor(text) { this.nodeType = 3; this.textContent = String(text); }
}
class Element {
  constructor(tag, id) {
    this.tagName = tag.toUpperCase();
    this.id = id || '';
    this.className = '';
    this.attributes = {};
    this.children = [];
    this.listeners = {};
    this.style = {};
    this.value = '';
    this._text = '';
  }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; }
  appendChild(child) { this.children.push(child); return child; }
  removeChild(child) { this.children = this.children.filter(c => c !== child); }
  get firstChild() { return this.children[0] || null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatch(ev) { (this.listeners[ev] || []).forEach(fn => fn({ target: this })); }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this.children.map(c => c.textContent).join('');
  }
  set textContent(v) { this.children = []; this._text = String(v); }
  focus() {}
  select() { this.selected = true; }
  setSelectionRange(a, b) { this.range = [a, b]; }
  getElementsByTagName(tag) {
    const out = [];
    const want = tag.toUpperCase();
    const walk = (n) => {
      for (const c of n.children) {
        if (c instanceof Element) {
          if (c.tagName === want) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
}

function runScenario(responses, options = {}) {
  const byId = {};
  const body = new Element('body');
  const ids = [
    'site-title', 'origin-text', 'pypi-endpoint-link', 'npm-endpoint-link',
    'inventory-banner', 'generated-at',
    'stat-total-projects', 'stat-total-versions', 'stat-total-files',
    'stat-pypi-projects', 'stat-pypi-versions', 'stat-pypi-files',
    'stat-npm-projects', 'stat-npm-versions', 'stat-npm-files',
    'search-summary', 'repo-filters', 'search-input', 'clear-search',
    'package-list', 'load-more-wrap', 'load-more-btn', 'empty-state',
    'copy-feedback', 'cmd-pip-install', 'cmd-pip-linux', 'cmd-pip-win',
    'cmd-npm-install', 'cmd-npm-config', 'cmd-npm-rc'
  ];
  for (const id of ids) {
    const tag = id.includes('btn') || id === 'clear-search' ? 'button' : (id === 'search-input' ? 'input' : 'div');
    const el = new Element(tag, id);
    byId[id] = el;
    body.appendChild(el);
  }
  for (const repo of ['all', 'python', 'npm']) {
    const btn = new Element('button');
    btn.className = repo === 'all' ? 'filter-btn is-active' : 'filter-btn';
    btn.setAttribute('data-repo', repo);
    byId['repo-filters'].appendChild(btn);
  }
  const pipCopy = new Element('button');
  pipCopy.className = 'btn copy-btn';
  pipCopy.setAttribute('data-copy-target', 'cmd-pip-install');
  pipCopy.textContent = '复制';
  body.appendChild(pipCopy);

  let selectedRangeUsed = false;
  const document = {
    readyState: 'complete',
    title: '',
    body,
    getElementById: (id) => byId[id] || null,
    getElementsByTagName: (tag) => body.getElementsByTagName(tag),
    createElement: (tag) => new Element(tag),
    createTextNode: (t) => new TextNode(t),
    createRange: () => ({ selectNodeContents() { selectedRangeUsed = true; } }),
    execCommand: () => Boolean(options.execCopyOk),
    addEventListener: () => {},
  };
  class FakeXHR {
    open(method, url) { this.url = url; this.readyState = 1; }
    send() {
      const resp = responses[this.url] || { status: 404, body: '' };
      this.status = resp.status;
      this.responseText = resp.body;
      this.readyState = 4;
      if (this.onreadystatechange) this.onreadystatechange();
    }
  }
  const windowObj = {
    location: { protocol: 'http:', host: options.host || '10.113.108.211:8082' },
    isSecureContext: false,
    getSelection: () => ({ removeAllRanges() {}, addRange() {} }),
    setTimeout: () => 1,
  };
  const ctx = {
    window: windowObj,
    document,
    navigator: {},
    XMLHttpRequest: FakeXHR,
  };
  ctx.window.document = document;
  vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
  return { byId, pipCopy, getSelectedFallback: () => selectedRangeUsed };
}

const sampleInventory = {
  schema_version: 1,
  generated_at: '2026-12-17T01:00:00Z',
  repositories: {
    python: {
      counts: { projects: 2, versions: 2, files: 2 },
      projects: [
        { name: 'mirror-smoke-cli', versions: [{ version: '1.2.0', files: [{ filename: 'mirror_smoke_cli-1.2.0-py3-none-any.whl', sha256: 'a'.repeat(64), url: '/pypi/packages/mirror_smoke_cli-1.2.0-py3-none-any.whl' }] }] },
        { name: 'mirror-smoke-core', versions: [{ version: '1.0.0', files: [{ filename: 'mirror_smoke_core-1.0.0-py3-none-any.whl', sha256: 'b'.repeat(64), url: '/pypi/packages/mirror_smoke_core-1.0.0-py3-none-any.whl' }] }] }
      ]
    },
    npm: {
      counts: { projects: 2, versions: 3, files: 3 },
      projects: [
        { name: 'mirror-smoke-base', versions: [{ version: '1.0.0', files: [{ filename: 'mirror-smoke-base-1.0.0.tgz', sha256: 'c'.repeat(64), integrity: 'sha512-x', url: '/npm/mirror-smoke-base/-/mirror-smoke-base-1.0.0.tgz' }] }] },
        { name: '@mirrorsite/smoke-scoped', versions: [
          { version: '2.0.0-alpha.1', files: [{ filename: 'smoke-scoped-2.0.0-alpha.1.tgz', sha256: 'd'.repeat(64), integrity: 'sha512-y', url: '/npm/@mirrorsite/smoke-scoped/-/smoke-scoped-2.0.0-alpha.1.tgz' }] },
          { version: '1.0.0', files: [{ filename: 'smoke-scoped-1.0.0.tgz', sha256: 'e'.repeat(64), integrity: 'sha512-z', url: '/npm/@mirrorsite/smoke-scoped/-/smoke-scoped-1.0.0.tgz' }] }
        ] }
      ]
    }
  }
};

// 1. Healthy scenario + scoped search + HTTP copy fallback
const ok = runScenario({
  '/site.json': { status: 200, body: JSON.stringify({ site_name: 'IntranetMirror', pypi_prefix: '/pypi', npm_prefix: '/npm' }) },
  '/inventory.json': { status: 200, body: JSON.stringify(sampleInventory) },
}, { host: '[::1]:8082', execCopyOk: false });
assert.strictEqual(ok.byId['site-title'].textContent, 'IntranetMirror');
assert.strictEqual(ok.byId['stat-total-projects'].textContent, '4');
assert.strictEqual(ok.byId['stat-total-versions'].textContent, '5');
assert.strictEqual(ok.byId['stat-total-files'].textContent, '5');
assert.ok(ok.byId['cmd-pip-install'].textContent.includes('--trusted-host ::1'));
ok.byId['search-input'].value = '@mirrorsite/smoke';
ok.byId['search-input'].dispatch('input');
assert.strictEqual(ok.byId['package-list'].children.length, 1);
assert.ok(ok.byId['package-list'].textContent.includes('@mirrorsite/smoke-scoped'));
ok.byId['search-input'].value = 'not-existing-pkg';
ok.byId['search-input'].dispatch('input');
assert.strictEqual(ok.byId['package-list'].children.length, 0);
assert.ok(!ok.byId['empty-state'].className.includes('is-hidden'));
ok.pipCopy.dispatch('click');
assert.ok(ok.getSelectedFallback());
assert.ok(ok.byId['copy-feedback'].textContent.includes('Ctrl+C'));

// 2. Corrupted / missing inventory degradation
for (const bad of [{ status: 404, body: '' }, { status: 200, body: '{broken' }]) {
  const deg = runScenario({ '/inventory.json': bad }, { execCopyOk: true });
  assert.strictEqual(deg.byId['stat-total-projects'].textContent, '--');
  assert.ok(!deg.byId['inventory-banner'].className.includes('is-hidden'));
  assert.ok(deg.byId['cmd-pip-install'].textContent.includes('10.113.108.211'));
  deg.pipCopy.dispatch('click');
  assert.ok(deg.byId['copy-feedback'].textContent.includes('已复制'));
}
"""
        result = subprocess.run([str(node), "-e", harness, str(WEB_DIR / "app.js")],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


@unittest.skipUnless(sys.platform == "linux", "runtime initialization requires Linux")
class PortalSyncAndGatewayTests(unittest.TestCase):
    def test_init_syncs_portal_assets_and_refresh_web_preserves_inventory(self):
        from mirrorctl.instance import initialize_instance

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            base.chmod(0o711)
            root = base / "site"
            cfg = validate_config({
                "site_name": "PortalTest",
                "public_url": "http://10.113.108.211:8082",
                "root": str(root),
            })
            initialize_instance(cfg)

            for name in ("index.html", "styles.css", "app.js", "site.json"):
                path = root / "web" / name
                self.assertTrue(path.is_file(), f"missing {name}")
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

            site_json = json.loads((root / "web/site.json").read_text(encoding="utf-8"))
            self.assertEqual(site_json, {
                "site_name": "PortalTest",
                "public_url": "http://10.113.108.211:8082",
                "pypi_prefix": "/pypi",
                "npm_prefix": "/npm",
            })
            for forbidden in (str(root), "127.0.0.1", "private", "htpasswd", "mirror-import"):
                self.assertNotIn(forbidden, json.dumps(site_json))

            (root / "web/index.html").write_text("stale placeholder", encoding="utf-8")
            (root / "web/inventory.json").write_text('{"schema_version":1}', encoding="utf-8")
            # Default init preserves existing web/index.html.
            initialize_instance(cfg, refresh_web=False)
            self.assertEqual((root / "web/index.html").read_text(encoding="utf-8"), "stale placeholder")
            # --refresh-web restores UI assets without touching inventory.json.
            initialize_instance(cfg, refresh_web=True)
            self.assertEqual((root / "web/index.html").read_bytes(), (WEB_DIR / "index.html").read_bytes())
            self.assertEqual((root / "web/inventory.json").read_text(encoding="utf-8"), '{"schema_version":1}')

    def test_live_gateway_serves_portal_assets_and_tolerates_missing_inventory(self):
        g = ManagedGateway(self.enterContext(ExitStack()))
        batch = g.make_batch(
            "portal-batch",
            wheels=[("portal_dep", "VAL = 1\n"), ("portal_root", "import portal_dep\n")],
            npm=[("portal-leaf", "1.0.0"), ("@portal/scoped", "1.0.0")],
        )
        self.assertEqual(g.cli("import", batch)["status"], "completed")
        g.cli("rebuild-index")

        expected_types = {
            "/": "text/html",
            "/styles.css": "text/css",
            "/app.js": "application/javascript",
            "/site.json": "application/json",
            "/inventory.json": "application/json",
        }
        for path, ctype in expected_types.items():
            with self.subTest(path=path):
                status, headers, body = request(g.port, path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get_content_type(), ctype)
                self.assertGreater(len(body), 0)

        inv_bytes = request(g.port, "/inventory.json")[2]
        inv = json.loads(inv_bytes)
        # Gateway.initialize seeds mirror-dep and mirror-demo (2), plus 2 from portal-batch = 4.
        self.assertEqual(inv["repositories"]["python"]["counts"], {"projects": 4, "versions": 4, "files": 4})
        self.assertEqual(inv["repositories"]["npm"]["counts"], {"projects": 2, "versions": 2, "files": 2})
        for forbidden in (str(g.root), "127.0.0.1", "private/", "htpasswd", "mirror-import"):
            self.assertNotIn(forbidden.encode(), inv_bytes)

        # Removing inventory.json must not block pip or npm downloads via gateway.
        (g.root / "web/inventory.json").unlink()
        self.assertEqual(request(g.port, "/inventory.json")[0], 404)
        self.assertEqual(request(g.port, "/")[0], 200)
        py_target = g.work / "pip-no-inv"
        g.run(g.python, "-m", "pip", "install", "--no-cache-dir", "--only-binary=:all:",
              "--target", py_target, "--trusted-host", "localhost",
              "--index-url", g.origin + "/pypi/simple/", "portal-root==1.0.0")
        npm_client = g.work / "npm-no-inv"
        npm_client.mkdir()
        g.run(g.node, g.npm, "install", "--cache", npm_client / "cache", "--fetch-retries=0",
              "--registry", g.origin + "/npm/", "--ignore-scripts", "--no-fund", "--no-audit",
              "@portal/scoped@1.0.0", cwd=npm_client)
