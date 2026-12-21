/* Static viewer for the crawled source lists.
 * Lists are loaded from data/index.json + JSON Lines chunk files served next
 * to this page (same origin, CDN-compressed); merged import for Legado goes
 * through /all/<kind>.json. */

// absolute paths: relative URLs inherit credentials when the page was opened
// as https://user:pass@host/, and fetch() refuses such URLs
const WEB_DATA = `${location.origin}/data`;

/* Data chunks are hundreds of MB, so they are kept in IndexedDB and only
 * downloaded again when the server's ETag differs (a 304 check costs no
 * body bytes). The page shows cached data immediately, then re-checks in
 * the background and silently swaps in newer data. */
const DB_NAME = "yuancang-data";
const DB_STORE = "files";

function idbOpen() {
  return new Promise((resolve, reject) => {
    if (!("indexedDB" in window)) return reject(new Error("no indexedDB"));
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(DB_STORE);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

function idbRequest(req) {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function idbGet(key) {
  try {
    const db = await idbOpen();
    const tx = db.transaction(DB_STORE, "readonly");
    const value = await idbRequest(tx.objectStore(DB_STORE).get(key));
    db.close();
    return value || null;
  } catch {
    return null;  // private mode or old browser: cache simply unavailable
  }
}

async function idbSet(key, value) {
  try {
    const db = await idbOpen();
    const tx = db.transaction(DB_STORE, "readwrite");
    tx.objectStore(DB_STORE).put(value, key);
    await new Promise((resolve, reject) => {
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error);
    });
    db.close();
  } catch {}
}

const KINDS = {
  book: {
    label: "书源",
    file: "booksource.json",
    name: "bookSourceName",
    url: "bookSourceUrl",
    group: "bookSourceGroup",
    scheme: "yuedu://booksource/importonline?src=",
  },
  sub: {
    label: "订阅源",
    file: "subscribe.json",
    name: "sourceName",
    url: "sourceUrl",
    group: "sourceGroup",
    scheme: "yuedu://rsssource/importonline?src=",
  },
};

const SITE_LABELS = { yuancang: "源仓", yck: "源仓库", yiove: "Yiove" };

// site -> book|sub, so a site chip in the 合集 view can come back
const KINDS_MAP_BY_SITE = { yuancang: "book", yck: "book", yiove: "book" };

const PAGE = 60;
const state = {
  tab: "book",
  site: "all",
  index: null,
  data: { book: [], sub: [] },
  collections: null,
  filtered: [],
  shown: 0,
  selected: new Set(),
  query: "",
  loading: { book: false, sub: false },
  progress: { book: "", sub: "" },
  error: { book: null, sub: null },
};

const $ = (id) => document.getElementById(id);
const listEl = $("list");

function selectedItemsRefs() {
  // [{chunk, pos}] of the selection, in list order
  const out = [];
  state.data[state.tab].forEach((rec, index) => {
    if (state.selected.has(itemId(state.tab, rec.entry, index))) out.push({ chunk: rec.chunk, pos: rec.pos });
  });
  return out;
}

function importSelectedUrl() {
  // /multi/ merges exactly the selected entries into one Legado JSON array.
  // Refs are grouped per chunk ("chunk:pos,pos;chunk:pos") - a few bytes per
  // entry, so thousands of selected sources still fit in one URL.
  const byChunk = new Map();
  for (const r of selectedItemsRefs()) {
    if (!byChunk.has(r.chunk)) byChunk.set(r.chunk, []);
    byChunk.get(r.chunk).push(r.pos);
  }
  const refs = [...byChunk].map(([chunk, pos]) => `${chunk}:${pos.join(",")}`).join(";");
  return `${location.origin}/multi/${KINDS[state.tab].file}?refs=${encodeURIComponent(refs)}`;
}

function fmtBytes(n) {
  if (!n) return "0 B";
  if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
  if (n >= 1024) return Math.round(n / 1024) + " KB";
  return n + " B";
}

/* fetch + JSON.parse with download progress and two retries */
async function fetchJson(url, onProgress) {
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    if (attempt) await new Promise((r) => setTimeout(r, attempt * 3000));
    try {
      // include cookies/basic auth: the Pages site is password protected
      const res = await fetch(url, { credentials: "include" });
      if (!res.ok) throw new Error(`${url.split("/").pop()}: HTTP ${res.status}`);
      if (!res.body) return await res.json();
      const reader = res.body.getReader();
      const chunks = [];
      let received = 0;
      const total = Number(res.headers.get("content-length")) || 0;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value);
        received += value.length;
        onProgress(received, total);
      }
      const all = new Uint8Array(received);
      let off = 0;
      for (const c of chunks) {
        all.set(c, off);
        off += c.length;
      }
      return JSON.parse(new TextDecoder("utf-8").decode(all));
    } catch (err) {
      lastErr = err instanceof Error ? err : new Error(String(err));
    }
  }
  throw lastErr;
}

/* fetch a JSON Lines chunk (one entry per line, lines separated by ",") with two retries */
async function fetchJsonl(url, onProgress) {
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    if (attempt) await new Promise((r) => setTimeout(r, attempt * 3000));
    try {
      const res = await fetch(url, { credentials: "include" });
      if (!res.ok) throw new Error(`${url.split("/").pop()}: HTTP ${res.status}`);
      const text = await res.text();
      const out = [];
      for (let line of text.split("\n")) {
        // tolerate CRLF: a trailing \r is not JSON whitespace to JSON.parse
        line = line.replace(/\r$/, "");
        if (!line) continue;
        // each line except the last carries the comma separating it from the next
        if (line.endsWith(",")) line = line.slice(0, -1);
        out.push(JSON.parse(line));
      }
      return out;
    } catch (err) {
      lastErr = err instanceof Error ? err : new Error(String(err));
    }
  }
  throw lastErr;
}

async function loadIndex() {
  if (!state.index) {
    state.index = await fetchJson(`${WEB_DATA}/index.json`, () => {});
    // drop cached chunks the index no longer references (renamed or removed)
    const live = new Set([...state.index.book, ...state.index.sub, ...(state.index.coll || [])].map((f) => f.file));
    const db = await idbOpen().catch(() => null);
    if (db) {
      const tx = db.transaction(DB_STORE, "readwrite");
      const store = tx.objectStore(DB_STORE);
      const keys = await idbRequest(store.getAllKeys());
      for (const key of keys) {
        if (/^(book|sub)-/.test(key) && !live.has(key)) store.delete(key);
      }
      db.close();
    }
  }
  return state.index;
}

function parseJsonl(text, file) {
  const out = [];
  for (let line of text.split("\n")) {
    // tolerate CRLF: a trailing \r is not JSON whitespace to JSON.parse
    line = line.replace(/\r$/, "");
    if (!line) continue;
    // each line except the last carries the comma separating it from the next
    if (line.endsWith(",")) line = line.slice(0, -1);
    try {
      out.push(JSON.parse(line));
    } catch (err) {
      throw new Error(`${file}: ${err.message}`);
    }
  }
  return out;
}

// one chunk from IndexedDB, or downloaded (and cached) when missing or changed
async function chunkText(file, { etagOnly = false } = {}) {
  const cached = await idbGet(file);
  const headers = {};
  if (cached && cached.etag) headers["If-None-Match"] = cached.etag;
  const res = await fetch(`${WEB_DATA}/${file}`, { headers, credentials: "include" });
  if (res.status === 304 && cached) return { text: cached.text, changed: false };
  if (!res.ok) throw new Error(`${file}: HTTP ${res.status}`);
  if (etagOnly) return { text: cached ? cached.text : null, changed: true };
  const text = await res.text();
  await idbSet(file, { etag: res.headers.get("ETag"), text, saved: Date.now() });
  return { text, changed: true };
}

function setData(kind, files, texts) {
  const items = [];
  files.forEach(({ site, file }, n) => {
    const chunk = parseJsonl(texts[n], file);
    chunk.forEach((entry, pos) => items.push({ entry, chunk: file, pos, site }));
  });
  state.data[kind] = items;
  renderSiteFilter();
  updateCounts();
  if (state.tab === kind) applyFilter();
}

function showDataNote(msg) {
  const el = $("data-note");
  el.hidden = !msg;
  el.textContent = msg || "";
}

async function load(kind) {
  if (state.data[kind].length || state.loading[kind]) return;
  state.loading[kind] = true;
  state.error[kind] = null;
  renderStatus();
  updateCounts();
  try {
    const index = await loadIndex();
    renderSiteFilter();
    const files = index[kind] || [];

    // 1. show what the browser already has, without waiting for the network
    const cached = await Promise.all(files.map((f) => idbGet(f.file)));
    if (cached.every(Boolean)) {
      setData(kind, files, cached.map((c) => c.text));
      showDataNote(`已显示浏览器缓存的数据（${files.length} 块），正在后台检查更新…`);
      state.loading[kind] = false;
      renderStatus();
    } else {
      state.progress[kind] = "首次打开需下载一次，之后从浏览器缓存秒显";
      renderStatus();
    }

    // 2. re-check every chunk in the background, swap in whatever changed.
    // Rebuild the list once at the end: rebuilding per changed chunk would
    // re-parse every entry dozens of times and freeze the page.
    const texts = cached.map((c) => (c ? c.text : null));
    let changed = 0;
    for (let n = 0; n < files.length; n++) {
      const { text, changed: isNew } = await chunkText(files[n].file, { etagOnly: !!cached[n] });
      if (!isNew) continue;
      changed++;
      texts[n] = text;
    }
    if (changed && texts.every(Boolean)) setData(kind, files, texts);
    if (cached.every(Boolean)) {
      showDataNote(changed ? `已在后台更新 ${changed} 块数据` : "数据已是最新");
      setTimeout(() => showDataNote(""), changed ? 8000 : 4000);
    }
  } catch (err) {
    state.error[kind] = String((err && err.message) || err);
  } finally {
    state.loading[kind] = false;
    renderStatus();
    updateCounts();
    if (state.tab === kind) applyFilter();
  }
}

function renderStatus() {
  const kind = state.tab;
  if (state.loading[kind]) {
    $("loading").hidden = false;
    $("loading-text").textContent =
      `正在下载${KINDS[kind].label}数据` + (state.progress[kind] ? `（${state.progress[kind]}）` : "…");
    $("error").hidden = true;
  } else if (state.error[kind]) {
    $("loading").hidden = true;
    $("error").hidden = false;
    $("error-text").textContent = `加载${KINDS[kind].label}失败：${state.error[kind]}`;
  } else {
    $("loading").hidden = true;
    $("error").hidden = true;
  }
}

function itemId(kind, entry, index) {
  return `${kind}:${entry[KINDS[kind].url] || ""}|${entry[KINDS[kind].name] || ""}|${index}`;
}

function renderSiteFilter() {
  const wrap = $("site-filter");
  const data = state.data[state.tab];
  // before the (hundreds of MB of) data finishes downloading, index.json
  // already lists every site that has chunks, so the chips render right away
  const sites = data.length
    ? [...new Set(data.map((r) => r.site))]
    : [...new Set(((state.index && state.index[state.tab]) || []).map((f) => f.site))];
  wrap.hidden = sites.length < 2 || state.tab === "coll";
  wrap.replaceChildren();
  if (sites.length < 2) return;
  const options = [["all", "全部站点"], ...sites.map((s) => [s, SITE_LABELS[s] || s])];
  if (state.tab !== "coll") {
    // collections are a Yiove-only listing: render the chip after Yiove
    options.push(["coll", "合集"]);
  }
  for (const [value, label] of options) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "chip-btn" + ((state.site === value && state.tab !== "coll") || (value === "coll" && state.tab === "coll") ? " active" : "");
    b.textContent = label;
    b.addEventListener("click", () => {
      if (value === "coll") {
        // the 合集 chip switches to the collections view (no entry selection)
        switchTab("coll");
        return;
      }
      if (state.tab === "coll") {
        // in the collection view, a site chip returns to the book/sub list
        switchTab(value === "all" ? "book" : KINDS_MAP_BY_SITE[value]);
      }
      state.site = value;
      renderSiteFilter();
      applyFilter();
    });
    wrap.append(b);
  }
}

function applyFilter() {
  if (state.tab === "coll") return;
  const k = KINDS[state.tab];
  const q = state.query.trim().toLowerCase();
  state.filtered = state.data[state.tab].map((rec, index) => ({ item: rec.entry, rec, index }))
    .filter(({ rec }) => state.site === "all" || rec.site === state.site)
    .filter(({ item }) => {
    if (!q) return true;
    const hay = [item[k.name], item[k.url], item[k.group]].filter(Boolean).join("\n").toLowerCase();
    return hay.includes(q);
  });
  state.shown = 0;
  listEl.replaceChildren();
  renderMore();
  updateSelectToggle();
  $("empty").hidden =
    state.filtered.length > 0 || state.loading[state.tab] || !!state.error[state.tab];
}

function renderMore() {
  if (state.tab === "coll") return;
  const k = KINDS[state.tab];
  const slice = state.filtered.slice(state.shown, state.shown + PAGE);
  const frag = document.createDocumentFragment();
  for (const { item, rec, index } of slice) {
    const id = itemId(state.tab, item, index);
    const li = document.createElement("li");
    li.className = "item";

    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = state.selected.has(id);
    cb.setAttribute("aria-label", `选择 ${item[k.name] || ""}`);
    cb.addEventListener("change", () => {
      cb.checked ? state.selected.add(id) : state.selected.delete(id);
      updateBatchbar();
    });

    const body = document.createElement("div");
    body.className = "item-body";
    const openLink = document.createElement("a");
    openLink.className = "item-open";
    openLink.href = item[k.url] || "#";
    openLink.target = "_blank";
    openLink.rel = "noreferrer noopener";
    if (!item[k.url]) openLink.addEventListener("click", (ev) => ev.preventDefault());
    const name = document.createElement("div");
    name.className = "item-name";
    name.textContent = item[k.name] || "(未命名)";
    const url = document.createElement("div");
    url.className = "item-url";
    url.textContent = item[k.url] || "";
    openLink.append(name, url);
    const chips = document.createElement("div");
    chips.className = "chips";
    for (const tag of String(item[k.group] || "").split(/[,，]/).map((s) => s.trim()).filter(Boolean).slice(0, 4)) {
      const c = document.createElement("span");
      c.className = "chip";
      c.textContent = tag;
      chips.append(c);
    }
    body.append(openLink, chips);

    const actions = document.createElement("div");
    actions.className = "item-actions";
    const copy = document.createElement("button");
    copy.className = "btn";
    copy.type = "button";
    copy.textContent = "复制";
    copy.addEventListener("click", () => {
      copyText(item[k.url] || "").then(() => toast("已复制地址"));
    });
    const open = document.createElement("a");
    open.className = "btn";
    open.textContent = "导入";
    // the reader needs a URL that returns a JSON array, not the source's own site
    open.href = k.scheme + encodeURIComponent(
      `${location.origin}/entry/${rec.chunk}/${rec.pos}`);
    actions.append(copy, open);

    li.append(cb, body, actions);
    frag.append(li);
  }
  listEl.append(frag);
  state.shown += slice.length;
}

/* the 合集 tab: curated bundles the crawler exports as standalone units.
 * collections.json is a few KB, so this tab is instant - no bulk download. */
async function loadCollections() {
  if (state.collections) return;
  try {
    state.collections = await fetchJson(`${WEB_DATA}/collections.json`, () => {});
  } catch {
    state.collections = [];
  }
  renderCollections();
}

function renderCollections() {
  const wrap = $("coll-list");
  wrap.hidden = state.tab !== "coll";
  const colls = state.collections || [];
  $("coll-empty").hidden = !(state.tab === "coll" && state.collections && !colls.length);
  wrap.replaceChildren();
  for (const c of colls) {
    const li = document.createElement("li");
    li.className = "item";

    const body = document.createElement("div");
    body.className = "item-body";
    const name = document.createElement("div");
    name.className = "item-name";
    name.textContent = c.name || c.id;
    const meta = document.createElement("div");
    meta.className = "item-url";
    meta.textContent = `${c.count} 条 · ${SITE_LABELS[c.site] || c.site}`;
    body.append(name, meta);

    // like the entry rows: the reader fetches this URL itself, so it works
    // without the site password
    const url = `${location.origin}/coll/${c.id}.json`;
    const actions = document.createElement("div");
    actions.className = "item-actions";
    const copy = document.createElement("button");
    copy.className = "btn";
    copy.type = "button";
    copy.textContent = "复制";
    copy.addEventListener("click", () => copyText(url).then(() => toast("已复制地址")));
    const download = document.createElement("a");
    download.className = "btn";
    download.textContent = "下载";
    download.href = url;
    download.download = (c.name || c.id).replace(/[\\/:*?"<>|]+/g, " ").trim().slice(0, 50) + ".json";
    const open = document.createElement("a");
    open.className = "btn";
    open.textContent = "导入";
    open.href = KINDS.book.scheme + encodeURIComponent(url);
    actions.append(copy, download, open);

    li.append(body, actions);
    wrap.append(li);
  }
}

function updateCounts() {
  for (const kind of ["book", "sub"]) {
    const el = $(`count-${kind}`);
    if (state.data[kind].length) el.textContent = `(${state.data[kind].length})`;
    else if (state.loading[kind]) el.textContent = "(加载中…)";
    else el.textContent = "";
  }
}

function updateBatchbar() {
  const n = state.selected.size;
  $("batchbar").hidden = n === 0;
  $("selected-count").textContent = `已选 ${n} 条`;
  updateSelectToggle();
}

function allFilteredSelected() {
  return state.filtered.length > 0 &&
    state.filtered.every(({ item, index }) => state.selected.has(itemId(state.tab, item, index)));
}

function updateSelectToggle() {
  // the coll tab has no per-entry selection; KINDS has no entry for it either
  if (state.tab === "coll") return;
  $("select-toggle").textContent = allFilteredSelected() ? "取消" : "全选";
}

function selectedItems() {
  const out = [];
  state.data[state.tab].forEach((item, index) => {
    if (state.selected.has(itemId(state.tab, item, index))) out.push(item);
  });
  return out;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.append(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
}

function download(items) {
  const blob = new Blob([JSON.stringify(items, null, 1)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = KINDS[state.tab].file;
  a.click();
  URL.revokeObjectURL(a.href);
}

let toastTimer;
function toast(msg) {
  let el = document.querySelector(".toast");
  if (!el) {
    el = document.createElement("div");
    el.className = "toast";
    document.body.append(el);
  }
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 1600);
}

function switchTab(tab) {
  state.tab = tab;
  state.site = "all";
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tab));
  if (tab === "coll") {
    // 合集 view: keep the toolbar (search + select all) and site chips
    // for filtering, only the entry list is swapped out
    $("toolbar").hidden = false;
    $("site-filter").hidden = false;
    $("batchbar").hidden = true;
    $("list").hidden = true;
    $("sentinel").hidden = true;
    $("empty").hidden = true;
    $("loading").hidden = true;
    $("error").hidden = true;
    renderCollections();
    loadCollections();
    return;
  }
  $("toolbar").hidden = false;
  $("list").hidden = false;
  $("sentinel").hidden = false;
  $("coll-list").hidden = true;
  $("coll-empty").hidden = true;
  renderStatus();
  renderSiteFilter();
  applyFilter();
  load(tab);
}

function init() {
  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting) && state.shown < state.filtered.length) {
        renderMore();
      }
    }, { rootMargin: "600px" });
    io.observe($("sentinel"));
  } else {
    window.addEventListener("scroll", () => {
      if (innerHeight + scrollY >= document.body.offsetHeight - 600 && state.shown < state.filtered.length) {
        renderMore();
      }
    });
  }

  document.querySelectorAll(".tab").forEach((t) => {
    t.addEventListener("click", () => {
      state.selected.clear();
      updateBatchbar();
      switchTab(t.dataset.tab);
    });
  });

  let searchTimer;
  $("search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = e.target.value;
      applyFilter();
    }, 150);
  });

  // toggles between selecting all filtered entries and clearing them
  $("select-toggle").addEventListener("click", () => {
    const clear = allFilteredSelected();
    for (const { item, index } of state.filtered) {
      const id = itemId(state.tab, item, index);
      clear ? state.selected.delete(id) : state.selected.add(id);
    }
    listEl.querySelectorAll('input[type="checkbox"]').forEach((cb) => { cb.checked = !clear; });
    updateBatchbar();
  });

  $("retry").addEventListener("click", () => load(state.tab));
  $("import-selected").addEventListener("click", () => {
    const n = state.selected.size;
    if (!n) return;
    location.href = KINDS[state.tab].scheme + encodeURIComponent(importSelectedUrl());
    toast(`正在导入 ${n} 条，请在阅读 App 里确认`);
  });
  $("copy-selected").addEventListener("click", () => {
    const urls = selectedItems().map((i) => i[KINDS[state.tab].url]).filter(Boolean).join("\n");
    copyText(urls).then(() => toast(`已复制 ${selectedItems().length} 个地址`));
  });
  $("download-selected").addEventListener("click", () => download(selectedItems()));
  $("clear-selected").addEventListener("click", () => {
    state.selected.clear();
    listEl.querySelectorAll('input[type="checkbox"]').forEach((cb) => { cb.checked = false; });
    updateBatchbar();
  });

  switchTab("book");
}

init();
