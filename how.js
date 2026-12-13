// seedcrawl "How it works" page. Figures come from config.js (SEEDCRAWL_FACTS,
// read from the code on the server), from results.json and from the job API;
// none are typed here. Text from the API is set with textContent only.
"use strict";

(function () {
  const API = String(window.SEEDCRAWL_API || "").replace(/\/+$/, "");
  const PAGES = window.SEEDCRAWL_MODE === "pages";
  const FACTS = window.SEEDCRAWL_FACTS || null;
  const OPEN_LIMITS = window.SEEDCRAWL_OPEN === true ? window.SEEDCRAWL_OPEN_LIMITS || null : null;
  const EXAMPLE_JOB = String(window.SEEDCRAWL_EXAMPLE_JOB || "");
  const README = String(window.SEEDCRAWL_README || "");
  const JOB_ID = /^[A-Za-z0-9_-]{1,64}$/;
  const DOMAIN = /^[A-Za-z0-9.-]{1,253}$/;
  const THEME_STORAGE = "seedcrawl.theme";
  const NARROW = 600;
  const EXAMPLE_ROWS = 100;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const $ = (id) => document.getElementById(id);
  const numberFormat = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
  const fmt = (n) => numberFormat.format(n);

  // Facts

  function fact(path) {
    return path.split(".").reduce((value, key) => (value == null ? undefined : value[key]), FACTS);
  }

  function plural(n, word) {
    return fmt(n) + " " + word + (n === 1 ? "" : "s");
  }

  function duration(seconds) {
    if (seconds >= 3600 && seconds % 3600 === 0) return plural(seconds / 3600, "hour");
    if (seconds >= 60 && seconds % 60 === 0) return plural(seconds / 60, "minute");
    return plural(seconds, "second");
  }

  const FORMATS = {
    number: (v) => fmt(v),
    weight: (v) => Number(v).toFixed(2),
    usd: (v) => "$" + Number(v).toFixed(2),
    seconds: (v) => duration(Number(v)),
    percent: (v) => fmt(Number(v) * 100) + "%",
    bytes: (v) => fmt(Number(v) / 1e6) + " MB",
    list: (v) => (Array.isArray(v) ? v.map(fmt).join(" and ") : String(v)),
    // "every second" rather than "every 1 second".
    every: (v) => duration(Number(v)).replace(/^1 /, ""),
  };

  function formatFact(path, format) {
    const value = fact(path);
    if (value === undefined || value === null) return "?";
    if (typeof value === "string" && !format) return value;
    return (FORMATS[format] || FORMATS.number)(value);
  }

  function fillFacts() {
    document.querySelectorAll("[data-fact]").forEach((el) => {
      const path = el.dataset.fact;
      const format = el.dataset.format || (path.startsWith("weights.") ? "weight" : "");
      el.textContent = formatFact(path, format);
    });
  }

  // Links, theme and the open demo

  function readStorage(key) {
    try {
      return window.localStorage.getItem(key);
    } catch (err) {
      return null;
    }
  }

  function writeStorage(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (err) {
      // The page works without it.
    }
  }

  function applyTheme(choice) {
    if (choice === "light" || choice === "dark") {
      document.documentElement.dataset.theme = choice;
    } else {
      delete document.documentElement.dataset.theme;
    }
  }

  function setUpTheme() {
    const select = $("theme");
    const saved = readStorage(THEME_STORAGE) || "system";
    select.value = ["light", "dark"].includes(saved) ? saved : "system";
    applyTheme(select.value);
    select.addEventListener("change", () => {
      writeStorage(THEME_STORAGE, select.value);
      applyTheme(select.value);
    });
  }

  function watchHref(jobId) {
    const id = encodeURIComponent(jobId);
    return PAGES ? "./?job=" + id : "/jobs/" + id;
  }

  function setLinks() {
    const start = PAGES ? "./" : "/";
    document.querySelectorAll('[data-link="start"]').forEach((a) => a.setAttribute("href", start));
    document.querySelectorAll('[data-link="about"]').forEach((a) => a.setAttribute("href", API + "/about"));
    if (JOB_ID.test(EXAMPLE_JOB)) {
      $("watch-example").setAttribute("href", watchHref(EXAMPLE_JOB));
      $("watch-example").hidden = false;
    }
    if (/^https:\/\//.test(README)) {
      $("readme-link").setAttribute("href", README);
      $("readme-link").hidden = false;
    }
  }

  function showOpenLimits() {
    const item = $("open-limit-item");
    const o = OPEN_LIMITS;
    if (o) {
      const budget = fmt(o.pages) + " pages, $" + o.usd + " and " + plural(o.minutes, "minute");
      $("open-limits").textContent = " Crawls started without a key get at most " + budget + ".";
      item.textContent = "This is an open demo: anyone can start a crawl without a key. Those crawls get at most "
        + budget + " each; " + fmt(o.running) + " run at once in all and " + fmt(o.per_address)
        + " per address, and together they spend at most $" + o.daily_usd + " a day.";
      item.hidden = false;
    } else if (window.SEEDCRAWL_OPEN === false) {
      item.textContent = "Starting a crawl on this server takes an API key.";
      item.hidden = false;
    }
  }

  // Drawing helpers

  function svgNode(tag, attrs, text) {
    const node = document.createElementNS(SVG_NS, tag);
    Object.entries(attrs || {}).forEach(([k, v]) => node.setAttribute(k, v));
    if (text !== undefined) node.textContent = text;
    return node;
  }

  const measure = (() => {
    const ctx = document.createElement("canvas").getContext("2d");
    return (text, weight, size) => {
      const family = getComputedStyle(document.body).fontFamily;
      ctx.font = weight + " " + size + "px " + family;
      return ctx.measureText(text).width;
    };
  })();

  function wrap(text, width, weight, size) {
    const lines = [];
    let line = "";
    text.split(" ").forEach((word) => {
      const next = line ? line + " " + word : word;
      if (line && measure(next, weight || 400, size || 13) > width) {
        lines.push(line);
        line = word;
      } else {
        line = next;
      }
    });
    if (line) lines.push(line);
    return lines;
  }

  // Text as one <text> with a <tspan> per wrapped line. Returns its height.
  function label(svg, text, x, y, opts) {
    const o = Object.assign({ cls: "d-text", width: 1e6, anchor: "start", line: 17, weight: 400, size: 13 }, opts);
    const lines = wrap(text, o.width, o.weight, o.size);
    const node = svgNode("text", { class: o.cls, x: x, y: y, "text-anchor": o.anchor });
    lines.forEach((ln, i) => node.append(svgNode("tspan", { x: x, dy: i ? o.line : 0 }, ln)));
    svg.append(node);
    return lines.length * o.line;
  }

  function arrowHead(svg, x, y, dir, cls) {
    const s = 6;
    const pts = {
      right: [[x, y], [x - s * 1.6, y - s], [x - s * 1.6, y + s]],
      left: [[x, y], [x + s * 1.6, y - s], [x + s * 1.6, y + s]],
      down: [[x, y], [x - s, y - s * 1.6], [x + s, y - s * 1.6]],
      up: [[x, y], [x - s, y + s * 1.6], [x + s, y + s * 1.6]],
    }[dir];
    svg.append(svgNode("polygon", { class: cls || "d-arrow", points: pts.map((p) => p.join(",")).join(" ") }));
  }

  function line(svg, d, cls) {
    svg.append(svgNode("path", { class: cls, d: d }));
  }

  // A box with centred text, sized to the text. Returns its half width.
  function textBox(svg, text, cx, cy, cls) {
    const w = Math.ceil(measure(text, 400, 13)) + 24;
    svg.append(svgNode("rect", { class: cls || "d-box-soft", x: cx - w / 2, y: cy - 15, width: w, height: 30 }));
    svg.append(svgNode("text", { class: "d-text d-on-ground", x: cx, y: cy, "text-anchor": "middle", "dominant-baseline": "central" }, text));
    return w / 2;
  }

  function newSvg(width, height) {
    return svgNode("svg", { width: width, height: height, viewBox: "0 0 " + width + " " + height, "aria-hidden": "true" });
  }

  // Redraw a drawing whenever its box changes width, at that real pixel size.
  function drawOnResize(wrapEl, draw) {
    let lastWidth = 0;
    const render = () => {
      const width = Math.floor(wrapEl.clientWidth);
      if (!width) return;
      lastWidth = width;
      wrapEl.replaceChildren(draw(width));
    };
    new ResizeObserver(() => {
      if (Math.floor(wrapEl.clientWidth) !== lastWidth) render();
    }).observe(wrapEl);
    if (document.fonts) document.fonts.ready.then(render);
    render();
  }

  // Pipeline: seeds, frontier, workers, verdicts, with the loop back and the read side.

  const STATIONS = () => [
    { name: "Seeds", sub: "Up to " + formatFact("limits.seeds") + " start URLs and one sentence" },
    { name: "Frontier", sub: "Postgres table, highest priority first" },
    { name: "Workers", sub: "Stateless processes; each lease runs these steps" },
    { name: "Verdicts", sub: "Relevant and list domains expand; the rest stop" },
  ];
  const WORKER_STEPS = ["lease", "fetch", "extract", "judge"];
  const LOOP_TEXT = "Links from relevant and list domains, scored, back into the frontier";
  const READ_SIDE = [
    { name: "Events table", sub: "a row per verdict" },
    { name: "API", sub: "JSON and server-sent events" },
    { name: "Watch page", sub: "map, curve and table" },
  ];

  function frontierRows(svg, x, y, w, rowH) {
    const lengths = [0.86, 0.64, 0.45, 0.28];
    lengths.forEach((share, i) => {
      if (i) svg.append(svgNode("line", { class: "d-cell", x1: x, x2: x + w, y1: y + i * rowH, y2: y + i * rowH }));
      svg.append(svgNode("rect", { class: i ? "d-bar-soft" : "d-bar", x: x + 10, y: y + i * rowH + rowH / 2 - 4, width: (w - 20) * share, height: 8 }));
    });
  }

  function workerCells(svg, x, y, w, rowH) {
    WORKER_STEPS.forEach((step, i) => {
      if (i) svg.append(svgNode("line", { class: "d-cell", x1: x, x2: x + w, y1: y + i * rowH, y2: y + i * rowH }));
      svg.append(svgNode("text", { class: "d-text d-on-ground", x: x + w / 2, y: y + i * rowH + rowH / 2, "text-anchor": "middle", "dominant-baseline": "central" }, step));
    });
  }

  function seedSquares(svg, cx, cy) {
    [-1, 0, 1].forEach((k) => {
      svg.append(svgNode("rect", { class: "d-seed", x: cx + k * 24 - 7, y: cy - 7, width: 14, height: 14 }));
    });
  }

  function drawPipelineWide(width) {
    const m = 16;
    const col = (width - 2 * m) / 4;
    const cx = [0, 1, 2, 3].map((i) => m + col * (i + 0.5));
    const bw = Math.min(col - 36, 190);
    const rowH = 26;
    const boxTop = 96;
    const boxH = rowH * 4;
    const yMain = boxTop + boxH / 2;
    const yLoop = boxTop + boxH + 52;
    const yRead = yLoop + 80;
    const height = yRead + 56;
    const svg = newSvg(width, height);
    const stations = STATIONS();

    stations.forEach((s, i) => {
      label(svg, s.name, cx[i], 30, { cls: "d-name", anchor: "middle", weight: 500, size: 16 });
      label(svg, s.sub, cx[i], 52, { cls: "d-small", anchor: "middle", width: col - 16 });
    });

    // The route: seeds to frontier to workers to the verdict split.
    const fx = cx[1] - bw / 2;
    const wx = cx[2] - bw / 2;
    const split = cx[3] - 44;
    const vx = cx[3] - 8;
    line(svg, "M" + (cx[0] + 31) + " " + yMain + " H" + (fx - 2), "d-route");
    arrowHead(svg, fx - 1, yMain, "right");
    line(svg, "M" + (fx + bw) + " " + yMain + " H" + (wx - 2), "d-route");
    arrowHead(svg, wx - 1, yMain, "right");
    line(svg, "M" + (wx + bw) + " " + yMain + " H" + split + " V" + (yMain - 24) + " H" + (vx - 10), "d-route");
    line(svg, "M" + split + " " + yMain + " V" + (yMain + 24) + " H" + (vx - 12), "d-route");

    // The loop back: from the relevant verdict to the frontier.
    line(svg, "M" + vx + " " + (yMain + 36) + " V" + yLoop + " H" + cx[1] + " V" + (boxTop + boxH + 12), "d-route");
    arrowHead(svg, cx[1], boxTop + boxH + 2, "up");
    label(svg, LOOP_TEXT, (cx[1] + vx) / 2, yLoop + 22, { cls: "d-text", anchor: "middle", width: vx - cx[1] - 24 });

    seedSquares(svg, cx[0], yMain);
    svg.append(svgNode("rect", { class: "d-box", x: fx, y: boxTop, width: bw, height: boxH }));
    frontierRows(svg, fx, boxTop, bw, rowH);
    svg.append(svgNode("rect", { class: "d-box", x: wx, y: boxTop, width: bw, height: boxH }));
    workerCells(svg, wx, boxTop, bw, rowH);
    svg.append(svgNode("circle", { class: "d-other", cx: vx, cy: yMain - 24, r: 9 }));
    svg.append(svgNode("circle", { class: "d-relevant", cx: vx, cy: yMain + 24, r: 12 }));

    // The read side: verdicts become events, the API streams them to the watch page.
    const tap = cx[3] + 34;
    line(svg, "M" + (vx + 10) + " " + (yMain - 24) + " H" + tap + " V" + (yRead - 18), "d-thin");
    line(svg, "M" + (vx + 13) + " " + (yMain + 24) + " H" + tap, "d-thin");
    arrowHead(svg, tap, yRead - 15, "down", "d-arrow-thin");
    const centres = [cx[3], cx[2], cx[1]];
    const halves = READ_SIDE.map((item, i) => textBox(svg, item.name, centres[i], yRead));
    for (let i = 0; i < 2; i++) {
      const from = centres[i] - halves[i];
      const to = centres[i + 1] + halves[i + 1];
      line(svg, "M" + from + " " + yRead + " H" + (to + 10), "d-thin");
      arrowHead(svg, to + 1, yRead, "left", "d-arrow-thin");
    }
    READ_SIDE.forEach((item, i) => label(svg, item.sub, centres[i], yRead + 34, { cls: "d-small", anchor: "middle", width: col - 16 }));
    return svg;
  }

  function drawPipelineNarrow(width) {
    const xs = 72;
    const bw = 88;
    const rowH = 26;
    const xl = xs + bw / 2 + 24;
    const tw = width - xl - 8;
    const stations = STATIONS();
    const yS = 40;
    const fTop = 100;
    const wTop = fTop + rowH * 4 + 56;
    const yV = wTop + rowH * 4 + 64;
    const yRead = yV + 112;
    const gap = 74;
    const height = yRead + gap * 2 + 40;
    const svg = newSvg(width, height);

    const titled = (s, y) => {
      label(svg, s.name, xl, y, { cls: "d-name", weight: 500, size: 16 });
      return y + 20 + label(svg, s.sub, xl, y + 20, { cls: "d-small", width: tw });
    };
    titled(stations[0], yS - 4);
    titled(stations[1], fTop + 14);
    titled(stations[2], wTop + 14);
    const verdictsEnd = titled(stations[3], yV - 8);

    line(svg, "M" + xs + " " + (yS + 8) + " V" + (fTop - 2), "d-route");
    arrowHead(svg, xs, fTop - 1, "down");
    line(svg, "M" + xs + " " + (fTop + rowH * 4) + " V" + (wTop - 2), "d-route");
    arrowHead(svg, xs, wTop - 1, "down");
    const split = yV - 30;
    line(svg, "M" + xs + " " + (wTop + rowH * 4) + " V" + split + " H" + (xs - 22) + " V" + (yV - 13), "d-route");
    line(svg, "M" + xs + " " + split + " H" + (xs + 22) + " V" + (yV - 10), "d-route");
    // Loop back on the left, from the relevant verdict up to the frontier.
    line(svg, "M" + (xs - 34) + " " + yV + " H12 V" + (fTop + rowH * 2) + " H" + (xs - bw / 2 - 10), "d-route");
    arrowHead(svg, xs - bw / 2 - 1, fTop + rowH * 2, "right");

    seedSquares(svg, xs, yS);
    svg.append(svgNode("rect", { class: "d-box", x: xs - bw / 2, y: fTop, width: bw, height: rowH * 4 }));
    frontierRows(svg, xs - bw / 2, fTop, bw, rowH);
    svg.append(svgNode("rect", { class: "d-box", x: xs - bw / 2, y: wTop, width: bw, height: rowH * 4 }));
    workerCells(svg, xs - bw / 2, wTop, bw, rowH);
    svg.append(svgNode("circle", { class: "d-relevant", cx: xs - 22, cy: yV, r: 12 }));
    svg.append(svgNode("circle", { class: "d-other", cx: xs + 22, cy: yV, r: 9 }));
    label(svg, LOOP_TEXT + ".", xl, verdictsEnd + 4, { cls: "d-small", width: tw });

    // Read side, stacked under the verdicts.
    line(svg, "M" + (xs - 22) + " " + (yV + 12) + " V" + (yV + 30) + " H" + xs + " V" + (yRead - 18), "d-thin");
    line(svg, "M" + (xs + 22) + " " + (yV + 9) + " V" + (yV + 30) + " H" + xs, "d-thin");
    arrowHead(svg, xs, yRead - 15, "down", "d-arrow-thin");
    READ_SIDE.forEach((item, i) => {
      const y = yRead + i * gap;
      textBox(svg, item.name, xs, y);
      label(svg, item.sub, xl, y + 5, { cls: "d-small", width: tw });
      if (i < READ_SIDE.length - 1) {
        line(svg, "M" + xs + " " + (y + 15) + " V" + (y + gap - 18), "d-thin");
        arrowHead(svg, xs, y + gap - 15, "down", "d-arrow-thin");
      }
    });
    return svg;
  }

  // Priority weights to scale; hops is drawn to the left of zero.

  function drawWeights(width) {
    const w = FACTS && FACTS.weights;
    if (!w) return newSvg(width, 0);
    const rows = [
      ["Anchor match", w.anchor, false],
      ["Parent confidence", w.parent, false],
      ["Relevant inlinks", w.inlink, false],
      ["Hops", w.hops, true],
    ];
    const labelW = Math.min(150, width * 0.4);
    const valueW = 52;
    const rowH = 34;
    const top = 8;
    const height = top + rows.length * rowH + 8;
    const plotW = width - labelW - valueW;
    const scale = plotW / (Math.max(w.anchor, w.parent, w.inlink) + w.hops);
    const zero = labelW + w.hops * scale;
    const svg = newSvg(width, height);
    svg.append(svgNode("line", { class: "d-axis", x1: zero, x2: zero, y1: top, y2: height - 8 }));
    rows.forEach(([name, value, negative], i) => {
      const y = top + i * rowH + rowH / 2;
      label(svg, name, 0, y + 5, { cls: "d-text d-on-ground" });
      const len = value * scale;
      const x = negative ? zero - len : zero;
      svg.append(svgNode("rect", { class: negative ? "d-neg" : "d-bar", x: x, y: y - 8, width: len, height: 16 }));
      const text = (negative ? "−" : "") + Number(value).toFixed(2);
      const tx = negative ? zero + 8 : zero + len + 8;
      svg.append(svgNode("text", { class: "d-text d-on-ground", x: tx, y: y + 5 }, text));
    });
    return svg;
  }

  // Lease timeline: a stalled worker A against worker B on one frontier row.

  function timelineSteps() {
    return {
      renew: formatFact("renew_every_seconds", "seconds"),
      lease: formatFact("lease_seconds", "seconds"),
    };
  }

  function drawTimelineWide(width) {
    const f = timelineSteps();
    const x0 = 120;
    const x1 = width - 16;
    const X = (t) => x0 + (x1 - x0) * t;
    const lanes = { a: 70, row: 170, b: 290 };
    const height = 380;
    const svg = newSvg(width, height);
    const t = { lease: 0.02, stall: 0.24, expire: 0.5, b: 0.6, commit: 0.78, late: 0.9 };

    [["Worker A", lanes.a], ["Frontier row", lanes.row], ["Worker B", lanes.b]].forEach(([name, y]) => {
      label(svg, name, 0, y + 5, { cls: "d-name d-on-ground", weight: 500, size: 16 });
      svg.append(svgNode("line", { class: "d-lane", x1: x0, x2: x1, y1: y, y2: y }));
    });

    // Worker A: working and renewing, then stalled.
    svg.append(svgNode("rect", { class: "d-lease", x: X(t.lease), y: lanes.a - 6, width: X(t.stall) - X(t.lease), height: 12 }));
    for (let k = 1; k <= 2; k++) {
      const x = X(t.lease + ((t.stall - t.lease) * k) / 3);
      svg.append(svgNode("line", { class: "d-axis", x1: x, x2: x, y1: lanes.a - 12, y2: lanes.a + 12 }));
    }
    svg.append(svgNode("rect", { class: "d-lease-dead", x: X(t.stall), y: lanes.a - 6, width: X(t.late) - X(t.stall), height: 12 }));
    label(svg, "Leases with token one, renews every " + f.renew, X(t.lease), lanes.a - 22, { cls: "d-text d-on-ground", width: X(t.stall) - X(t.lease) + 80 });
    label(svg, "Stops renewing: killed or stalled", X(t.stall) + 8, lanes.a + 30, { cls: "d-text d-on-ground", width: X(t.expire) - X(t.stall) });
    label(svg, "Wakes and writes with token one", X(t.late), lanes.a - 22, { cls: "d-text d-on-ground", anchor: "end", width: X(t.late) - X(t.b) });

    // The frontier row.
    const seg = (from, to, text, cls) => {
      svg.append(svgNode("rect", { class: cls, x: X(from), y: lanes.row - 13, width: X(to) - X(from), height: 26 }));
      if (text) svg.append(svgNode("text", { class: "d-text d-on-ground", x: X(from) + 8, y: lanes.row, "dominant-baseline": "central" }, text));
    };
    seg(t.lease, t.expire, "leased, token one", "d-box-soft");
    seg(t.b, t.commit, "token two", "d-box-soft");
    seg(t.commit, 1, "done", "d-box");
    label(svg, "No renewal for " + f.lease + ": the janitor sets it back to queued and clears the token",
      X(t.expire), lanes.row + 34, { cls: "d-text d-on-ground", anchor: "middle", width: Math.min(220, X(t.late) - X(t.stall) - 40) });

    // Worker B.
    svg.append(svgNode("rect", { class: "d-lease", x: X(t.b), y: lanes.b - 6, width: X(t.commit) - X(t.b), height: 12 }));
    label(svg, "Leases with token two", X(t.b), lanes.b + 30, { cls: "d-text d-on-ground", width: X(t.commit) - X(t.b) - 4 });
    label(svg, "Commits: token two matches", X(t.commit) + 8, lanes.b + 30, { cls: "d-text d-on-ground", width: x1 - X(t.commit) - 8 });
    line(svg, "M" + X(t.commit) + " " + (lanes.b - 8) + " V" + (lanes.row + 15), "d-thin");
    arrowHead(svg, X(t.commit), lanes.row + 14, "up", "d-arrow-thin");

    // A's late write is refused.
    const lx = X(t.late);
    line(svg, "M" + lx + " " + (lanes.a + 8) + " V" + (lanes.row - 24), "d-thin");
    const r = 9;
    svg.append(svgNode("path", { class: "d-refused", d: "M" + (lx - r) + " " + (lanes.row - r) + " L" + (lx + r) + " " + (lanes.row + r) + " M" + (lx + r) + " " + (lanes.row - r) + " L" + (lx - r) + " " + (lanes.row + r) }));
    label(svg, "No row has token one: rolled back", x1, lanes.row + 34, { cls: "d-text d-on-ground d-danger", anchor: "end", width: x1 - X(t.commit) - 12 });

    svg.append(svgNode("line", { class: "d-axis", x1: x0, x2: x1 - 8, y1: height - 16, y2: height - 16 }));
    arrowHead(svg, x1, height - 16, "right");
    label(svg, "time", x0, height - 24, { cls: "d-small d-on-ground" });
    return svg;
  }

  function drawTimelineNarrow(width) {
    const f = timelineSteps();
    const lanes = { a: 22, row: 54, b: 86 };
    const xl = 116;
    const tw = width - xl - 4;
    const steps = [
      ["Worker A leases the row with token one and renews it every " + f.renew + ".", "a"],
      ["Worker A stops renewing: killed or stalled.", "a"],
      ["No renewal for " + f.lease + ": the janitor sets the row back to queued and clears the token.", "row"],
      ["Worker B leases it with token two.", "b"],
      ["Worker B commits: token two matches, the row is done.", "b"],
      ["Worker A wakes and writes with token one. No row matches, so its transaction rolls back.", "refused"],
    ];
    const ys = [];
    let y = 44;
    steps.forEach(([text]) => {
      ys.push(y);
      y += Math.max(wrap(text, tw, 400, 13).length * 17, 20) + 22;
    });
    const height = y + 4;
    const svg = newSvg(width, height);
    [["A", lanes.a], ["Row", lanes.row], ["B", lanes.b]].forEach(([name, x]) => {
      svg.append(svgNode("text", { class: "d-small d-on-ground", x: x, y: 16, "text-anchor": "middle" }, name));
      svg.append(svgNode("line", { class: "d-lane", x1: x, x2: x, y1: 26, y2: height }));
    });
    const mid = (i) => ys[i] + 5;
    // A working, then stalled.
    svg.append(svgNode("rect", { class: "d-lease", x: lanes.a - 6, y: mid(0), width: 12, height: mid(1) - mid(0) }));
    svg.append(svgNode("rect", { class: "d-lease-dead", x: lanes.a - 6, y: mid(1), width: 12, height: mid(5) - mid(1) }));
    // The row: token one until the reap, token two until the commit, then done.
    svg.append(svgNode("rect", { class: "d-box-soft", x: lanes.row - 8, y: mid(0), width: 16, height: mid(2) - mid(0) }));
    svg.append(svgNode("rect", { class: "d-box-soft", x: lanes.row - 8, y: mid(3), width: 16, height: mid(4) - mid(3) }));
    svg.append(svgNode("rect", { class: "d-box", x: lanes.row - 8, y: mid(4), width: 16, height: height - mid(4) - 4 }));
    // B working.
    svg.append(svgNode("rect", { class: "d-lease", x: lanes.b - 6, y: mid(3), width: 12, height: mid(4) - mid(3) }));
    // The refused write.
    const ry = mid(5);
    line(svg, "M" + (lanes.a + 8) + " " + ry + " H" + (lanes.row - 14), "d-thin");
    const r = 7;
    svg.append(svgNode("path", { class: "d-refused", d: "M" + (lanes.row - r) + " " + (ry - r) + " L" + (lanes.row + r) + " " + (ry + r) + " M" + (lanes.row + r) + " " + (ry - r) + " L" + (lanes.row - r) + " " + (ry + r) }));
    steps.forEach(([text, kind], i) => {
      label(svg, text, xl, ys[i] + 9, { cls: kind === "refused" ? "d-text d-on-ground d-danger" : "d-text d-on-ground", width: tw });
    });
    return svg;
  }

  function setUpDrawings() {
    drawOnResize($("pipeline"), (w) => (w < NARROW ? drawPipelineNarrow(w) : drawPipelineWide(w)));
    drawOnResize($("weights"), drawWeights);
    drawOnResize($("timeline"), (w) => (w < NARROW ? drawTimelineNarrow(w) : drawTimelineWide(w)));
  }

  // Example verdicts from the example job

  async function getJson(url) {
    const response = await fetch(url, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error("HTTP " + response.status);
    return response.json();
  }

  // A model-written sentence, not a rule code such as "parked" or "robots".
  function isSentence(item) {
    return item && typeof item.reason === "string" && item.reason.trim().includes(" ") && typeof item.domain === "string";
  }

  function verdictCard(item, status) {
    const card = document.createElement("article");
    card.className = "verdict";
    const head = document.createElement("div");
    head.className = "verdict-head";
    const domain = document.createElement(DOMAIN.test(item.domain) ? "a" : "span");
    domain.className = "verdict-domain";
    domain.textContent = item.domain;
    if (domain.tagName === "A") {
      domain.href = "https://" + item.domain + "/";
      domain.rel = "noopener noreferrer";
    }
    const meta = document.createElement("span");
    meta.className = "verdict-status";
    const score = Number(item.score);
    meta.textContent = status + (Number.isFinite(score) ? ", confidence " + score.toFixed(2) : "");
    head.append(domain, meta);
    const reason = document.createElement("p");
    reason.className = "verdict-reason";
    reason.textContent = "“" + item.reason.trim() + "”";
    card.append(head, reason);
    if (typeof item.found_from === "string" && item.found_from) {
      const from = document.createElement("p");
      from.className = "verdict-from";
      from.textContent = "Found from " + item.found_from;
      card.append(from);
    }
    return card;
  }

  async function showExamples() {
    const note = $("examples-note");
    if (!JOB_ID.test(EXAMPLE_JOB)) {
      note.textContent = "No example crawl is set on this server, so there is no live verdict to show.";
      return;
    }
    const base = API + "/v1/jobs/" + encodeURIComponent(EXAMPLE_JOB) + "/domains?limit=" + EXAMPLE_ROWS + "&status=";
    let relevant;
    let irrelevant;
    try {
      [relevant, irrelevant] = await Promise.all([getJson(base + "relevant"), getJson(base + "irrelevant")]);
    } catch (err) {
      note.textContent = "I could not load the example crawl from the API.";
      return;
    }
    const pick = (body, best) => {
      const items = (body && Array.isArray(body.items) ? body.items : []).filter(isSentence);
      if (best) items.sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0));
      return items[0];
    };
    const cards = [];
    const yes = pick(relevant, true);
    const no = pick(irrelevant, false);
    if (yes) cards.push(verdictCard(yes, "A relevant domain"));
    if (no) cards.push(verdictCard(no, "A domain judged not relevant"));
    if (!cards.length) {
      note.textContent = "The example crawl has no judged domains to show yet.";
      return;
    }
    $("verdicts").replaceChildren(...cards);
    $("verdicts").hidden = false;
    note.hidden = true;
  }

  // Benchmark results, from results.json as bench/report.py writes it

  const MODES = [["priority", "Priority"], ["fifo", "First in, first out"]];
  const STOP_REASONS = {
    budget_pages: "page budget",
    budget_usd: "spend budget",
    budget_minutes: "time budget",
    daily_cap: "daily spend cap",
    frontier_empty: "ran out of links",
    user_stop: "stopped by hand",
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const count = (v) => (isNum(v) ? fmt(v) : "n/a");
  const pct = (part, whole) => fmt(Math.round((100 * part) / whole)) + "%";

  function money(value, digits) {
    const n = Number(value);
    return value !== null && value !== undefined && Number.isFinite(n) ? "$" + n.toFixed(digits) : "n/a";
  }

  function precisionCell(run) {
    const p = run.precision;
    if (run.precision_status === "checked" && p && isNum(p.correct) && isNum(p.checked) && p.checked > 0) {
      return pct(p.correct, p.checked) + " of " + fmt(p.checked) + " checked";
    }
    return typeof run.precision_status === "string" ? run.precision_status : "not checked yet";
  }

  function recallCell(recall) {
    if (recall === null) return "seed links not recorded";
    if (!recall || !isNum(recall.known) || !isNum(recall.found)) return "n/a";
    if (recall.known === 0) return "no known domains";
    return fmt(recall.found) + " of " + fmt(recall.known) + " (" + pct(recall.found, recall.known) + ")";
  }

  function wallTime(seconds) {
    if (!isNum(seconds)) return "n/a";
    const total = Math.round(seconds);
    return Math.floor(total / 60) + "m " + String(total % 60).padStart(2, "0") + "s";
  }

  function stopCell(run) {
    const reason = STOP_REASONS[run.stop_reason] || run.stop_reason || "n/a";
    return run.settled === false ? reason + " (not settled)" : reason;
  }

  const DISCOVERY_ROWS = [
    ["Relevant domains per thousand pages", (r) => (isNum(r.relevant_per_1000_pages) ? r.relevant_per_1000_pages.toFixed(1) : "n/a")],
    ["Relevant domains found", (r) => count(r.relevant)],
    ["Found at the first hop", (r) => count(r.relevant_hop_1)],
    ["Found further out", (r) => count(r.relevant_hop_2_plus)],
    ["Pages fetched", (r) => count(r.pages)],
    ["Precision, checked by hand", precisionCell],
    ["Recall, all known domains", (r) => recallCell(r.recall)],
    ["Recall, known domains no seed page links to", (r) => recallCell(r.recall_beyond_seed_pages)],
    ["Cost per relevant domain", (r) => money(r.usd_per_relevant, 4)],
    ["Pages per relevant domain", (r) => (isNum(r.pages_per_relevant) ? r.pages_per_relevant.toFixed(1) : "n/a")],
    ["Model spend", (r) => money(r.usd, 2)],
    ["Repeat page requests", (r) => count(r.repeat_requests)],
    ["Wall time", (r) => wallTime(r.wall_seconds)],
    ["Stopped by", stopCell],
  ];

  const CHAOS_ROWS = [
    ["Worker processes killed", "kills"],
    ["Lost URLs", "lost_urls"],
    ["Judged errors: a home page that kept failing", "judged_errors"],
    ["Failed after repeated kills", "failed_after_repeated_kills"],
    ["Cancelled after the stop", "cancelled_after_stop"],
    ["Duplicate committed fetches", "duplicate_committed_fetches"],
    ["Duplicate verdicts", "duplicate_verdicts"],
    ["Repeat page requests", "repeat_requests"],
  ];

  function table(headers, rows) {
    const t = el("table", "bench-table");
    const thead = el("thead");
    const hr = el("tr");
    headers.forEach((h, i) => {
      const th = el("th", i ? "num" : "", h);
      th.scope = "col";
      hr.append(th);
    });
    thead.append(hr);
    const tbody = el("tbody");
    rows.forEach(([name, cells]) => {
      const tr = el("tr");
      const th = el("th", "", name);
      th.scope = "row";
      tr.append(th, ...cells.map((c) => el("td", "num", c)));
      tbody.append(tr);
    });
    t.append(thead, tbody);
    const scroll = el("div", "bench-scroll");
    scroll.append(t);
    return scroll;
  }

  function verticalBlock(vertical, runs, data) {
    const modes = MODES.filter(([mode]) => runs[mode]);
    const tuning = modes.some(([mode]) => runs[mode].tuning_set === true);
    const block = el("section", "bench-vertical");
    block.append(el("h3", "", vertical + (tuning ? " (tuning set)" : "")));
    const dates = modes.map(([mode, name]) => name + " run " + (runs[mode].date || "undated")).join(", ");
    block.append(el("p", "bench-meta", dates));
    const rows = DISCOVERY_ROWS.map(([name, cell]) => [name, modes.map(([mode]) => String(cell(runs[mode])))]);
    block.append(table([""].concat(modes.map(([, name]) => name)), rows));
    const target = data.targets && data.targets[vertical];
    if (target && isNum(target.linked_from_seed_pages) && isNum(target.known)) {
      block.append(el("p", "bench-note", fmt(target.linked_from_seed_pages) + " of " + fmt(target.known)
        + " known domains are linked from a seed page."));
    }
    const differ = data.settings_differ && data.settings_differ[vertical];
    if (Array.isArray(differ) && differ.length) {
      block.append(el("p", "bench-warning", "These runs differ in " + differ.join(" and ")
        + ", so they do not compare like for like."));
    }
    return block;
  }

  function chaosBlock(chaos) {
    const block = el("section", "bench-vertical bench-chaos");
    block.append(el("h3", "", "Chaos: worker processes killed during a crawl"));
    block.append(el("p", "bench-meta", "A priority crawl while the supervisor kills a random worker process on a timer. "
      + "Each frontier row that was leased and did not end done is counted in exactly one of the next four rows. "
      + "Repeat requests are counted, not assumed to be zero."));
    const rows = CHAOS_ROWS.map(([name, key]) => [name, chaos.map((c) => count(c[key]))]);
    block.append(table([""].concat(chaos.map((c) => String(c.vertical || "unnamed"))), rows));
    chaos.forEach((c) => {
      const states = c.lost_by_state && typeof c.lost_by_state === "object" ? Object.entries(c.lost_by_state) : [];
      if (states.length) {
        block.append(el("p", "bench-note", "Lost URLs in " + String(c.vertical || "unnamed") + ", by the state they ended in: "
          + states.map(([state, n]) => state + " " + count(n)).join(", ") + "."));
      }
    });
    return block;
  }

  // Discovery curves as small multiples: priority in solid ink, first in, first out dashed.

  function wholeTicks(max) {
    if (max <= 0) return [0, 1];
    const rough = max / 4;
    const mag = Math.pow(10, Math.floor(Math.log10(rough)));
    const step = Math.max(1, [1, 2, 5, 10].map((m) => m * mag).find((s) => s >= rough));
    const ticks = [];
    for (let v = 0; v < max + step; v += step) ticks.push(v);
    return ticks;
  }

  // The usable points of one curve; empty when there are none.
  function validCurve(points) {
    return Array.isArray(points) ? points.filter((p) => Array.isArray(p) && isNum(p[0]) && isNum(p[1])) : [];
  }

  function curveSeries(curves) {
    return MODES.map(([mode]) => ({ mode, points: validCurve(curves && curves[mode]) })).filter((s) => s.points.length);
  }

  function drawCurves(width, curves) {
    const series = curveSeries(curves);
    const ends = series.map((s) => {
      const last = s.points[s.points.length - 1];
      return { last, text: (s.mode === "priority" ? "priority " : "FIFO ") + fmt(last[1]) };
    });
    const labelW = Math.max(...ends.map((e) => measure(e.text, 400, 13)));
    const height = 240;
    const m = { top: 24, right: Math.ceil(labelW) + 16, bottom: 40, left: 44 };
    const plotW = Math.max(40, width - m.left - m.right);
    const plotH = height - m.top - m.bottom;
    const xs = wholeTicks(Math.max(...series.flatMap((s) => s.points.map((p) => p[0]))));
    const ys = wholeTicks(Math.max(...series.flatMap((s) => s.points.map((p) => p[1]))));
    const sx = (v) => m.left + (plotW * v) / xs[xs.length - 1];
    const sy = (v) => m.top + plotH - (plotH * v) / ys[ys.length - 1];
    const svg = newSvg(width, height);
    ys.forEach((v) => {
      svg.append(svgNode("line", { class: v ? "d-grid" : "d-axis", x1: m.left, x2: m.left + plotW, y1: sy(v), y2: sy(v) }));
      svg.append(svgNode("text", { class: "d-small", x: m.left - 8, y: sy(v), "text-anchor": "end", "dominant-baseline": "central" }, fmt(v)));
    });
    xs.forEach((v) => {
      svg.append(svgNode("text", { class: "d-small", x: sx(v), y: m.top + plotH + 18, "text-anchor": "middle" }, fmt(v)));
    });
    svg.append(svgNode("text", { class: "d-small", x: m.left + plotW, y: height - 4, "text-anchor": "end" }, "Pages fetched"));
    svg.append(svgNode("text", { class: "d-small", x: m.left - 8, y: 12 }, "Relevant domains"));
    series.forEach((s) => {
      const d = s.points.map((p, i) => (i ? "L" : "M") + sx(p[0]).toFixed(1) + " " + sy(p[1]).toFixed(1)).join(" ");
      svg.append(svgNode("path", { class: s.mode === "priority" ? "d-curve" : "d-curve-fifo", d: d }));
    });
    // End labels sit right of the line end, kept clear of the x tick labels below the axis
    // and of each other, working upwards from the lowest.
    const lowest = m.top + plotH - 10;
    ends.forEach((e) => { e.y = Math.min(sy(e.last[1]), lowest); });
    ends.sort((a, b) => b.y - a.y);
    ends.forEach((e, i) => {
      if (i && ends[i - 1].y - e.y < 16) e.y = ends[i - 1].y - 16;
      svg.append(svgNode("text", { class: "d-text", x: sx(e.last[0]) + 8, y: e.y, "dominant-baseline": "central" }, e.text));
    });
    return svg;
  }

  function curvesBlock(data) {
    const curves = data.curves && typeof data.curves === "object" ? data.curves : {};
    const verticals = Object.keys(curves).filter((v) => curveSeries(curves[v]).length);
    if (!verticals.length) return null;
    const figure = el("figure", "bench-curves");
    const grid = el("div", "bench-curve-grid");
    verticals.sort().forEach((vertical) => {
      const cell = el("div", "bench-curve");
      cell.append(el("h4", "", vertical));
      const wrapEl = el("div", "drawing-wrap");
      wrapEl.setAttribute("role", "img");
      wrapEl.setAttribute("aria-label", "Relevant domains found against pages fetched in " + vertical);
      cell.append(wrapEl);
      grid.append(cell);
      requestAnimationFrame(() => drawOnResize(wrapEl, (w) => drawCurves(w, curves[vertical])));
    });
    figure.append(grid, el("figcaption", "", "Relevant domains found as pages are fetched. Solid: priority. Dashed: first in, first out."));
    return figure;
  }

  function repoLinks() {
    if (!/^https:\/\//.test(README)) return null;
    let results;
    let raw;
    try {
      results = new URL("bench/RESULTS.md", README).href;
      raw = new URL("bench/results/", README).href;
    } catch (err) {
      return null;
    }
    const p = el("p", "bench-note");
    const a1 = el("a", "", "RESULTS.md");
    a1.href = results;
    const a2 = el("a", "", "raw rows");
    a2.href = raw;
    p.append("How each number is made is in ", a1, ", next to the ", a2, " it is computed from.");
    return p;
  }

  function resultsMissing() {
    $("results-state").textContent = "Benchmark runs are in progress. Numbers appear here once they are committed.";
  }

  async function showResults() {
    let data;
    try {
      data = await getJson("results.json");
    } catch (err) {
      resultsMissing();
      return;
    }
    const runs = data && Array.isArray(data.runs) ? data.runs : [];
    const byVertical = new Map();
    runs.forEach((run) => {
      if (!run || typeof run.vertical !== "string" || !MODES.some(([mode]) => mode === run.mode)) return;
      if (!byVertical.has(run.vertical)) byVertical.set(run.vertical, {});
      byVertical.get(run.vertical)[run.mode] = run;
    });
    if (!byVertical.size) {
      resultsMissing();
      return;
    }
    const bench = el("div", "bench");
    if (typeof data.tuning_note === "string" && data.tuning_note) {
      $("tuning-note").textContent = data.tuning_note;
      $("tuning-note").hidden = false;
      bench.append(el("p", "bench-lead", data.tuning_note));
    }
    const tuned = [...new Set(runs.filter((r) => r && r.tuning_set === true).map((r) => String(r.vertical)))];
    if (tuned.length) {
      bench.append(el("p", "bench-lead", "I tuned the priority weights on " + tuned.join(", ")
        + " only; the other verticals played no part in choosing them."));
    }
    const grid = el("div", "bench-verticals");
    byVertical.forEach((modes, vertical) => grid.append(verticalBlock(vertical, modes, data)));
    bench.append(grid);
    const curves = curvesBlock(data);
    if (curves) bench.append(curves);
    const chaos = (Array.isArray(data.chaos) ? data.chaos : []).filter((c) => c && typeof c === "object");
    if (chaos.length) bench.append(chaosBlock(chaos));
    const links = repoLinks();
    if (links) bench.append(links);
    $("results").replaceChildren(bench);
  }

  function main() {
    setUpTheme();
    setLinks();
    fillFacts();
    showOpenLimits();
    setUpDrawings();
    showExamples();
    showResults();
  }

  main();
})();
