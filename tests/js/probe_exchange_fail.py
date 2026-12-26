# -*- coding: utf-8 -*-
"""探针 2：切换交易所的**失败路径**与**正确操作路径**的实况。

只改网络层：把 (exchange, symbol) 不匹配的组合返回 500（模拟真实 TradingView），
观察用户看到什么、界面留下什么状态。
"""
import json
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8005"
EXCHANGES = [
    {"id": "GATEIO", "label": "Gate.io"}, {"id": "BINANCE", "label": "Binance"},
    {"id": "BYBIT", "label": "Bybit"}, {"id": "OKX", "label": "OKX"},
    {"id": "OANDA", "label": "OANDA"}, {"id": "SSE", "label": "上交所"},
    {"id": "HKEX", "label": "港交所"}, {"id": "NYSE", "label": "纽交所"},
    {"id": "NASDAQ", "label": "纳斯达克"}, {"id": "", "label": "自动（探测）"},
]
TIMEFRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]
VALID = {
    "NASDAQ": ["NVDA", "AAPL", "TSM"], "GATEIO": ["BTCUSDT", "ETHUSDT"],
    "SSE": ["600519", "601318"],
}
CURSOR = {"last_symbol": "NVDA", "last_tradingview_exchange": "NASDAQ", "last_timeframe": "5m"}
TOKEN = "v1.eyJzdWIiOiJhZG1pbiIsImV4cCI6NDEwMjQ0NDgwMH0.sig"
BARS = [{"seq": i, "ts_open": 1791000000000 + i * 300000, "open": 200, "high": 201,
         "low": 199, "close": 200.5, "volume": 10, "closed": i < 19} for i in range(20)]


def run():
    log = {"subscribe": []}
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.add_init_script("try{localStorage.setItem('pa_token',%s)}catch(e){}" % json.dumps(TOKEN))

        def handle(route):
            url = route.request.url
            path = url.split(BASE, 1)[-1]
            if path.startswith("/api/auth/me"):
                return route.fulfill(json={"authenticated": True, "user_id": "admin",
                                           "role": "admin", "is_admin": True})
            if path.startswith("/api/settings"):
                return route.fulfill(json={"general": dict(CURSOR), "provider": {}, "feishu": {},
                                           "pushplus": {}, "tushare": {}, "tradingview": {}})
            if path.startswith("/api/tv/exchanges"):
                return route.fulfill(json=EXCHANGES)
            if path.startswith("/api/timeframes"):
                return route.fulfill(json=TIMEFRAMES)
            if path.startswith("/api/tv/symbols"):
                from urllib.parse import parse_qs, urlparse
                ex = parse_qs(urlparse(url).query).get("exchange", [""])[0]
                return route.fulfill(json={"exchange": ex, "symbols": VALID.get(ex, [])})
            if path.startswith("/api/tv/search"):
                return route.fulfill(json={"results": []})
            if path.startswith("/api/subscribe"):
                body = json.loads(route.request.post_data or "{}")
                log["subscribe"].append(body)
                ok = body.get("symbol") in VALID.get(body.get("exchange"), [])
                if not ok:
                    # 真实 TradingView 对不存在的组合就是取不到数据
                    return route.fulfill(status=500,
                                         content_type="application/json",
                                         headers={"X-Error-Type": "symbol"},
                                         body=json.dumps({"detail":
                                             "symbol %s not found on %s"
                                             % (body.get("symbol"), body.get("exchange")),
                                             "error_type": "symbol"}))
                return route.fulfill(json={"status": "subscribed", **body})
            if path.startswith("/api/bars/next-close"):
                return route.fulfill(json={"next_close_ts": 1791000000000, "seconds_remaining": 30,
                                           "market_closed": False})
            if path.startswith("/api/bars"):
                return route.fulfill(json={"bars": BARS, "meta": {}})
            if path.startswith("/api/records"):
                return route.fulfill(json=[])
            if path.startswith("/api/experience"):
                return route.fulfill(json={"entries": [], "cycles": {}})
            if path.startswith("/api/order-opportunity-types"):
                return route.fulfill(json=["限价单"])
            return route.fulfill(json={})

        page.route("**/api/**", handle)
        errs = []
        page.on("pageerror", lambda e: errs.append("pageerror: " + str(e)))
        page.on("console", lambda m: errs.append("console.error: " + m.text) if m.type == "error" else None)

        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        def st(tag):
            return page.evaluate("""(tag) => {
                const q = (s) => document.querySelector(s);
                const err = q('#switch-error');
                const btn = q('#btn-apply-subscribe');
                return { tag,
                  exch: q('#ds-exchange').value, exch_ds: q('#ds-exchange').dataset.current||'',
                  tf: q('#ds-timeframe').value,
                  sym_hidden: q('#ds-symbol').value, sym_shown: q('#ds-symbol-search').value,
                  err_shown: !!(err && !err.hasAttribute('hidden')),
                  err_text: (err && !err.hasAttribute('hidden')) ? err.textContent.trim() : '',
                  btn_disabled: btn.disabled, btn_text: btn.textContent,
                  chart_bars: (window.lastBars||[]).length,
                };
            }""", tag)

        out = [("BOOT", st("boot"))]

        # 1) 切交易所但不重选品种 → 应用 → 真实会 500
        page.select_option("#ds-exchange", "GATEIO")
        page.wait_for_timeout(900)
        page.click("#btn-apply-subscribe")
        page.wait_for_timeout(1500)
        out.append(("①切GATEIO→直接应用(失败路径)", st("fail-1")))
        out.append(("   POST body", list(log["subscribe"])))

        # 2) 等 5 秒看错误提示是否消失、界面残留什么
        page.wait_for_timeout(4500)
        out.append(("②错误提示 5 秒后", st("fail-1-after")))

        # 3) 正确操作：在下拉里挑一个该交易所真实存在的品种再应用
        page.click("#ds-symbol-search")
        page.wait_for_timeout(700)
        items = page.evaluate("""() => Array.from(document.querySelectorAll('.symbol-search-item'))
                                        .map(e=>e.dataset.symbol)""")
        out.append(("③GATEIO 候选品种", items))
        if items:
            page.click(".symbol-search-item[data-symbol='%s']" % items[0])
            page.wait_for_timeout(400)
            out.append(("③选中候选后(未应用)", st("picked")))
            log["subscribe"].clear()
            page.click("#btn-apply-subscribe")
            page.wait_for_timeout(1500)
            out.append(("③应用(正确组合)", st("ok")))
            out.append(("   POST body", list(log["subscribe"])))

        b.close()

    print("=" * 78)
    for tag, val in out:
        if isinstance(val, dict):
            print("\n── " + tag)
            for k, v in val.items():
                if k != "tag":
                    print("     %-18s = %r" % (k, v))
        else:
            print("── " + tag + ": " + str(val))
    print("\n页面错误:")
    for e in errs[:12]:
        print("  -", e)
    if not errs:
        print("  (无)")


if __name__ == "__main__":
    run()
