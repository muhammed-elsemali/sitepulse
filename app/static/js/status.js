// SitePulse status page.
// Fetches /api/status every 10 seconds and draws the page.
// Safety rule: every value from the API goes into the page with textContent
// or setAttribute, never parsed as HTML markup.
"use strict";

(() => {
  const POLL_MS = 10_000;
  // Phones show the last 30 days; wider screens show all 90.
  // Same breakpoint as the CSS (min-width: 640px).
  const narrowScreen = window.matchMedia("(max-width: 639.98px)");
  const visibleDays = () => (narrowScreen.matches ? 30 : 90);
  const FETCH_TIMEOUT_MS = 8_000;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const STATUS_LABEL = {
    up: "Up", slow: "Slow", down: "Down", unknown: "Unknown", pending: "Pending",
  };
  const OVERALL_LABEL = {
    operational: "All systems operational",
    degraded: "Some sites are slow",
    outage: "Some sites are down",
    unknown: "Status unknown",
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const ui = {
    overall: $("#overall"),
    overallTitle: $("#overall-title"),
    updated: $("#updated"),
    interval: $("#interval"),
    offline: $("#offline"),
    monitorOffline: $("#monitor-offline"),
    sites: $("#sites"),
    version: $("#version"),
    template: $("#site-template"),
    tooltip: $("#tooltip"),
  };

  const cards = new Map();   // site id -> card state
  let lastSuccess = null;    // time of the last successful fetch (browser clock)
  let rendered = false;
  let inFlight = false;
  let pollTimer = null;

  // ------------------------------------------------------------ formatting
  const dayFormat = new Intl.DateTimeFormat("en", {
    weekday: "short", month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
  });
  const timeFormat = new Intl.DateTimeFormat("en", {
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const number = new Intl.NumberFormat("en");

  const isNumber = (v) => typeof v === "number" && Number.isFinite(v);
  const formatPercent = (v) => (isNumber(v) ? `${v.toFixed(2)}%` : "—");
  const formatMs = (v) => (isNumber(v) ? `${number.format(Math.round(v))} ms` : "—");
  const plural = (n, word) => `${number.format(n)} ${word}${n === 1 ? "" : "s"}`;
  const knownStatus = (s) => (Object.hasOwn(STATUS_LABEL, s) ? s : "pending");
  const formatCoverage = (v) => (isNumber(v) ? `${Math.round(v * 100)}%` : "—");
  // Below this share of monitored rounds, a day bar is striped
  const PARTIAL_COVERAGE = 0.5;

  function formatDay(isoDate) {
    const date = new Date(`${isoDate}T00:00:00Z`);
    return Number.isNaN(date.getTime()) ? String(isoDate) : dayFormat.format(date);
  }

  function formatTime(iso) {
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? "—" : timeFormat.format(date);
  }

  function formatAgo(seconds) {
    if (seconds < 60) return `Last updated ${plural(seconds, "second")} ago`;
    const minutes = Math.floor(seconds / 60);
    return `Last updated ${plural(minutes, "minute")} ago`;
  }

  // Only http(s) links are allowed, so a bad URL can never run code.
  function safeHref(url) {
    try {
      const parsed = new URL(url);
      return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
    } catch {
      return null;
    }
  }

  function barLevel(uptime) {
    if (!isNumber(uptime)) return "none";
    if (uptime >= 99) return "good";
    if (uptime >= 95) return "warning";
    return "critical";
  }

  // Restart a CSS animation class (used to show a status change).
  function replay(element, className) {
    element.classList.remove(className);
    void element.offsetWidth;   // force a reflow so the animation starts again
    element.classList.add(className);
  }

  // --------------------------------------------------------------- tooltip
  function showTooltip(rect, title, rows) {
    const tip = ui.tooltip;
    const heading = document.createElement("div");
    heading.className = "tooltip__title";
    heading.textContent = title;
    const lines = rows.map(([label, value]) => {
      const row = document.createElement("div");
      row.className = "tooltip__row";
      const strong = document.createElement("strong");
      strong.textContent = value;
      row.append(`${label} `, strong);
      return row;
    });
    tip.replaceChildren(heading, ...lines);
    tip.hidden = false;

    const margin = 8;
    const width = tip.offsetWidth;
    const height = tip.offsetHeight;
    let left = rect.left + rect.width / 2 - width / 2;
    left = Math.max(margin, Math.min(left, window.innerWidth - width - margin));
    let top = rect.top - height - margin;
    if (top < margin) top = rect.bottom + margin;
    tip.style.left = `${Math.round(left)}px`;
    tip.style.top = `${Math.round(top)}px`;
  }

  function hideTooltip() {
    ui.tooltip.hidden = true;
  }

  // ----------------------------------------------------------- daily bars
  function setupBars(card) {
    const bars = card.bars;
    const pick = (clientX) => {
      const rect = bars.getBoundingClientRect();
      const count = card.daily.length;
      if (!count) return -1;
      const index = Math.floor(((clientX - rect.left) / rect.width) * count);
      return Math.max(0, Math.min(count - 1, index));
    };
    const onPointer = (event) => showBar(card, pick(event.clientX));
    bars.addEventListener("pointermove", onPointer);
    bars.addEventListener("pointerdown", onPointer);
    bars.addEventListener("pointerleave", (event) => {
      if (event.pointerType === "mouse") clearBar(card);
    });
    bars.addEventListener("blur", () => clearBar(card));
    bars.addEventListener("focus", () => showBar(card, card.daily.length - 1));
    bars.addEventListener("keydown", (event) => {
      const last = card.daily.length - 1;
      const moves = { ArrowLeft: -1, ArrowRight: 1, Home: -Infinity, End: Infinity };
      if (!(event.key in moves) || last < 0) return;
      event.preventDefault();
      const current = card.activeBar < 0 ? last : card.activeBar;
      showBar(card, Math.max(0, Math.min(last, current + moves[event.key])));
    });
  }

  function showBar(card, index) {
    const day = card.daily[index];
    const bar = card.bars.children[index];
    if (!day || !bar) return;
    if (card.activeBar >= 0) card.bars.children[card.activeBar]?.classList.remove("is-active");
    card.activeBar = index;
    card.bars.classList.add("is-hovering");
    bar.classList.add("is-active");
    showTooltip(bar.getBoundingClientRect(), formatDay(day.date), [
      ["Uptime", isNumber(day.uptime) ? formatPercent(day.uptime) : "No data"],
      ["Checks", number.format(day.checks || 0)],
      ["Monitored", `${formatCoverage(day.coverage)} of the day`],
    ]);
  }

  function clearBar(card) {
    if (card.activeBar >= 0) card.bars.children[card.activeBar]?.classList.remove("is-active");
    card.activeBar = -1;
    card.bars.classList.remove("is-hovering");
    hideTooltip();
  }

  function renderBars(card, daily) {
    card.allDaily = Array.isArray(daily) ? daily : [];
    card.daily = card.allDaily.slice(-visibleDays());
    card.fields["days-title"].textContent = `Uptime, last ${card.daily.length} days`;
    card.fields["days-start"].textContent = `${card.daily.length} days ago`;
    const bars = card.bars;
    while (bars.children.length < card.daily.length) {
      const bar = document.createElement("span");
      bar.className = "bar";
      bars.append(bar);
    }
    while (bars.children.length > card.daily.length) bars.lastElementChild.remove();

    let withData = 0;
    let partial = 0;
    let lowest = null;
    card.daily.forEach((day, i) => {
      const bar = bars.children[i];
      bar.dataset.level = barLevel(day.uptime);
      // Only days with data can be partial; empty days already look empty
      const isPartial = isNumber(day.uptime) && isNumber(day.coverage)
        && day.coverage < PARTIAL_COVERAGE;
      if (isPartial) {
        bar.dataset.partial = "true";
        partial += 1;
      } else {
        delete bar.dataset.partial;
      }
      if (isNumber(day.uptime)) {
        withData += 1;
        lowest = lowest === null ? day.uptime : Math.min(lowest, day.uptime);
      }
    });

    let summary = withData
      ? `${plural(withData, "day")} with data, lowest ${formatPercent(lowest)}`
      : "No data yet";
    if (partial) summary += `, ${plural(partial, "day")} mostly not monitored`;
    card.fields["days-summary"].textContent = summary;
    bars.setAttribute(
      "aria-label",
      `Daily uptime for the last ${card.daily.length} days: ${summary}. Use the arrow keys to read each day.`,
    );
    if (card.activeBar >= 0 && card.activeBar < card.daily.length) showBar(card, card.activeBar);
  }

  // ------------------------------------------------------------ sparkline
  function svg(name, attributes) {
    const element = document.createElementNS(SVG_NS, name);
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
    return element;
  }

  function setupSpark(card) {
    const area = card.spark;
    const onPointer = (event) => {
      const points = card.sparkPoints;
      if (!points.length) return;
      const rect = area.getBoundingClientRect();
      const x = event.clientX - rect.left;
      let nearest = 0;
      points.forEach((p, i) => {
        if (Math.abs(p.x - x) < Math.abs(points[nearest].x - x)) nearest = i;
      });
      const point = points[nearest];
      card.crosshair.setAttribute("x1", point.x);
      card.crosshair.setAttribute("x2", point.x);
      card.focus.setAttribute("cx", point.x);
      card.focus.setAttribute("cy", point.y);
      card.crosshair.style.display = "";
      card.focus.style.display = "";
      card.sparkActive = true;
      showTooltip(
        { left: rect.left + point.x, width: 0, top: rect.top + point.y, bottom: rect.top + point.y },
        formatTime(point.check.checked_at),
        [["Status", STATUS_LABEL[knownStatus(point.check.status)]],
         ["Response", formatMs(point.check.response_ms)]],
      );
    };
    const clear = () => {
      card.sparkActive = false;
      if (card.crosshair) card.crosshair.style.display = "none";
      if (card.focus) card.focus.style.display = "none";
      hideTooltip();
    };
    area.addEventListener("pointermove", onPointer);
    area.addEventListener("pointerdown", onPointer);
    area.addEventListener("pointerleave", (event) => {
      if (event.pointerType === "mouse") clear();
    });
  }

  function renderSpark(card, recent) {
    card.recent = Array.isArray(recent) ? recent : [];
    if (card.sparkActive) {   // the old tooltip would show old data
      card.sparkActive = false;
      hideTooltip();
    }
    const area = card.spark;
    const width = Math.max(area.clientWidth, 120);
    const height = area.clientHeight || 56;
    const pad = 6;
    area.setAttribute("viewBox", `0 0 ${width} ${height}`);

    const checks = card.recent.filter((c) => isNumber(c.response_ms));
    const children = [];
    card.sparkPoints = [];

    if (checks.length < 2) {
      children.push(svg("text", { x: 0, y: height / 2, class: "spark__empty" }));
      children[0].textContent = "Not enough checks yet";
      card.fields["spark-summary"].textContent = "";
      area.setAttribute("aria-label", "Response time chart: not enough checks yet");
    } else {
      const values = checks.map((c) => c.response_ms);
      const max = Math.max(...values, 1);
      const average = values.reduce((sum, v) => sum + v, 0) / values.length;
      const base = height - pad;
      const step = (width - pad * 2) / (checks.length - 1);
      card.sparkPoints = checks.map((check, i) => ({
        x: pad + i * step,
        y: base - (check.response_ms / max) * (height - pad * 2),
        check,
      }));
      const line = card.sparkPoints.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
      const first = card.sparkPoints[0];
      const last = card.sparkPoints[card.sparkPoints.length - 1];

      children.push(svg("line", { class: "spark__base", x1: pad, x2: width - pad, y1: base, y2: base }));
      children.push(svg("polygon", {
        class: "spark__area",
        points: `${first.x},${base} ${line} ${last.x},${base}`,
      }));
      children.push(svg("polyline", { class: "spark__line", points: line }));
      for (const p of card.sparkPoints) {
        if (p.check.status === "down" || p.check.status === "unknown") {
          const kind = p.check.status === "down" ? "spark__down" : "spark__unknown";
          children.push(svg("circle", { class: kind, cx: p.x, cy: p.y, r: 4 }));
        }
      }
      const downCount = checks.filter((c) => c.status === "down").length;
      const unknownCount = checks.filter((c) => c.status === "unknown").length;
      const summary = `avg ${formatMs(average)} · max ${formatMs(max)}`;
      card.fields["spark-summary"].textContent = summary;
      area.setAttribute(
        "aria-label",
        `Response time of the last ${checks.length} checks: ${summary}, `
          + `${plural(downCount, "failed check")}, ${number.format(unknownCount)} unknown`,
      );
    }

    card.crosshair = svg("line", { class: "spark__cross", y1: 0, y2: height });
    card.focus = svg("circle", { class: "spark__focus", r: 4 });
    card.crosshair.style.display = "none";
    card.focus.style.display = "none";
    area.replaceChildren(...children, card.crosshair, card.focus);
  }

  // ----------------------------------------------------------------- cards
  function createCard() {
    const root = ui.template.content.firstElementChild.cloneNode(true);
    const fields = {};
    root.querySelectorAll("[data-field]").forEach((el) => { fields[el.dataset.field] = el; });
    const card = {
      root,
      fields,
      name: $(".site__name", root),
      url: $(".site__url", root),
      label: $(".pill__label", root),
      bars: $(".bars", root),
      spark: $(".spark__svg", root),
      status: null,
      allDaily: [],
      daily: [],
      recent: [],
      sparkPoints: [],
      sparkActive: false,
      activeBar: -1,
    };
    setupBars(card);
    setupSpark(card);
    return card;
  }

  function updateCard(card, site) {
    const status = knownStatus(site.status);
    if (card.status !== null && card.status !== status) replay(card.root, "is-changed");
    card.status = status;
    card.root.dataset.status = status;
    card.label.textContent = STATUS_LABEL[status];

    card.name.textContent = String(site.name ?? "");
    const href = safeHref(site.url);
    card.url.textContent = String(site.url ?? "");
    if (href) card.url.setAttribute("href", href);
    else card.url.removeAttribute("href");
    card.url.title = `Open ${site.url} in a new tab`;

    // An unknown check never reached the site, so its time means nothing
    card.fields.response.textContent = status === "unknown" ? "—" : formatMs(site.response_ms);
    card.fields.uptime_24h.textContent = formatPercent(site.uptime_24h);
    card.fields.uptime_7d.textContent = formatPercent(site.uptime_7d);
    card.fields.uptime_30d.textContent = formatPercent(site.uptime_30d);

    renderBars(card, site.daily);
    renderSpark(card, site.recent);
  }

  function renderSites(sites) {
    if (!rendered) {
      ui.sites.replaceChildren();
      ui.sites.setAttribute("aria-busy", "false");
    }
    if (!sites.length) {
      cards.clear();
      const empty = document.createElement("p");
      empty.className = "card empty";
      empty.textContent = "No sites are being monitored yet.";
      ui.sites.replaceChildren(empty);
      return;
    }
    $(".empty", ui.sites)?.remove();

    const seen = new Set();
    sites.forEach((site) => {
      const id = String(site.id);
      seen.add(id);
      let card = cards.get(id);
      if (!card) {
        card = createCard();
        cards.set(id, card);
      }
      // Append first (it moves the card, so the order follows the API),
      // then fill it: the sparkline needs the card's real width.
      ui.sites.append(card.root);
      updateCard(card, site);
    });
    for (const [id, card] of cards) {
      if (!seen.has(id)) {
        card.root.remove();
        cards.delete(id);
      }
    }
  }

  function renderOverall(data) {
    const state = Object.hasOwn(OVERALL_LABEL, data.overall) ? data.overall : "operational";
    const previous = ui.overall.dataset.state;
    ui.overall.dataset.state = state;
    ui.overallTitle.textContent = OVERALL_LABEL[state];
    if (previous !== "loading" && previous !== state) replay(ui.overall, "is-changed");

    ui.monitorOffline.hidden = data.monitor?.status !== "offline";

    const interval = isNumber(data.check_interval_seconds) ? data.check_interval_seconds : 10;
    ui.interval.textContent = `Checks every ${plural(interval, "second")}`;
  }

  function render(data) {
    renderOverall(data);
    renderSites(Array.isArray(data.sites) ? data.sites : []);
    rendered = true;
  }

  // --------------------------------------------------------------- polling
  function updateClock() {
    if (lastSuccess === null) return;
    const seconds = Math.max(0, Math.floor((Date.now() - lastSuccess) / 1000));
    ui.updated.textContent = formatAgo(seconds);
  }

  function schedule() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(refresh, POLL_MS);
  }

  async function refresh() {
    if (inFlight) return;
    if (document.hidden && rendered) {   // no need to poll a hidden tab
      schedule();
      return;
    }
    inFlight = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
    try {
      const response = await fetch("/api/status", {
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      render(await response.json());
      lastSuccess = Date.now();
      ui.offline.hidden = true;
      updateClock();
    } catch (error) {
      ui.offline.hidden = false;   // keep the last data on screen
      console.warn("SitePulse status fetch failed:", error);
    } finally {
      clearTimeout(timeout);
      inFlight = false;
      schedule();
    }
  }

  async function loadVersion() {
    try {
      const response = await fetch("/health", { cache: "no-store" });
      if (!response.ok) return;
      const health = await response.json();
      if (health.version) ui.version.textContent = `v${health.version}`;
    } catch {
      // the version is only a detail in the footer
    }
  }

  // Redraw sparklines when the width changes (they are drawn in real pixels).
  let resizeFrame = 0;
  window.addEventListener("resize", () => {
    cancelAnimationFrame(resizeFrame);
    resizeFrame = requestAnimationFrame(() => {
      for (const card of cards.values()) renderSpark(card, card.recent);
    });
  });
  narrowScreen.addEventListener("change", () => {
    for (const card of cards.values()) {
      clearBar(card);
      renderBars(card, card.allDaily);
    }
  });
  window.addEventListener("scroll", hideTooltip, { passive: true });
  document.addEventListener("pointerdown", (event) => {
    if (!event.target.closest(".bars, .spark__svg")) {
      for (const card of cards.values()) clearBar(card);
      hideTooltip();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });

  setInterval(updateClock, 1000);
  refresh();
  loadVersion();
})();
