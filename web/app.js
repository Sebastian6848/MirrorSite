(function () {
  "use strict";

  var DEFAULT_ORIGIN = "http://10.113.108.211:8082";
  var DEFAULT_PYPI_PREFIX = "/pypi";
  var DEFAULT_NPM_PREFIX = "/npm";
  var PAGE_STEP = 50;

  var state = {
    siteName: "MirrorSite",
    origin: DEFAULT_ORIGIN,
    trustedHost: "10.113.108.211",
    pypiPrefix: DEFAULT_PYPI_PREFIX,
    npmPrefix: DEFAULT_NPM_PREFIX,
    repoFilter: "all",
    query: "",
    limit: PAGE_STEP,
    inventoryOk: false,
    items: []
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function trimText(value) {
    if (typeof value !== "string") {
      return "";
    }
    return value.replace(/^\s+|\s+$/g, "");
  }

  function startsWith(text, prefix) {
    return typeof text === "string" && text.indexOf(prefix) === 0;
  }

  function hasClass(el, name) {
    if (!el) {
      return false;
    }
    return (" " + el.className + " ").indexOf(" " + name + " ") !== -1;
  }

  function addClass(el, name) {
    if (el && !hasClass(el, name)) {
      el.className = trimText(el.className + " " + name);
    }
  }

  function removeClass(el, name) {
    if (!el) {
      return;
    }
    var padded = " " + el.className + " ";
    while (padded.indexOf(" " + name + " ") !== -1) {
      padded = padded.replace(" " + name + " ", " ");
    }
    el.className = trimText(padded);
  }

  function setText(el, text) {
    if (!el) {
      return;
    }
    if (typeof el.textContent === "string") {
      el.textContent = text;
    } else {
      el.innerText = text;
    }
  }

  function clearChildren(el) {
    if (!el) {
      return;
    }
    while (el.firstChild) {
      el.removeChild(el.firstChild);
    }
  }

  function createEl(tag, className, text) {
    var el = document.createElement(tag);
    if (className) {
      el.className = className;
    }
    if (typeof text === "string") {
      setText(el, text);
    }
    return el;
  }

  function extractHost(origin) {
    var match = /^https?:\/\/(\[[^\]]+\]|[^:\/\?#]+)(?::\d+)?/i.exec(origin || "");
    if (!match) {
      return "10.113.108.211";
    }
    var host = match[1];
    if (startsWith(host, "[") && host.charAt(host.length - 1) === "]") {
      return host.slice(1, -1);
    }
    return host;
  }

  function normalizeOrigin(raw) {
    if (!raw || typeof raw !== "string") {
      return DEFAULT_ORIGIN;
    }
    var cleaned = trimText(raw).replace(/\/+$/, "");
    if (!/^https?:\/\//i.test(cleaned)) {
      return DEFAULT_ORIGIN;
    }
    return cleaned;
  }

  function isArray(value) {
    return Object.prototype.toString.call(value) === "[object Array]";
  }

  function isPlainObject(value) {
    return value !== null && typeof value === "object" && !isArray(value);
  }

  function getJson(url, callback) {
    var xhr = new XMLHttpRequest();
    xhr.open("GET", url, true);
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) {
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          callback(null, JSON.parse(xhr.responseText));
        } catch (err) {
          callback(new Error("invalid json"));
        }
      } else {
        callback(new Error("http " + xhr.status));
      }
    };
    try {
      xhr.send();
    } catch (err) {
      callback(err);
    }
  }

  function selectElementText(el) {
    if (!el) {
      return;
    }
    try {
      if (window.getSelection && document.createRange) {
        var range = document.createRange();
        range.selectNodeContents(el);
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      } else if (document.body && document.body.createTextRange) {
        var textRange = document.body.createTextRange();
        textRange.moveToElementText(el);
        textRange.select();
      }
    } catch (err) {
      // Ignore selection failure on restricted elements.
    }
  }

  function copyWithTextarea(text) {
    var box = document.createElement("textarea");
    box.value = text;
    box.setAttribute("readonly", "readonly");
    box.style.position = "fixed";
    box.style.left = "-9999px";
    box.style.top = "0";
    document.body.appendChild(box);
    var copied = false;
    try {
      box.focus();
      box.select();
      if (typeof box.setSelectionRange === "function") {
        box.setSelectionRange(0, text.length);
      }
      copied = document.execCommand("copy");
    } catch (err) {
      copied = false;
    }
    document.body.removeChild(box);
    return !!copied;
  }

  function reportCopyStatus(message, button) {
    var feedback = byId("copy-feedback");
    if (feedback) {
      setText(feedback, message);
    }
    if (button) {
      var prev = button.getAttribute("data-orig-label") || trimText(button.textContent || button.innerText || "") || "复制";
      button.setAttribute("data-orig-label", prev);
      setText(button, message.indexOf("Ctrl+C") !== -1 ? "请按 Ctrl+C" : "已复制");
      window.setTimeout(function () {
        setText(button, prev);
      }, 2200);
    }
  }

  function copyText(text, fallbackEl, button) {
    if (window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        navigator.clipboard.writeText(text).then(
          function () {
            reportCopyStatus("已复制到剪贴板。", button);
          },
          function () {
            if (copyWithTextarea(text)) {
              reportCopyStatus("已复制到剪贴板。", button);
            } else {
              selectElementText(fallbackEl);
              reportCopyStatus("当前 HTTP 环境限制自动复制，已选中文本，请按 Ctrl+C 手动复制。", button);
            }
          }
        );
        return;
      } catch (err) {
        // Fall back to execCommand below.
      }
    }
    if (copyWithTextarea(text)) {
      reportCopyStatus("已复制到剪贴板。", button);
    } else {
      selectElementText(fallbackEl);
      reportCopyStatus("当前 HTTP 环境限制自动复制，已选中文本，请按 Ctrl+C 手动复制。", button);
    }
  }

  function applySiteConfig(meta) {
    var browserOrigin = "";
    if (window.location && (window.location.protocol === "http:" || window.location.protocol === "https:") && window.location.host) {
      browserOrigin = window.location.protocol + "//" + window.location.host;
    }
    if (isPlainObject(meta)) {
      if (typeof meta.site_name === "string" && trimText(meta.site_name)) {
        state.siteName = trimText(meta.site_name);
      }
      if (typeof meta.pypi_prefix === "string" && startsWith(meta.pypi_prefix, "/")) {
        state.pypiPrefix = meta.pypi_prefix;
      }
      if (typeof meta.npm_prefix === "string" && startsWith(meta.npm_prefix, "/")) {
        state.npmPrefix = meta.npm_prefix;
      }
      if (!browserOrigin && typeof meta.public_url === "string") {
        browserOrigin = meta.public_url;
      }
    }
    state.origin = normalizeOrigin(browserOrigin || DEFAULT_ORIGIN);
    state.trustedHost = extractHost(state.origin);
    renderSiteHeaderAndGuides();
  }

  function renderSiteHeaderAndGuides() {
    var pypiSimple = state.origin + state.pypiPrefix + "/simple/";
    var npmRegistry = state.origin + state.npmPrefix + "/";

    document.title = state.siteName + " — 内网离线软件镜像站";
    setText(byId("site-title"), state.siteName);
    setText(byId("origin-text"), state.origin);

    var pypiLink = byId("pypi-endpoint-link");
    if (pypiLink) {
      pypiLink.setAttribute("href", state.pypiPrefix + "/simple/");
      setText(pypiLink, "PyPI Simple (" + state.pypiPrefix + "/simple/)");
    }
    var npmLink = byId("npm-endpoint-link");
    if (npmLink) {
      npmLink.setAttribute("href", state.npmPrefix + "/-/ping");
      setText(npmLink, "npm Ping (" + state.npmPrefix + "/-/ping)");
    }

    setText(
      byId("cmd-pip-install"),
      "pip install --index-url " + pypiSimple + " --trusted-host " + state.trustedHost + " <包名>"
    );
    var iniContent = "[global]\nindex-url = " + pypiSimple + "\ntrusted-host = " + state.trustedHost;
    setText(byId("cmd-pip-linux"), iniContent);
    setText(byId("cmd-pip-win"), iniContent);
    setText(
      byId("cmd-npm-install"),
      "npm install --registry " + npmRegistry + " --no-audit <包名>"
    );
    setText(
      byId("cmd-npm-config"),
      "npm config set registry " + npmRegistry + "\nnpm config set audit false"
    );
    setText(
      byId("cmd-npm-rc"),
      "registry=" + npmRegistry + "\naudit=false"
    );
  }

  function buildInstallCommand(item) {
    var latestVersion = item.versions && item.versions.length > 0 ? item.versions[0].version : "";
    if (item.repo === "python") {
      var spec = latestVersion ? item.name + "==" + latestVersion : item.name;
      return "pip install --index-url " + state.origin + state.pypiPrefix + "/simple/ --trusted-host " + state.trustedHost + " " + spec;
    }
    var npmSpec = latestVersion ? item.name + "@" + latestVersion : item.name;
    return "npm install --registry " + state.origin + state.npmPrefix + "/ --no-audit " + npmSpec;
  }

  function parseInventory(data) {
    if (!isPlainObject(data) || !isPlainObject(data.repositories)) {
      return null;
    }
    var pythonRepo = data.repositories.python;
    var npmRepo = data.repositories.npm;
    if (!isPlainObject(pythonRepo) || !isPlainObject(npmRepo)) {
      return null;
    }
    if (!isPlainObject(pythonRepo.counts) || !isPlainObject(npmRepo.counts)) {
      return null;
    }
    if (!isArray(pythonRepo.projects) || !isArray(npmRepo.projects)) {
      return null;
    }

    var items = [];
    var repoSpecs = [
      { key: "python", data: pythonRepo },
      { key: "npm", data: npmRepo }
    ];
    for (var r = 0; r < repoSpecs.length; r++) {
      var repoKey = repoSpecs[r].key;
      var projects = repoSpecs[r].data.projects;
      for (var i = 0; i < projects.length; i++) {
        var proj = projects[i];
        if (!isPlainObject(proj) || typeof proj.name !== "string" || !isArray(proj.versions)) {
          continue;
        }
        var versions = [];
        var fileCount = 0;
        var searchParts = [proj.name.toLowerCase()];
        for (var v = 0; v < proj.versions.length; v++) {
          var rel = proj.versions[v];
          if (!isPlainObject(rel) || typeof rel.version !== "string" || !isArray(rel.files)) {
            continue;
          }
          searchParts.push(rel.version.toLowerCase());
          var files = [];
          for (var f = 0; f < rel.files.length; f++) {
            var file = rel.files[f];
            if (!isPlainObject(file) || typeof file.filename !== "string") {
              continue;
            }
            fileCount += 1;
            searchParts.push(file.filename.toLowerCase());
            files.push({
              filename: file.filename,
              sha256: typeof file.sha256 === "string" ? file.sha256 : "",
              integrity: typeof file.integrity === "string" ? file.integrity : "",
              url: typeof file.url === "string" && startsWith(file.url, "/") ? file.url : ""
            });
          }
          versions.push({ version: rel.version, files: files });
        }
        items.push({
          repo: repoKey,
          name: proj.name,
          versions: versions,
          fileCount: fileCount,
          searchText: searchParts.join(" ")
        });
      }
    }

    items.sort(function (a, b) {
      if (a.name < b.name) {
        return -1;
      }
      if (a.name > b.name) {
        return 1;
      }
      if (a.repo < b.repo) {
        return -1;
      }
      if (a.repo > b.repo) {
        return 1;
      }
      return 0;
    });

    return {
      generatedAt: typeof data.generated_at === "string" ? data.generated_at : "",
      pythonCounts: pythonRepo.counts,
      npmCounts: npmRepo.counts,
      items: items
    };
  }

  function safeInt(value) {
    return typeof value === "number" && value >= 0 ? String(value) : "--";
  }

  function renderStats(parsed) {
    if (!parsed) {
      setText(byId("generated-at"), "索引更新时间：暂不可用");
      setText(byId("stat-total-projects"), "--");
      setText(byId("stat-total-versions"), "--");
      setText(byId("stat-total-files"), "--");
      setText(byId("stat-pypi-projects"), "--");
      setText(byId("stat-pypi-versions"), "--");
      setText(byId("stat-pypi-files"), "--");
      setText(byId("stat-npm-projects"), "--");
      setText(byId("stat-npm-versions"), "--");
      setText(byId("stat-npm-files"), "--");
      return;
    }

    var py = parsed.pythonCounts;
    var np = parsed.npmCounts;
    var totalProj = (py.projects || 0) + (np.projects || 0);
    var totalVer = (py.versions || 0) + (np.versions || 0);
    var totalFiles = (py.files || 0) + (np.files || 0);

    setText(byId("generated-at"), "索引更新时间：" + (parsed.generatedAt || "未知"));
    setText(byId("stat-total-projects"), safeInt(totalProj));
    setText(byId("stat-total-versions"), safeInt(totalVer));
    setText(byId("stat-total-files"), safeInt(totalFiles));
    setText(byId("stat-pypi-projects"), safeInt(py.projects));
    setText(byId("stat-pypi-versions"), safeInt(py.versions));
    setText(byId("stat-pypi-files"), safeInt(py.files));
    setText(byId("stat-npm-projects"), safeInt(np.projects));
    setText(byId("stat-npm-versions"), safeInt(np.versions));
    setText(byId("stat-npm-files"), safeInt(np.files));
  }

  function renderDetailsNode(item) {
    var details = createEl("div", "package-details");
    for (var i = 0; i < item.versions.length; i++) {
      var rel = item.versions[i];
      var row = createEl("div", "version-row");
      row.appendChild(createEl("span", "version-tag", "v" + rel.version));
      var ul = createEl("ul", "file-list");
      for (var j = 0; j < rel.files.length; j++) {
        var file = rel.files[j];
        var li = createEl("li", "file-item");
        if (file.url) {
          var link = createEl("a", "", file.filename);
          link.setAttribute("href", file.url);
          li.appendChild(link);
        } else {
          li.appendChild(createEl("span", "", file.filename));
        }
        if (file.sha256) {
          li.appendChild(createEl("span", "digest-text", "SHA256: " + file.sha256));
        }
        if (file.integrity) {
          li.appendChild(createEl("span", "digest-text", "SRI: " + file.integrity));
        }
        ul.appendChild(li);
      }
      row.appendChild(ul);
      details.appendChild(row);
    }
    return details;
  }

  function renderPackageList() {
    var listEl = byId("package-list");
    var emptyEl = byId("empty-state");
    var summaryEl = byId("search-summary");
    var loadMoreWrap = byId("load-more-wrap");
    clearChildren(listEl);

    if (!state.inventoryOk) {
      addClass(emptyEl, "is-hidden");
      addClass(loadMoreWrap, "is-hidden");
      setText(summaryEl, "库存索引暂不可用");
      return;
    }

    var needle = trimText(state.query).toLowerCase();
    var matches = [];
    for (var i = 0; i < state.items.length; i++) {
      var item = state.items[i];
      if (state.repoFilter !== "all" && item.repo !== state.repoFilter) {
        continue;
      }
      if (needle && item.searchText.indexOf(needle) === -1) {
        continue;
      }
      matches.push(item);
    }

    setText(summaryEl, "共匹配 " + matches.length + " 个包项目（库存共 " + state.items.length + " 个包项目）");

    if (matches.length === 0) {
      removeClass(emptyEl, "is-hidden");
      addClass(loadMoreWrap, "is-hidden");
      return;
    }
    addClass(emptyEl, "is-hidden");

    var visibleCount = matches.length < state.limit ? matches.length : state.limit;
    for (var idx = 0; idx < visibleCount; idx++) {
      (function (pkg) {
        var card = createEl("div", "package-item");
        var summary = createEl("div", "package-summary");

        var title = createEl("div", "package-title");
        var badge = createEl("span", pkg.repo === "python" ? "badge badge-pypi" : "badge badge-npm", pkg.repo === "python" ? "PyPI" : "npm");
        title.appendChild(badge);
        title.appendChild(createEl("span", "package-name", pkg.name));

        var latestText = pkg.versions.length > 0 ? "最新 " + pkg.versions[0].version : "无版本";
        title.appendChild(createEl("span", "package-counts", latestText + " · " + pkg.versions.length + " 个版本 · " + pkg.fileCount + " 个文件"));

        var actions = createEl("div", "package-actions");
        var copyBtn = createEl("button", "btn btn-small", "复制安装命令");
        copyBtn.setAttribute("type", "button");
        var toggleBtn = createEl("button", "btn btn-small btn-secondary", "查看版本与文件");
        toggleBtn.setAttribute("type", "button");

        var detailsContainer = null;
        var expanded = false;

        copyBtn.addEventListener("click", function () {
          copyText(buildInstallCommand(pkg), card, copyBtn);
        });

        toggleBtn.addEventListener("click", function () {
          if (!detailsContainer) {
            detailsContainer = renderDetailsNode(pkg);
            card.appendChild(detailsContainer);
            expanded = true;
            setText(toggleBtn, "收起版本");
          } else if (expanded) {
            addClass(detailsContainer, "is-hidden");
            expanded = false;
            setText(toggleBtn, "查看版本与文件");
          } else {
            removeClass(detailsContainer, "is-hidden");
            expanded = true;
            setText(toggleBtn, "收起版本");
          }
        });

        actions.appendChild(copyBtn);
        actions.appendChild(toggleBtn);
        summary.appendChild(title);
        summary.appendChild(actions);
        card.appendChild(summary);
        listEl.appendChild(card);
      })(matches[idx]);
    }

    if (matches.length > visibleCount) {
      removeClass(loadMoreWrap, "is-hidden");
      setText(byId("load-more-btn"), "显示更多结果（剩余 " + (matches.length - visibleCount) + " 项）");
    } else {
      addClass(loadMoreWrap, "is-hidden");
    }
  }

  function showInventoryUnavailable(reason) {
    state.inventoryOk = false;
    state.items = [];
    renderStats(null);
    var banner = byId("inventory-banner");
    if (banner) {
      setText(
        banner,
        "提示：当前尚未生成库存目录或 /inventory.json 暂不可用（" + reason + "）。请管理员执行 mirrorctl rebuild-index 重建展示索引。这不影响您直接使用下方的 pip / npm 源下载已有软件包。"
      );
      removeClass(banner, "is-hidden");
    }
    renderPackageList();
  }

  function bindEvents() {
    var filterWrap = byId("repo-filters");
    if (filterWrap) {
      var buttons = filterWrap.getElementsByTagName("button");
      for (var i = 0; i < buttons.length; i++) {
        (function (btn) {
          btn.addEventListener("click", function () {
            for (var j = 0; j < buttons.length; j++) {
              removeClass(buttons[j], "is-active");
            }
            addClass(btn, "is-active");
            state.repoFilter = btn.getAttribute("data-repo") || "all";
            state.limit = PAGE_STEP;
            renderPackageList();
          });
        })(buttons[i]);
      }
    }

    var searchInput = byId("search-input");
    if (searchInput) {
      var onQueryChange = function () {
        state.query = searchInput.value || "";
        state.limit = PAGE_STEP;
        renderPackageList();
      };
      searchInput.addEventListener("input", onQueryChange);
      searchInput.addEventListener("keyup", onQueryChange);
    }

    var clearBtn = byId("clear-search");
    if (clearBtn) {
      clearBtn.addEventListener("click", function () {
        if (searchInput) {
          searchInput.value = "";
        }
        state.query = "";
        state.limit = PAGE_STEP;
        renderPackageList();
      });
    }

    var loadMoreBtn = byId("load-more-btn");
    if (loadMoreBtn) {
      loadMoreBtn.addEventListener("click", function () {
        state.limit += PAGE_STEP;
        renderPackageList();
      });
    }

    var copyButtons = document.getElementsByTagName("button");
    for (var k = 0; k < copyButtons.length; k++) {
      (function (btn) {
        if (!hasClass(btn, "copy-btn")) {
          return;
        }
        btn.addEventListener("click", function () {
          var targetId = btn.getAttribute("data-copy-target");
          var target = byId(targetId);
          var text = target ? (target.textContent || target.innerText || "") : "";
          if (text) {
            copyText(text, target, btn);
          }
        });
      })(copyButtons[k]);
    }
  }

  function init() {
    applySiteConfig(null);
    bindEvents();

    getJson("/site.json", function (err, siteData) {
      if (!err && siteData) {
        applySiteConfig(siteData);
      }
    });

    getJson("/inventory.json", function (err, invData) {
      if (err) {
        showInventoryUnavailable(err.message || "请求失败");
        return;
      }
      var parsed = parseInventory(invData);
      if (!parsed) {
        showInventoryUnavailable("索引格式无效");
        return;
      }
      state.inventoryOk = true;
      state.items = parsed.items;
      addClass(byId("inventory-banner"), "is-hidden");
      renderStats(parsed);
      renderPackageList();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
