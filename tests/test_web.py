"""LT-08 Offline Web Dashboard, Attribution, Security, and E2E Flow Tests."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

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
