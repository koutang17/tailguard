"""LT-08 Offline Web Dashboard, Attribution, Security, and E2E Flow Tests."""

from __future__ import annotations

from datetime import date
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import PROJECT_ROOT, DataSettings
from tests.conftest import FrozenClock

WEB_DIR: Path = PROJECT_ROOT / "src" / "web"


class _DomInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.links: list[tuple[str, str]] = []
        self.tabs: list[dict[str, str]] = []
        self.panels: set[str] = set()
        self._current_href: str | None = None
        self._current_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if "id" in attr_map and attr_map["id"]:
            self.ids.add(attr_map["id"])
        if tag == "a":
            self._current_href = attr_map.get("href", "")
            self._current_text = []
        if attr_map.get("role") == "tab":
            self.tabs.append(attr_map)
        if attr_map.get("role") == "tabpanel" and "id" in attr_map:
            self.panels.add(attr_map["id"])

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._current_href is not None:
            self.links.append((self._current_href, "".join(self._current_text).strip()))
            self._current_href = None
            self._current_text = []


def test_web_entrypoint_static_assets_and_openapi_unchanged(
    frozen_clock: FrozenClock,
) -> None:
    """GET / and /static/tailguard/* return 200 while OpenAPI keeps exactly the 5 /api/* paths."""
    app = create_app(
        settings=DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    )
    with TestClient(app) as tc:
        r_html = tc.get("/")
        assert r_html.status_code == 200
        assert "text/html" in r_html.headers["content-type"]
        assert "/static/tailguard/styles.css" in r_html.text
        assert "/static/tailguard/app.js" in r_html.text

        r_css = tc.get("/static/tailguard/styles.css")
        assert r_css.status_code == 200
        assert "text/css" in r_css.headers["content-type"]

        r_js = tc.get("/static/tailguard/app.js")
        assert r_js.status_code == 200
        assert "javascript" in r_js.headers["content-type"]

        r_openapi = tc.get("/openapi.json")
        assert r_openapi.status_code == 200
        spec = json.loads(r_openapi.text)
        assert set(spec["paths"].keys()) == {
            "/api/health",
            "/api/pools",
            "/api/pools/{pool_address}",
            "/api/risk/quote",
            "/api/backtests/walk-forward",
        }


def test_web_attribution_dom_wiring_xss_safety_and_no_external_deps() -> None:
    """Verify §1 attribution, ARIA tab wiring, DOM ID consistency, zero innerHTML, and zero CDNs."""
    html_text = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css_text = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
    js_text = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    inspector = _DomInspector()
    inspector.feed(html_text)

    # 1. Exact attribution links in header, all 3 tabs, charts, error boxes, and footer
    cg_links = [text for href, text in inspector.links if href == "https://www.coingecko.com/en/api"]
    gt_links = [text for href, text in inspector.links if href == "https://www.geckoterminal.com"]
    assert len(cg_links) >= 11
    assert all(text == "Data by Coingecko API" for text in cg_links)
    assert len(gt_links) >= 8
    assert all(text == "On-chain data powered by GeckoTerminal" for text in gt_links)
    assert "模拟数据" in html_text
    assert "lt09-backtest-mount" in inspector.ids
    assert "lt09-rwa-mount" in inspector.ids

    # 2. All 3 ARIA tabs map cleanly to existing tabpanels:
    #    Tab1 = Scanner + Kelly + Impact SVG; Tab2 = Walk-Forward & HWM; Tab3 = Solana RWA comparison
    assert len(inspector.tabs) == 3
    assert [t.get("aria-controls") for t in inspector.tabs] == [
        "panel-scanner-risk",
        "panel-backtest",
        "panel-rwa",
    ]
    for tab in inspector.tabs:
        assert tab.get("aria-controls") in inspector.panels

    tab1_start = html_text.index('id="panel-scanner-risk"')
    tab2_start = html_text.index('id="panel-backtest"')
    tab3_start = html_text.index('id="panel-rwa"')
    tab1_html = html_text[tab1_start:tab2_start]
    tab2_html = html_text[tab2_start:tab3_start]
    tab3_html = html_text[tab3_start:]

    assert 'id="scan-form"' in tab1_html
    assert 'id="risk-form"' in tab1_html
    assert 'id="impact-svg"' in tab1_html
    assert 'id="lt09-backtest-mount"' in tab2_html
    assert 'id="lt09-rwa-mount"' in tab3_html
    for section_html in (tab1_html, tab2_html, tab3_html):
        assert "Data by Coingecko API" in section_html
        assert "On-chain data powered by GeckoTerminal" in section_html

    # 3. Every $("...") ID referenced in app.js exists in index.html
    referenced_ids = set(re.findall(r'\$\("([a-zA-Z0-9_-]+)"\)', js_text))
    missing_ids = referenced_ids - inspector.ids
    assert not missing_ids, f"app.js references missing HTML IDs: {missing_ids}"

    # 4. Bounded bps formatting & 640px responsive overflow guards
    assert "function fmtBps(" in js_text
    assert "toFixed(4)" in js_text
    assert "scrollIntoView" in js_text
    assert "overflow-x: clip" in css_text
    assert "min-width: 0" in css_text
    assert "@media (max-width: 680px)" in css_text

    # 4. Strict XSS & zero-external-dependency checks
    combined = html_text + "\n" + css_text + "\n" + js_text
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
        "pro-api.coingecko.com",
        "api.coingecko.com",
        "unpkg.com",
        "jsdelivr.net",
        "cdnjs.cloudflare.com",
        "fonts.googleapis.com",
    ):
        assert forbidden not in combined, f"Forbidden pattern {forbidden!r} found in web assets"

    # 5. Verify JS risk payload builder omits empty fee_bps_override, freezes curve base payload,
    #    and invalidates/clears stale curve on target change, form edit, or error
    assert 'if (feeOverride !== "")' in js_text
    assert "AbortController" in js_text
    assert 'data.provider_reachable === null' in js_text
    assert "const frozenBasePayload = Object.freeze(buildRiskPayload());" in js_text
    assert "Object.assign({}, frozenBasePayload, { proposed_usd: String(qStr) })" in js_text
    assert "function invalidateRiskState()" in js_text
    assert "clearRiskOutput();" in js_text
    assert 'addEventListener("input", invalidateRiskState)' in js_text
    # Ensure sampling loop never re-reads mutable DOM via buildRiskPayload(q)
    submit_body = js_text[js_text.index("async function submitRiskQuote()") :]
    assert submit_body.count("buildRiskPayload(") == 1
    # Ensure sub-cent downward quantization never rounds up past capital_usd
    assert "Math.floor(v * 100)" in js_text
    assert "cap < 0.01" in js_text
    assert "if (floored > cap) return;" in js_text


def test_web_lt09_forms_charts_status_attribution_and_api_surface() -> None:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    start = html.index('id="panel-backtest"')
    end = html.index("</main>", start)
    panels = html[start:end]
    inspector = _DomInspector()
    inspector.feed(panels)

    assert "LT-09 占位" not in panels
    assert {
        "bt-form", "bt-inherit", "bt-submit", "bt-cancel", "bt-reset", "bt-state", "bt-error",
        "bt-equity-svg", "bt-point-detail", "bt-metrics-body", "bt-execution-summary", "bt-folds-body",
        "rwa-form", "rwa-asset", "rwa-tail", "rwa-submit", "rwa-cancel", "rwa-error",
        "rwa-sides", "rwa-side-template", "rwa-side-error-template", "rwa-bars-svg",
    } <= inspector.ids
    assert 'id="bt-equity-svg" viewBox="0 0 840 310" tabindex="0"' in panels
    assert "全期最大回撤" in panels
    assert "COOLDOWN 冷却" in panels and "BANKRUPT 破产" in panels
    assert "测试末日（含）" in panels and "结束日 UTC（不含）" in panels
    bt_form = panels[panels.index('id="bt-form"') : panels.index("</form>")]
    assert set(re.findall(r'\bname="([^"]+)"', bt_form)) == {
        "pool_address", "selected_mint", "start_date", "end_date", "initial_capital_usd",
        "train_bars", "test_bars", "spread_bps", "fee_bps",
    }
    assert {
        "https://www.coingecko.com/en/api", "https://www.geckoterminal.com"
    } == {href for href, _text in inspector.links}
    for attr_text in ("Data by Coingecko API", "On-chain data powered by GeckoTerminal"):
        assert sum(text == attr_text for _href, text in inspector.links) >= 10
        for region in (
            "bt-state", "bt-error", "bt-equity-svg", "bt-metrics-body", "bt-folds-body",
            "rwa-error", "rwa-bars-svg", "rwa-side-template", "rwa-side-error-template",
        ):
            marker = panels.index(f'id="{region}"')
            last = panels.rfind(">", 0, marker) + 1
            assert attr_text in panels[max(0, last - 1200) : marker + 1700], region

    assert set(re.findall(r'"(/api/[a-zA-Z/?-]+)"', js)) == {
        "/api/health", "/api/pools?", "/api/pools/", "/api/risk/quote",
        "/api/backtests/walk-forward",
    }
    assert "initial_equity_usd" not in js
    assert "state.backtestController !== controller" in js
    assert "state.comparisonController !== controller" in js
    assert 'setAttribute("aria-busy"' in js
    assert "result.source.stale" in js and "STALE_DATA" in js
    assert "不可定义" in js
    assert "流动性对照" in js
    assert "retry_after_s: remote.retry_after_s" in js
    assert "message: WALK_ERRORS[code]" in js
    assert "baseline_planned_position_usd" in js and "guard_planned_position_usd" in js
    assert "baseline_extrapolated" in js and "test_end" in js
    assert "point.excess_total_return" in js and "point.guard_state" in js
    assert "metrics.baseline.max_drawdown" in js and "metrics.guard.max_drawdown" in js


def test_web_lt09_late_fixture_health_preserves_submitted_dates_on_both_panels() -> None:
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    date_setter = js.split("  function setRunDates(", 1)[1].split("  function readWalkParams(", 1)[0]
    health = js.split("  async function loadHealth()", 1)[1].split("  function applyPoolDisplayFilters(", 1)[0]
    walk = js.split("  async function runBacktest()", 1)[1].split("  function svgLabel(", 1)[0]
    compare = js.split("  async function runComparison()", 1)[1].split("  function init()", 1)[0]
    adopt = js.split("  function adoptComparison(", 1)[1].split("  async function runComparisonSide(", 1)[0]
    reset = js.split("  function resetWalk()", 1)[1].split("  async function runBacktest()", 1)[0]

    # The shared preset setter checks the submitted/edited pair before any
    # defaultValue or value write, even after the request has completed.
    guard = "state.datesCommitted[prefix]"
    assert date_setter.index("if (!force &&") < date_setter.index(guard)
    assert date_setter.index(guard) < date_setter.index("startInput.defaultValue = start;")
    assert "startInput.value !== startInput.defaultValue" in date_setter
    assert "endInput.value !== endInput.defaultValue" in date_setter
    assert 'setRunDates("bt");' in health and 'setRunDates("rwa");' in health
    assert walk.index("state.datesCommitted.bt = true;") < walk.index("await postMarketData")
    assert compare.index("state.datesCommitted.rwa = true;") < compare.index("await discoverComparison")
    assert adopt.index("state.datesCommitted.bt = true;") < adopt.index('$("bt-start").value =')
    assert "state.datesCommitted.bt = false;" in reset and 'setRunDates("bt", true);' in reset


def _strict_web_json(response: Any) -> dict[str, Any]:
    def reject(token: str) -> Any:
        raise AssertionError(f"Unexpected JSON token {token!r}.")

    return json.loads(response.text, parse_constant=reject)


@pytest.mark.parametrize(
    ("symbol", "pool_key", "mint_key"),
    [
        ("TGMICRO", "THIN_MICRO_USDC", "TGMICRO"),
        ("NVDAx", "MID_NVDAX_USDC_ORCA", "NVDAX_PRIMARY"),
        ("SPYx", "RWA_SPYX_USDC", "SPYX_RWA"),
        ("GAPPY", "DIRTY_GAPPY_ZEROVOL", "GAPPY"),
    ],
)
def test_web_lt09_fixture_comparison_requests_use_real_risk_and_walk_contracts(
    symbol: str,
    pool_key: str,
    mint_key: str,
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    app = create_app(
        settings=DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    )
    target = {
        "pool_address": fixture_manifest["pools"][pool_key],
        "selected_mint": fixture_manifest["mints"][mint_key],
    }
    with TestClient(app) as client:
        scan_response = client.get("/api/pools", params={"view": "search", "query": symbol})
        assert scan_response.status_code == 200
        scan = _strict_web_json(scan_response)
        pool = next(item for item in scan["items"] if item["pool_address"] == target["pool_address"])
        assert target["selected_mint"] in (pool["base"]["mint"], pool["quote"]["mint"])

        quote_response = client.post("/api/risk/quote", json={
            **target, "capital_usd": "10000", "proposed_usd": "500",
            "spread_bps": "50", "fee_bps_override": "30",
        })
        walk_response = client.post("/api/backtests/walk-forward", json={
            **target, "start_date": "2026-08-01", "end_date": "2026-12-02",
            "initial_capital_usd": "10000", "train_bars": 30, "test_bars": 20,
            "spread_bps": "50", "fee_bps": "30",
        })
        assert quote_response.status_code == walk_response.status_code == 200
        quote, walk = _strict_web_json(quote_response), _strict_web_json(walk_response)

    for result in (scan, quote, walk):
        assert result["source"]["mode"] == "fixture"
        assert result["source"]["attribution"] == "Data by Coingecko API"
    assert quote["assumptions"]["fee_source"] == "override"
    assert walk["assumptions"]["fee_source"] == "backtest_assumption"
    assert quote["assumptions"]["fee_bps"] == walk["assumptions"]["fee_bps"] == "30"
    assert quote["assumptions"]["spread_bps"] == walk["assumptions"]["spread_bps"] == "50"
    assert isinstance(quote["recommended_usd"], str)
    assert isinstance(quote["hard_limits_usd"]["kelly"], str)
    assert isinstance(walk["baseline_depth_check"]["threshold_met"], bool)
    assert len(walk["points"]) == (date(2026, 12, 2) - date(2026, 8, 1)).days
    assert [fold["n_test_days"] for fold in walk["folds"]] == [20, 20, 20, 20, 20, 20, 3]
    assert walk["points"][0]["day_utc"] == "2026-08-01"
    assert walk["points"][-1]["day_utc"] == "2026-12-01"
    for point in walk["points"]:
        assert isinstance(point["baseline_planned_position_usd"], str)
        assert isinstance(point["guard_planned_position_usd"], str)
        assert point["guard_state"] in {"ACTIVE", "COOLDOWN", "BANKRUPT"}
    if symbol == "GAPPY":
        assert quote["status"] == "NO_VOLUME" and quote["recommended_usd"] == "0"
        assert walk["counts"]["no_candle_days"] > 0
        assert walk["counts"]["zero_volume_days"] > 0
        assert any(fold["train_start"] is None and fold["train_end"] is None for fold in walk["folds"])
    if symbol == "TGMICRO":
        assert "OUTSIDE_IMPACT_DOMAIN" in quote["data_flags"]


def test_web_lt09_walk_422_and_404_keep_structured_error_contract(
    frozen_clock: FrozenClock, fixture_manifest: dict[str, Any]
) -> None:
    app = create_app(
        settings=DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    )
    payload = {
        "pool_address": fixture_manifest["pools"]["RWA_SPYX_USDC"],
        "selected_mint": fixture_manifest["mints"]["SPYX_RWA"],
        "start_date": "2026-08-01", "end_date": "2026-12-02", "initial_capital_usd": "10000",
        "train_bars": 30, "test_bars": 20,
    }
    with TestClient(app) as client:
        short = client.post("/api/backtests/walk-forward", json={**payload, "start_date": "2026-12-01"})
        missing = client.post("/api/backtests/walk-forward", json={**payload, "pool_address": "A" * 32})
    for response, status, code in [(short, 422, "INSUFFICIENT_HISTORY"), (missing, 404, "POOL_NOT_FOUND")]:
        assert response.status_code == status
        body = _strict_web_json(response)
        assert set(body) == {"error"}
        assert set(body["error"]) == {"code", "message", "retry_after_s"}
        assert body["error"]["code"] == code


def test_web_e2e_health_scan_detail_risk_and_error_paths(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """Offline E2E through TestClient: health -> scan -> detail -> normal & thin quotes -> 422/404."""
    app = create_app(
        settings=DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    )
    mid_pool = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mid_mint = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    thin_pool = fixture_manifest["pools"]["THIN_MICRO_USDC"]
    thin_mint = fixture_manifest["mints"]["TGMICRO"]

    with TestClient(app) as tc:
        # 1. Health distinguishes mode and unprobed provider
        h = tc.get("/api/health").json()
        assert h["mode"] == "fixture"
        assert h["provider_reachable"] is None

        # 2. Scanner views & pagination
        top = tc.get("/api/pools?view=top&page=1").json()
        assert top["source"]["mode"] == "fixture"
        assert len(top["items"]) >= 1

        search = tc.get("/api/pools?view=search&query=NVDAx&page=1").json()
        assert any(p["pool_address"] == mid_pool for p in search["items"])

        mint_scan = tc.get(f"/api/pools?view=mint&mint={mid_mint}&page=1").json()
        assert mint_scan["items"][0]["dispersion_pool_count"] == 3

        # 3. Pool detail validation
        detail = tc.get(f"/api/pools/{mid_pool}?selected_mint={mid_mint}").json()
        assert detail["pool"]["pool_address"] == mid_pool
        assert detail["pool"]["selected_mint"] == mid_mint

        # 4. Normal pool quote (omitting fee_bps_override)
        normal_q = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": mid_pool,
                "selected_mint": mid_mint,
                "capital_usd": "10000.00",
                "proposed_usd": "500.00",
                "spread_bps": "50",
            },
        )
        assert normal_q.status_code == 200
        nq = normal_q.json()
        assert nq["status"] == "OK"
        assert float(nq["recommended_usd"]) > 0
        assert nq["proposed_impact_bps"] is not None

        # 5. Thin pool quote (proposed > D_live -> null impact + OUTSIDE_IMPACT_DOMAIN)
        thin_q = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": thin_pool,
                "selected_mint": thin_mint,
                "capital_usd": "10000.00",
                "proposed_usd": "500.00",
                "spread_bps": "50",
            },
        )
        assert thin_q.status_code == 200
        tq = thin_q.json()
        assert tq["proposed_impact_bps"] is None
        assert "OUTSIDE_IMPACT_DOMAIN" in tq["data_flags"]
        assert float(tq["safe_max_usd"]) <= 3.70

        # 6. 422 & 404 error envelopes
        r422 = tc.get(f"/api/pools/{mid_pool}?selected_mint={thin_mint}")
        assert r422.status_code == 422
        assert r422.json()["error"]["code"] == "MINT_MISMATCH"

        r404 = tc.get(f"/api/pools/11111111111111111111111111111111?selected_mint={mid_mint}")
        assert r404.status_code == 404
        assert r404.json()["error"]["code"] == "POOL_NOT_FOUND"

        # 7. Sub-cent capital=0.009, proposed=0.008 preserves precision & returns 200 OK
        subcent_q = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": mid_pool,
                "selected_mint": mid_mint,
                "capital_usd": "0.009",
                "proposed_usd": "0.008",
                "spread_bps": "50",
            },
        )
        assert subcent_q.status_code == 200
        sq = subcent_q.json()
        assert sq["status"] == "OK"
        assert sq["proposed_usd"] == "0.008"
        assert sq["proposed_impact_bps"] is not None
