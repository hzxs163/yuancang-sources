/* Static viewer for the crawled source lists.
 * Data comes from output/*.json, either served next to this page (local dev)
 * or from the GitHub raw URL of this repository on Qoder Sites. */

const REPO_RAW = "https://raw.githubusercontent.com/hzxs163/yuancang-sources/main";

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

const PAGE = 60;
const state = {
  tab: "book",
  data: { book: [], sub: [] },
  filtered: [],
  shown: 0,
  selected: new Set(),
  query: "",
};

const $ = (id) => document.getElementById(id);
const listEl = $("list");

function dataUrl(kind) {
  // Use the local file when the page is served from the repo, raw URL otherwise.
  if (location.hostname === "localhost" || location.hostname === "127.0.0.1") {
    return `../output/${KINDS[kind].file}`;
  }
  return `${REPO_RAW}/output/${KINDS[kind].file}`;
}

async function load(kind) {
  if (state.data[kind].length) return;
  const res = await fetch(dataUrl(kind));
  if (!res.ok) throw new Error(`加载 ${KINDS[kind].label} 失败 (HTTP ${res.status})`);
  const items = await res.json();
  state.data[kind] = Array.isArray(items) ? items : [];
}

function itemId(kind, item, index) {
  return `${kind}:${item[KINDS[kind].url] || ""}|${item[KINDS[kind].name] || ""}|${index}`;
}

function applyFilter() {
  const k = KINDS[state.tab];
  const q = state.query.trim().toLowerCase();
  state.filtered = state.data[state.tab].map((item, index) => ({ item, index })).filter(({ item }) => {
    if (!q) return true;
    const hay = [item[k.name], item[k.url], item[k.group]].filter(Boolean).join("\n").toLowerCase();
    return hay.includes(q);
  });
  state.shown = 0;
  listEl.replaceChildren();
  renderMore();
  $("empty").hidden = state.filtered.length > 0;
  updateCounts();
}

function renderMore() {
  const k = KINDS[state.tab];
  const slice = state.filtered.slice(state.shown, state.shown + PAGE);
  const frag = document.createDocumentFragment();
  for (const { item, index } of slice) {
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
    open.href = k.scheme + encodeURIComponent(item[k.url] || "");
    actions.append(copy, open);

    li.append(cb, body, actions);
    frag.append(li);
  }
  listEl.append(frag);
  state.shown += slice.length;
}

function updateCounts() {
  $("count-book").textContent = state.data.book.length ? `(${state.data.book.length})` : "";
  $("count-sub").textContent = state.data.sub.length ? `(${state.data.sub.length})` : "";
}

function updateBatchbar() {
  const n = state.selected.size;
  $("batchbar").hidden = n === 0;
  $("selected-count").textContent = `已选 ${n} 条`;
}

function selectedItems() {
  const k = KINDS[state.tab];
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

async function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tab));
  $("error").hidden = true;
  try {
    await load(tab);
  } catch (err) {
    $("error").textContent = err.message;
    $("error").hidden = false;
  }
  const k = KINDS[tab];
  $("import-title").textContent = `一键导入全部${k.label}`;
  $("import-url").textContent = dataUrl(tab);
  $("import-link").href = k.scheme + encodeURIComponent(dataUrl(tab));
  applyFilter();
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

  // acts as a button: select every filtered entry, then reset itself
  $("select-filtered").addEventListener("change", (e) => {
    for (const { item, index } of state.filtered) state.selected.add(itemId(state.tab, item, index));
    e.target.checked = false;
    listEl.querySelectorAll('input[type="checkbox"]').forEach((cb) => { cb.checked = true; });
    updateBatchbar();
  });

  $("import-copy").addEventListener("click", () => copyText(dataUrl(state.tab)).then(() => toast("已复制数据地址")));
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
