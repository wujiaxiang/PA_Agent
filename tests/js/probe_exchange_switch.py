# -*- coding: utf-8 -*-
"""真实浏览器探针：切换交易所时「交易对」与「交易所」的联动到底是什么行为。

不 mock 业务实现，只在网络层喂**受控响应**，跑的是真实 app.js。
目的是拿到可复核的证据（DOM 实况 + 出站请求体），而不是读代码猜。
"""
import json
import sys
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8005"

EXCHANGES = [
    {"id": "GATEIO", "label": "Gate.io"},
    {"id": "BINANCE", "label": "Binance"},
    {"id": "BYBIT", "label": "Bybit"},
    {"id": "OKX", "label": "OKX"},
    {"id": "OANDA", "label": "OANDA"},
    {"id": "SSE", "label": "上交所"},
    {"id": "HKEX", "label": "港交所"},
    {"id": "NYSE", "label": "纽交所"},
    {"id": "NASDAQ", "label": "纳斯达克"},
    {"id": "", "label": "自动（探测）"},
]
TIMEFRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]

# 各交易所的品种表：刻意让 NVDA 只存在于 NASDAQ（真实世界就是如此）
SYMBOLS = {
    "NASDAQ": ["NVDA", "AAPL", "TSM", "AMD"],
    "GATEIO": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
    "SSE": ["600519", "601318"],
    "": ["BTCUSDT", "NVDA"],
}

# 生产库实况：会话游标 NVDA / NASDAQ / 5m
CURSOR = {"last_symbol": "NVDA", "last_tradingview_exchange": "NASDAQ", "last_timeframe": "5m"}

TOKEN = "v1." + "eyJzdWIiOiJhZG1pbiIsImV4cCI6NDEwMjQ0NDgwMH0" + ".sig"

BARS = [
    {"seq": i, "ts_open": 1791000000000 + i * 300000, "open": 200, "high": 201,
     "low": 199, "close": 200.5, "volume": 10, "closed": i < 19}
    for i in range(20)
]


def run():
    log = {"subscribe_bodies": [], "bars_urls": [], "symbols_urls": [], "records_urls": []}
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.add_init_script(
            "try{localStorage.setItem('pa_token', %s);}catch(e){}" % json.dumps(TOKEN)
        )

        def handle(route):
            url = route.request.url
            path = url.split(BASE, 1)[-1]
            method = route.request.method
            if path.startswith("/api/auth/me"):
                return route.fulfill(json={"authenticated": True, "user_id": "admin",
                                           "display_name": "admin", "role": "admin",
                                           "is_admin": True, "auth_required": True})
            if path.startswith("/api/settings"):
                return route.fulfill(json={"general": dict(CURSOR), "provider": {},
                                           "feishu": {}, "pushplus": {}, "tushare": {},
                                           "tradingview": {}})
            if path.startswith("/api/tv/exchanges"):
                return route.fulfill(json=EXCHANGES)
            if path.startswith("/api/timeframes"):
                return route.fulfill(json=TIMEFRAMES)
            if path.startswith("/api/tv/symbols"):
                from urllib.parse import parse_qs, urlparse
                ex = parse_qs(urlparse(url).query).get("exchange", [""])[0]
                log["symbols_urls"].append(ex)
                return route.fulfill(json={"exchange": ex, "symbols": SYMBOLS.get(ex, [])})
            if path.startswith("/api/tv/search"):
                return route.fulfill(json={"results": []})
            if path.startswith("/api/subscribe"):
                try:
                    body = json.loads(route.request.post_data or "{}")
                except Exception:
                    body = {"__unparsed__": route.request.post_data}
                log["subscribe_bodies"].append(body)
                return route.fulfill(json={"status": "subscribed", **body})
            if path.startswith("/api/bars/next-close"):
                return route.fulfill(json={"next_close_ts": 1791000000000, "seconds_remaining": 30,
                                           "market_closed": False})
            if path.startswith("/api/bars"):
                log["bars_urls"].append(path)
                return route.fulfill(json={"bars": BARS, "meta": {}})
            if path.startswith("/api/records"):
                log["records_urls"].append(path)
                return route.fulfill(json=[])
            if path.startswith("/api/experience"):
                return route.fulfill(json={"entries": [], "cycles": {}})
            if path.startswith("/api/order-opportunity-types"):
                return route.fulfill(json=["限价单", "市价单"])
            return route.fulfill(json={})

        page.route("**/api/**", handle)

        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append("console." + m.type + ": " + m.text)
                if m.type == "error" else None)

        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        def state(tag):
            return page.evaluate(
                """(tag) => {
                    const ex = document.querySelector('#ds-exchange');
                    const tf = document.querySelector('#ds-timeframe');
                    const hid = document.querySelector('#ds-symbol');
                    const shown = document.querySelector('#ds-symbol-search');
                    const err = document.querySelector('#switch-error');
                    return {
                        tag,
                        exchange_value: ex ? ex.value : null,
                        exchange_dataset: ex ? (ex.dataset.current || '') : null,
                        exchange_selectedIndex: ex ? ex.selectedIndex : null,
                        timeframe_value: tf ? tf.value : null,
                        symbol_hidden: hid ? hid.value : null,
                        symbol_shown: shown ? shown.value : null,
                        symbol_input_type: hid ? hid.type : null,
                        switch_error: (err && !err.hasAttribute('hidden'))
                            ? (err.textContent || '').trim() : '',
                        mode: (document.querySelector('#data-mode-bar') || {}).dataset
                            ? document.querySelector('#data-mode-bar').dataset.mode : null,
                    };
                }""", tag)

        out = []
        out.append(("BOOT(初始)", state("boot")))

        # ── 场景 1：只切交易所下拉（不点应用）────────────────────────────
        page.select_option("#ds-exchange", "GATEIO")
        page.wait_for_timeout(1200)
        out.append(("切换交易所→GATEIO(未点应用)", state("exch-only")))
        out.append(("  期间 /api/tv/symbols?exchange=", list(log["symbols_urls"])))
        out.append(("  期间 /api/bars 请求", list(log["bars_urls"])))

        # ── 场景 2：此时点「应用」────────────────────────────────────────
        log["subscribe_bodies"].clear()
        page.click("#btn-apply-subscribe")
        page.wait_for_timeout(2500)
        out.append(("点「应用」(未重选品种)", state("apply-1")))
        out.append(("  POST /api/subscribe body", list(log["subscribe_bodies"])))

        # ── 场景 3：打开品种下拉看看给用户什么候选 ──────────────────────
        page.click("#ds-symbol-search")
        page.wait_for_timeout(600)
        items = page.evaluate(
            """() => Array.from(document.querySelectorAll('.symbol-search-item'))
                     .map(e => e.dataset.symbol).slice(0, 12)""")
        out.append(("聚焦品种框(空查询)候选", items))

        # ── 场景 4：清空搜索框后看隐藏域是否也被清空 ────────────────────
        page.fill("#ds-symbol-search", "")
        page.wait_for_timeout(400)
        out.append(("清空搜索框后", state("cleared")))

        # ── 场景 5：切到 SSE（A股）后点应用 ────────────────────────────
        page.keyboard.press("Escape")
        page.select_option("#ds-exchange", "SSE")
        page.wait_for_timeout(800)
        log["subscribe_bodies"].clear()
        page.click("#btn-apply-subscribe")
        page.wait_for_timeout(2500)
        out.append(("切到 SSE 后点应用", state("apply-sse")))
        out.append(("  POST /api/subscribe body", list(log["subscribe_bodies"])))

        b.close()

    print("=" * 78)
    for tag, val in out:
        if isinstance(val, dict):
            print(f"\n── {tag}")
            for k, v in val.items():
                if k == "tag":
                    continue
                print(f"     {k:24s} = {v!r}")
        else:
            print(f"── {tag}: {val}")
    print("\n" + "=" * 78)
    print("页面错误/console.error:")
    for e in errors[:20]:
        print("  -", e)
    if not errors:
        print("  (无)")


if __name__ == "__main__":
    sys.exit(run())
