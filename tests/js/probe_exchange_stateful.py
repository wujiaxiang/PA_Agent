# -*- coding: utf-8 -*-
"""探针 3：状态化后端模型（subscribe 会更新会话游标，与真实后端同构）。

目的：把「mock 不更新游标」造成的假象排除掉，只看真实存在的联动缺陷。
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
    "SSE": ["600519", "601318"], "": ["BTCUSDT"],
}
TOKEN = "v1.eyJzdWIiOiJhZG1pbiIsImV4cCI6NDEwMjQ0NDgwMH0.sig"
BARS = [{"seq": i, "ts_open": 1791000000000 + i * 300000, "open": 200, "high": 201,
         "low": 199, "close": 200.5, "volume": 10, "closed": i < 19} for i in range(20)]


def run():
    # 服务端状态：会话游标（与 pa_agent/storage/ephemeral.Cursor 同构）
    cursor = {"symbol": "NVDA", "timeframe": "5m", "exchange": "NASDAQ"}
    log = {"subscribe": [], "bars": [], "settings": 0}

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
                log["settings"] += 1
                return route.fulfill(json={"general": {
                    "last_symbol": cursor["symbol"],
                    "last_timeframe": cursor["timeframe"],
                    "last_tradingview_exchange": cursor["exchange"],
                }, "provider": {}, "feishu": {}, "pushplus": {}, "tushare": {}, "tradingview": {}})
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
                log["subscribe"].append(dict(body))
                if body.get("symbol") not in VALID.get(body.get("exchange"), []):
                    return route.fulfill(status=500, content_type="application/json",
                                         headers={"X-Error-Type": "symbol"},
                                         body=json.dumps({
                                             "detail": "symbol %s not found on %s" % (
                                                 body.get("symbol"), body.get("exchange")),
                                             "error_type": "symbol"}))
                cursor.update({"symbol": body["symbol"], "timeframe": body["timeframe"],
                               "exchange": body["exchange"]})
                return route.fulfill(json={"status": "subscribed", **body})
            if path.startswith("/api/bars/next-close"):
                return route.fulfill(json={"next_close_ts": 1791000000000, "seconds_remaining": 30,
                                           "market_closed": False})
            if path.startswith("/api/bars"):
                log["bars"].append(dict(cursor))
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
                return { tag,
                  exch: q('#ds-exchange').value, exch_ds: q('#ds-exchange').dataset.current||'',
                  tf: q('#ds-timeframe').value,
                  sym_hidden: q('#ds-symbol').value, sym_shown: q('#ds-symbol-search').value,
                  err: (err && !err.hasAttribute('hidden')) ? err.textContent.trim() : '',
                };
            }""", tag)

        out = [("BOOT", st("boot"), dict(cursor))]

        # ① 只切交易所，直接应用 → 真实后端必然 500（GATEIO/NVDA 不存在）
        page.select_option("#ds-exchange", "GATEIO")
        page.wait_for_timeout(800)
        out.append(("①切GATEIO未重选品种", st("s1"), dict(cursor)))
        log["subscribe"].clear()
        page.click("#btn-apply-subscribe")
        page.wait_for_timeout(1800)
        out.append(("①直接应用→失败", st("s2"), dict(cursor)))
        out.append(("   POST", list(log["subscribe"]), None))

        # ② 挑一个 GATEIO 真实存在的品种，应用 → 应成功且界面自洽
        page.click("#ds-symbol-search")
        page.wait_for_timeout(700)
        page.click(".symbol-search-item[data-symbol='BTCUSDT']")
        page.wait_for_timeout(300)
        out.append(("②选中BTCUSDT", st("s3"), dict(cursor)))
        log["subscribe"].clear()
        page.click("#btn-apply-subscribe")
        page.wait_for_timeout(1800)
        out.append(("②应用→成功", st("s4"), dict(cursor)))
        out.append(("   POST", list(log["subscribe"]), None))

        # ③ 清空搜索框（点 ✕ 按钮）后直接应用 → 会不会把不可见的旧值发出去？
        page.fill("#ds-symbol-search", "")
        page.wait_for_timeout(300)
        page.click("#btn-symbol-clear")
        page.wait_for_timeout(500)
        out.append(("③清空搜索框", st("s5"), dict(cursor)))
        log["subscribe"].clear()
        page.click("#btn-apply-subscribe")
        page.wait_for_timeout(1800)
        out.append(("③清空后应用", st("s6"), dict(cursor)))
        out.append(("   POST", list(log["subscribe"]), None))

        # ④ 刷新页面：游标是否被正确回显（刷新还原）
        log["bars"].clear()
        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        out.append(("④刷新后回显", st("s7"), dict(cursor)))
        out.append(("   刷新后 /api/bars 用的游标", list(log["bars"]), None))

        b.close()

    print("=" * 78)
    for tag, val, cur in out:
        if isinstance(val, dict):
            print("\n── " + tag)
            for k, v in val.items():
                if k != "tag":
                    print("     %-12s = %r" % (k, v))
            if cur:
                print("     %-12s = %r" % ("[服务端游标]", cur))
        else:
            print("── " + tag + ": " + str(val))
    print("\n页面错误:")
    for e in errs[:12]:
        print("  -", e)
    if not errs:
        print("  (无)")


if __name__ == "__main__":
    run()
