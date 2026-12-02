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
    $("bt-hook-pool").textContent = poolAddress;
    $("bt-hook-mint").textContent = selectedMint;
    $("rwa-hook-pool").textContent = poolAddress;
    $("rwa-hook-mint").textContent = selectedMint;
    if (changed) {
      invalidateRiskState();
    }
  }

  function renderPoolDetail(pool) {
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
    syncSelectedTargets(pool.pool_address, pool.selected_mint);
    renderPoolTable();
  }

  async function loadPoolDetail(poolAddress, selectedMint) {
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
      renderPoolDetail(data.pool);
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

  // ---------------- Wire Events ----------------
  function init() {
    setupTabs();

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
