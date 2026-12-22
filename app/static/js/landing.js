// SitePulse landing page.
// - mobile menu, reveal on scroll, glow that follows the mouse, steps line
// - live data from /api/status every 10 seconds (preview card and numbers)
// Safety rule: every value from the API goes into the page with textContent,
// never parsed as HTML markup.
"use strict";

(() => {
  const POLL_MS = 10_000;
  const FETCH_TIMEOUT_MS = 8_000;
  const PREVIEW_ROWS = 5;
  const COUNT_MS = 1400;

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
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)");

  const number = new Intl.NumberFormat("en");
  const isNumber = (v) => typeof v === "number" && Number.isFinite(v);
  const knownStatus = (s) => (Object.hasOwn(STATUS_LABEL, s) ? s : "pending");
  const formatMs = (v) => (isNumber(v) ? `${number.format(Math.round(v))} ms` : "—");
  const formatPercent = (v, digits = 2) => (isNumber(v) ? `${v.toFixed(digits)}%` : "—");

  // ------------------------------------------------------------ mobile menu
  function setupMenu() {
    const nav = $(".nav");
    const toggle = $(".nav__toggle");
    const menu = $("#nav-menu");
    if (!nav || !toggle || !menu) return;

    const setOpen = (open, { focusToggle = false } = {}) => {
      nav.dataset.open = String(open);
      toggle.setAttribute("aria-expanded", String(open));
      toggle.setAttribute("aria-label", open ? "Close menu" : "Open menu");
      if (!open && focusToggle) toggle.focus();
    };

    toggle.addEventListener("click", () => {
      const open = nav.dataset.open !== "true";
      setOpen(open);
      if (open) menu.querySelector("a")?.focus();
    });
    menu.addEventListener("click", (event) => {
      if (event.target.closest("a")) setOpen(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && nav.dataset.open === "true") setOpen(false, { focusToggle: true });
    });
    document.addEventListener("pointerdown", (event) => {
      if (nav.dataset.open === "true" && !nav.contains(event.target)) setOpen(false);
    });
    window.matchMedia("(min-width: 768px)").addEventListener("change", () => setOpen(false));
  }

  // -------------------------------------------------------- reveal on scroll
  function setupReveal() {
    const items = $$(".reveal");
    if (reducedMotion.matches || !("IntersectionObserver" in window)) {
      items.forEach((el) => el.classList.add("is-visible"));
      return;
    }
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        entry.target.classList.add("is-visible");
        observer.unobserve(entry.target);
      }
    }, { rootMargin: "0px 0px -8% 0px", threshold: 0.12 });
    items.forEach((el) => observer.observe(el));
  }

  // ------------------------------------------- feature cards: glow follows mouse
  function setupFeatureGlow() {
    for (const card of $$(".feature")) {
      const glow = $(".feature__glow", card);
      let frame = 0;
      card.addEventListener("pointerenter", () => {
        if (finePointer.matches && !reducedMotion.matches) card.classList.add("is-hovered");
      });
      card.addEventListener("pointerleave", () => card.classList.remove("is-hovered"));
      card.addEventListener("pointermove", (event) => {
        if (!card.classList.contains("is-hovered")) return;
        const rect = card.getBoundingClientRect();
        const x = event.clientX - rect.left;
        const y = event.clientY - rect.top;
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(() => {
          glow.style.transform = `translate(${x}px, ${y}px) translate(-50%, -50%)`;
        });
      });
    }
  }

  // ------------------------------------------------ how it works: the line
  function setupSteps() {
    const steps = $(".steps");
    if (!steps) return;
    const track = $(".steps__track", steps);
    const line = $(".steps__line", steps);
    const items = $$(".step", steps);
    const numbers = items.map((item) => $(".step__number", item));
    let centers = [];
    let drawn = 0;   // the line only grows: it stays drawn after you scroll past

    // Place the track from the center of the first number to the last one.
    function measure() {
      const box = steps.getBoundingClientRect();
      centers = numbers.map((n) => {
        const r = n.getBoundingClientRect();
        return { x: r.left - box.left + r.width / 2, y: r.top - box.top + r.height / 2 };
      });
      const first = centers[0];
      const last = centers[centers.length - 1];
      const horizontal = Math.abs(last.y - first.y) < 4;
      steps.dataset.orientation = horizontal ? "horizontal" : "vertical";
      Object.assign(track.style, horizontal
        ? { left: `${first.x}px`, top: `${first.y - 1}px`, width: `${last.x - first.x}px`, height: "2px" }
        : { left: `${first.x - 1}px`, top: `${first.y}px`, width: "2px", height: `${last.y - first.y}px` });
      update();
    }

    // Progress 0..1 while the section scrolls through the middle of the screen.
    function update() {
      let progress = 1;
      if (!reducedMotion.matches) {
        const rect = track.getBoundingClientRect();
        const horizontal = steps.dataset.orientation === "horizontal";
        const viewport = window.innerHeight;
        if (horizontal) {
          progress = (viewport * 0.85 - rect.top) / (viewport * 0.35);
        } else {
          progress = (viewport * 0.7 - rect.top) / Math.max(rect.height, 1);
        }
        progress = Math.max(drawn, Math.min(1, progress));
        drawn = progress;
      }
      line.style.setProperty("--progress", progress.toFixed(4));
      const length = steps.dataset.orientation === "horizontal"
        ? centers.at(-1).x - centers[0].x
        : centers.at(-1).y - centers[0].y;
      items.forEach((item, i) => {
        const position = steps.dataset.orientation === "horizontal"
          ? centers[i].x - centers[0].x
          : centers[i].y - centers[0].y;
        item.classList.toggle("is-active", progress * length >= position - 1);
      });
    }

    let frame = 0;
    const schedule = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(update);
    };
    window.addEventListener("scroll", schedule, { passive: true });
    window.addEventListener("resize", () => requestAnimationFrame(measure));
    measure();
  }

  // ------------------------------------------------------------ live numbers
  const numbers = {
    elements: Object.fromEntries($$("[data-number]").map((el) => [el.dataset.number, el])),
    values: null,       // latest values from the API
    inView: false,
    counted: false,
  };

  const NUMBER_FORMAT = {
    sites: (v) => number.format(Math.round(v)),
    checks: (v) => number.format(Math.round(v)),
    uptime: (v) => formatPercent(v),
  };

  function showNumbers(progress) {
    const eased = 1 - Math.pow(1 - progress, 3);   // ease-out cubic
    for (const [key, format] of Object.entries(NUMBER_FORMAT)) {
      const value = numbers.values[key];
      numbers.elements[key].textContent = isNumber(value) ? format(value * eased) : "—";
    }
    numbers.elements.interval.textContent = `Every ${numbers.values.interval}s`;
  }

  function countUp() {
    if (numbers.counted || !numbers.values || !numbers.inView) return;
    numbers.counted = true;
    if (reducedMotion.matches) {
      showNumbers(1);
      return;
    }
    const start = performance.now();
    const step = (now) => {
      const progress = Math.min(1, (now - start) / COUNT_MS);
      showNumbers(progress);
      if (progress < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  function setupNumbers() {
    const strip = $(".numbers");
    if (!strip) return;
    if (!("IntersectionObserver" in window)) {
      numbers.inView = true;
      return;
    }
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        numbers.inView = true;
        observer.disconnect();
        countUp();
      }
    }, { threshold: 0.4 });
    observer.observe(strip);
  }

  function updateNumbers(data) {
    const sites = Array.isArray(data.sites) ? data.sites : [];
    const totalChecks = sites.reduce((sum, site) => sum + (Array.isArray(site.daily)
      ? site.daily.reduce((s, day) => s + (isNumber(day.checks) ? day.checks : 0), 0)
      : 0), 0);
    const uptimes = sites.map((s) => s.uptime_30d).filter(isNumber);
    const interval = isNumber(data.check_interval_seconds) ? data.check_interval_seconds : 10;
    numbers.values = {
      sites: sites.length,
      checks: totalChecks,
      uptime: uptimes.length ? uptimes.reduce((a, b) => a + b, 0) / uptimes.length : null,
      interval,
    };
    if (numbers.counted) showNumbers(1);   // later updates: no animation
    else countUp();
  }

  // ------------------------------------------------------------ preview card
  const preview = {
    overall: $(".preview__overall"),
    overallText: $("#preview-overall"),
    list: $("#preview-list"),
    fallback: $("#preview-fallback"),
    updated: $("#preview-updated"),
    hasData: false,
  };

  function previewRow(site) {
    const status = knownStatus(site.status);
    const row = document.createElement("li");
    row.className = "preview__row";

    const siteCell = document.createElement("span");
    siteCell.className = "preview__site";
    const dot = document.createElement("span");
    dot.className = "status-dot";
    dot.dataset.status = status;
    dot.setAttribute("aria-hidden", "true");
    const text = document.createElement("span");
    text.style.minWidth = "0";
    const name = document.createElement("span");
    name.className = "preview__name";
    name.textContent = String(site.name ?? "");
    const label = document.createElement("span");
    label.className = "preview__status";
    label.textContent = STATUS_LABEL[status];
    text.append(name, label);
    siteCell.append(dot, text);

    const response = document.createElement("span");
    response.textContent = status === "unknown" ? "—" : formatMs(site.response_ms);
    const uptime = document.createElement("span");
    uptime.textContent = formatPercent(site.uptime_24h);

    row.append(siteCell, response, uptime);
    return row;
  }

  function renderPreview(data) {
    const sites = Array.isArray(data.sites) ? data.sites : [];
    const state = Object.hasOwn(OVERALL_LABEL, data.overall) ? data.overall : "operational";
    preview.overall.dataset.state = state;
    preview.overallText.textContent = sites.length ? OVERALL_LABEL[state] : "No sites monitored yet";

    const rows = sites.slice(0, PREVIEW_ROWS).map(previewRow);
    if (sites.length > PREVIEW_ROWS) {
      const more = document.createElement("li");
      more.className = "preview__more";
      more.textContent = `+ ${sites.length - PREVIEW_ROWS} more on the status page`;
      rows.push(more);
    }
    // Only animate rows in the first time; later refreshes swap quietly.
    if (preview.hasData) rows.forEach((row) => { row.style.animation = "none"; });
    preview.list.replaceChildren(...rows);
    preview.list.hidden = false;
    preview.fallback.hidden = true;
    preview.updated.textContent = "Updated just now";
    preview.hasData = true;
  }

  function previewUnavailable() {
    if (preview.hasData) {
      preview.updated.textContent = "Reconnecting…";   // keep the last data
      return;
    }
    preview.overall.dataset.state = "loading";
    preview.overallText.textContent = "Live preview";
    preview.list.hidden = true;
    preview.fallback.hidden = false;
    preview.updated.textContent = "Updates every 10 seconds";
  }

  function renderCta(data) {
    const sites = Array.isArray(data.sites) ? data.sites : [];
    const text = $("#cta-text");
    if (!text || !sites.length) return;
    const count = sites.length === 1 ? "1 site is" : `${number.format(sites.length)} sites are`;
    text.textContent = `${count} being checked right now. Watch every check as it happens.`;
  }

  // ----------------------------------------------------------------- polling
  let inFlight = false;
  let pollTimer = null;

  function schedule() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(refresh, POLL_MS);
  }

  async function refresh() {
    if (inFlight) return;
    if (document.hidden && preview.hasData) {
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
      const data = await response.json();
      renderPreview(data);
      updateNumbers(data);
      renderCta(data);
    } catch {
      previewUnavailable();   // calm fallback, never an error message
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
      if (health.version) $("#version").textContent = `v${health.version}`;
    } catch {
      // the version is only a detail in the footer
    }
  }

  // -------------------------------------------------------------------- start
  const url = $("#preview-url");
  if (url) url.textContent = `${window.location.host}/status`;

  setupMenu();
  setupReveal();
  setupFeatureGlow();
  setupSteps();
  setupNumbers();
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });
  refresh();
  loadVersion();
})();
