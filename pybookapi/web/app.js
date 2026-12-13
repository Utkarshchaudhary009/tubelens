(() => {
  "use strict";

  const API = "/api/v1";
  const PAGE_SIZE = 24;
  const SOURCE_COLORS = [
    "#f3ca7a",
    "#5fd3c4",
    "#b98cff",
    "#ff9f7a",
    "#7ab8ff",
    "#9ee07a",
    "#ff8fb8",
    "#e0d27a",
    "#8fe3e0",
    "#c9a4ff",
    "#ffb37a",
    "#7fe0a8",
  ];

  const state = {
    mode: "search",
    q: "",
    kind: "",
    format: "",
    category: "",
    downloadable: false,
    sort: "relevance",
    yearFrom: "",
    yearTo: "",
    language: "",
    sources: new Set(),
    results: [],
    total: 0,
    next: null,
    loading: false,
    sourcesInfo: [],
    categoriesInfo: [],
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

  const els = {
    form: $("#search-form"),
    input: $("#q"),
    topBtn: $("#top-btn"),
    downloadableToggle: $("#downloadable-toggle"),
    categoryRow: $("#category-row"),
    categoryInput: $("#category-input"),
    filtersToggle: $("#filters-toggle"),
    filterPanel: $("#filter-panel"),
    filterCount: $("#filter-count"),
    kindRow: $("#kind-row"),
    formatRow: $("#format-row"),
    sortRow: $("#sort-row"),
    yearFrom: $("#year-from"),
    yearTo: $("#year-to"),
    language: $("#language"),
    sourceRow: $("#source-row"),
    sourcesClear: $("#sources-clear"),
    filtersReset: $("#filters-reset"),
    status: $("#status"),
    statusCount: $("#status-count"),
    statusMeta: $("#status-meta"),
    sourceStrip: $("#source-strip"),
    warnings: $("#warnings"),
    results: $("#results"),
    empty: $("#empty"),
    emptyTitle: $("#empty-title"),
    emptyCopy: $("#empty-copy"),
    error: $("#error"),
    errorCopy: $("#error-copy"),
    loadmore: $("#loadmore"),
    loadmoreHint: $("#loadmore-hint"),
    dialog: $("#detail"),
    detailBody: $("#detail-body"),
    detailClose: $("#detail-close"),
    toast: $("#toast"),
    sourceCount: $("#source-count"),
    footerSources: $("#footer-sources"),
  };

  const KIND_LABEL = {
    book: "Book",
    audiobook: "Audiobook",
    comics: "Comic",
    paper: "Paper",
    article: "Article",
    magazine: "Magazine",
  };

  const FORMAT_ORDER = ["epub", "pdf", "mobi", "azw3", "cbz", "m4b", "mp3", "txt", "html"];

  /* ---------- helpers ---------- */

  const escapeHtml = (value) =>
    String(value ?? "").replace(/[&<>"']/g, (char) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[char]);

  const sourceColor = (id) => {
    let hash = 0;
    for (let index = 0; index < id.length; index += 1) {
      hash = (hash * 31 + id.charCodeAt(index)) >>> 0;
    }
    return SOURCE_COLORS[hash % SOURCE_COLORS.length];
  };

  const sourcePill = (id, failed = false) =>
    `<span class="source-pill${failed ? " is-failed" : ""}">` +
    `<span class="source-dot" style="--dot:${sourceColor(id)}"></span>` +
    `${escapeHtml(id)}</span>`;

  const initials = (title) => {
    const words = String(title || "")
      .replace(/[^\p{L}\p{N}\s]/gu, " ")
      .split(/\s+/)
      .filter(Boolean);
    if (!words.length) return "?";
    const first = words[0][0] || "";
    const second = words.length > 1 ? words[1][0] : words[0][1] || "";
    return (first + second).toUpperCase();
  };

  const coverMarkup = (work, imageClass = "") =>
    `<div class="cover-fallback"><span>${escapeHtml(initials(work.title))}</span></div>` +
    (work.cover
      ? `<img class="${imageClass}" src="${escapeHtml(work.cover)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" />`
      : "");

  const hydrateCovers = (root = document) => {
    $$(".cover img, .detail-cover img", root).forEach((img) => {
      if (img.dataset.bound) return;
      img.dataset.bound = "1";
      img.addEventListener("load", () => img.classList.add("is-loaded"));
      img.addEventListener("error", () => {
        img.classList.remove("is-loaded");
        img.classList.add("is-broken");
      });
      if (img.complete && img.naturalWidth > 0) img.classList.add("is-loaded");
    });
  };

  const formatCount = (value) => new Intl.NumberFormat().format(value);

  const formatsOf = (work) => {
    const set = new Set((work.assets || []).map((asset) => asset.format));
    return [...set].sort((a, b) => {
      const ai = FORMAT_ORDER.indexOf(a);
      const bi = FORMAT_ORDER.indexOf(b);
      return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi);
    });
  };

  const downloadUrl = (id, index, inline = false, asset = null) => {
    const base = asset?.download_url || `${API}/download/${encodeURIComponent(id)}?index=${index}`;
    if (!inline) return base;
    return `${base}${base.includes("?") ? "&" : "?"}inline=1`;
  };

  const isReadablePage = (asset) => asset?.format === "html";

  const primaryAsset = (work) => {
    const assets = work.assets || [];
    for (const format of FORMAT_ORDER) {
      const match = assets.find((asset) => asset.format === format);
      if (match) return match;
    }
    return assets[0] || null;
  };

  const toast = (message) => {
    els.toast.textContent = message;
    els.toast.classList.add("is-visible");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => els.toast.classList.remove("is-visible"), 2200);
  };

  const copyText = async (text) => {
    try {
      await navigator.clipboard.writeText(text);
      toast("Copied to clipboard");
    } catch {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.append(area);
      area.select();
      try {
        document.execCommand("copy");
        toast("Copied to clipboard");
      } catch {
        toast("Could not copy");
      }
      area.remove();
    }
  };

  /* ---------- filters ---------- */

  const activeFilterCount = () => {
    let count = 0;
    if (state.kind) count += 1;
    if (state.format) count += 1;
    if (state.category) count += 1;
    if (state.downloadable) count += 1;
    if (state.sort !== "relevance") count += 1;
    if (state.yearFrom) count += 1;
    if (state.yearTo) count += 1;
    if (state.language) count += 1;
    if (state.sources.size) count += 1;
    return count;
  };

  const syncModeButtons = () => {
    els.topBtn.setAttribute("aria-pressed", String(state.mode === "top"));
    els.downloadableToggle.setAttribute("aria-pressed", String(state.downloadable));
  };

  const renderCategories = () => {
    const chips = [
      '<button class="chip" type="button" data-category="" aria-pressed="false">All topics</button>',
      ...state.categoriesInfo.map(
        (cat) =>
          `<button class="chip" type="button" data-category="${escapeHtml(cat.id)}" aria-pressed="false">${escapeHtml(cat.label)}</button>`,
      ),
    ];
    els.categoryRow.innerHTML = chips.join("");
    syncCategorySelection();
  };

  const syncCategorySelection = () => {
    const active = state.category.toLowerCase();
    $$("[data-category]", els.categoryRow).forEach((item) => {
      item.setAttribute("aria-pressed", String(item.dataset.category === active));
    });
    els.categoryInput.value = state.category;
  };

  const loadCategories = async () => {
    try {
      const response = await fetch(`${API}/categories`);
      if (!response.ok) throw new Error("categories");
      state.categoriesInfo = await response.json();
    } catch {
      state.categoriesInfo = [
        { id: "fiction", label: "Fiction" },
        { id: "self-help", label: "Self-Help" },
        { id: "business", label: "Business" },
        { id: "finance", label: "Finance & Money" },
        { id: "science", label: "Science" },
        { id: "technology", label: "Technology" },
        { id: "history", label: "History" },
        { id: "classics", label: "Classics" },
      ];
    }
    renderCategories();
  };

  const syncFilterCount = () => {
    const count = activeFilterCount();
    els.filterCount.hidden = count === 0;
    els.filterCount.textContent = String(count);
  };

  const renderSources = () => {
    if (!state.sourcesInfo.length) {
      els.sourceRow.innerHTML =
        '<span class="status-meta">Sources unavailable right now.</span>';
      return;
    }
    els.sourceRow.innerHTML = state.sourcesInfo
      .map((source) => {
        const active = state.sources.has(source.id);
        return (
          `<button class="chip source-chip" type="button" data-source="${escapeHtml(source.id)}"` +
          ` aria-pressed="${active}" title="${escapeHtml(source.description)}">` +
          `<span class="source-dot" style="--dot:${sourceColor(source.id)}"></span>` +
          `${escapeHtml(source.id)}</button>`
        );
      })
      .join("");
  };

  const loadSources = async () => {
    try {
      const response = await fetch(`${API}/sources`);
      if (!response.ok) throw new Error("sources");
      state.sourcesInfo = await response.json();
      const count = state.sourcesInfo.length;
      els.sourceCount.textContent = String(count);
      els.footerSources.textContent = `${count} sources`;
      renderSources();
    } catch {
      els.sourceRow.innerHTML =
        '<span class="status-meta">Could not load the source list.</span>';
    }
  };

  /* ---------- rendering ---------- */

  const cardMarkup = (work, index) => {
    const authors = (work.authors || []).slice(0, 2).join(", ");
    const extraAuthors = (work.authors || []).length > 2 ? " et al." : "";
    const score = Math.round((work.score || 0) * 100);
    const formats = formatsOf(work);
    const primary = primaryAsset(work);
    const primaryIndex = primary ? (work.assets || []).indexOf(primary) : -1;
    return `
      <article class="card" tabindex="0" role="button" data-id="${escapeHtml(work.id)}"
        style="animation-delay:${Math.min(index, 11) * 28}ms" aria-label="${escapeHtml(work.title)}">
        <div class="cover">
          ${coverMarkup(work)}
          <div class="cover-badges">
            <span class="badge">${escapeHtml(KIND_LABEL[work.kind] || work.kind)}</span>
            <span class="badge badge-score">${score}%</span>
          </div>
          <span class="cover-source">
            <span class="source-dot" style="--dot:${sourceColor(work.source)}"></span>
            ${escapeHtml(work.source)}
          </span>
        </div>
        <div class="card-body">
          <h3 class="card-title">${escapeHtml(work.title)}</h3>
          <p class="card-authors">${authors ? escapeHtml(authors + extraAuthors) : "Unknown author"}</p>
          <div class="card-meta">
            ${work.year ? `<span>${work.year}</span><span class="dot"></span>` : ""}
            <span>${escapeHtml(KIND_LABEL[work.kind] || work.kind)}</span>
            ${work.pages ? `<span class="dot"></span><span>${formatCount(work.pages)} pp</span>` : ""}
          </div>
          ${
            formats.length
              ? `<div class="formats">${formats
                  .slice(0, 4)
                  .map(
                    (format) =>
                      `<span class="format${format === "epub" || format === "pdf" || format === "txt" ? " is-free" : ""}">${escapeHtml(format)}</span>`,
                  )
                  .join("")}</div>`
              : ""
          }
          <div class="card-actions">
            ${
              primary
                ? isReadablePage(primary)
                  ? `<a class="card-download" href="${escapeHtml(downloadUrl(work.id, primaryIndex, true, primary))}" target="_blank" rel="noreferrer">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 4h6v6m0-6-8 8M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5" stroke-linecap="round" stroke-linejoin="round"/></svg>
                      Read online
                    </a>`
                  : `<a class="card-download" href="${escapeHtml(downloadUrl(work.id, primaryIndex, false, primary))}" download target="_blank" rel="noreferrer">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0 4-4m-4 4-4-4M5 19h14" stroke-linecap="round" stroke-linejoin="round"/></svg>
                      Download ${escapeHtml(primary.format.toUpperCase())}
                    </a>`
                : `<button class="card-download card-download-muted" type="button" data-open-id="${escapeHtml(work.id)}">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" stroke-linecap="round" stroke-linejoin="round"/></svg>
                    Details &amp; files
                  </button>`
            }
          </div>
        </div>
      </article>`;
  };

  const skeletonMarkup = (count = 10) =>
    Array.from({ length: count }, () => `
      <div class="skeleton" aria-hidden="true">
        <div class="sk-cover"></div>
        <div class="sk-lines">
          <div class="sk-line"></div>
          <div class="sk-line short"></div>
        </div>
      </div>`).join("");

  const renderResults = (append = false) => {
    if (!append) {
      els.results.innerHTML = state.results.map(cardMarkup).join("");
    } else {
      const start = state.results.length - state.lastBatch;
      els.results.insertAdjacentHTML(
        "beforeend",
        state.results.slice(start).map((work, index) => cardMarkup(work, index)).join(""),
      );
    }
    hydrateCovers(els.results);
    const hasResults = state.results.length > 0;
    els.results.hidden = !hasResults;
    els.empty.hidden = hasResults;
    if (!hasResults) {
      const filtered = activeFilterCount() > 0;
      els.emptyTitle.textContent = filtered ? "No matches with these filters" : "Nothing on this shelf";
      els.emptyCopy.textContent = filtered
        ? "Try removing a filter, widening the years, or choosing all sources."
        : "Try a shorter query, a different spelling, or another catalog.";
    }
    els.loadmore.hidden = state.next === null;
    if (state.next !== null) {
      els.loadmoreHint.textContent = `${formatCount(state.results.length)} of ${formatCount(state.total)}`;
    }
  };

  const renderStatus = (data) => {
    els.status.hidden = false;
    const elapsed = Math.round(
      (data.sources || []).reduce((max, source) => Math.max(max, source.elapsed_ms || 0), 0),
    );
    const okSources = (data.sources || []).filter((source) => source.ok).length;
    els.statusCount.innerHTML = `<em>${formatCount(data.total)}</em> results`;
    els.statusMeta.textContent =
      `${okSources}/${(data.sources || []).length} sources · ${elapsed} ms · ` +
      `showing ${formatCount(data.results.length)}`;
    els.sourceStrip.innerHTML = (data.sources || [])
      .map((source) =>
        source.ok
          ? `<span class="source-pill" title="${source.count} results in ${Math.round(source.elapsed_ms)} ms">` +
            `<span class="source-dot" style="--dot:${sourceColor(source.source)}"></span>` +
            `${escapeHtml(source.source)} <span style="color:var(--faint)">${source.count}</span></span>`
          : `<span class="source-pill is-failed" title="${escapeHtml(source.error || "failed")}">` +
            `<span class="source-dot" style="--dot:#ff8f85"></span>${escapeHtml(source.source)}</span>`,
      )
      .join("");
  };

  const renderWarnings = (warnings) => {
    if (!warnings || !warnings.length) {
      els.warnings.hidden = true;
      els.warnings.innerHTML = "";
      return;
    }
    els.warnings.innerHTML = warnings
      .map((warning) => `<div class="warning">${escapeHtml(warning)}</div>`)
      .join("");
    els.warnings.hidden = false;
  };

  const showError = (message, { keepResults = false } = {}) => {
    els.error.hidden = false;
    els.errorCopy.textContent = message;
    if (!keepResults) {
      els.results.hidden = true;
      els.empty.hidden = true;
      els.loadmore.hidden = true;
    }
  };

  const resetError = () => {
    els.error.hidden = true;
  };

  /* ---------- search ---------- */

  const params = (offset) => {
    const query = new URLSearchParams();
    if (state.mode !== "top" && state.q) query.set("q", state.q);
    query.set("limit", String(PAGE_SIZE));
    query.set("offset", String(offset));
    if (state.mode !== "top") query.set("sort", state.sort);
    if (state.kind) query.set("kinds", state.kind);
    if (state.format) query.set("format", state.format);
    if (state.category) query.set("category", state.category);
    if (state.downloadable) query.set("downloadable", "true");
    if (state.yearFrom) query.set("year_from", state.yearFrom);
    if (state.yearTo) query.set("year_to", state.yearTo);
    if (state.language) query.set("language", state.language);
    if (state.sources.size) query.set("sources", [...state.sources].join(","));
    return query;
  };

  const runSearch = async ({ append = false, mode = null } = {}) => {
    if (mode) state.mode = mode;
    const query = els.input.value.trim();
    if (state.mode !== "top" && !query && !state.category) {
      state.mode = "top";
    }
    if (state.loading) return;
    state.q = query;
    state.loading = true;
    syncModeButtons();
    resetError();
    els.results.setAttribute("aria-busy", "true");

    const offset = append ? state.next ?? 0 : 0;
    if (!append) {
      state.results = [];
      state.total = 0;
      state.next = null;
      els.results.innerHTML = skeletonMarkup(10);
      els.results.hidden = false;
      els.empty.hidden = true;
      els.loadmore.hidden = true;
      els.status.hidden = true;
      els.warnings.hidden = true;
    } else {
      els.loadmore.disabled = true;
    }

    const endpoint = state.mode === "top" ? "top" : "search";
    const url = `${API}/${endpoint}?${params(offset).toString()}`;
    try {
      const response = await fetch(url);
      const data = await response.json();
      if (!response.ok) {
        throw new Error(data?.error?.message || `Request failed (${response.status})`);
      }
      state.lastBatch = data.results.length;
      state.results = append ? state.results.concat(data.results) : data.results;
      state.total = data.total;
      state.next = data.next_offset;
      renderResults(append);
      renderStatus(data);
      renderWarnings(data.warnings);
      const pageUrl = new URL(window.location.href);
      if (state.mode === "top") {
        pageUrl.searchParams.delete("q");
        pageUrl.searchParams.set("mode", "top");
      } else {
        pageUrl.searchParams.delete("mode");
        if (state.q) pageUrl.searchParams.set("q", state.q);
        else pageUrl.searchParams.delete("q");
      }
      if (state.category) pageUrl.searchParams.set("category", state.category);
      else pageUrl.searchParams.delete("category");
      history.replaceState(null, "", pageUrl);
    } catch (error) {
      showError(error.message || "The API did not respond.", {
        keepResults: append && state.results.length > 0,
      });
    } finally {
      state.loading = false;
      els.results.setAttribute("aria-busy", "false");
      els.loadmore.disabled = false;
    }
  };

  /* ---------- detail ---------- */

  const detailMeta = (work) => {
    const rows = [];
    if (work.year) rows.push(["Year", work.year]);
    if (work.publisher) rows.push(["Publisher", work.publisher]);
    if (work.pages) rows.push(["Pages", formatCount(work.pages)]);
    if (work.language) rows.push(["Language", work.language]);
    if (work.series) rows.push(["Series", work.series]);
    if (work.isbn?.length) rows.push(["ISBN", work.isbn.join(", ")]);
    for (const key of ["doi", "arxiv", "gutenberg", "openlibrary", "lccn", "oclc", "md5"]) {
      if (work.identifiers?.[key]) rows.push([key.toUpperCase(), work.identifiers[key]]);
    }
    return rows;
  };

  const renderDetail = (work) => {
    const authors = (work.authors || []).join(", ");
    const score = Math.round((work.score || 0) * 100);
    const primary = primaryAsset(work);
    const assets = work.assets || [];
    const primaryIndex = primary ? assets.indexOf(primary) : -1;
    const primaryInline = primary ? ["html", "txt"].includes(primary.format) : false;
    const meta = detailMeta(work);
    const external = work.source_url;

    els.detailBody.innerHTML = `
      <div class="detail-hero">
        <div class="detail-cover">${coverMarkup(work)}</div>
        <div class="detail-info">
          <div class="detail-kicker">
            <span class="badge">${escapeHtml(KIND_LABEL[work.kind] || work.kind)}</span>
            ${sourcePill(work.source)}
            <span class="badge badge-score">${score}% match</span>
            ${work.license ? `<span class="badge">${escapeHtml(work.license)}</span>` : ""}
          </div>
          <h2 class="detail-title" id="detail-title">${escapeHtml(work.title)}</h2>
          <p class="detail-authors">${authors ? `by ${escapeHtml(authors)}` : "Unknown author"}</p>
          <div class="detail-actions">
            ${
              primary
                ? isReadablePage(primary)
                  ? `<a class="btn btn-primary" href="${escapeHtml(downloadUrl(work.id, primaryIndex, true, primary))}" target="_blank" rel="noreferrer">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 4h6v6m0-6-8 8M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5" stroke-linecap="round" stroke-linejoin="round"/></svg>
                      Read online
                    </a>`
                  : `<a class="btn btn-primary" href="${escapeHtml(downloadUrl(work.id, primaryIndex, false, primary))}" download target="_blank" rel="noreferrer">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 3v12m0 0 4-4m-4 4-4-4M5 19h14" stroke-linecap="round" stroke-linejoin="round"/></svg>
                      Download ${escapeHtml(primary.format.toUpperCase())}
                    </a>`
                : ""
            }
            ${
              primary && primary.format === "txt"
                ? `<a class="btn" href="${escapeHtml(downloadUrl(work.id, primaryIndex, true, primary))}" target="_blank" rel="noreferrer">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 4h6v6m0-6-8 8M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5" stroke-linecap="round" stroke-linejoin="round"/></svg>
                    Read inline
                  </a>`
                : ""
            }
            ${
              assets.some((a) => ["txt", "html", "htm", "xhtml", "epub", "pdf"].includes((a.format || "").toLowerCase()))
                ? `<a class="btn" href="/ui/tts.html?work_id=${encodeURIComponent(work.id)}">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M11 5 6 9H2v6h4l5 4V5zm4.5 3.5a5 5 0 0 1 0 7m2.8-9.8a9 9 0 0 1 0 12.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
                    Listen (Kokoro TTS)
                  </a>`
                : ""
            }
            ${
              external
                ? `<a class="btn" href="${escapeHtml(external)}" target="_blank" rel="noreferrer">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 4h6v6m0-6-8 8M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5" stroke-linecap="round" stroke-linejoin="round"/></svg>
                    Source page
                  </a>`
                : ""
            }
            <button class="btn" type="button" data-copy="${escapeHtml(work.id)}">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h8" stroke-linecap="round"/></svg>
              Copy ID
            </button>
          </div>
          ${
            meta.length
              ? `<dl class="meta-grid">${meta
                  .map(([label, value]) => `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`)
                  .join("")}</dl>`
              : ""
          }
        </div>
      </div>
      ${
        work.description
          ? `<section class="detail-section"><h3>About</h3><p class="detail-description">${escapeHtml(work.description)}</p></section>`
          : ""
      }
      ${
        work.subjects?.length
          ? `<section class="detail-section"><h3>Subjects</h3><div class="subject-row">${work.subjects
              .slice(0, 18)
              .map((subject) => `<span class="subject">${escapeHtml(subject)}</span>`)
              .join("")}</div></section>`
          : ""
      }
      ${
        assets.length
          ? `<section class="detail-section"><h3>Available files</h3><div class="asset-list">${assets
              .map(
                (asset, assetIndex) => `
                <a class="asset" href="${escapeHtml(downloadUrl(work.id, assetIndex, false, asset))}" download target="_blank" rel="noreferrer">
                  <span class="asset-left">
                    <span class="asset-format">${escapeHtml(asset.format)}</span>
                    <span>
                      <span class="asset-name">${escapeHtml(asset.format.toUpperCase())}${asset.size ? ` · ${Math.round(asset.size / 1024 / 1024)} MB` : ""}</span>
                      <span class="asset-url">${escapeHtml(downloadUrl(work.id, assetIndex, false, asset))}</span>
                    </span>
                  </span>
                  <span class="asset-arrow">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0 4-4m-4 4-4-4M5 19h14" stroke-linecap="round" stroke-linejoin="round"/></svg>
                    Download
                  </span>
                </a>`,
              )
              .join("")}</div></section>`
          : ""
      }
      <section class="detail-section">
        <h3>Identifiers</h3>
        <div class="subject-row">
          <span class="subject">${escapeHtml(work.id)}</span>
          ${Object.entries(work.identifiers || {})
            .map(([key, value]) => `<span class="subject">${escapeHtml(key)}: ${escapeHtml(value)}</span>`)
            .join("")}
        </div>
      </section>`;

    hydrateCovers(els.dialog);
  };

  const openDetail = async (id) => {
    els.detailBody.innerHTML =
      '<div class="detail-loading"><div class="spinner" role="status" aria-label="Loading details"></div></div>';
    if (!els.dialog.open) {
      els.dialog.showModal();
      document.body.classList.add("modal-open");
    }
    try {
      const response = await fetch(`${API}/works/${encodeURIComponent(id)}`);
      const data = await response.json();
      if (!response.ok) throw new Error(data?.error?.message || "Could not load this work.");
      renderDetail(data);
    } catch (error) {
      els.detailBody.innerHTML = `<div class="detail-error">${escapeHtml(error.message)}</div>`;
    }
  };

  /* ---------- events ---------- */

  els.form.addEventListener("submit", (event) => {
    event.preventDefault();
    runSearch({ mode: els.input.value.trim() ? "search" : "top" });
  });

  $$("[data-quick]").forEach((button) => {
    button.addEventListener("click", () => {
      els.input.value = button.dataset.quick;
      runSearch({ mode: "search" });
      els.input.focus();
    });
  });

  els.topBtn.addEventListener("click", () => {
    els.input.value = "";
    runSearch({ mode: "top" });
  });

  els.downloadableToggle.addEventListener("click", () => {
    state.downloadable = !state.downloadable;
    syncModeButtons();
    syncFilterCount();
    runSearch();
  });

  els.categoryRow.addEventListener("click", (event) => {
    const button = event.target.closest("[data-category]");
    if (!button) return;
    state.category = button.dataset.category;
    syncCategorySelection();
    syncFilterCount();
    if (!els.input.value.trim()) {
      runSearch({ mode: "top" });
    } else {
      runSearch();
    }
  });

  els.categoryInput.addEventListener("change", () => {
    state.category = els.categoryInput.value.trim();
    syncCategorySelection();
    syncFilterCount();
    if (!els.input.value.trim()) {
      runSearch({ mode: "top" });
    } else {
      runSearch();
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && !/input|textarea|select/i.test(document.activeElement.tagName)) {
      event.preventDefault();
      els.input.focus();
      els.input.select();
    }
    if (event.key === "Escape" && els.dialog.open) {
      els.dialog.close();
    }
  });

  els.filtersToggle.addEventListener("click", () => {
    const open = els.filtersToggle.getAttribute("aria-expanded") === "true";
    els.filtersToggle.setAttribute("aria-expanded", String(!open));
    els.filterPanel.hidden = open;
  });

  els.kindRow.addEventListener("click", (event) => {
    const button = event.target.closest("[data-kind]");
    if (!button) return;
    state.kind = button.dataset.kind;
    $$("[data-kind]", els.kindRow).forEach((item) => {
      item.setAttribute("aria-pressed", String(item === button));
    });
    syncFilterCount();
    runSearch();
  });

  els.formatRow.addEventListener("click", (event) => {
    const button = event.target.closest("[data-format]");
    if (!button) return;
    state.format = button.dataset.format;
    $$("[data-format]", els.formatRow).forEach((item) => {
      item.setAttribute("aria-pressed", String(item === button));
    });
    syncFilterCount();
    runSearch();
  });

  els.sortRow.addEventListener("click", (event) => {
    const button = event.target.closest("[data-sort]");
    if (!button) return;
    state.sort = button.dataset.sort;
    $$("[data-sort]", els.sortRow).forEach((item) => {
      item.setAttribute("aria-pressed", String(item === button));
    });
    syncFilterCount();
    runSearch();
  });

  els.sourceRow.addEventListener("click", (event) => {
    const button = event.target.closest("[data-source]");
    if (!button) return;
    const id = button.dataset.source;
    if (state.sources.has(id)) {
      state.sources.delete(id);
      button.setAttribute("aria-pressed", "false");
    } else {
      state.sources.add(id);
      button.setAttribute("aria-pressed", "true");
    }
    syncFilterCount();
    runSearch();
  });

  const numberOrEmpty = (value) => (/^\d+$/.test(value) ? value : "");

  els.yearFrom.addEventListener("change", () => {
    state.yearFrom = numberOrEmpty(els.yearFrom.value.trim());
    syncFilterCount();
    runSearch();
  });
  els.yearTo.addEventListener("change", () => {
    state.yearTo = numberOrEmpty(els.yearTo.value.trim());
    syncFilterCount();
    runSearch();
  });
  els.language.addEventListener("change", () => {
    state.language = els.language.value.trim();
    syncFilterCount();
    runSearch();
  });

  els.sourcesClear.addEventListener("click", () => {
    state.sources.clear();
    renderSources();
    syncFilterCount();
    runSearch();
  });

  els.filtersReset.addEventListener("click", () => {
    state.kind = "";
    state.format = "";
    state.category = "";
    state.downloadable = false;
    state.sort = "relevance";
    state.yearFrom = "";
    state.yearTo = "";
    state.language = "";
    state.sources.clear();
    els.yearFrom.value = "";
    els.yearTo.value = "";
    els.language.value = "";
    $$("[data-kind]", els.kindRow).forEach((item) =>
      item.setAttribute("aria-pressed", String(item.dataset.kind === "")),
    );
    $$("[data-format]", els.formatRow).forEach((item) =>
      item.setAttribute("aria-pressed", String(item.dataset.format === "")),
    );
    $$("[data-sort]", els.sortRow).forEach((item) =>
      item.setAttribute("aria-pressed", String(item.dataset.sort === "relevance")),
    );
    syncCategorySelection();
    syncModeButtons();
    renderSources();
    syncFilterCount();
    runSearch();
  });

  els.loadmore.addEventListener("click", () => {
    if (state.next === null) return;
    runSearch({ append: true });
  });

  els.results.addEventListener("click", (event) => {
    if (event.target.closest("a[href]")) return;
    const detailBtn = event.target.closest("[data-open-id]");
    if (detailBtn) {
      openDetail(detailBtn.dataset.openId);
      return;
    }
    const card = event.target.closest("[data-id]");
    if (card) openDetail(card.dataset.id);
  });

  els.results.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const card = event.target.closest("[data-id]");
    if (!card) return;
    event.preventDefault();
    openDetail(card.dataset.id);
  });

  els.detailBody.addEventListener("click", (event) => {
    const button = event.target.closest("[data-copy]");
    if (button) copyText(button.dataset.copy);
  });

  els.detailClose.addEventListener("click", () => els.dialog.close());
  els.dialog.addEventListener("click", (event) => {
    if (event.target === els.dialog) els.dialog.close();
  });
  els.dialog.addEventListener("close", () => {
    els.detailBody.innerHTML = "";
    document.body.classList.remove("modal-open");
  });

  /* ---------- boot ---------- */

  const boot = async () => {
    syncFilterCount();
    syncModeButtons();
    await Promise.all([loadSources(), loadCategories()]);
    const current = new URL(window.location.href).searchParams;
    const initial = current.get("q");
    const initialCategory = current.get("category") || "";
    const initialMode = current.get("mode");
    if (initialCategory) {
      state.category = initialCategory;
      syncCategorySelection();
      syncFilterCount();
    }
    if (initialMode === "top" || (!initial && initialCategory)) {
      els.input.value = "";
      runSearch({ mode: "top" });
    } else {
      els.input.value = initial || "Dune";
      runSearch({ mode: "search" });
    }
  };

  boot();
})();
