/* All file operations go through the native review API. Local paths are display text. */
(() => {
  "use strict";

  const el = (id) => document.getElementById(id);
  const all = (selector) => Array.from(document.querySelectorAll(selector));
  const views = {
    large:     { title: "大文件雷达", hint: "按大小列出前 50 个文件与空目录。", select: "勾选当前结果" },
    dedup:     { title: "重复文件", hint: "按内容分组，每组保留最近修改的一份。", select: "全选旧副本" },
    "dev-system": { title: "深度清理", hint: "查看开发缓存和系统目录中过期的可清理项目。", select: "勾选当前类别" },
  };
  const titles = { overview: "工作台", config: "规则配置" };
  const records = new Map(Object.keys(views).map((name) => [name, {
    path: "", revision: 0, busy: false, snapshot: null, rows: [], issues: [],
    selection: new Set(), filter: "", category: "", limit: 120, error: "",
  }]));
  const stateNames = { done: "已完成", undone: "已撤销", pending: "待核实", failed: "失败", undoing: "回滚中" };
  const integer = new Intl.NumberFormat("zh-CN");
  let page = "overview";
  let overview = null;
  let connected = false;
  let acting = false;
  let decision = null;
  let refreshSequence = 0;
  let themeRevision = 0;
  let themeSaving = false;
  let themeDirty = false;
  let savedTheme = "light";
  let noticeTimer;

  function setText(id, text) {
    const node = el(id);
    if (node) node.textContent = text;
  }

  function show(id, visible) {
    const node = el(id);
    if (node) node.hidden = !visible;
  }

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function icon(id) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const use = document.createElementNS(ns, "use");
    use.setAttribute("href", "#i-" + id);
    svg.append(use);
    return svg;
  }

  function bytes(n) {
    const units = ["B", "KB", "MB", "GB", "TB", "PB"];
    let value = Math.max(0, Number(n) || 0);
    let unit = 0;
    while (value >= 1000 && unit < units.length - 1) { value /= 1000; unit++; }
    return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: unit && value < 100 ? 1 : 0 })
      .format(value) + " " + units[unit];
  }

  function notice(text, error = false) {
    clearTimeout(noticeTimer);
    const element = el("notice");
    element.classList.toggle("is-error", error);
    element.textContent = text;
    element.hidden = !text;
    if (text && !error) noticeTimer = setTimeout(() => { element.hidden = true; }, 5000);
  }

  function message(error) {
    return error && typeof error.message === "string" ? error.message : String(error);
  }

  async function call(method, ...args) {
    const api = window.pywebview && window.pywebview.api;
    if (!api || typeof api[method] !== "function") throw new Error("本地服务尚未连接，请从桌面入口打开面板。");
    return api[method](...args);
  }

  function applyTheme(theme) {
    const dark = theme === "dark";
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    const toggle = el("theme-toggle");
    toggle.setAttribute("aria-checked", String(dark));
    toggle.title = dark ? "切换到浅色外观" : "切换到深色外观";
  }

  async function saveTheme() {
    if (!connected || themeSaving || !themeDirty) return;
    themeSaving = true;
    try {
      while (themeDirty) {
        const next = document.documentElement.dataset.theme;
        themeDirty = false;
        try {
          await call("set_theme", next);
          savedTheme = next;
        } catch (error) {
          if (!themeDirty) {
            applyTheme(savedTheme);
            notice("无法保存外观设置 · " + message(error), true);
          }
        }
      }
    } finally {
      themeSaving = false;
    }
  }

  function toggleTheme() {
    themeRevision++;
    themeDirty = true;
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
    saveTheme();
  }

  function directoryLabel(fullPath, roots) {
    const windows = /^[a-z]:[\\/]|^\\\\/i.test(fullPath);
    const normalize = (path) => windows ? path.replace(/\\/g, "/") : path;
    const compare = (path) => windows ? path.toLowerCase() : path;
    const path = normalize(fullPath);
    const slash = path.lastIndexOf("/");
    if (slash < 0) return "当前目录";
    const parent = path.slice(0, slash) || "/";
    let match = null;
    for (const candidate of roots) {
      const root = normalize(candidate).replace(/\/+$/, "") || "/";
      const prefix = root.endsWith("/") ? root : root + "/";
      if ((compare(parent) === compare(root) || compare(parent).startsWith(compare(prefix))) &&
          (!match || root.length > match.length)) match = root;
    }
    if (!match) return fullPath.slice(0, slash + (parent === "/" || /^[a-z]:$/i.test(parent) ? 1 : 0));
    const rootName = match.slice(match.lastIndexOf("/") + 1) || "/";
    const parts = parent.slice(match.length).split("/").filter(Boolean);
    if (rootName === "/") return "/" + parts.join(" / ");
    return [rootName, ...parts].join(" / ");
  }

  function activityIcon(entry) {
    if (entry.state === "undone") return ["undo", "undo"];
    if (entry.kind === "trash") return ["trash", "trash"];
    const ext = entry.name.toLowerCase().split(".").pop();
    if (entry.name.includes(".")) {
      if (["png", "jpg", "jpeg", "heic", "webp", "gif", "tiff", "bmp", "svg", "avif"].includes(ext)) return ["image", "image"];
      if (["csv", "xls", "xlsx", "ods", "numbers", "tsv"].includes(ext)) return ["sheet", "sheet"];
      if (ext === "pdf") return ["pdf", "file"];
      if (["doc", "docx", "md", "txt", "rtf", "odt", "pages"].includes(ext)) return ["document", "file"];
    }
    return ["move", "folder"];
  }

  function renderActivity(entries) {
    const list = el("activity-list");
    if (!entries.length) {
      const empty = make("li", "empty-activity");
      empty.append(icon("history"), make("strong", "", "还没有操作记录"),
        make("small", "", "归档或撤销后，记录会显示在这里。"));
      list.replaceChildren(empty);
      return;
    }
    const items = entries.map((entry) => {
      const row = make("li", "activity-row");
      const badge = make("span", "activity-icon");
      const [kind, symbol] = activityIcon(entry);
      badge.dataset.kind = kind;
      badge.append(icon(symbol));
      const copy = make("span", "activity-copy");
      const fullPath = entry.state === "undone" ? entry.source : entry.destination || entry.source;
      const path = make("small", "activity-path", directoryLabel(fullPath, overview.config.watch_dirs));
      path.title = fullPath;
      copy.append(make("strong", "activity-name", entry.name), path);
      const meta = make("span", "activity-meta");
      const action = entry.kind === "trash" ? "回收" : "归档";
      const label = entry.state === "done" ? action : action + " · " + (stateNames[entry.state] || entry.state);
      const time = make("time", "activity-time", String(entry.time).slice(5, 16));
      time.title = entry.time;
      meta.append(make("span", "activity-kind", label), time);
      row.append(badge, copy, meta);
      return row;
    });
    list.replaceChildren(...items);
  }

  function renderPathList(id, items, emptyText) {
    const list = el(id);
    if (!list) return;
    const tag = ["UL", "OL"].includes(list.tagName) ? "li" : "div";
    list.replaceChildren(...(items.length ? items : [emptyText]).map((value) => {
      const node = make(tag, "config-value", value);
      node.title = value;
      return node;
    }));
  }

  function renderOverview() {
    const { today, watch, disk, config, recent } = overview;
    setText("today-count", integer.format(today));
    setText("watch-count", integer.format(config.watch_dirs.length));
    setText("watch-state", watch.running ?
      (watch.execute === true ? "监听中 · 执行" : watch.execute === false ? "监听中 · 预览" : "监听中") : "已暂停");
    setText("watch-mode", watch.running ?
      (watch.execute === true ? "执行模式" : watch.execute === false ? "预览模式" : "模式未知") : "未启动");
    all("[data-watch-light]").forEach((node) => node.classList.toggle("is-running", watch.running));
    const watchLabel = el("watch-toggle").querySelector("[data-label]");
    (watchLabel || el("watch-toggle")).textContent = watch.running ? "停止监听" : "启动监听";
    const pct = disk && disk.total ? Math.round(100 * disk.used / disk.total) : null;
    setText("disk-free", pct === null ? "—" : bytes(disk.free));
    setText("disk-total", pct === null ? "—" : bytes(disk.total));
    setText("disk-used", pct === null ? "—" : bytes(disk.used));
    setText("disk-percent", pct === null ? "—" : pct + "%");
    const meter = el("disk-meter");
    if (meter) {
      meter.value = pct || 0;
      meter.style.setProperty("--usage", (pct || 0) + "%");
      meter.setAttribute("aria-label", "磁盘已用空间");
      if (pct === null) meter.removeAttribute("aria-valuenow");
      else meter.setAttribute("aria-valuenow", String(pct));
    }
    renderActivity(recent);
    setText("config-path", config.path);
    setText("config-expiry", config.expiry_days + " 天");
    renderPathList("watch-dirs", config.watch_dirs, "尚未配置监听目录");
    renderPathList("ignore-paths", [...config.ignore_paths, ...config.ignore_names], "未添加额外忽略规则");
    const rules = el("config-rules");
    if (rules) {
      rules.replaceChildren(...Object.entries(config.categories).map(([category, suffixes]) => {
        const item = make("div", "rule-row");
        item.append(make("strong", "rule-name", category), make("span", "rule-suffixes", suffixes.join("  ")));
        return item;
      }));
    }
  }

  function refreshControls() {
    const busy = acting || Boolean(decision);
    for (const id of ["undo", "watch-toggle", "open-config"]) {
      el(id).disabled = !overview || busy;
    }
    const current = records.get(page);
    if (current) {
      el("scan").disabled = !connected || !current.path.trim() || current.busy || busy;
      el("pick-dir").disabled = !connected || busy;
      el("review-selection").disabled = !current.selection.size || busy || current.busy;
      el("clear-selection").disabled = busy;
    }
  }

  async function refreshOverview(report = true) {
    const version = ++refreshSequence;
    const themeStamp = themeRevision;
    const themePending = themeDirty || themeSaving;
    try {
      const fresh = await call("overview");
      if (version !== refreshSequence) return;
      overview = fresh;
      if (!themePending && !themeSaving && !themeDirty && themeStamp === themeRevision) {
        savedTheme = fresh.theme;
        applyTheme(fresh.theme);
      }
      for (const record of records.values()) {
        if (!record.revision && !record.path) record.path = fresh.config.default_root || "";
      }
      if (records.has(page) && el("path-input").value !== records.get(page).path) {
        el("path-input").value = records.get(page).path;
      }
      renderOverview();
      refreshControls();
    } catch (error) {
      if (version === refreshSequence && (report || !overview)) notice(message(error), true);
    }
  }

  function navigate(next) {
    if (!(next in views || next in titles) || decision) return;
    const changed = page !== next;
    page = next;
    const review = records.get(next);
    all("[data-page]").forEach((node) => { node.hidden = node.dataset.page !== (review ? "review" : next); });
    all("[data-nav]").forEach((node) => {
      const active = node.dataset.nav === page;
      node.classList.toggle("active", active);
      if (active) node.setAttribute("aria-current", "page");
      else node.removeAttribute("aria-current");
    });
    setText("page-title", review ? views[next].title : titles[next]);
    show("refresh-overview", page === "overview");
    if (review) {
      setText("review-description", views[next].hint);
      setText("review-title", "扫描范围");
      el("path-input").value = review.path;
      el("filter").value = review.filter;
      renderReview();
    } else {
      show("selection-bar", false);
    }
    if (changed) {
      const scroller = document.querySelector("main");
      if (scroller) scroller.scrollTop = 0;
    }
    refreshControls();
  }

  function invalidate(record) {
    record.revision++;
    record.busy = false;
    record.snapshot = null;
    record.rows = [];
    record.issues = [];
    record.selection.clear();
    record.filter = "";
    record.category = "";
    record.error = "";
    record.limit = 120;
  }

  function setPath(path) {
    const record = records.get(page);
    if (!record || record.path === path) return;
    invalidate(record);
    record.path = path;
    el("path-input").value = path;
    el("filter").value = "";
    renderReview();
  }

  async function scan() {
    const view = page;
    const record = records.get(view);
    if (!record || !record.path.trim() || record.busy || acting || decision) return;
    invalidate(record);
    const revision = record.revision;
    record.busy = true;
    el("filter").value = "";
    renderReview();
    try {
      const data = await call("scan", view, record.path);
      if (revision !== record.revision) return;
      record.snapshot = data.snapshot;
      record.scanRoot = data.root || record.path;
      record.rows = data.rows;
      record.issues = data.issues;
    } catch (error) {
      if (revision === record.revision) record.error = message(error);
    } finally {
      if (revision === record.revision) {
        record.busy = false;
        if (page === view) renderReview();
      }
    }
  }

  function filtered(record) {
    const term = record.filter.trim().toLocaleLowerCase();
    return record.rows.filter((row) => (!record.category || row.group === record.category) &&
      (!term || row.path.toLocaleLowerCase().includes(term) || row.label.toLocaleLowerCase().includes(term)));
  }

  function selectionBar(record) {
    let total = 0;
    for (const row of record.rows) if (record.selection.has(row.id)) total += row.size;
    show("selection-bar", record.selection.size > 0);
    setText("selection-count", integer.format(record.selection.size));
    setText("selection-size", bytes(total));
    refreshControls();
  }

  function resultRow(row, record) {
    const tr = make("tr", record.selection.has(row.id) ? "row-selected" : "");
    tr.dataset.row = String(row.id);
    const box = make("input", "row-check");
    box.type = "checkbox";
    box.checked = record.selection.has(row.id);
    box.disabled = !row.selectable;
    box.setAttribute("aria-label", (row.selectable ? "选择 " : "保留 ") + row.name);
    const mark = make("td", "check-cell");
    mark.append(box);
    const wrap = make("div", "file-cell");
    const fileIcon = make("span", "file-icon");
    fileIcon.append(icon(row.label === "空目录" || row.label === "过期缓存" ? "folder" : "file"));
    const copy = make("span", "file-copy");
    const filename = make("strong", "file-name", row.name);
    filename.title = row.name;
    const path = make("small", "file-path", directoryLabel(row.path, [record.scanRoot]));
    path.title = row.path;
    copy.append(filename, path);
    wrap.append(fileIcon, copy);
    const name = make("td");
    name.append(wrap);
    const category = make("td", "category-cell");
    category.append(make("span", row.selectable ? "row-category" : "row-category protected", row.label));
    if (row.group && page !== "large") category.append(make("small", "file-path", row.group));
    tr.append(mark, name, make("td", "size", bytes(row.size)), category);
    tr.addEventListener("click", (event) => {
      if (!row.selectable || event.target === box || String(window.getSelection()).length) return;
      box.click();
      box.focus({ preventScroll: true });
    });
    box.addEventListener("change", () => {
      if (!row.selectable || record !== records.get(page) || !record.snapshot) return;
      if (box.checked) record.selection.add(row.id);
      else record.selection.delete(row.id);
      tr.classList.toggle("row-selected", box.checked);
      selectionBar(record);
    });
    return tr;
  }

  function renderReview() {
    const record = records.get(page);
    if (!record) return;
    const category = el("category");
    const categoryField = category.closest("[data-category-field]") || category;
    categoryField.hidden = page !== "dev-system";
    const groups = [...new Set(record.rows.map((row) => row.group).filter(Boolean))];
    if (page === "dev-system") {
      category.replaceChildren(new Option("全部类别", ""), ...groups.map((name) => new Option(name, name)));
      category.value = record.category;
    }
    const matched = filtered(record);
    const nodes = matched.slice(0, record.limit).map((row) => resultRow(row, record));
    if (matched.length > nodes.length) {
      const more = make("button", "more-results", "显示更多（剩余 " + integer.format(matched.length - nodes.length) + " 项）");
      more.type = "button";
      const td = make("td");
      td.colSpan = 4;
      td.append(more);
      const tr = make("tr");
      tr.append(td);
      nodes.push(tr);
      more.addEventListener("click", () => {
        const nextIndex = record.limit;
        record.limit += 120;
        renderReview();
        const next = el("results").children[nextIndex];
        if (next) {
          next.tabIndex = -1;
          next.focus();
        }
      });
    }
    el("results").replaceChildren(...nodes);
    show("review-empty", !matched.length);
    const emptyLabel = el("review-empty").querySelector("[data-label]") || el("review-empty");
    emptyLabel.textContent = record.error ? "扫描未完成" : record.busy ? "正在扫描…" :
      !record.snapshot ? "选择目录后开始扫描" : record.rows.length ? "没有匹配的项目" : "未找到符合条件的项目";
    const issueCount = record.issues.length;
    const status = record.error || (record.busy ? "正在读取目录…" : record.snapshot ?
      "共 " + integer.format(record.rows.length) + " 项" + (matched.length !== record.rows.length ? " · 匹配 " + integer.format(matched.length) + " 项" : "") +
      (issueCount ? " · " + integer.format(issueCount) + " 项未能扫描" : "") : "");
    setText("review-status", status);
    el("review-status").title = record.issues.slice(0, 12).map((issue) => issue.path + " · " + issue.message).join("\n");
    el("review-status").classList.toggle("is-error", Boolean(record.error));
    el("review-table").setAttribute("aria-busy", String(record.busy));
    const select = el("select-visible");
    (select.querySelector("[data-label]") || select).textContent = views[page].select;
    select.disabled = !matched.some((row) => row.selectable) || acting;
    selectionBar(record);
  }

  function discardToken(token) {
    if (token) call("cancel_confirmation", token).catch(() => {});
  }

  function openDecision(options) {
    const dialog = el("decision");
    decision = { origin: document.activeElement, ...options };
    setText("decision-title", options.title);
    const details = el("decision-details");
    const content = [make("p", "decision-summary", options.summary)];
    if (options.preview) {
      const { paths, count, size } = options.preview;
      if (options.kind === "recycle") {
        content.push(make("strong", "decision-total", integer.format(count) + " 项 · " + bytes(size)));
      }
      if (paths.length) {
        const list = make("ul", "decision-paths");
        const fragment = document.createDocumentFragment();
        for (const path of paths) fragment.append(make("li", "", path));
        list.append(fragment);
        content.push(list);
      }
    }
    details.replaceChildren(...content);
    const execute = el("decision-execute");
    execute.textContent = options.executeLabel;
    execute.classList.toggle("danger", options.kind !== "watch-choice");
    show("decision-preview", options.kind === "watch-choice");
    setText("decision-preview", "开始预览监听");
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    refreshControls();
    el("decision-cancel").focus();
  }

  function closeDecision(cancel) {
    if (!decision) return null;
    const previous = decision;
    decision = null;
    const dialog = el("decision");
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
    if (cancel && previous.preview) discardToken(previous.preview.token);
    refreshControls();
    if (previous.origin && previous.origin.isConnected && !previous.origin.disabled) previous.origin.focus();
    return previous;
  }

  async function action(task) {
    if (acting) return;
    const origin = document.activeElement;
    acting = true;
    refreshControls();
    try { await task(origin); }
    catch (error) { notice(message(error), true); }
    finally {
      acting = false;
      refreshControls();
      if (decision) el("decision-cancel").focus();
    }
  }

  async function previewSelection() {
    const view = page;
    const record = records.get(view);
    if (!record || decision || !record.selection.size) return;
    const snapshot = record.snapshot;
    const ids = [...record.selection];
    await action(async (origin) => {
      const preview = await call("preview_recycle", snapshot, ids);
      if (page !== view || record.snapshot !== snapshot || ids.length !== record.selection.size ||
          !ids.every((id) => record.selection.has(id))) {
        discardToken(preview.token);
        return;
      }
      if (!preview.token) { notice(preview.message); return; }
      openDecision({ origin, kind: "recycle", title: "确认移入回收站？", summary: preview.message,
        executeLabel: "移入回收站", preview });
    });
  }

  async function previewUndo() {
    await action(async (origin) => {
      const preview = await call("preview_undo");
      if (page !== "overview") { discardToken(preview.token); return; }
      if (!preview.token) { notice(preview.message); return; }
      openDecision({ origin, kind: "undo", title: "撤销最近一批归档？", summary: preview.message,
        executeLabel: "确认撤销", preview });
    });
  }

  function watchToggle() {
    if (!overview || decision || acting) return;
    if (overview.watch.running) {
      action(async () => {
        const result = await call("set_watch", "stop");
        notice(result.message);
        await refreshOverview();
      });
    } else {
      openDecision({ kind: "watch-choice", title: "启动目录监听", summary: "预览监听会记录计划操作。执行监听会按配置归档文件，并将过期安装包移入回收站。",
        executeLabel: "设置执行监听…" });
    }
  }

  async function decide(previewOnly = false) {
    if (acting || !decision) return;
    const choice = closeDecision(false);
    await action(async () => {
      if (choice.kind === "watch-choice") {
        const result = await call("set_watch", previewOnly ? "preview" : "execute");
        if (!previewOnly && result.token) {
          if (page !== "overview") { discardToken(result.token); return; }
          openDecision({ origin: choice.origin, kind: "watch-execute", title: "启用执行监听？", summary: result.message,
            executeLabel: "确认启用", preview: result });
          return;
        }
        notice(result.message);
      } else {
        const token = choice.preview.token;
        // After a confirmation attempt stale rows must never remain actionable.
        let result;
        try { result = await call("confirm", token); }
        finally {
          for (const record of records.values()) invalidate(record);
          if (records.has(page)) { el("filter").value = ""; renderReview(); el("scan").focus(); }
        }
        const issues = result.issues || [];
        const firstIssue = issues[0];
        notice(result.message + (firstIssue ? " · " + firstIssue.path + " " + firstIssue.message : ""), Boolean(firstIssue));
      }
      await refreshOverview();
    });
  }

  function wire() {
    // A dropped file must never navigate away from the document hosting the bridge.
    for (const type of ["dragover", "drop"]) {
      window.addEventListener(type, (event) => event.preventDefault(), true);
    }
    const on = (id, event, handler) => { el(id).addEventListener(event, handler); };
    all("[data-nav]").forEach((node) => node.addEventListener("click", () => navigate(node.dataset.nav)));
    on("theme-toggle", "click", toggleTheme);
    on("refresh-overview", "click", () => refreshOverview());
    on("watch-toggle", "click", watchToggle);
    on("undo", "click", previewUndo);
    on("open-config", "click", () => action(async () => notice((await call("open_config")).message)));
    on("pick-dir", "click", () => {
      const view = page;
      const record = records.get(view);
      const stamp = record.revision;
      action(async () => {
        const picked = await call("choose_directory");
        if (picked.path && page === view && stamp === record.revision) setPath(picked.path);
      });
    });
    on("path-input", "input", (event) => setPath(event.target.value));
    on("path-input", "keydown", (event) => {
      if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); scan(); }
    });
    on("scan", "click", scan);
    on("filter", "input", (event) => {
      const record = records.get(page);
      record.filter = event.target.value;
      record.limit = 120;
      renderReview();
    });
    on("category", "change", (event) => {
      const record = records.get(page);
      record.category = event.target.value;
      record.limit = 120;
      renderReview();
    });
    on("clear-selection", "click", () => {
      records.get(page).selection.clear();
      renderReview();
      el("select-visible").focus();
    });
    function selectVisible() {
      const record = records.get(page);
      if (!record || acting || decision) return;
      for (const row of filtered(record)) if (row.selectable) record.selection.add(row.id);
      renderReview();
    }
    on("select-visible", "click", selectVisible);
    on("review-selection", "click", previewSelection);
    on("review-table", "keydown", (event) => {
      const boxes = Array.from(el("results").querySelectorAll("input:not(:disabled)"));
      const i = boxes.indexOf(document.activeElement);
      if ((event.key === "ArrowDown" || event.key === "ArrowUp") && boxes.length) {
        event.preventDefault();
        boxes[Math.max(0, Math.min(boxes.length - 1, i + (event.key === "ArrowDown" ? 1 : -1)))].focus();
      } else if (event.key === "Enter" && i >= 0) { event.preventDefault(); previewSelection(); }
      else if (event.key.toLowerCase() === "a" && !event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault(); selectVisible();
      }
    });
    on("decision-cancel", "click", () => closeDecision(true));
    on("decision-execute", "click", () => decide(false));
    on("decision-preview", "click", () => decide(true));
    on("decision", "cancel", (event) => { event.preventDefault(); closeDecision(true); });
    on("decision", "keydown", (event) => {
      if (event.key === "Escape") { event.preventDefault(); closeDecision(true); }
      else if (event.key === "Tab") {
        const buttons = Array.from(el("decision").querySelectorAll("button:not([hidden]):not(:disabled)"));
        const first = buttons[0], last = buttons[buttons.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }
    });
    function connect() {
      if (connected || !window.pywebview?.api?.overview) return;
      connected = true;
      notice("");
      refreshControls();
      refreshOverview();
      saveTheme();
    }
    function dateHeading() {
      setText("today-date", new Intl.DateTimeFormat("zh-CN", {
        month: "long", day: "numeric", weekday: "long",
      }).format(new Date()));
    }
    applyTheme(document.documentElement.dataset.theme === "dark" ? "dark" : "light");
    dateHeading();
    navigate("overview");
    window.addEventListener("pywebviewready", connect);
    connect();
    setTimeout(() => {
      if (!connected) notice("尚未连接本地服务，请通过 neat-keeper 的桌面入口打开。", true);
    }, 7000);
    setInterval(() => {
      if (!document.hidden && page === "overview" && !decision && !acting && connected) {
        dateHeading();
        refreshOverview(false);
      }
    }, 12000);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wire, { once: true });
  else wire();
})();
