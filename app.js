// seedcrawl start and watch pages. Everything that comes from the API is set
// with textContent or as an SVG/canvas value, never parsed as HTML: reasons
// are written by a model reading untrusted pages.
"use strict";

(function () {
  const API = String(window.SEEDCRAWL_API || "").replace(/\/+$/, "");
  // Served by the API itself, the watch view lives at /jobs/{id}; built for
  // GitHub Pages it is ?job={id} next to index.html.
  const PAGES = window.SEEDCRAWL_MODE === "pages";
  const OPEN = window.SEEDCRAWL_OPEN === true;
  // Keyless crawls have smaller budgets; the API enforces them, the form shows them.
  const OPEN_LIMITS = OPEN ? openLimits(window.SEEDCRAWL_OPEN_LIMITS) : null;
  const EXAMPLE_JOB = String(window.SEEDCRAWL_EXAMPLE_JOB || "");
  const JOB_ID = /^[A-Za-z0-9_-]{1,64}$/;
  const KEY_STORAGE = "seedcrawl.apiKey";
  const THEME_STORAGE = "seedcrawl.theme";
  const MAX_GRAPH_NODES = 2000;
  const PAGE_SIZE = 500;
  const LABELLED_RELEVANT = 8;
  const JOB_REFRESH_MS = 4000;
  const STREAM_RETRY_MS = 5000;
  const REDUCED_MOTION = window.matchMedia("(prefers-reduced-motion: reduce)");

  const EXAMPLE = {
    seeds: ["https://www.python.org/community/", "https://www.djangoproject.com/"],
    lookingFor: "open-source Python web frameworks and libraries with their own project websites",
    pages: 200,
    usd: "0.20",
    minutes: 10,
  };

  const STOP_REASONS = {
    budget_pages: "Page budget reached",
    budget_usd: "Spend budget reached",
    budget_minutes: "Time budget reached",
    daily_cap: "Daily spend cap reached",
    frontier_empty: "Ran out of links to follow",
    user_stop: "Stopped by its owner",
    term_expansion_failed: "Could not read the description",
  };

  const $ = (id) => document.getElementById(id);
  const numberFormat = new Intl.NumberFormat("en-US");
  const fmt = (n) => numberFormat.format(n);

  // Routing and links

  function apiUrl(path) {
    return API + path;
  }

  function startHref() {
    return PAGES ? window.location.pathname : "/";
  }

  // The page builds its own watch links; it never follows the API's watch_url.
  function watchHref(jobId) {
    const id = encodeURIComponent(jobId);
    return PAGES ? window.location.pathname + "?job=" + id : "/jobs/" + id;
  }

  function jobIdFromLocation() {
    const id = PAGES
      ? new URLSearchParams(window.location.search).get("job")
      : (window.location.pathname.match(/\/jobs\/([^/]+)$/) || [])[1];
    return id && JOB_ID.test(id) ? id : null;
  }

  function siteHref(domain) {
    return "https://" + domain + "/";
  }

  // Storage that may be unavailable (private windows, blocked site data).

  function readStorage(store, key) {
    try {
      return window[store].getItem(key);
    } catch (err) {
      return null;
    }
  }

  function writeStorage(store, key, value) {
    try {
      window[store].setItem(key, value);
    } catch (err) {
      // The page works without it.
    }
  }

  // Theme

  function applyTheme(choice) {
    if (choice === "light" || choice === "dark") {
      document.documentElement.dataset.theme = choice;
    } else {
      delete document.documentElement.dataset.theme;
    }
  }

  function setUpTheme(onChange) {
    const select = $("theme");
    const saved = readStorage("localStorage", THEME_STORAGE) || "system";
    select.value = ["light", "dark"].includes(saved) ? saved : "system";
    applyTheme(select.value);
    select.addEventListener("change", () => {
      writeStorage("localStorage", THEME_STORAGE, select.value);
      applyTheme(select.value);
      onChange();
    });
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", onChange);
  }

  // API calls

  class ApiError extends Error {
    constructor(status, code, message, details) {
      super(message);
      this.status = status;
      this.code = code;
      this.details = Array.isArray(details) ? details : [];
    }
  }

  async function request(path, options) {
    let response;
    try {
      response = await fetch(apiUrl(path), options);
    } catch (err) {
      throw new ApiError(0, "unreachable", "I could not reach the seedcrawl API.");
    }
    let body = null;
    try {
      body = await response.json();
    } catch (err) {
      body = null;
    }
    if (!response.ok) {
      const error = (body && body.error) || {};
      throw new ApiError(
        response.status,
        error.code || "error",
        error.message || "The API answered with status " + response.status + ".",
        error.details,
      );
    }
    return body;
  }

  // Start view

  function showStart() {
    document.title = "Start a crawl · seedcrawl";
    $("start-view").hidden = false;
    const form = $("start-form");
    const savedKey = readStorage("sessionStorage", KEY_STORAGE);
    fillExample();
    if (savedKey) $("api-key").value = savedKey;
    $("key-note").textContent = API
      ? "Your key stays in this browser tab and is only sent to " + API + ", in the Authorization header."
      : "Your key stays in this browser tab and is only sent to this API, in the Authorization header.";
    $("key-field").hidden = OPEN;
    $("open-note").hidden = !OPEN;
    if (OPEN_LIMITS) applyOpenLimits(OPEN_LIMITS);
    if (JOB_ID.test(EXAMPLE_JOB)) {
      $("example-job-link").setAttribute("href", watchHref(EXAMPLE_JOB));
      $("example-job").hidden = false;
    }
    $("clear-example").addEventListener("click", () => {
      $("seeds").value = "";
      $("looking-for").value = "";
      $("example-note").hidden = true;
      $("seeds").focus();
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      submitJob(form);
    });
  }

  function fillExample() {
    const limits = OPEN_LIMITS || { pages: Infinity, usd: Infinity, minutes: Infinity };
    $("seeds").value = EXAMPLE.seeds.join("\n");
    $("looking-for").value = EXAMPLE.lookingFor;
    $("budget-pages").value = Math.min(EXAMPLE.pages, limits.pages);
    $("budget-usd").value = Math.min(Number(EXAMPLE.usd), limits.usd).toFixed(2);
    $("budget-minutes").value = Math.min(EXAMPLE.minutes, limits.minutes);
  }

  function openLimits(raw) {
    const limits = raw || {};
    const pages = Number(limits.pages);
    const usd = Number(limits.usd);
    const minutes = Number(limits.minutes);
    return [pages, usd, minutes].every((n) => Number.isFinite(n) && n > 0) ? { pages, usd, minutes } : null;
  }

  function applyOpenLimits(limits) {
    const usd = "$" + limits.usd.toFixed(2);
    $("open-note").textContent = "Open demo: crawls without a key are limited to " + fmt(limits.pages) +
      " pages, " + usd + " and " + limits.minutes + " minutes each.";
    $("budget-pages").max = limits.pages;
    $("budget-usd").max = limits.usd;
    $("budget-minutes").max = limits.minutes;
    $("pages-hint").textContent = "1 to " + fmt(limits.pages);
    $("usd-hint").textContent = "Up to " + usd;
    $("minutes-hint").textContent = "1 to " + limits.minutes;
  }

  function clearErrors() {
    document.querySelectorAll(".field-error").forEach((node) => {
      node.hidden = true;
      node.textContent = "";
    });
    document.querySelectorAll("[aria-invalid]").forEach((node) => node.removeAttribute("aria-invalid"));
    const result = $("form-result");
    result.hidden = true;
    result.className = "form-result";
    result.replaceChildren();
  }

  const FIELD_INPUTS = {
    seeds: "seeds",
    looking_for: "looking-for",
    "budget.pages": "budget-pages",
    "budget.usd": "budget-usd",
    "budget.minutes": "budget-minutes",
    key: "api-key",
  };

  function showFieldError(field, message) {
    const slot = document.querySelector('[data-error-for="' + CSS.escape(field) + '"]');
    if (!slot) return false;
    slot.textContent = slot.textContent ? slot.textContent + " " + message : message;
    slot.hidden = false;
    $(FIELD_INPUTS[field]).setAttribute("aria-invalid", "true");
    return true;
  }

  // ["body", "budget", "usd"] -> "budget.usd"; ["body", "seeds", 2] -> "seeds".
  function fieldFor(location) {
    const parts = location.slice(1).filter((part) => !/^[0-9]+$/.test(part));
    if (parts[0] === "budget" && parts[1]) return "budget." + parts[1];
    return parts[0] || "";
  }

  function readForm() {
    return {
      seeds: $("seeds").value.split(/\s+/).map((s) => s.trim()).filter(Boolean),
      looking_for: $("looking-for").value.trim(),
      budget: {
        pages: Number($("budget-pages").value),
        usd: $("budget-usd").value.trim(),
        minutes: Number($("budget-minutes").value),
      },
    };
  }

  function showFormResult(text, items, isError) {
    const result = $("form-result");
    result.className = isError ? "form-result is-error" : "form-result";
    result.replaceChildren(document.createTextNode(text));
    if (items.length) {
      const list = document.createElement("ul");
      items.forEach((item) => {
        const li = document.createElement("li");
        li.textContent = item;
        list.append(li);
      });
      result.append(list);
    }
    result.hidden = false;
  }

  async function submitJob(form) {
    clearErrors();
    const key = OPEN ? "" : $("api-key").value.trim();
    if (!key && !OPEN) {
      showFieldError("key", "Paste your API key. I need it to start a crawl.");
      $("api-key").focus();
      return;
    }
    const button = $("submit");
    button.disabled = true;
    showFormResult("Starting the crawl.", [], false);
    try {
      const body = await request("/v1/discover", {
        method: "POST",
        headers: key
          ? { "Content-Type": "application/json", Authorization: "Bearer " + key }
          : { "Content-Type": "application/json" },
        body: JSON.stringify(readForm()),
      });
      if (key) writeStorage("sessionStorage", KEY_STORAGE, key);
      showFormResult("The crawl is queued. Opening its page.", [], false);
      window.location.assign(watchHref(body.job_id));
    } catch (err) {
      button.disabled = false;
      showSubmitError(err);
    }
  }

  function showSubmitError(err) {
    if (err.status === 401) {
      showFieldError("key", "The API did not accept this key.");
      showFormResult("The crawl did not start.", [], true);
      return;
    }
    const unplaced = [];
    const details = Array.isArray(err.details) ? err.details : [];
    details.forEach((detail) => {
      const message = String(detail.message || "").replace(/^Value error, /, "");
      if (!showFieldError(fieldFor(detail.location || []), message)) unplaced.push(message);
    });
    const lead = details.length ? "The crawl did not start. Check the fields marked below." : err.message;
    showFormResult(lead, unplaced, true);
    const firstInvalid = document.querySelector('[aria-invalid="true"]');
    if (firstInvalid) firstInvalid.focus();
  }

  // Watch view: state

  const state = {
    jobId: null,
    job: null,
    nodes: new Map(),
    links: [],
    relevant: [],
    rows: new Map(),
    judged: new Set(),
    newest: null,
    lastEventId: "",
    source: null,
    streamRetry: null,
    refreshTimer: null,
    lastRefresh: 0,
    layoutDone: false,
  };

  function showWatch(jobId) {
    state.jobId = jobId;
    $("watch-view").hidden = false;
    $("new-crawl").hidden = false;
    document.title = "Crawl " + jobId + " · seedcrawl";
    graph.init();
    curve.init();
    let resizeTimer = null;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => state.rows.forEach(updateReasonToggle), 150);
    });
    loadJob();
  }

  async function loadJob() {
    try {
      state.job = await request("/v1/jobs/" + encodeURIComponent(state.jobId));
    } catch (err) {
      showLoadError(err);
      return;
    }
    renderHead();
    addSeeds(state.job.seeds);
    try {
      await loadDomains();
    } catch (err) {
      showNotice(err.message + " The map and table may be incomplete.");
    }
    linkAll();
    graph.layout();
    showGraphEmpty();
    fillTable();
    curve.render();
    if (!state.job.settled) openStream();
  }

  function showLoadError(err) {
    const status = $("status");
    status.dataset.state = "failed";
    if (err.status === 404) {
      $("status-text").textContent = "Job not found";
      $("looking-for-title").textContent = "I can't find this crawl.";
      showNotice("Check the link. Job ids are case sensitive. You can also start a new crawl.");
    } else {
      $("status-text").textContent = "API unreachable";
      $("looking-for-title").textContent = "I can't load this crawl right now.";
      showNotice(err.message + " Reload the page to try again.");
    }
    $("board").hidden = true;
    document.querySelector(".figures").hidden = true;
  }

  function showNotice(text) {
    const notice = $("notice");
    notice.textContent = text;
    notice.hidden = !text;
  }

  async function fetchDomains(status, limit) {
    const items = [];
    let total = Infinity;
    while (items.length < Math.min(total, limit)) {
      const take = Math.min(PAGE_SIZE, limit - items.length);
      const page = await request(
        "/v1/jobs/" + encodeURIComponent(state.jobId) + "/domains?status=" + status +
          "&limit=" + take + "&offset=" + items.length,
      );
      total = page.total;
      items.push(...page.items);
      if (!page.items.length) break;
    }
    return { items, total };
  }

  // Domains already loaded are remembered as judged, so the event stream's
  // replay of them does not count them twice.
  async function loadDomains() {
    const relevant = await fetchDomains("relevant", Infinity);
    relevant.items.forEach((item) => {
      state.judged.add(item.domain);
      addRelevantRow(item.domain, item.score, item.reason, item.found_from);
    });
    relevant.items.slice(0, MAX_GRAPH_NODES).forEach((item) => {
      addNode(item.domain, "relevant", item.score, item.inlinks, item.found_from, false);
    });
    const newest = relevant.items[relevant.items.length - 1];
    if (newest) state.newest = newest.domain;
    for (const status of ["irrelevant", "blocked"]) {
      const room = MAX_GRAPH_NODES - state.nodes.size;
      if (room <= 0) break;
      const page = await fetchDomains(status, room);
      page.items.forEach((item) => {
        state.judged.add(item.domain);
        addNode(item.domain, status, item.score, 0, item.found_from, false);
      });
    }
    for (const status of ["unreadable", "error"]) {
      const page = await fetchDomains(status, MAX_GRAPH_NODES);
      page.items.forEach((item) => state.judged.add(item.domain));
    }
  }

  // Graph data

  function hostOf(url) {
    try {
      return new URL(url).hostname.toLowerCase().replace(/\.$/, "");
    } catch (err) {
      return "";
    }
  }

  function seedKey(url) {
    return hostOf(url).replace(/^www\./, "");
  }

  // found_from is the page a domain was first linked from. Its node is the
  // longest suffix of that page's host that is on the map.
  function parentFor(foundFrom) {
    const labels = hostOf(foundFrom || "").split(".").filter(Boolean);
    for (let i = 0; i < labels.length - 1; i++) {
      const candidate = labels.slice(i).join(".");
      if (state.nodes.has(candidate)) return candidate;
    }
    return null;
  }

  // Joins a node to the node it was found from, once both are on the map.
  function linkNode(node) {
    if (node.linked || node.kind === "seed") return false;
    const parent = parentFor(node.foundFrom);
    if (!parent || parent === node.id) return false;
    node.linked = true;
    state.links.push({ source: parent, target: node.id });
    return true;
  }

  // A parent can arrive after its children: a list page judged irrelevant
  // still has its links followed, and the stream reports them in any order.
  function linkAll() {
    let added = false;
    state.nodes.forEach((node) => {
      if (linkNode(node)) added = true;
    });
    return added;
  }

  function addSeeds(seeds) {
    (seeds || []).forEach((url) => {
      const key = seedKey(url);
      if (key && !state.nodes.has(key)) {
        state.nodes.set(key, { id: key, kind: "seed", score: 1, inlinks: 0, born: 0 });
      }
    });
    const line = Array.from(state.nodes.keys());
    $("seeds-line").textContent = line.length ? "Starting from " + listText(line) + "." : "";
  }

  function listText(items) {
    if (items.length <= 1) return items.join("");
    return items.slice(0, -1).join(", ") + " and " + items[items.length - 1];
  }

  function addNode(domain, kind, score, inlinks, foundFrom, live) {
    if (state.nodes.has(domain) || state.nodes.size >= MAX_GRAPH_NODES) return null;
    const node = {
      id: domain, kind, foundFrom, linked: false,
      score: score || 0, inlinks: inlinks || 0, born: live ? performance.now() : 0,
    };
    state.nodes.set(domain, node);
    return node;
  }

  function addRelevantRow(domain, score, reason, foundFrom) {
    if (state.rows.has(domain) || state.relevant.some((row) => row.domain === domain)) return null;
    const row = { domain, score, reason, foundFrom };
    state.relevant.push(row);
    return row;
  }

  // Watch view: header

  function money(value, digits) {
    const n = Number(value);
    return Number.isFinite(n) ? "$" + n.toFixed(digits) : "$0";
  }

  function minutesSince(iso) {
    return iso ? Math.max(0, (Date.now() - Date.parse(iso)) / 60000) : 0;
  }

  function durationText(minutes) {
    const whole = Math.floor(minutes);
    const seconds = Math.round((minutes - whole) * 60);
    if (whole === 0) return seconds + "s";
    return whole + "m " + String(seconds).padStart(2, "0") + "s";
  }

  function statusText(job) {
    if (job.status === "queued") return "Queued, waiting for a worker";
    if (job.status === "running") return "Running";
    const ended = { done: "Finished", stopped: "Stopped", failed: "Failed" }[job.status] || job.status;
    return job.settled ? ended : ended + ", counting the last pages in flight";
  }

  function renderHead() {
    const job = state.job;
    const counters = job.counters;
    const status = $("status");
    status.dataset.state = job.status;
    $("status-text").textContent = statusText(job);
    $("looking-for-title").textContent = job.looking_for;
    $("fig-pages").textContent = fmt(counters.pages_fetched);
    $("fig-pages-unit").textContent = "of " + fmt(job.budget.pages);
    $("fig-relevant").textContent = fmt(counters.relevant);
    $("fig-relevant-unit").textContent = "not counting starting sites";
    $("fig-spent").textContent = money(job.usd_spent, 3);
    $("fig-spent-unit").textContent = "of " + money(job.budget.usd, 2);
    renderTimeFigure(job);
    $("tally").textContent = tallyText(counters, job.status);
    if (state.layoutDone) showGraphEmpty();
  }

  function renderTimeFigure(job) {
    const label = $("fig-time-label");
    const value = $("fig-time");
    const unit = $("fig-time-unit");
    if (job.status === "queued") {
      label.textContent = "Time";
      value.textContent = "Not started";
      unit.textContent = "budget " + job.budget.minutes + " min";
    } else if (job.status === "running") {
      label.textContent = "Running for";
      value.textContent = durationText(minutesSince(job.started_at));
      unit.textContent = "of " + job.budget.minutes + " min";
    } else {
      label.textContent = "Stopped because";
      value.textContent = STOP_REASONS[job.stop_reason] || String(job.stop_reason || "unknown").replace(/_/g, " ");
      const minutes = job.started_at && job.finished_at
        ? (Date.parse(job.finished_at) - Date.parse(job.started_at)) / 60000 : null;
      unit.textContent = minutes === null ? "" : "after " + durationText(minutes);
    }
  }

  function tallyText(c, status) {
    const unvisited = status === "running" || status === "queued"
      ? fmt(c.candidates) + " waiting in the queue"
      : fmt(c.candidates) + " found but not visited before the crawl stopped";
    const parts = [
      fmt(c.irrelevant) + " not relevant",
      fmt(c.blocked) + " blocked",
      fmt(c.unreadable) + " unreadable",
      fmt(c.error || 0) + " failed to load",
      unvisited,
    ];
    return "Other domains found: " + parts.join(", ") + ".";
  }

  function showGraphEmpty() {
    const empty = $("graph-empty");
    const job = state.job;
    const discovered = state.nodes.size > 0 && Array.from(state.nodes.values()).some((n) => n.kind !== "seed");
    if (discovered) {
      empty.hidden = true;
    } else if (job.status === "queued") {
      empty.textContent = "The crawl is queued. It starts as soon as a worker picks it up.";
      empty.hidden = false;
    } else if (job.status === "running") {
      empty.textContent = "Fetching the starting sites. Domains appear here as I judge them.";
      empty.hidden = false;
    } else {
      empty.textContent = "This crawl found no other domains.";
      empty.hidden = false;
    }
    const shown = state.nodes.size;
    const found = job.counters.relevant + job.counters.irrelevant + job.counters.blocked;
    $("graph-foot").textContent = shown >= MAX_GRAPH_NODES
      ? "Showing the first " + fmt(MAX_GRAPH_NODES) + " of " + fmt(found) + " judged domains."
      : "Hover a dot to see its domain. Lines join each domain to the site it was found from.";
  }

  // Watch view: table

  function fillTable() {
    const rows = state.relevant.slice().reverse().map(tableRow);
    $("domains-body").replaceChildren(...rows);
    renderTableMeta();
    requestAnimationFrame(() => state.rows.forEach(updateReasonToggle));
  }

  function prependRow(row) {
    const tr = tableRow(row);
    $("domains-body").prepend(tr);
    renderTableMeta();
    requestAnimationFrame(() => updateReasonToggle(tr));
  }

  function renderTableMeta() {
    const count = state.relevant.length;
    $("table-sub").textContent = count ? fmt(count) + " found, newest first" : "";
    const empty = $("table-empty");
    empty.hidden = count > 0;
    empty.textContent = state.job && state.job.settled
      ? "No relevant domains in this crawl."
      : "Relevant domains appear here as soon as I judge them.";
  }

  // A domain name with a break opportunity after each dot, so it wraps
  // between labels instead of in the middle of one.
  function domainText(parent, domain) {
    domain.split(".").forEach((label, i, labels) => {
      parent.append(document.createTextNode(label + (i < labels.length - 1 ? "." : "")));
      if (i < labels.length - 1) parent.append(document.createElement("wbr"));
    });
  }

  function foundFromDomain(foundFrom) {
    return parentFor(foundFrom) || hostOf(foundFrom || "").replace(/^www\./, "");
  }

  function tableRow(row) {
    const tr = document.createElement("tr");
    const domainCell = document.createElement("td");
    domainCell.className = "domain";
    const link = document.createElement("a");
    link.href = siteHref(row.domain);
    link.rel = "noopener noreferrer";
    link.target = "_blank";
    domainText(link, row.domain);
    domainCell.append(link);

    const score = document.createElement("td");
    score.className = "num";
    score.textContent = Number(row.score || 0).toFixed(2);

    const reason = document.createElement("td");
    reason.className = "reason";
    const text = document.createElement("p");
    text.className = "reason-text";
    text.textContent = row.reason || "";
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "reason-toggle";
    toggle.textContent = "Show all";
    toggle.setAttribute("aria-expanded", "false");
    toggle.hidden = true;
    toggle.addEventListener("click", () => {
      const open = tr.classList.toggle("is-open");
      toggle.textContent = open ? "Show less" : "Show all";
      toggle.setAttribute("aria-expanded", String(open));
    });
    reason.append(text, toggle);

    const from = document.createElement("td");
    from.className = "from";
    const fromDomain = foundFromDomain(row.foundFrom);
    if (fromDomain) domainText(from, fromDomain);
    else from.textContent = "start";

    tr.append(domainCell, score, reason, from);
    state.rows.set(row.domain, tr);
    return tr;
  }

  // The toggle shows only when the clamped reason is cut short.
  function updateReasonToggle(tr) {
    if (tr.classList.contains("is-open")) return;
    const text = tr.querySelector(".reason-text");
    tr.querySelector(".reason-toggle").hidden = text.scrollHeight <= text.clientHeight + 1;
  }

  // Watch view: live stream

  function openStream() {
    closeStream();
    // A new EventSource starts where the last one stopped; the browser's own
    // reconnects carry Last-Event-ID, which the API prefers.
    const after = state.lastEventId ? "?after=" + encodeURIComponent(state.lastEventId) : "";
    const source = new EventSource(apiUrl("/v1/jobs/" + encodeURIComponent(state.jobId) + "/events" + after));
    state.source = source;
    const track = (event) => {
      if (event.lastEventId) state.lastEventId = event.lastEventId;
    };
    ["job_started", "domain_judged", "curve", "job_finished", "job_settled"].forEach((type) => {
      source.addEventListener(type, track);
    });
    source.addEventListener("open", () => showNotice(""));
    source.addEventListener("error", () => onStreamError(source));
    source.addEventListener("job_started", () => refreshJob(true));
    source.addEventListener("domain_judged", (event) => onJudged(JSON.parse(event.data)));
    source.addEventListener("curve", (event) => onCurve(JSON.parse(event.data)));
    source.addEventListener("job_finished", () => refreshJob(true));
    source.addEventListener("job_settled", () => {
      closeStream();
      refreshJob(true);
    });
  }

  function closeStream() {
    if (state.source) state.source.close();
    state.source = null;
    clearTimeout(state.streamRetry);
  }

  async function onStreamError(source) {
    if (source !== state.source) return;
    if (source.readyState === EventSource.CONNECTING) {
      showNotice("The live stream dropped. Reconnecting.");
    } else {
      showNotice("The live stream closed. I will try again in a few seconds.");
      state.streamRetry = setTimeout(openStream, STREAM_RETRY_MS);
    }
    // A job that settled without our seeing job_settled ends its stream on
    // every reconnect; stop reconnecting once the job says so.
    await refreshJob(true);
    if (state.job && state.job.settled) {
      closeStream();
      showNotice("");
    }
  }

  function onJudged(event) {
    if (state.judged.has(event.domain)) return;
    state.judged.add(event.domain);
    const counters = state.job.counters;
    if (event.status in counters) counters[event.status] += 1;
    if (counters.candidates > 0) counters.candidates -= 1;
    if (event.status === "relevant") {
      const row = addRelevantRow(event.domain, event.confidence, event.reason, event.found_from);
      if (row) {
        state.newest = event.domain;
        prependRow(row);
      }
    }
    if (["relevant", "irrelevant", "blocked"].includes(event.status)) {
      const node = addNode(event.domain, event.status, event.confidence, 0, event.found_from, true);
      if (node) {
        linkAll();
        graph.queue();
      }
    }
    renderHead();
    refreshJob(false);
  }

  function onCurve(point) {
    const curvePoints = state.job.curve;
    if (!curvePoints.some((p) => p.pages === point.pages)) {
      curvePoints.push(point);
      curvePoints.sort((a, b) => a.pages - b.pages);
    }
    state.job.counters.pages_fetched = Math.max(state.job.counters.pages_fetched, point.pages);
    renderHead();
    curve.render();
  }

  // Events carry no page or spend totals, so while events arrive the job is
  // read again at most every few seconds. The domain counters from the job
  // are exact; the ones counted from events are only for the time between.
  async function refreshJob(now) {
    if (!now) {
      if (state.refreshTimer) return;
      const wait = Math.max(0, state.lastRefresh + JOB_REFRESH_MS - Date.now());
      state.refreshTimer = setTimeout(() => {
        state.refreshTimer = null;
        refreshJob(true);
      }, wait);
      return;
    }
    state.lastRefresh = Date.now();
    try {
      state.job = await request("/v1/jobs/" + encodeURIComponent(state.jobId));
    } catch (err) {
      return;
    }
    renderHead();
    renderTableMeta();
    curve.render();
  }

  function tickRunningClock() {
    if (state.job && state.job.status === "running") renderTimeFigure(state.job);
  }

  // Colours come from the CSS custom properties so both themes stay in one place.

  function palette() {
    const style = getComputedStyle(document.documentElement);
    const read = (name) => style.getPropertyValue(name).trim();
    return {
      ground: read("--plane"),
      ink: read("--ink"),
      edge: read("--edge"),
      hollow: read("--hollow"),
      high: read("--relevant-high"),
      low: read("--relevant-low"),
      accent: read("--accent"),
      accentInk: read("--accent-ink"),
      font: read("--font"),
    };
  }

  function parseHex(hex) {
    const value = parseInt(hex.replace("#", ""), 16);
    return [(value >> 16) & 255, (value >> 8) & 255, value & 255];
  }

  // Score 1 draws in the high colour, score 0.5 (the relevance threshold) in the low one.
  function scoreColour(colours, score) {
    const t = Math.min(1, Math.max(0, (score - 0.5) / 0.5));
    const high = parseHex(colours.high);
    const low = parseHex(colours.low);
    const mix = high.map((h, i) => Math.round(low[i] + (h - low[i]) * t));
    return "rgb(" + mix.join(",") + ")";
  }

  // Domain map: d3-force lays it out; a canvas draws it so a few thousand nodes stay cheap.

  const graph = (function () {
    const SEED_SIZE = 10;
    const FIT_PAD = 16;
    const MAX_SCALE = 4;
    const PHONE = window.matchMedia("(max-width: 600px)");
    const APPEAR_MS = 360;
    let canvas;
    let context;
    let width = 0;
    let height = 0;
    let view = { scale: 1, x: 0, y: 0 };
    let simulation = null;
    let pending = false;
    let animating = false;
    let hovered = null;

    function radius(node) {
      if (node.kind === "seed") return SEED_SIZE / 2;
      if (node.kind === "relevant") return Math.min(12, 4 + 2 * Math.sqrt(node.inlinks));
      return 2.5;
    }

    function init() {
      canvas = $("graph");
      context = canvas.getContext("2d");
      new ResizeObserver(resize).observe($("graph-wrap"));
      PHONE.addEventListener("change", () => sizeToContent());
      canvas.addEventListener("pointermove", onPointer);
      canvas.addEventListener("pointerdown", onPointer);
      canvas.addEventListener("pointerleave", () => setHovered(null));
    }

    function resize() {
      const box = $("graph-wrap").getBoundingClientRect();
      width = box.width;
      height = box.height;
      const ratio = window.devicePixelRatio || 1;
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      sizeToContent();
      draw();
    }

    function nodes() {
      return Array.from(state.nodes.values());
    }

    function forces(sim) {
      const d3 = window.d3;
      sim
        .force("link", d3.forceLink(state.links).id((d) => d.id)
          .distance((l) => (l.target.kind === "relevant" ? 46 : 24)).strength(0.9))
        .force("charge", d3.forceManyBody()
          .strength((d) => (d.kind === "seed" ? -260 : d.kind === "relevant" ? -60 : -12)).distanceMax(360))
        .force("collide", d3.forceCollide((d) => radius(d) + 2))
        .force("x", d3.forceX(0).strength(0.05))
        .force("y", d3.forceY(0).strength(0.05));
    }

    // The first layout runs to rest before anything is drawn. Later nodes are
    // placed around their parents while everything already on the map stays put.
    function layout() {
      if (!window.d3) return;
      const all = nodes();
      const seeds = all.filter((n) => n.kind === "seed");
      seeds.forEach((node, i) => {
        const angle = (2 * Math.PI * i) / seeds.length;
        node.x = seeds.length > 1 ? 160 * Math.cos(angle) : 0;
        node.y = seeds.length > 1 ? 160 * Math.sin(angle) : 0;
      });
      placeNear(all.filter((n) => n.kind !== "seed"));
      simulation = window.d3.forceSimulation(all).stop();
      forces(simulation);
      simulation.tick(Math.min(300, 120 + all.length / 4));
      all.forEach(pin);
      state.layoutDone = true;
      sizeToContent();
      draw();
    }

    // On a phone the box takes the layout's own proportions, so a wide map
    // does not float in a tall empty box. The ResizeObserver redraws it.
    function sizeToContent() {
      const wrap = $("graph-wrap");
      const all = nodes().filter((n) => n.x !== undefined);
      if (!PHONE.matches || !all.length || !width) {
        wrap.style.height = "";
        return;
      }
      const { w, h } = bounds(all);
      const target = Math.round(Math.min(560, Math.max(240, (width - 2 * FIT_PAD) * (h / w) + 2 * FIT_PAD)));
      if (Math.abs(target - height) > 1) wrap.style.height = target + "px";
    }

    function pin(node) {
      node.fx = node.x;
      node.fy = node.y;
    }

    function placeNear(list) {
      const byId = state.nodes;
      const parentOf = new Map(state.links.map((l) => [typeof l.target === "object" ? l.target.id : l.target,
        typeof l.source === "object" ? l.source.id : l.source]));
      list.forEach((node) => {
        if (node.x !== undefined) return;
        const parent = byId.get(parentOf.get(node.id));
        const angle = hashAngle(node.id);
        const base = parent && parent.x !== undefined ? parent : { x: 0, y: 0 };
        node.x = base.x + 30 * Math.cos(angle);
        node.y = base.y + 30 * Math.sin(angle);
      });
    }

    function hashAngle(text) {
      let h = 2166136261;
      for (let i = 0; i < text.length; i++) h = Math.imul(h ^ text.charCodeAt(i), 16777619);
      return ((h >>> 0) / 4294967296) * 2 * Math.PI;
    }

    function queue() {
      if (pending) return;
      pending = true;
      setTimeout(addPending, 400);
    }

    function addPending() {
      pending = false;
      if (!simulation) {
        layout();
        return;
      }
      const all = nodes();
      const fresh = all.filter((n) => n.fx === undefined && n.kind !== "seed");
      placeNear(fresh);
      simulation.nodes(all);
      forces(simulation);
      simulation.alpha(0.6);
      simulation.tick(80);
      fresh.forEach(pin);
      showGraphEmpty();
      sizeToContent();
      animate();
    }

    function animate() {
      if (animating) return;
      animating = true;
      const step = () => {
        draw();
        const now = performance.now();
        const growing = !REDUCED_MOTION.matches && nodes().some((n) => n.born && now - n.born < APPEAR_MS);
        if (growing) {
          requestAnimationFrame(step);
        } else {
          animating = false;
          draw();
        }
      };
      requestAnimationFrame(step);
    }

    function bounds(all) {
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      all.forEach((n) => {
        minX = Math.min(minX, n.x - radius(n));
        maxX = Math.max(maxX, n.x + radius(n));
        minY = Math.min(minY, n.y - radius(n));
        maxY = Math.max(maxY, n.y + radius(n));
      });
      return { minX, minY, maxX, maxY, w: Math.max(1, maxX - minX), h: Math.max(1, maxY - minY) };
    }

    // Scales the settled layout to fill the box, FIT_PAD in from each edge.
    function fit(all) {
      if (!all.length) return;
      const { minX, minY, maxX, maxY, w, h } = bounds(all);
      const scale = Math.min(MAX_SCALE, (width - 2 * FIT_PAD) / w, (height - 2 * FIT_PAD) / h);
      view = {
        scale,
        x: width / 2 - ((minX + maxX) / 2) * scale,
        y: height / 2 - ((minY + maxY) / 2) * scale,
      };
    }

    const toScreen = (n) => [view.x + n.x * view.scale, view.y + n.y * view.scale];

    function growth(node, now) {
      if (!node.born || REDUCED_MOTION.matches) return 1;
      const t = Math.min(1, (now - node.born) / APPEAR_MS);
      return 1 - Math.pow(1 - t, 3);
    }

    function draw() {
      if (!context || !width) return;
      const colours = palette();
      const all = nodes().filter((n) => n.x !== undefined);
      context.clearRect(0, 0, width, height);
      $("legend-newest").hidden = !state.nodes.has(state.newest);
      fit(all);
      const now = performance.now();
      const nodeScale = Math.max(0.7, Math.min(1.4, view.scale));

      context.strokeStyle = colours.edge;
      context.lineWidth = 1;
      context.beginPath();
      state.links.forEach((l) => {
        if (typeof l.source !== "object" || l.target.x === undefined) return;
        const [x1, y1] = toScreen(l.source);
        const [x2, y2] = toScreen(l.target);
        context.moveTo(x1, y1);
        context.lineTo(x2, y2);
      });
      context.stroke();

      const order = { irrelevant: 0, blocked: 0, relevant: 1, seed: 2 };
      all.slice().sort((a, b) => order[a.kind] - order[b.kind] || a.score - b.score).forEach((node) => {
        const [x, y] = toScreen(node);
        const g = growth(node, now);
        context.globalAlpha = g;
        const r = radius(node) * nodeScale * (0.4 + 0.6 * g);
        if (node.kind === "seed") {
          context.fillStyle = colours.ink;
          context.fillRect(x - r, y - r, 2 * r, 2 * r);
        } else if (node.kind === "relevant") {
          const newest = node.id === state.newest;
          context.beginPath();
          context.arc(x, y, newest ? Math.max(r, 6) : r, 0, 2 * Math.PI);
          context.fillStyle = newest ? colours.accent : scoreColour(colours, node.score);
          context.fill();
          if (newest) {
            context.lineWidth = 1.5;
            context.strokeStyle = colours.accentInk;
            context.stroke();
          }
        } else {
          context.beginPath();
          context.arc(x, y, r, 0, 2 * Math.PI);
          context.lineWidth = 1.2;
          context.strokeStyle = colours.hollow;
          context.stroke();
        }
      });
      context.globalAlpha = 1;
      drawLabels(all, colours, nodeScale);
    }

    function labelled(all) {
      const seeds = all.filter((n) => n.kind === "seed");
      const top = all.filter((n) => n.kind === "relevant")
        .sort((a, b) => b.inlinks - a.inlinks || b.score - a.score || a.id.localeCompare(b.id))
        .slice(0, LABELLED_RELEVANT);
      // Labels placed earlier win a clash, so the newest find always gets one.
      const first = [state.nodes.get(state.newest), hovered].filter(Boolean);
      return first.concat(seeds, top).filter((node, i, list) => list.indexOf(node) === i);
    }

    // Labels sit right of their node, or left near the right edge; one that
    // would overlap a label already drawn is skipped.
    function drawLabels(all, colours, nodeScale) {
      const placed = [];
      context.textBaseline = "middle";
      context.lineJoin = "round";
      labelled(all).forEach((node) => {
        const seed = node.kind === "seed";
        context.font = (seed ? "500 " : "400 ") + "13px " + colours.font;
        const textWidth = context.measureText(node.id).width;
        const [x, y] = toScreen(node);
        const gap = radius(node) * nodeScale + 5;
        const leftSide = x + gap + textWidth > width - 8;
        const tx = leftSide ? x - gap - textWidth : x + gap;
        const box = { x: tx - 2, y: y - 9, w: textWidth + 4, h: 18 };
        const clash = placed.some((p) => box.x < p.x + p.w && p.x < box.x + box.w && box.y < p.y + p.h && p.y < box.y + box.h);
        if (clash && node !== hovered) return;
        placed.push(box);
        context.lineWidth = 4;
        context.strokeStyle = colours.ground;
        context.strokeText(node.id, tx, y);
        context.fillStyle = colours.ink;
        context.fillText(node.id, tx, y);
      });
    }

    function nodeAt(px, py) {
      let best = null;
      let bestDistance = 12;
      state.nodes.forEach((node) => {
        if (node.x === undefined) return;
        const [x, y] = toScreen(node);
        const d = Math.hypot(x - px, y - py);
        if (d < bestDistance) {
          best = node;
          bestDistance = d;
        }
      });
      return best;
    }

    function onPointer(event) {
      const box = canvas.getBoundingClientRect();
      setHovered(nodeAt(event.clientX - box.left, event.clientY - box.top));
    }

    const KIND_TEXT = {
      seed: "Starting site",
      relevant: "Relevant",
      irrelevant: "Not relevant",
      blocked: "Blocked by robots.txt or a safety check",
    };

    function setHovered(node) {
      if (node === hovered) return;
      hovered = node;
      const tip = $("tooltip");
      canvas.style.cursor = node ? "default" : "";
      if (!node) {
        tip.hidden = true;
        draw();
        return;
      }
      const name = document.createElement("strong");
      name.textContent = node.id;
      const detail = node.kind === "relevant"
        ? KIND_TEXT.relevant + ", score " + node.score.toFixed(2) +
          (node.inlinks ? ", " + node.inlinks + " relevant inlinks" : "")
        : KIND_TEXT[node.kind];
      tip.replaceChildren(name, document.createTextNode(detail));
      tip.hidden = false;
      const [x, y] = toScreen(node);
      const tipBox = tip.getBoundingClientRect();
      const left = Math.min(Math.max(8, x + 12), width - tipBox.width - 8);
      const top = y + 14 + tipBox.height > height ? y - 14 - tipBox.height : y + 14;
      tip.style.left = left + "px";
      tip.style.top = Math.max(8, top) + "px";
      draw();
    }

    return { init, layout, queue, draw };
  })();

  // Discovery curve: relevant domains against pages fetched, drawn at real pixel size.

  const curve = (function () {
    const SVG = "http://www.w3.org/2000/svg";
    const MARGIN = { top: 32, right: 24, bottom: 40, left: 44 };
    let wrap;

    function init() {
      wrap = $("curve-wrap");
      new ResizeObserver(render).observe(wrap);
    }

    function svgNode(tag, attrs, text) {
      const node = document.createElementNS(SVG, tag);
      Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, String(value)));
      if (text !== undefined) node.textContent = text;
      return node;
    }

    function niceStep(max, count) {
      const raw = max / count;
      const power = Math.pow(10, Math.floor(Math.log10(raw)));
      const n = raw / power;
      return Math.max(1, (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * power);
    }

    function ticks(max, count) {
      const step = niceStep(max, count);
      const top = Math.ceil(max / step) * step;
      const list = [];
      for (let v = 0; v <= top + step / 2; v += step) list.push(v);
      return list;
    }

    function points(job) {
      const list = [{ pages: 0, relevant: 0 }].concat(job.curve || []);
      const now = { pages: job.counters.pages_fetched, relevant: job.counters.relevant };
      const last = list[list.length - 1];
      if (now.pages > last.pages) list.push(now);
      return list;
    }

    function render() {
      if (!wrap || !state.job) return;
      const box = wrap.getBoundingClientRect();
      const width = Math.max(0, box.width - 16);
      const height = Math.max(0, box.height - 8);
      if (width < 120 || height < 100) return;
      const job = state.job;
      const data = points(job);
      const last = data[data.length - 1];
      const xTicks = ticks(Math.max(job.budget.pages, last.pages, 1), width < 320 ? 3 : 5);
      const yTicks = ticks(Math.max(last.relevant, 4), 4);
      const xMax = xTicks[xTicks.length - 1];
      const yMax = yTicks[yTicks.length - 1];
      const plotW = width - MARGIN.left - MARGIN.right;
      const plotH = height - MARGIN.top - MARGIN.bottom;
      const sx = (v) => MARGIN.left + (v / xMax) * plotW;
      const sy = (v) => MARGIN.top + plotH - (v / yMax) * plotH;

      const svg = svgNode("svg", { viewBox: "0 0 " + width + " " + height, role: "img",
        "aria-label": fmt(last.relevant) + " relevant domains after " + fmt(last.pages) + " pages" });
      yTicks.forEach((v) => {
        svg.append(svgNode("line", { class: v === 0 ? "curve-axis" : "curve-grid", x1: MARGIN.left, x2: MARGIN.left + plotW, y1: sy(v), y2: sy(v) }));
        svg.append(svgNode("text", { class: "curve-text", x: MARGIN.left - 8, y: sy(v), "text-anchor": "end", "dominant-baseline": "middle" }, fmt(v)));
      });
      xTicks.forEach((v) => {
        svg.append(svgNode("text", { class: "curve-text", x: sx(v), y: MARGIN.top + plotH + 18, "text-anchor": "middle" }, fmt(v)));
      });
      svg.append(svgNode("text", { class: "curve-text", x: MARGIN.left + plotW, y: height - 4, "text-anchor": "end" }, "Pages fetched"));
      svg.append(svgNode("text", { class: "curve-text", x: MARGIN.left - 8, y: 12, "dominant-baseline": "middle" }, "Relevant domains"));

      const path = data.map((p, i) => (i ? "L" : "M") + sx(p.pages).toFixed(1) + " " + sy(p.relevant).toFixed(1)).join(" ");
      svg.append(svgNode("path", { class: "curve-line", d: path }));
      const endX = sx(last.pages);
      const endY = sy(last.relevant);
      svg.append(svgNode("circle", { class: "curve-dot", cx: endX, cy: endY, r: 3.5 }));
      const endLabel = fmt(last.relevant) + " at " + fmt(last.pages) + " pages";
      const anchorEnd = endX > MARGIN.left + plotW * 0.6;
      svg.append(svgNode("text", {
        class: "curve-text is-end",
        x: anchorEnd ? endX - 8 : endX + 8,
        y: endY - 12 < MARGIN.top + 6 ? endY + 16 : endY - 12,
        "text-anchor": anchorEnd ? "end" : "start",
      }, endLabel));
      wrap.replaceChildren(svg);
    }

    return { init, render };
  })();

  // Start

  function setLinks() {
    document.querySelectorAll('[data-link="start"]').forEach((a) => a.setAttribute("href", startHref()));
    document.querySelectorAll('[data-link="how"]').forEach((a) => a.setAttribute("href", PAGES ? "how.html" : "/how"));
    $("about-link").setAttribute("href", apiUrl("/about"));
    const readme = String(window.SEEDCRAWL_README || "");
    if (/^https:\/\//.test(readme)) {
      $("readme-link").setAttribute("href", readme);
      $("readme-link").hidden = false;
    }
  }

  function main() {
    setUpTheme(() => {
      graph.draw();
      curve.render();
    });
    setLinks();
    const jobId = jobIdFromLocation();
    if (jobId) {
      showWatch(jobId);
      setInterval(tickRunningClock, 1000);
      if (document.fonts) document.fonts.ready.then(() => graph.draw());
    } else {
      showStart();
    }
  }

  main();
})();
