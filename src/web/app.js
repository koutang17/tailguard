"use strict";

(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";

  const state = {
    mode: "unknown",
    stale: false,
    rawPools: [],
    selectedPool: null,
    scanSeq: 0,
    detailSeq: 0,
    riskSeq: 0,
    scanController: null,
    detailController: null,
    riskController: null,
    backtestController: null,
    comparisonController: null,
    datesCommitted: { bt: false, rwa: false },
    chartKeyboard: null,
    comparisonSides: [],
    retryTimers: {},
  };

  function $(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function fmtScalar(value) {
    if (value === null || value === undefined) return "—";
    if (typeof value === "number") {
      return Number.isFinite(value) ? String(value) : "—";
    }
    const text = String(value).trim();
    if (!text || text === "NaN" || text === "Infinity" || text === "-Infinity" || text === "undefined") {
      return "—";
    }
    return text;
  }

  function fmtUsd(value) {
    const s = fmtScalar(value);
    if (s === "—") return "—";
    const num = Number(s);
    if (!Number.isFinite(num)) return s;
    if (Math.abs(num) > 0 && Math.abs(num) < 0.01) {
      return "$" + s;
    }
    return "$" + num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
  }

  function fmtPct(value) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
    return (Number(value) * 100).toFixed(3) + "%";
  }

  function fmtBps(value) {
    const s = fmtScalar(value);
    if (s === "—") return "—";
    const num = Number(s);
    if (!Number.isFinite(num)) return s;
    const rounded = num.toFixed(4).replace(/\.?0+$/, "");
    return (rounded === "-0" ? "0" : rounded) + " bps";
  }

  function updateFooterDataState() {
    const el = $("footer-data-state");
    const modeLabel = state.mode === "fixture" ? "fixture (模拟数据)" : state.mode;
    const staleLabel = state.stale ? "stale" : "fresh";
    el.textContent = modeLabel + " / " + staleLabel;
  }

  function stopRetryCountdown(channel) {
    if (state.retryTimers[channel]) {
      window.clearInterval(state.retryTimers[channel]);
      delete state.retryTimers[channel];
    }
  }

  function hideError(prefix) {
    stopRetryCountdown(prefix);
    $(prefix + "-error").classList.add("hidden");
    $(prefix + "-error-code").textContent = "";
    $(prefix + "-error-msg").textContent = "";
    $(prefix + "-error-retry").textContent = "";
  }

  function showError(prefix, status, body) {
    stopRetryCountdown(prefix);
    const err = body && body.error ? body.error : {};
    const code = fmtScalar(err.code || ("HTTP_" + status));
    const msg = fmtScalar(err.message || "请求失败");
    const retryAfter = typeof err.retry_after_s === "number" && Number.isFinite(err.retry_after_s)
      ? Math.max(0, Math.floor(err.retry_after_s))
      : null;

    $(prefix + "-error-code").textContent = code + " (HTTP " + status + ")";
    $(prefix + "-error-msg").textContent = msg;
    const retryEl = $(prefix + "-error-retry");
    if (retryAfter !== null && retryAfter > 0) {
      let remaining = retryAfter;
      retryEl.textContent = "请在 " + remaining + "s 后手动重试（不自动重试）";
      state.retryTimers[prefix] = window.setInterval(function () {
        remaining -= 1;
        if (remaining <= 0) {
          stopRetryCountdown(prefix);
          retryEl.textContent = "冷却已结束，可手动重试";
        } else {
          retryEl.textContent = "请在 " + remaining + "s 后手动重试（不自动重试）";
        }
      }, 1000);
    } else {
      retryEl.textContent = "";
    }
    $(prefix + "-error").classList.remove("hidden");
  }

  async function apiFetchJson(url, options) {
    const resp = await fetch(url, options);
    let data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }
    if (!resp.ok) {
      const error = new Error("API error");
      error.status = resp.status;
      error.body = data;
      throw error;
    }
    return data;
  }

  // ---------------- Tabs & Keyboard Navigation ----------------
  function activateTab(tabName) {
    const tabs = Array.from(document.querySelectorAll(".tg-tab"));
    tabs.forEach(function (btn) {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
      btn.tabIndex = active ? 0 : -1;
      const panel = $(btn.getAttribute("aria-controls"));
      if (panel) {
        panel.classList.toggle("hidden", !active);
        panel.hidden = !active;
      }
    });
  }

  function setupTabs() {
    const tablist = document.querySelector(".tg-tabs");
    const tabs = Array.from(document.querySelectorAll(".tg-tab"));
    tabs.forEach(function (btn) {
      btn.addEventListener("click", function () {
        activateTab(btn.dataset.tab);
      });
    });
    tablist.addEventListener("keydown", function (ev) {
      const idx = tabs.indexOf(document.activeElement);
      if (idx === -1) return;
      let nextIdx = null;
      if (ev.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
      else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx !== null) {
        ev.preventDefault();
        tabs[nextIdx].focus();
        activateTab(tabs[nextIdx].dataset.tab);
      }
    });
  }

  // ---------------- Health ----------------
  async function loadHealth() {
    try {
      const data = await apiFetchJson("/api/health");
      state.mode = fmtScalar(data.mode);
      $("health-mode").textContent = state.mode;
      $("health-status").textContent = fmtScalar(data.status);
      $("health-key").textContent = data.key_configured ? "已配置" : "未配置";
      $("health-provider").textContent =
        data.provider_reachable === null
          ? "未探测"
          : (data.provider_reachable ? "可达" : "不可达");
      $("fixture-banner").classList.toggle("hidden", data.mode !== "fixture");
      if (data.mode === "fixture") {
        setRunDates("bt");
        setRunDates("rwa");
      }
      updateFooterDataState();
    } catch (_err) {
      $("health-status").textContent = "不可用";
    }
  }

  // ---------------- Scanner & Detail ----------------
  function applyPoolDisplayFilters(items) {
    if (!$("filter-longtail-enabled").checked) {
      return items;
    }
    const minRes = Number($("filter-min-reserve").value);
    const maxRes = Number($("filter-max-reserve").value);
    const minVol = Number($("filter-min-volume").value);
    return items.filter(function (pool) {
      if (pool.reserve_usd === null || pool.reserve_usd === undefined) return false;
      const r = Number(pool.reserve_usd);
      const v = Number(pool.volume_24h_usd);
      if (!Number.isFinite(r) || !Number.isFinite(v)) return false;
      if (Number.isFinite(minRes) && r < minRes) return false;
      if (Number.isFinite(maxRes) && r > maxRes) return false;
      if (Number.isFinite(minVol) && v < minVol) return false;
      return true;
    });
  }

  function renderPoolTable() {
    const tbody = $("scan-tbody");
    clearNode(tbody);
    const filtered = applyPoolDisplayFilters(state.rawPools);

    if (filtered.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "tg-empty";
      td.textContent = state.rawPools.length > 0
        ? "当前长尾筛选条件下无匹配池（可取消勾选筛选查看原始行）"
        : "暂无匹配的池子数据";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    filtered.forEach(function (pool) {
      const tr = document.createElement("tr");
      if (state.selectedPool && state.selectedPool.pool_address === pool.pool_address) {
        tr.classList.add("is-selected");
      }

      const tdPair = document.createElement("td");
      const titleDiv = document.createElement("div");
      titleDiv.textContent = fmtScalar(pool.base.symbol || "?") + " / " + fmtScalar(pool.quote.symbol || "?");
      const addrDiv = document.createElement("div");
      addrDiv.className = "tg-mono tg-break";
      addrDiv.textContent = "pool: " + fmtScalar(pool.pool_address);
      const mintDiv = document.createElement("div");
      mintDiv.className = "tg-mono tg-break";
      mintDiv.textContent = "mint: " + fmtScalar(pool.selected_mint);
      tdPair.appendChild(titleDiv);
      tdPair.appendChild(addrDiv);
      tdPair.appendChild(mintDiv);

      const tdDex = document.createElement("td");
      tdDex.className = "tg-mono";
      tdDex.textContent = fmtScalar(pool.dex_id);

      const tdPrice = document.createElement("td");
      tdPrice.className = "num tg-mono";
      tdPrice.textContent = fmtUsd(pool.price_usd);

      const tdVol = document.createElement("td");
      tdVol.className = "num tg-mono";
      tdVol.textContent = fmtUsd(pool.volume_24h_usd);

      const tdRes = document.createElement("td");
      tdRes.className = "num tg-mono";
      tdRes.textContent = fmtUsd(pool.reserve_usd);

      const tdDisp = document.createElement("td");
      tdDisp.className = "num tg-mono";
      tdDisp.textContent = pool.dispersion_bps !== null && pool.dispersion_bps !== undefined
        ? fmtBps(pool.dispersion_bps) + " (" + fmtScalar(pool.dispersion_pool_count) + ")"
        : "—";

      const tdFlags = document.createElement("td");
      tdFlags.className = "tg-mono";
      tdFlags.textContent = pool.data_flags && pool.data_flags.length ? pool.data_flags.join(", ") : "OK";

      const tdAct = document.createElement("td");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tg-btn";
      btn.textContent = "详情";
      btn.addEventListener("click", function () {
        loadPoolDetail(pool.pool_address, pool.selected_mint);
      });
      tdAct.appendChild(btn);

      tr.appendChild(tdPair);
      tr.appendChild(tdDex);
      tr.appendChild(tdPrice);
      tr.appendChild(tdVol);
      tr.appendChild(tdRes);
      tr.appendChild(tdDisp);
      tr.appendChild(tdFlags);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  function clearRiskOutput() {
    $("risk-status-code").textContent = "READY";
    $("risk-status-text").textContent = "请从上方列表选择池子或填写参数后点击“计算风控报价”。";
    $("risk-status-banner").className = "tg-alert tg-alert-neutral";
    [
      "risk-safe-max",
      "risk-recommended",
      "risk-depth",
      "risk-impact",
      "risk-fee-info",
      "risk-spread-info",
      "risk-kelly-info",
      "risk-source-info",
      "limit-equity",
      "limit-portfolio",
      "limit-depth",
      "limit-volume",
      "limit-kelly",
      "limit-binding",
      "risk-flags",
    ].forEach(function (id) {
      $(id).textContent = "—";
    });
    clearNode($("impact-svg"));
  }

  function invalidateRiskState() {
    state.riskSeq += 1;
    if (state.riskController) {
      state.riskController.abort();
      state.riskController = null;
    }
    hideError("risk");
    clearRiskOutput();
  }

  function syncSelectedTargets(poolAddress, selectedMint) {
    const changed =
      $("risk-pool").value !== poolAddress || $("risk-mint").value !== selectedMint;
    $("risk-pool").value = poolAddress;
    $("risk-mint").value = selectedMint;
    if ($("bt-hook-pool").value !== poolAddress || $("bt-hook-mint").value !== selectedMint) {
      $("bt-hook-pool").value = poolAddress;
      $("bt-hook-mint").value = selectedMint;
      invalidateBacktest();
    }
    $("rwa-hook-pool").textContent = poolAddress;
    $("rwa-hook-mint").textContent = selectedMint;
    if (changed) {
      invalidateRiskState();
    }
  }

  function renderPoolDetail(pool, syncTargets = true) {
    state.selectedPool = pool;
    $("detail-pool-address").textContent = fmtScalar(pool.pool_address);
    $("detail-selected-mint").textContent = fmtScalar(pool.selected_mint);
    $("detail-pair-mints").textContent =
      "base(" + fmtScalar(pool.base.symbol) + "): " + fmtScalar(pool.base.mint) +
      " | quote(" + fmtScalar(pool.quote.symbol) + "): " + fmtScalar(pool.quote.mint);
    $("detail-dex").textContent = fmtScalar(pool.dex_id);
    $("detail-price").textContent = fmtUsd(pool.price_usd);
    $("detail-volume").textContent = fmtUsd(pool.volume_24h_usd);
    $("detail-reserve").textContent = fmtUsd(pool.reserve_usd);
    $("detail-fee").textContent = fmtBps(pool.fee_bps) + " (" + fmtScalar(pool.fee_source) + ")";
    $("detail-dispersion").textContent = pool.dispersion_bps !== null && pool.dispersion_bps !== undefined
      ? fmtBps(pool.dispersion_bps)
      : "—";
    const ageVal = pool.source && typeof pool.source.snapshot_age_s === "number"
      ? pool.source.snapshot_age_s.toFixed(1) + "s"
      : "—";
    $("detail-age").textContent = fmtScalar(pool.source && pool.source.fetched_at_utc) + " / " + ageVal;
    $("detail-flags").textContent = pool.data_flags && pool.data_flags.length ? pool.data_flags.join(", ") : "NONE";

    const isStale = Boolean(pool.source && pool.source.stale);
    const badge = $("detail-stale-badge");
    badge.textContent = isStale ? "STALE" : "FRESH";
    badge.className = "tg-badge " + (isStale ? "tg-badge-danger" : "tg-badge-ok");

    $("detail-use-base").disabled = false;
    $("detail-use-quote").disabled = false;
    $("detail-goto-risk").disabled = false;
    if (syncTargets) syncSelectedTargets(pool.pool_address, pool.selected_mint);
    renderPoolTable();
  }

  async function loadPoolDetail(poolAddress, selectedMint, syncTargets = true) {
    hideError("detail");
    if (state.detailController) {
      state.detailController.abort();
    }
    const controller = new AbortController();
    state.detailController = controller;
    const reqId = ++state.detailSeq;

    const url =
      "/api/pools/" +
      encodeURIComponent(poolAddress) +
      "?selected_mint=" +
      encodeURIComponent(selectedMint);

    try {
      const data = await apiFetchJson(url, { signal: controller.signal });
      if (reqId !== state.detailSeq) return;
      renderPoolDetail(data.pool, syncTargets);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (reqId !== state.detailSeq) return;
      showError("detail", err.status || 500, err.body);
    }
  }

  async function loadPools() {
    hideError("scan");
    if (state.scanController) {
      state.scanController.abort();
    }
    const controller = new AbortController();
    state.scanController = controller;
    const reqId = ++state.scanSeq;

    const view = $("scan-view").value;
    const rawInput = $("scan-input").value.trim();
    const page = Math.max(1, Math.min(10, parseInt($("scan-page").value || "1", 10) || 1));
    $("scan-page").value = String(page);
    $("scan-page-indicator").textContent = "Page " + page;

    const params = new URLSearchParams({ view: view, page: String(page) });
    if (view === "search") {
      params.set("query", rawInput);
    } else if (view === "mint") {
      params.set("mint", rawInput);
    }

    try {
      const data = await apiFetchJson("/api/pools?" + params.toString(), { signal: controller.signal });
      if (reqId !== state.scanSeq) return;
      state.rawPools = Array.isArray(data.items) ? data.items : [];
      state.mode = fmtScalar(data.source && data.source.mode);
      state.stale = Boolean(data.source && data.source.stale);
      $("scan-fetched-at").textContent = fmtScalar(data.source && data.source.fetched_at_utc);
      $("scan-skipped").textContent = fmtScalar(data.skipped_invalid_rows);
      const staleBadge = $("scan-stale-badge");
      staleBadge.textContent = state.stale ? "STALE" : "FRESH";
      staleBadge.className = "tg-badge " + (state.stale ? "tg-badge-danger" : "tg-badge-ok");
      updateFooterDataState();
      renderPoolTable();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (reqId !== state.scanSeq) return;
      state.rawPools = [];
      renderPoolTable();
      showError("scan", err.status || 500, err.body);
    }
  }

  // ---------------- Risk Calculator & SVG Impact Curve ----------------
  function buildRiskPayload(proposedOverride) {
    const payload = {
      pool_address: $("risk-pool").value.trim(),
      selected_mint: $("risk-mint").value.trim(),
      capital_usd: $("risk-capital").value.trim(),
      proposed_usd: proposedOverride !== undefined ? String(proposedOverride) : $("risk-proposed").value.trim(),
      spread_bps: $("risk-spread").value.trim(),
    };
    const feeOverride = $("risk-fee-override").value.trim();
    if (feeOverride !== "") {
      payload.fee_bps_override = feeOverride;
    }
    return payload;
  }

  function buildImpactSampleSizes(capitalStr, proposedStr, depthStr) {
    const cap = Number(capitalStr);
    const prop = Number(proposedStr);
    const depth = depthStr !== null && depthStr !== undefined ? Number(depthStr) : NaN;
    if (!Number.isFinite(cap) || cap < 0.01) return [];
    const maxSample = Number.isFinite(depth) && depth > 0
      ? Math.min(cap, Math.max(depth, Number.isFinite(prop) ? prop : 0))
      : cap;
    const candidates = [
      maxSample * 0.1,
      maxSample * 0.25,
      maxSample * 0.5,
      maxSample * 0.85,
    ];
    const seen = new Set();
    const out = [];
    candidates.forEach(function (v) {
      if (!Number.isFinite(v) || v < 0.01) return;
      // Quantize strictly downward to whole cents so samples never exceed capital_usd.
      const cents = Math.floor(v * 100);
      if (cents < 1) return;
      const floored = cents / 100;
      if (floored > cap) return;
      if (Number.isFinite(prop) && Math.abs(floored - prop) < 1e-9) return;
      const fixed = floored.toFixed(2);
      if (!seen.has(fixed)) {
        seen.add(fixed);
        out.push(fixed);
      }
    });
    out.sort(function (a, b) { return Number(a) - Number(b); });
    return out.slice(0, 4);
  }

  function createSvgEl(tag, attrs) {
    const el = document.createElementNS(SVG_NS, tag);
    Object.keys(attrs).forEach(function (k) {
      el.setAttribute(k, String(attrs[k]));
    });
    return el;
  }

  function renderImpactSvg(samples, mainResult) {
    const svg = $("impact-svg");
    clearNode(svg);

    const W = 560;
    const H = 240;
    const padL = 56;
    const padR = 24;
    const padT = 22;
    const padB = 38;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    // Axes
    svg.appendChild(createSvgEl("line", { x1: padL, y1: padT, x2: padL, y2: H - padB, stroke: "#334155", "stroke-width": 1 }));
    svg.appendChild(createSvgEl("line", { x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, stroke: "#334155", "stroke-width": 1 }));

    const validPts = samples.filter(function (pt) {
      return pt.impactBps !== null && Number.isFinite(pt.q) && Number.isFinite(pt.impactBps);
    });

    const recUsd = Number(mainResult.recommended_usd);
    if (validPts.length === 0) {
      const msg = createSvgEl("text", {
        x: W / 2,
        y: H / 2,
        fill: "#93a4b8",
        "text-anchor": "middle",
        "font-size": 12,
      });
      msg.textContent = "无可绘制的有限冲击点 (recommended_usd = " + fmtUsd(mainResult.recommended_usd) + ")";
      svg.appendChild(msg);
      return;
    }

    const maxX = Math.max.apply(null, validPts.map(function (p) { return p.q; }).concat([1]));
    const maxY = Math.max.apply(null, validPts.map(function (p) { return p.impactBps; }).concat([10]));
    function sx(q) { return padL + (q / maxX) * plotW; }
    function sy(bps) { return H - padB - (bps / maxY) * plotH; }

    // Polyline connecting backend-returned finite points
    const ptsAttr = validPts.map(function (p) {
      return sx(p.q).toFixed(1) + "," + sy(p.impactBps).toFixed(1);
    }).join(" ");
    svg.appendChild(createSvgEl("polyline", {
      fill: "none",
      stroke: "#38bdf8",
      "stroke-width": 2,
      points: ptsAttr,
    }));

    validPts.forEach(function (p) {
      svg.appendChild(createSvgEl("circle", {
        cx: sx(p.q).toFixed(1),
        cy: sy(p.impactBps).toFixed(1),
        r: p.isRecommended ? 5 : 3.5,
        fill: p.isRecommended ? "#10b981" : "#38bdf8",
      }));
    });

    // Label recommended_usd directly
    const recLabel = createSvgEl("text", {
      x: padL + 6,
      y: padT + 12,
      fill: recUsd > 0 ? "#10b981" : "#f59e0b",
      "font-size": 11,
      "font-family": "monospace",
    });
    recLabel.textContent = recUsd > 0
      ? "recommended_usd = " + fmtUsd(mainResult.recommended_usd)
      : "recommended_usd = $0.00 (零仓位)";
    svg.appendChild(recLabel);

    const xCaption = createSvgEl("text", {
      x: W - padR,
      y: H - 8,
      fill: "#93a4b8",
      "text-anchor": "end",
      "font-size": 11,
    });
    xCaption.textContent = "q (USD) · max=" + fmtUsd(maxX);
    svg.appendChild(xCaption);

    const yCaption = createSvgEl("text", {
      x: padL,
      y: 12,
      fill: "#93a4b8",
      "font-size": 11,
    });
    yCaption.textContent = "impact (bps) · max=" + maxY.toFixed(1);
    svg.appendChild(yCaption);
  }

  function renderRiskResult(res) {
    const banner = $("risk-status-banner");
    const statusCode = $("risk-status-code");
    const statusText = $("risk-status-text");
    statusCode.textContent = fmtScalar(res.status);

    const hasWarningFlags = Array.isArray(res.data_flags) && res.data_flags.indexOf("OUTSIDE_IMPACT_DOMAIN") !== -1;
    if (res.status === "OK" && !hasWarningFlags) {
      banner.className = "tg-alert tg-alert-ok";
      statusText.textContent = "在当前模型假设下存在正净期望，建议不超过所有硬上限。";
    } else if (res.status === "OK" && hasWarningFlags) {
      banner.className = "tg-alert tg-alert-warn";
      statusText.textContent = "拟单金额超出有效深度代理 D_live（OUTSIDE_IMPACT_DOMAIN），安全建议已收紧至硬上限内。";
    } else {
      banner.className = "tg-alert tg-alert-error";
      statusText.textContent = "风控阻断（" + fmtScalar(res.status) + "）：已强制归零建议仓位，绝不基于无效或过期数据下单。";
    }

    $("risk-safe-max").textContent = fmtUsd(res.safe_max_usd);
    $("risk-recommended").textContent = fmtUsd(res.recommended_usd);
    $("risk-depth").textContent = fmtUsd(res.depth_proxy_usd);
    $("risk-impact").textContent = res.proposed_impact_bps !== null && res.proposed_impact_bps !== undefined
      ? fmtBps(res.proposed_impact_bps)
      : "—";

    const a = res.assumptions || {};
    $("risk-fee-info").textContent = fmtBps(a.fee_bps) + " (" + fmtScalar(a.fee_source) + ")";
    $("risk-spread-info").textContent = fmtBps(a.spread_bps) + " (" + fmtScalar(a.spread_source) + ")";
    $("risk-kelly-info").textContent = fmtPct(res.expected_net_return_at_recommended) + " / " + fmtPct(res.kelly_fraction_at_recommended);

    const src = res.source || {};
    state.mode = fmtScalar(src.mode);
    state.stale = Boolean(src.stale);
    updateFooterDataState();
    const ageStr = typeof src.snapshot_age_s === "number" ? src.snapshot_age_s.toFixed(1) + "s" : "—";
    $("risk-source-info").textContent = fmtScalar(src.fetched_at_utc) + " (" + ageStr + ")";

    const lim = res.hard_limits_usd || {};
    $("limit-equity").textContent = fmtUsd(lim.equity);
    $("limit-portfolio").textContent = fmtUsd(lim.portfolio);
    $("limit-depth").textContent = fmtUsd(lim.depth);
    $("limit-volume").textContent = fmtUsd(lim.volume);
    $("limit-kelly").textContent = fmtUsd(lim.kelly);
    $("limit-binding").textContent = res.binding_limits && res.binding_limits.length ? res.binding_limits.join(", ") : "—";
    $("risk-flags").textContent = res.data_flags && res.data_flags.length ? res.data_flags.join(", ") : "NONE";
  }

  async function submitRiskQuote() {
    hideError("risk");
    if (state.riskController) {
      state.riskController.abort();
    }
    const controller = new AbortController();
    state.riskController = controller;
    const reqId = ++state.riskSeq;

    const frozenBasePayload = Object.freeze(buildRiskPayload());
    $("bt-hook-pool").textContent = frozenBasePayload.pool_address;
    $("bt-hook-mint").textContent = frozenBasePayload.selected_mint;
    $("rwa-hook-pool").textContent = frozenBasePayload.pool_address;
    $("rwa-hook-mint").textContent = frozenBasePayload.selected_mint;

    function makeSamplePayload(qStr) {
      return Object.assign({}, frozenBasePayload, { proposed_usd: String(qStr) });
    }

    try {
      const mainRes = await apiFetchJson("/api/risk/quote", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(frozenBasePayload),
        signal: controller.signal,
      });
      if (reqId !== state.riskSeq) return;
      renderRiskResult(mainRes);

      const samples = [];
      if (mainRes.proposed_impact_bps !== null && mainRes.proposed_impact_bps !== undefined) {
        samples.push({
          q: Number(frozenBasePayload.proposed_usd),
          impactBps: Number(mainRes.proposed_impact_bps),
          isRecommended: false,
        });
      }

      const recVal = Number(mainRes.recommended_usd);
      if (Number.isFinite(recVal) && recVal > 0 && mainRes.status === "OK") {
        const recPayload = makeSamplePayload(mainRes.recommended_usd);
        const recRes = await apiFetchJson("/api/risk/quote", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(recPayload),
          signal: controller.signal,
        });
        if (reqId !== state.riskSeq) return;
        if (recRes.proposed_impact_bps !== null && recRes.proposed_impact_bps !== undefined) {
          samples.push({
            q: recVal,
            impactBps: Number(recRes.proposed_impact_bps),
            isRecommended: true,
          });
        }
      }

      if (mainRes.depth_proxy_usd !== null && mainRes.status === "OK") {
        const extraSizes = buildImpactSampleSizes(
          frozenBasePayload.capital_usd,
          frozenBasePayload.proposed_usd,
          mainRes.depth_proxy_usd
        );
        for (let i = 0; i < extraSizes.length; i += 1) {
          const qStr = extraSizes[i];
          const qNum = Number(qStr);
          if (
            !Number.isFinite(qNum) ||
            qNum <= 0 ||
            qNum > Number(frozenBasePayload.capital_usd) ||
            Math.abs(qNum - Number(frozenBasePayload.proposed_usd)) < 1e-9 ||
            (Number.isFinite(recVal) && Math.abs(qNum - recVal) < 1e-9)
          ) {
            continue;
          }
          const ptRes = await apiFetchJson("/api/risk/quote", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(makeSamplePayload(qStr)),
            signal: controller.signal,
          });
          if (reqId !== state.riskSeq) return;
          if (ptRes.proposed_impact_bps !== null && ptRes.proposed_impact_bps !== undefined) {
            samples.push({
              q: Number(qStr),
              impactBps: Number(ptRes.proposed_impact_bps),
              isRecommended: false,
            });
          }
        }
      }

      if (reqId !== state.riskSeq) return;
      samples.sort(function (a, b) { return a.q - b.q; });
      renderImpactSvg(samples, mainRes);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (reqId !== state.riskSeq) return;
      clearRiskOutput();
      showError("risk", err.status || 500, err.body);
    }
  }

  const WALK_PATH = "/api/backtests/walk-forward";
  const QUOTE_PATH = "/api/risk/quote";
  const DAY_MS = 86400000;
  const POOL_ID = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
  const WALK_ERRORS = Object.freeze({
    VALIDATION_ERROR: "请检查标的、金额、费率和 UTC 日期范围。",
    POOL_NOT_FOUND: "找不到该池，或其历史暂不可用。",
    MINT_MISMATCH: "所选 mint 不属于该池。",
    INSUFFICIENT_HISTORY: "可用历史不足，请调整 UTC 区间或训练 K 数后重试。",
    UPSTREAM_NOT_CONFIGURED: "实时数据服务未配置。",
    UPSTREAM_AUTH: "实时数据鉴权失败。",
    UPSTREAM_PLAN: "当前数据计划不支持此请求。",
    UPSTREAM_RATE_LIMIT: "数据服务请求过多。",
    UPSTREAM_UNAVAILABLE: "暂时无法连接数据服务。",
    UPSTREAM_BAD_DATA: "数据服务返回的结果不完整或无法解析。",
    INTERNAL_ERROR: "后台未能完成请求，请稍后重试。",
  });
  const HWM_STATUS = Object.freeze({
    ACTIVE: "ACTIVE 运行",
    COOLDOWN: "COOLDOWN 冷却",
    BANKRUPT: "BANKRUPT 破产",
  });

  function runError(code, status) {
    return { status: status, body: { error: { code: code } } };
  }

  function showRunError(channel, err) {
    const remote = err && err.body && err.body.error || {};
    const code = typeof remote.code === "string" && Object.hasOwn(WALK_ERRORS, remote.code)
      ? remote.code : "UPSTREAM_UNAVAILABLE";
    const status = err && Number.isInteger(err.status) && err.status >= 400 && err.status <= 599
      ? err.status : 503;
    showError(channel, status, {
      error: { code: code, message: WALK_ERRORS[code], retry_after_s: remote.retry_after_s },
    });
  }

  function postMarketData(path, payload, signal) {
    return apiFetchJson(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: signal,
    });
  }

  function moneyInput(id, lower, upper, allowZero) {
    const raw = $(id).value.trim();
    const value = Number(raw);
    if (!/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(raw) || !Number.isFinite(value) ||
        value < lower || value > upper || (!allowZero && value <= 0)) {
      throw runError("VALIDATION_ERROR", 422);
    }
    return raw;
  }

  function countInput(id, minimum, maximum) {
    const raw = $(id).value;
    const value = Number(raw);
    if (!/^\d+$/.test(raw) || !Number.isInteger(value) || value < minimum || value > maximum) {
      throw runError("VALIDATION_ERROR", 422);
    }
    return value;
  }

  function setRunDates(prefix, force) {
    const startInput = $(prefix + "-start");
    const endInput = $(prefix + "-end");
    // Late health detection may change presets only while the date pair is
    // untouched. Preserve parameters already submitted or adopted by this panel.
    if (!force && (
      state.datesCommitted[prefix] || startInput.value !== startInput.defaultValue ||
      endInput.value !== endInput.defaultValue
    )) return;
    const today = new Date().toISOString().slice(0, 10);
    const fixtureEnd = today < "2026-12-02" ? today : "2026-12-02";
    const end = state.mode === "fixture" ? fixtureEnd : today;
    const start = state.mode === "fixture" && end > "2026-08-21"
      ? "2026-08-01" : new Date(Date.parse(end) - 20 * DAY_MS).toISOString().slice(0, 10);
    startInput.defaultValue = start;
    endInput.defaultValue = end;
    startInput.value = start;
    endInput.value = end;
  }

  function readWalkParams(prefix) {
    const start = $(prefix + "-start").value;
    const end = $(prefix + "-end").value;
    const days = (Date.parse(end) - Date.parse(start)) / DAY_MS;
    const testBars = countInput(prefix + "-test", 5, 60);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(start) || !/^\d{4}-\d{2}-\d{2}$/.test(end) ||
        !Number.isFinite(days) || days < testBars || days > 730 || end > new Date().toISOString().slice(0, 10)) {
      throw runError("VALIDATION_ERROR", 422);
    }
    return {
      start_date: start,
      end_date: end,
      initial_capital_usd: moneyInput(prefix + "-capital", 0, 1e9, false),
      train_bars: countInput(prefix + "-train", 30, 180),
      test_bars: testBars,
      fee_bps: moneyInput(prefix + "-fee", 0, 1000, true),
      spread_bps: moneyInput(prefix + "-spread", 0, 1000, true),
    };
  }

  function readTarget(pool, mint) {
    if (typeof pool !== "string" || typeof mint !== "string" || !POOL_ID.test(pool) || !POOL_ID.test(mint)) {
      throw runError("VALIDATION_ERROR", 422);
    }
    return { pool_address: pool, selected_mint: mint };
  }

  function percent(value) {
    const scaled = Number(value) * 100;
    return value !== null && value !== undefined && Number.isFinite(scaled) ? scaled.toFixed(3) + "%" : "—";
  }

  function numberForChart(value) {
    const scalar = fmtScalar(value);
    const number = Number(scalar);
    return Number.isFinite(number) && number >= 0 ? number : null;
  }

  function appendText(parent, tag, text, className) {
    const child = document.createElement(tag);
    if (className) child.className = className;
    child.textContent = text;
    parent.appendChild(child);
    return child;
  }

  function appendValues(parent, rows) {
    rows.forEach(function (row) {
      appendText(parent, "dt", row[0]);
      appendText(parent, "dd", row[1], "tg-mono tg-break");
    });
  }

  function sourceText(source) {
    if (!source) return "—";
    const mode = source.mode === "fixture" ? "模拟数据 · FIXTURE" : source.mode === "live" ? "LIVE" : "—";
    return mode + " · " + (source.stale ? "STALE" : "FRESH") + " · " + fmtScalar(source.fetched_at_utc);
  }

  function depthValue(depth) {
    return depth && typeof depth.threshold_met === "boolean" ? (depth.threshold_met ? "是" : "否") : "—";
  }

  function backtestResultReady(result) {
    if (!result || !Array.isArray(result.points) || result.points.length === 0 || !Array.isArray(result.folds) ||
        !result.metrics || !result.metrics.baseline || !result.metrics.guard ||
        !result.counts || !result.assumptions || !result.baseline_depth_check || !result.source) {
      throw runError("UPSTREAM_BAD_DATA", 503);
    }
    return result;
  }

  function setWalkBusy(busy) {
    $("bt-submit").disabled = busy;
    $("bt-cancel").disabled = !busy;
    $("bt-form").setAttribute("aria-busy", String(busy));
  }

  function clearWalkResult() {
    $("bt-results").classList.add("hidden");
    $("bt-source").textContent = "";
    $("bt-source").classList.remove("tg-source-stale");
    $("bt-point-detail").textContent = "—";
    state.chartKeyboard = null;
    ["bt-equity-svg", "bt-metrics-body", "bt-execution-summary", "bt-warnings", "bt-folds-body"].forEach(function (id) {
      clearNode($(id));
    });
  }

  function invalidateBacktest(message) {
    if (state.backtestController) {
      state.backtestController.abort();
      state.backtestController = null;
    }
    setWalkBusy(false);
    hideError("bt");
    clearWalkResult();
    $("bt-state-message").textContent = typeof message === "string" ? message : "参数已更新，可以运行回测。";
  }

  function inheritScanTarget() {
    if (!state.selectedPool) {
      invalidateBacktest("请先在扫描页打开池子详情，或手动填写 Pool 和 Mint。");
      return;
    }
    syncSelectedTargets(state.selectedPool.pool_address, state.selectedPool.selected_mint);
  }

  function resetWalk() {
    invalidateBacktest("已重置回测参数。");
    state.datesCommitted.bt = false;
    $("bt-form").reset();
    setRunDates("bt", true);
    if (state.selectedPool) inheritScanTarget();
  }

  async function runBacktest() {
    if (state.backtestController) return;
    invalidateBacktest("正在运行回测…");
    let input;
    try {
      input = Object.freeze(Object.assign(
        readTarget($("bt-hook-pool").value.trim(), $("bt-hook-mint").value.trim()), readWalkParams("bt")
      ));
    } catch (err) {
      $("bt-state-message").textContent = "等待有效参数。";
      showRunError("bt", err);
      return;
    }
    const controller = new AbortController();
    state.backtestController = controller;
    state.datesCommitted.bt = true;
    setWalkBusy(true);
    try {
      const result = await postMarketData(WALK_PATH, input, controller.signal);
      if (state.backtestController !== controller) return;
      renderWalkResult(backtestResultReady(result));
    } catch (err) {
      if (state.backtestController !== controller || err && err.name === "AbortError") return;
      clearWalkResult();
      $("bt-state-message").textContent = "回测失败，可调整设置后重试。";
      showRunError("bt", err);
    } finally {
      if (state.backtestController === controller) {
        state.backtestController = null;
        setWalkBusy(false);
      }
    }
  }

  function svgLabel(svg, x, y, text, attrs) {
    const label = createSvgEl("text", Object.assign({ x: x, y: y, class: "tg-graph-label" }, attrs));
    label.textContent = text;
    svg.appendChild(label);
  }

  function renderWalkChart(points) {
    const svg = $("bt-equity-svg");
    const values = points.map(function (point) {
      return [numberForChart(point.baseline_equity_usd), numberForChart(point.guard_equity_usd)];
    });
    const peak = Math.max(1, ...values.flat().filter(function (value) { return value !== null; }));
    const left = 108;
    const right = 821;
    const top = 18;
    const bottom = 228;
    const slot = (right - left) / points.length;
    const x = function (index) { return left + (index + 0.5) * slot; };
    const y = function (value) { return bottom - value / peak * (bottom - top); };

    for (let tick = 0; tick <= 4; tick += 1) {
      const amount = peak * (tick / 4);
      const tickY = y(amount);
      svg.appendChild(createSvgEl("line", { x1: left, y1: tickY, x2: right, y2: tickY, class: "tg-graph-grid" }));
      svgLabel(svg, left - 9, tickY + 4, fmtUsd(amount), { "text-anchor": "end" });
    }
    svgLabel(svg, left, 287, fmtScalar(points[0].day_utc) + " UTC");
    svgLabel(svg, right, 287, fmtScalar(points[points.length - 1].day_utc) + " UTC", { "text-anchor": "end" });

    points.forEach(function (point, index) {
      const stateName = Object.hasOwn(HWM_STATUS, point.guard_state) ? point.guard_state.toLowerCase() : "unknown";
      svg.appendChild(createSvgEl("rect", {
        x: left + index * slot, y: 246, width: slot, height: 15, class: "tg-band-" + stateName,
      }));
      if (point.skip_reason === "NO_CANDLE" || point.skip_reason === "INVALID_CANDLE") {
        svg.appendChild(createSvgEl("line", {
          x1: x(index), x2: x(index), y1: 230, y2: 241, class: "tg-gap-tick",
        }));
      }
    });
    ["base", "guard"].forEach(function (label, seriesIndex) {
      let started = false;
      const commands = values.map(function (pair, index) {
        const value = pair[seriesIndex];
        if (value === null) { started = false; return ""; }
        const command = (started ? "L" : "M") + x(index) + " " + y(value);
        started = true;
        return command;
      });
      svg.appendChild(createSvgEl("path", {
        d: commands.join(" "), class: "tg-equity-" + label, "vector-effect": "non-scaling-stroke",
      }));
    });

    const cursor = createSvgEl("line", { x1: x(0), x2: x(0), y1: top, y2: 262, class: "tg-chart-cursor" });
    svg.appendChild(cursor);
    let active = 0;
    function selectPoint(index) {
      active = Math.max(0, Math.min(points.length - 1, index));
      const point = points[active];
      cursor.setAttribute("x1", String(x(active)));
      cursor.setAttribute("x2", String(x(active)));
      const items = [
        fmtScalar(point.day_utc) + " UTC",
        "基准净值 " + fmtScalar(point.baseline_equity_usd) + " USD",
        "TailGuard 净值 " + fmtScalar(point.guard_equity_usd) + " USD",
        "基准计划仓位 " + fmtScalar(point.baseline_planned_position_usd) + " USD",
        "TailGuard 计划仓位 " + fmtScalar(point.guard_planned_position_usd) + " USD",
        "累计超额 " + percent(point.excess_total_return),
        "HWM " + (Object.hasOwn(HWM_STATUS, point.guard_state) ? HWM_STATUS[point.guard_state] : "—"),
      ];
      if (point.skip_reason) items.push("跳过原因 " + fmtScalar(point.skip_reason));
      $("bt-point-detail").textContent = items.join(" · ");
    }
    points.forEach(function (_point, index) {
      const hit = createSvgEl("rect", {
        x: left + index * slot, y: top, width: slot, height: 243, class: "tg-chart-hit", "aria-hidden": "true",
      });
      hit.addEventListener("pointerenter", function () { selectPoint(index); });
      hit.addEventListener("click", function () { selectPoint(index); });
      svg.appendChild(hit);
    });
    state.chartKeyboard = function (event) {
      let index;
      if (event.key === "ArrowRight") index = active + 1;
      else if (event.key === "ArrowLeft") index = active - 1;
      else if (event.key === "Home") index = 0;
      else if (event.key === "End") index = points.length - 1;
      else return;
      event.preventDefault();
      selectPoint(index);
    };
    selectPoint(0);
  }

  function sharpeText(value) {
    return value === null ? "不可定义" : fmtScalar(value);
  }

  function renderWalkResult(result) {
    const metrics = result.metrics;
    const counts = result.counts;
    const rows = [
      ["期末净值", fmtUsd(metrics.baseline.final_equity_usd), fmtUsd(metrics.guard.final_equity_usd)],
      ["总收益率", percent(metrics.baseline.total_return), percent(metrics.guard.total_return)],
      ["Sharpe", sharpeText(metrics.baseline.sharpe), sharpeText(metrics.guard.sharpe)],
      ["全期最大回撤", percent(metrics.baseline.max_drawdown), percent(metrics.guard.max_drawdown)],
    ];
    rows.forEach(function (cells) {
      const row = document.createElement("tr");
      appendText(row, "th", cells[0]).setAttribute("scope", "row");
      appendText(row, "td", cells[1], "tg-mono");
      appendText(row, "td", cells[2], "tg-mono");
      $("bt-metrics-body").appendChild(row);
    });
    const depth = result.baseline_depth_check;
    appendValues($("bt-execution-summary"), [
      ["超额收益率（TailGuard − 基准）", percent(metrics.excess_return)],
      ["成交日 · 基准 / TailGuard", fmtScalar(counts.baseline_executed) + " / " + fmtScalar(counts.guard_executed)],
      ["冷却日", fmtScalar(counts.cooldown_days)],
      ["缺 K / 零量日", fmtScalar(counts.no_candle_days) + " / " + fmtScalar(counts.zero_volume_days)],
      ["基准外推日（逐日严格 >20%）", fmtScalar(counts.baseline_extrapolated)],
      ["基准成交金额 / 可用深度", fmtUsd(depth.executed_notional_usd) + " / " + fmtUsd(depth.available_depth_usd)],
      ["基准聚合深度阈值（≥20%）", depthValue(depth)],
      ["历史单边费率 / 来源", fmtBps(result.assumptions.fee_bps) + " / " + fmtScalar(result.assumptions.fee_source)],
      ["往返点差 / 来源", fmtBps(result.assumptions.spread_bps) + " / " + fmtScalar(result.assumptions.spread_source)],
    ]);
    $("bt-hwm-note").textContent = "HWM 风险水位阈值 " + percent(result.assumptions.hwm_trigger) +
      " · 冷却 " + fmtScalar(result.assumptions.cooldown_days) + " 个 UTC 日；日内开盘建仓、收盘结算，不含隔夜持仓风险。";
    (Array.isArray(result.warnings) ? result.warnings : []).forEach(function (warning) {
      appendText($("bt-warnings"), "li", fmtScalar(warning));
    });
    result.folds.forEach(function (fold) {
      const check = fold.baseline_depth_check || {};
      const row = document.createElement("tr");
      [
        fmtScalar(fold.fold_id), fmtScalar(fold.train_start), fmtScalar(fold.train_end), fmtScalar(fold.test_start),
        fmtScalar(fold.test_end), fmtScalar(fold.n_test_days), fmtUsd(fold.baseline_close_equity_usd),
        fmtUsd(fold.guard_close_equity_usd), percent(fold.baseline_return), percent(fold.guard_return),
        percent(fold.excess_return), fmtUsd(check.executed_notional_usd), fmtUsd(check.available_depth_usd), depthValue(check),
      ].forEach(function (value) { appendText(row, "td", value, "tg-mono"); });
      $("bt-folds-body").appendChild(row);
    });
    renderWalkChart(result.points);
    $("bt-source").textContent = sourceText(result.source);
    $("bt-source").classList.toggle("tg-source-stale", result.source.stale === true);
    $("bt-state-message").textContent = "回测完成 · " + result.points.length + " 个样本外 UTC 日。";
    $("bt-results").classList.remove("hidden");
    state.stale = Boolean(result.source.stale);
    updateFooterDataState();
  }

  function makeComparisonSides() {
    const mount = $("rwa-sides");
    clearNode(mount);
    state.comparisonSides = ["RWA 样例", "长尾样例"].map(function (label, index) {
      const card = $("rwa-side-template").content.firstElementChild.cloneNode(true);
      const part = function (name) { return card.querySelector('[data-side="' + name + '"]'); };
      const side = { label: label, index: index, part: part, errors: {}, candidate: null, result: null };
      ["search", "risk", "backtest"].forEach(function (channel) {
        const prefix = "rwa-side-" + index + "-" + channel;
        const alert = $("rwa-side-error-template").content.firstElementChild.cloneNode(true);
        alert.id = prefix + "-error";
        ["code", "msg", "retry"].forEach(function (kind) {
          alert.querySelector('[data-error="' + kind + '"]').id = prefix + "-error-" + kind;
        });
        part("errors").appendChild(alert);
        side.errors[channel] = prefix;
      });
      part("title").textContent = label;
      part("status").textContent = "等待运行。";
      part("scanner").addEventListener("click", function () { adoptComparison(side, "scanner-risk"); });
      part("walk").addEventListener("click", function () { adoptComparison(side, "backtest"); });
      mount.appendChild(card);
      return side;
    });
  }

  function setComparisonBusy(busy) {
    $("rwa-submit").disabled = busy;
    $("rwa-cancel").disabled = !busy;
    $("rwa-form").setAttribute("aria-busy", String(busy));
  }

  function invalidateComparison(message) {
    if (state.comparisonController) {
      state.comparisonController.abort();
      state.comparisonController = null;
    }
    state.comparisonSides.forEach(function (side) {
      Object.values(side.errors).forEach(stopRetryCountdown);
    });
    setComparisonBusy(false);
    hideError("rwa");
    makeComparisonSides();
    clearNode($("rwa-bars-svg"));
    $("rwa-chart-state").textContent = "运行对照后显示各策略的后端最大回撤。";
    $("rwa-state-message").textContent = typeof message === "string" ? message : "参数已更新，可以重新运行对照。";
  }

  function validCandidate(pool, token) {
    return pool && token && typeof pool.pool_address === "string" && typeof token.mint === "string" &&
      POOL_ID.test(pool.pool_address) && POOL_ID.test(token.mint);
  }

  function selectToken(pool, symbol) {
    const sides = [pool.base, pool.quote];
    return symbol
      ? sides.find(function (token) { return token && typeof token.symbol === "string" && token.symbol.toUpperCase() === symbol.toUpperCase(); })
      : sides.find(function (token) { return token && token.mint === pool.selected_mint; });
  }

  function listCandidates(data, symbol) {
    if (!data || !Array.isArray(data.items) || !data.source) throw runError("UPSTREAM_BAD_DATA", 503);
    return data.items.flatMap(function (pool) {
      if (!pool) return [];
      const token = selectToken(pool, symbol);
      return validCandidate(pool, token) ? [{ pool: pool, token: token }] : [];
    });
  }

  function reserveOrder(a, b) {
    const reserve = function (entry) {
      const value = numberForChart(entry.pool.reserve_usd);
      return value === null ? -1 : value;
    };
    return reserve(b) - reserve(a);
  }

  function poolsForComparison(view, query, signal) {
    const params = new URLSearchParams({ view: view, page: "1" });
    if (query) params.set("query", query);
    return apiFetchJson("/api/pools?" + params.toString(), { signal: signal });
  }

  function distinctCandidate(a, b) {
    return a.pool.pool_address !== b.pool.pool_address && a.token.mint !== b.token.mint;
  }

  async function discoverComparison(symbols, signal) {
    const found = await Promise.allSettled(symbols.map(async function (symbol) {
      const data = await poolsForComparison("search", symbol, signal);
      return {
        candidates: listCandidates(data, symbol).sort(reserveOrder),
        mode: data.source.mode,
      };
    }));
    const good = found.map(function (entry) { return entry.status === "fulfilled"; });
    let first = good[0] ? found[0].value.candidates[0] : null;
    let second = good[1] ? found[1].value.candidates.find(function (item) {
      return !first || distinctCandidate(first, item);
    }) : null;
    const live = found.some(function (entry) { return entry.status === "fulfilled" && entry.value.mode === "live"; });
    if (good[0] && good[1] && live && (!first || !second)) {
      const data = await poolsForComparison("top", null, signal);
      const ordered = listCandidates(data).filter(function (item) {
        const reserve = numberForChart(item.pool.reserve_usd);
        return reserve !== null && reserve > 0;
      }).sort(reserveOrder);
      first = ordered[0];
      second = first && ordered.slice().reverse().find(function (item) { return distinctCandidate(first, item); });
      if (!second) return { kind: "empty", entries: [null, null] };
      return { kind: "liquidity", entries: [first, second] };
    }
    return {
      kind: "symbols",
      entries: [first, second],
      errors: found.map(function (entry) { return entry.status === "rejected" ? entry.reason : null; }),
    };
  }

  function renderComparisonRisk(side, result) {
    if (!result || !result.status || !result.hard_limits_usd || !result.source) throw runError("UPSTREAM_BAD_DATA", 503);
    const caps = result.hard_limits_usd;
    const binding = Array.isArray(result.binding_limits) && result.binding_limits.length
      ? result.binding_limits.map(fmtScalar).join(" / ") : "—";
    appendValues(side.part("risk"), [
      ["风险状态", fmtScalar(result.status)],
      ["风控深度代理", fmtUsd(result.depth_proxy_usd)],
      ["建议仓位 / 安全上限", fmtUsd(result.recommended_usd) + " / " + fmtUsd(result.safe_max_usd)],
      ["绑定上限", binding],
      ["本金 / 组合 / 深度 / 成交量 / Kelly 硬帽", [caps.equity, caps.portfolio, caps.depth, caps.volume, caps.kelly].map(fmtUsd).join(" / ")],
      ["风控来源", sourceText(result.source)],
    ]);
    if (result.status === "STALE_DATA" || result.source.stale) {
      side.stale = true;
      side.part("risk").classList.add("tg-source-stale");
    }
  }

  function renderComparisonWalk(side, result) {
    backtestResultReady(result);
    const metrics = result.metrics;
    const depth = result.baseline_depth_check;
    side.result = result;
    side.stale = Boolean(side.stale || result.source.stale);
    appendValues(side.part("backtest"), [
      ["基准 / TailGuard 期末净值", fmtUsd(metrics.baseline.final_equity_usd) + " / " + fmtUsd(metrics.guard.final_equity_usd)],
      ["基准 / TailGuard 全期最大回撤", percent(metrics.baseline.max_drawdown) + " / " + percent(metrics.guard.max_drawdown)],
      ["超额收益率", percent(metrics.excess_return)],
      ["基准成交额 / 可用深度", fmtUsd(depth.executed_notional_usd) + " / " + fmtUsd(depth.available_depth_usd)],
      ["基准聚合深度阈值（≥20%）", depthValue(depth)],
      ["基准外推日（逐日严格 >20%）", fmtScalar(result.counts.baseline_extrapolated)],
      ["回测来源", sourceText(result.source)],
    ]);
    if (result.source.stale) side.part("backtest").classList.add("tg-source-stale");
  }

  function renderComparisonBars() {
    const svg = $("rwa-bars-svg");
    clearNode(svg);
    const groups = state.comparisonSides.flatMap(function (side) {
      if (!side.result) return [];
      const metrics = side.result.metrics;
      return [[side.label, numberForChart(metrics.baseline.max_drawdown), numberForChart(metrics.guard.max_drawdown)]];
    });
    if (!groups.length) {
      $("rwa-chart-state").textContent = "暂无可绘制回测。";
      return;
    }
    $("rwa-chart-state").textContent = groups.length < 2
      ? "仅显示已完成回测的一组。"
      : "相同百分比刻度，柱值来自后端全期最大回撤。";
    const x = 220;
    const width = 430;
    [0, 0.25, 0.5, 0.75, 1].forEach(function (tick) {
      const tickX = x + tick * width;
      svg.appendChild(createSvgEl("line", { x1: tickX, x2: tickX, y1: 20, y2: 151, class: "tg-graph-grid" }));
      svgLabel(svg, tickX, 170, percent(tick), { "text-anchor": "middle" });
    });
    groups.forEach(function (group, index) {
      const y = 20 + index * 65;
      [[group[1], "基准", "base"], [group[2], "TailGuard", "guard"]].forEach(function (row, offset) {
        if (row[0] === null) return;
        const rowY = y + offset * 26;
        svgLabel(svg, x - 12, rowY + 12, group[0] + " · " + row[1], { "text-anchor": "end" });
        svg.appendChild(createSvgEl("rect", {
          x: x, y: rowY, width: Math.min(row[0], 1) * width, height: 15, class: "tg-bar-" + row[2],
        }));
        svgLabel(svg, x + Math.min(row[0], 1) * width + 8, rowY + 12, percent(row[0]));
      });
    });
  }

  function adoptComparison(side, tab) {
    if (!side.candidate || !side.input || !state.comparisonSides.includes(side)) return;
    const target = readTarget(side.candidate.pool.pool_address, side.candidate.token.mint);
    const input = side.input;
    if (state.detailController) state.detailController.abort();
    state.detailSeq += 1;
    state.selectedPool = null;
    hideError("detail");
    [
      "detail-pool-address", "detail-selected-mint", "detail-pair-mints", "detail-dex", "detail-price",
      "detail-volume", "detail-reserve", "detail-fee", "detail-dispersion", "detail-age", "detail-flags",
    ].forEach(function (id) { $(id).textContent = "—"; });
    $("detail-stale-badge").textContent = "—";
    $("detail-stale-badge").className = "tg-badge tg-badge-neutral";
    ["detail-use-base", "detail-use-quote", "detail-goto-risk"].forEach(function (id) { $(id).disabled = true; });
    renderPoolTable();
    syncSelectedTargets(target.pool_address, target.selected_mint);
    $("risk-capital").value = input.initial_capital_usd;
    $("risk-proposed").value = input.proposed_usd;
    $("risk-spread").value = input.spread_bps;
    $("risk-fee-override").value = input.fee_bps;
    $("bt-capital").value = input.initial_capital_usd;
    state.datesCommitted.bt = true;
    $("bt-start").value = input.start_date;
    $("bt-end").value = input.end_date;
    $("bt-train").value = String(input.train_bars);
    $("bt-test").value = String(input.test_bars);
    $("bt-spread").value = input.spread_bps;
    $("bt-fee").value = input.fee_bps;
    invalidateRiskState();
    invalidateBacktest("已载入对照标的和参数。");
    activateTab(tab);
    $(tab === "backtest" ? "bt-submit" : "risk-proposed").focus();
    loadPoolDetail(target.pool_address, target.selected_mint, false);
  }

  async function runComparisonSide(side, item, input, controller) {
    const pool = item.pool;
    const target = readTarget(pool.pool_address, item.token.mint);
    side.candidate = item;
    side.input = input;
    side.stale = Boolean(pool.source && pool.source.stale);
    side.part("status").textContent = "正在计算风控和回测…";
    appendValues(side.part("identity"), [
      ["所选符号", fmtScalar(item.token.symbol)],
      ["Pool Address", target.pool_address],
      ["Selected Mint", target.selected_mint],
      ["Base / Quote Mint", fmtScalar(pool.base && pool.base.mint) + " / " + fmtScalar(pool.quote && pool.quote.mint)],
      ["24h 成交量", fmtUsd(pool.volume_24h_usd)],
      ["池子总储备", fmtUsd(pool.reserve_usd)],
      ["扫描来源", sourceText(pool.source)],
    ]);
    side.part("actions").classList.remove("hidden");
    const quotePayload = Object.assign({}, target, {
      capital_usd: input.initial_capital_usd, proposed_usd: input.proposed_usd,
      spread_bps: input.spread_bps, fee_bps_override: input.fee_bps,
    });
    const { proposed_usd: _proposed, ...walkParams } = input;
    const checks = [
      ["risk", QUOTE_PATH, quotePayload, renderComparisonRisk],
      ["backtest", WALK_PATH, Object.assign({}, target, walkParams), renderComparisonWalk],
    ];
    const completed = await Promise.all(checks.map(async function (check) {
      try {
        const result = await postMarketData(check[1], check[2], controller.signal);
        if (state.comparisonController !== controller) return false;
        check[3](side, result);
        renderComparisonBars();
        return true;
      } catch (err) {
        if (state.comparisonController === controller && (!err || err.name !== "AbortError")) {
          showRunError(side.errors[check[0]], err);
        }
        return false;
      }
    }));
    if (state.comparisonController === controller) {
      const finished = completed.filter(Boolean).length;
      side.part("status").textContent = (side.stale ? "STALE · " : "") +
        (finished === 2 ? "风控与回测已完成。" : finished === 1 ? "部分结果可用。" : "本组未取得可用结果，可重新运行。");
      side.part("status").classList.toggle("tg-source-stale", side.stale);
    }
  }

  async function runComparison() {
    if (state.comparisonController) return;
    invalidateComparison("正在查找对照池…");
    let input;
    try {
      const proposed = moneyInput("rwa-proposed", 0, 1e9, false);
      const params = readWalkParams("rwa");
      if (Number(proposed) > Number(params.initial_capital_usd)) throw runError("VALIDATION_ERROR", 422);
      input = Object.freeze(Object.assign(params, { proposed_usd: proposed }));
    } catch (err) {
      $("rwa-state-message").textContent = "等待有效参数。";
      showRunError("rwa", err);
      return;
    }
    const symbols = [$("rwa-asset").value, $("rwa-tail").value];
    const controller = new AbortController();
    state.comparisonController = controller;
    state.datesCommitted.rwa = true;
    setComparisonBusy(true);
    try {
      const result = await discoverComparison(symbols, controller.signal);
      if (state.comparisonController !== controller) return;
      const liquidityOnly = result.kind !== "symbols";
      $("rwa-state-message").textContent = result.kind === "empty"
        ? "流动性对照 · 不足两个不同标的，可重试或更换样例。"
        : liquidityOnly
          ? "流动性对照 · 样例未齐，改按池子储备比较。"
          : "符号样例对照 · 两组使用相同本金、拟单、UTC 区间、训练参数与成本。";
      await Promise.all(state.comparisonSides.map(async function (side, index) {
        side.label = liquidityOnly ? (index === 0 ? "较高储备候选" : "较低储备候选") : side.label;
        side.part("title").textContent = side.label;
        const entry = result.entries[index];
        if (!entry) {
          const lookupError = result.errors && result.errors[index];
          side.part("status").textContent = lookupError
            ? "查询失败，可重新运行。" : "未找到可用的独立标的。可更换样例并重试。";
          if (lookupError) showRunError(side.errors.search, lookupError);
          return;
        }
        await runComparisonSide(side, entry, input, controller);
      }));
      if (state.comparisonController === controller) {
        renderComparisonBars();
        state.stale = state.comparisonSides.some(function (side) { return side.stale; });
        updateFooterDataState();
      }
    } catch (err) {
      if (state.comparisonController !== controller || err && err.name === "AbortError") return;
      $("rwa-state-message").textContent = "当前无法取得流动性对照候选，可手动重试。";
      showRunError("rwa", err);
      state.comparisonSides.forEach(function (side) { side.part("status").textContent = "暂无可用候选。"; });
      renderComparisonBars();
    } finally {
      if (state.comparisonController === controller) {
        state.comparisonController = null;
        setComparisonBusy(false);
      }
    }
  }

  // ---------------- Wire Events ----------------
  function init() {
    setupTabs();
    setRunDates("bt");
    setRunDates("rwa");
    makeComparisonSides();
    $("bt-form").addEventListener("submit", function (ev) { ev.preventDefault(); runBacktest(); });
    $("bt-form").addEventListener("input", function () { invalidateBacktest(); });
    $("bt-cancel").addEventListener("click", function () { invalidateBacktest("已取消回测。"); });
    $("bt-reset").addEventListener("click", resetWalk);
    $("bt-inherit").addEventListener("click", inheritScanTarget);
    $("bt-equity-svg").addEventListener("keydown", function (ev) {
      if (state.chartKeyboard) state.chartKeyboard(ev);
    });
    $("rwa-form").addEventListener("submit", function (ev) { ev.preventDefault(); runComparison(); });
    $("rwa-form").addEventListener("input", function () { invalidateComparison(); });
    $("rwa-cancel").addEventListener("click", function () { invalidateComparison("已取消对照。"); });

    $("scan-form").addEventListener("submit", function (ev) {
      ev.preventDefault();
      loadPools();
    });
    $("scan-prev-page").addEventListener("click", function () {
      const p = Math.max(1, (parseInt($("scan-page").value || "1", 10) || 1) - 1);
      $("scan-page").value = String(p);
      loadPools();
    });
    $("scan-next-page").addEventListener("click", function () {
      const p = Math.min(10, (parseInt($("scan-page").value || "1", 10) || 1) + 1);
      $("scan-page").value = String(p);
      loadPools();
    });
    ["filter-longtail-enabled", "filter-min-reserve", "filter-max-reserve", "filter-min-volume"].forEach(function (id) {
      $(id).addEventListener("change", renderPoolTable);
    });

    $("detail-use-base").addEventListener("click", function () {
      if (state.selectedPool) {
        loadPoolDetail(state.selectedPool.pool_address, state.selectedPool.base.mint);
      }
    });
    $("detail-use-quote").addEventListener("click", function () {
      if (state.selectedPool) {
        loadPoolDetail(state.selectedPool.pool_address, state.selectedPool.quote.mint);
      }
    });
    $("detail-goto-risk").addEventListener("click", function () {
      if (state.selectedPool) {
        syncSelectedTargets(state.selectedPool.pool_address, state.selectedPool.selected_mint);
        activateTab("scanner-risk");
        const sec = $("risk-section");
        if (sec && typeof sec.scrollIntoView === "function") {
          sec.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        $("risk-proposed").focus();
      }
    });

    ["risk-pool", "risk-mint", "risk-capital", "risk-proposed", "risk-spread", "risk-fee-override"].forEach(function (id) {
      $(id).addEventListener("input", invalidateRiskState);
    });

    $("risk-form").addEventListener("submit", function (ev) {
      ev.preventDefault();
      submitRiskQuote();
    });

    loadHealth();
    loadPools();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
