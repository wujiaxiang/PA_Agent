"""经验库「自然产生案例」的全链路测试。

这条链路此前从未被任何测试覆盖过，而它恰恰是经验库存在的理由：

    下单信号 → 阶段一写 pending → 结算（win/loss/unresolved）
            → 程序化复盘 → 注入 Stage 2 提示词

真机上之所以没跑到，是因为真实分析给出的是「不下单」，门控正确拦下 ——
**门控对了，但链路也就没人验证了**。这里用 mock 把门控打开，走的是
**生产入口**（``spawn_post_order_followup`` / ``settle_record`` /
``_render_experience``），不是内部函数。

两条铁律（踩过才知道）：

1. **必须走生产入口**。曾因测试直接调 ``attach_review(..., verdict=...)``
   ——那是一条只有测试会走的分支，于是「复盘从未进过提示词」这个 bug 在
   全绿的测试里活了很多轮。
2. **K 线快照是最新在前**（``bars[0]`` = newest）。锚点取 ``bars[0]`` 就等于
   锚在最新 bar 上，其后一根都没有，记录永远停在 pending。
"""

from __future__ import annotations

import json
from typing import Any

import pytest


# ── 假数据源（基类签名：subscribe(symbol, timeframe)，交易所在 set_exchange）──

def _bars(*, n: int = 40, base: float = 100.0, tp_at: int | None = None,
          sl_at: int | None = None, tp_level: float = 120.0,
          sl_level: float = 90.0, step: float = 1.0,
          trend: int = 1) -> list[Any]:
    """造一段 K 线。``tp_at`` / ``sl_at`` 指定第几根触到 ``tp_level`` /
    ``sl_level``。

    触价用的是**绝对价位**，不是相对 base 的比例 —— 写成 ``base * 1.2`` 时，
    趋势里第 40 根的实际价格早已是 base+40，两者对不上，触价判断全部落空。

    ``trend`` 必须随场景给方向：只造上涨行情时，TP 永远先于 SL 被穿到，
    「触止损」那个用例会稳定判成 win（实测过）。

    快照是**最新在前**（对齐生产契约）。

    **直接用真实的 ``KlineBar`` 数据类**，不造自己的 stub：先前用替身时因为
    少了 ``open`` 字段，结算阶段直接 AttributeError —— 替身掩盖的正是
    「生产代码到底读 bar 的哪些字段」这个问题。真实类型才能回答它。
    """
    from pa_agent.data.base import KlineBar

    out: list[Any] = []
    for i in range(n):
        price = base + i * step * (1 if trend >= 0 else -1)
        high, low = price + 0.2, price - 0.2
        if i == tp_at:
            high = tp_level
        if i == sl_at:
            low = sl_level
        # 生产契约：bars[0] 是**未收盘**的 forming bar（closed=False），
        # 入场锚点取「最后一根已收盘 bar」。全部标 closed=True 会让锚点落到
        # 最新 bar 上，其后一根都没有，记录永远停在 pending。
        out.append(KlineBar(seq=n - i, ts_open=1000 + i * 60, open=price,
                            high=high, low=low, close=price,
                            volume=1.0 + i, closed=(i != n - 1)))
    return list(reversed(out))          # newest-first


class _FakeSource:
    """共享源：三轴匹配才复用，否则生产代码会建专用源（这里不给）。"""

    def __init__(self, symbol: str, timeframe: str, exchange: str,
                 bars: list[Any]):
        self._symbol, self._timeframe, self._exchange = symbol, timeframe, exchange
        self._bars = bars

    def _match(self) -> bool:
        return (self._symbol, self._timeframe, self._exchange) == ("BTCUSDT", "1h", "GATEIO")

    def latest_snapshot(self, n: int, **kw: Any):
        return self._bars if self._match() else []


class _Frame:
    def __init__(self, bars: list[Any]):
        self.bars = bars


class _Settings:
    class general:                       # noqa: N801
        alert_on_order_opportunity = True
        decision_confidence_threshold = None
        # **故意给一个错的交易所**：symbol/timeframe 走本次分析，交易所若从
        # 这里读就会写出结算不了的记录（真机见过 GATEIO/NVDA）。
        last_tradingview_exchange = "WRONG_EXCHANGE"
        last_symbol = "WRONG_SYMBOL"
        last_timeframe = "99m"

    class prompt:                        # noqa: N801
        experience_auto_write = True
        experience_max_entries = 3
        experience_max_chars_per_entry = 400
        experience_verify_bars = 10


class _Record:
    """假装是 AnalysisRecord：只暴露生产代码真正会读的属性。

    ``order_type`` 用的是**中文词表**里的值（``ORDER_OPPORTUNITY_TYPES``）——
    写 ``"limit"`` 会被门控正确拦下，那不是 bug，是模型本来就输出中文。
    """

    def __init__(self):
        self.stage1_diagnosis = {
            "cycle_position": "trending_tr",
            "direction": "bullish",
            "detected_patterns": ["always_in"],
            "confidence": 78,
            "summary": "趋势中回踩不破结构，顺大周期做多",
        }
        self.stage2_decision = {
            "decision": {
                "order_type": "限价单",   # 词表是中文：{"限价单","突破单","市价单"}
                "order_direction": "做多",
                "trade_confidence": 82,
                "entry_price": 100.0,
                "take_profit_price": 120.0,
                "stop_loss_price": 90.0,
            }
        }


@pytest.fixture()
def loop(db_path_isolated):
    """隔离库。

    **复用 conftest 的 ``db_path_isolated``**，不自建 hub：早先这里
    ``reset_hub_for_tests(tmp)`` 之后还 ``close_all()``，等于把**全局** hub
    关掉了 —— 同一进程里后续测试拿到的是已关闭的连接，于是一串无关用例
    开始随机失败（实测 ``test_record_user_isolation`` 5 条变红）。
    """
    from pa_agent.storage.db import initialize_storage

    initialize_storage()
    yield


def _run_stage1(loop, *, bars, record=None, user_id="admin"):
    """走生产入口：``spawn_post_order_followup`` → 门控 → 写 pending。"""
    from web.api.order_followup import spawn_post_order_followup

    # 返回值是「是否起了通知线程」，与 pending 写入无关 —— 写入在同步段完成，
    # 在起线程之前。这里不关心返回值，只保证整条路没抛。
    spawn_post_order_followup(
        record=record or _Record(),
        frame=_Frame(bars),
        settings=_Settings(),
        symbol="BTCUSDT",
        timeframe="1h",
        exchange="GATEIO",
        data_source=_FakeSource("BTCUSDT", "1h", "GATEIO", bars),
        user_id=user_id,
    )


def _pending(loop, user_id: str | None = None):
    """列待验证记录。默认 ``None`` = 遍历所有用户（与结算同一条路径）。"""
    from pa_agent.records.experience_writer import ExperienceWriter

    return ExperienceWriter().list_pending(limit=10, user_id=user_id)


def _settle(loop, bars, shared_source):
    """用**更晚的** K 线快照结算。

    真实时序是：信号触发时写 pending（锚点 = 最后一根已收盘 bar），几小时后
    才有后续 K 线可供判定。用同一批 bar 结算等于「刚入场就结算」，
    锚点之后一根都没有 —— 那不是缺陷，是时序不对。
    """
    from web.api import experience_verifier as ev
    from pa_agent.records.experience_writer import ExperienceWriter

    return ev.verify_pending(
        shared_source=shared_source,
        source_factory=None,             # 不给专用源：范围外应当安静跳过
        settings=_Settings(),
        scope=None,
        writer=ExperienceWriter(),
    )


#: 入场时能看到的 K 线数（最后 40 根），其后才是「未来」
_AT_ENTRY = 40
#: ``_bars`` 里第一根的 ts_open
_AT_ENTRY_BASE_MS = 1000


def _pending_anchor(bars) -> int:
    """生产写入口径：最后一根**已收盘** bar 的 ts_open。"""
    closed = [b for b in bars if b.closed]
    return closed[0].ts_open if closed else bars[1].ts_open


def _later(*, extra: int, tp_at: int | None = None, sl_at: int | None = None,
           **kw: Any) -> list[Any]:
    """构造「未来」的 K 线：从入场那一刻再往后 ``extra`` 根。"""
    return _bars(n=_AT_ENTRY + extra, tp_at=tp_at, sl_at=sl_at, **kw)


def test_order_signal_creates_a_pending_entry(loop):
    """下单信号必须**自动**产生 pending 条目（阶段一）。"""
    _run_stage1(loop, bars=_bars(n=_AT_ENTRY))

    pending = _pending(loop)
    assert len(pending) == 1, f"下单信号没有自动写入经验条目：{pending}"
    eid, content = pending[0]
    assert content["symbol"] == "BTCUSDT"
    assert content["user_id"] == "admin"
    assert content["entry_price"] == 100.0
    assert content["take_profit_price"] == 120.0
    assert content["stop_loss_price"] == 90.0
    # 自描述：只有 pnl_pct 的记录会让模型事后诸葛亮
    assert content.get("analysis_context"), "必须写 analysis_context"
    assert content.get("bars_snapshot"), "必须写 bars_snapshot"


def test_entry_exchange_matches_the_analysis_not_the_frozen_setting(loop):
    """**回归守卫**：交易所必须与 symbol/timeframe **同源**。

    真机实测写出一条 ``GATEIO/NVDA`` 的记录（美股挂在加密交易所下）——
    因为 symbol/timeframe 取自本次分析，而交易所从
    ``settings.general.last_tradingview_exchange``（**冻结**的只读字段）读，
    两者取自不同真相源。那条记录 TradingView 永远无数据，永久停在 pending。
    """
    _run_stage1(loop, bars=_bars(n=_AT_ENTRY))

    _, content = _pending(loop)[0]
    assert content["exchange"] == "GATEIO", (
        f"交易所取自冻结字段（{content['exchange']}），与本次分析的品种不配对")


def test_no_order_signal_creates_nothing(loop):
    """门控必须真的拦得住 —— 不下单不该产生任何经验条目。"""
    class _NoTrade(_Record):
        def __init__(self):
            super().__init__()
            self.stage2_decision = {"decision": {"order_type": "不下单",
                                                  "trade_confidence": 20}}

    _run_stage1(loop, bars=_bars(n=_AT_ENTRY), record=_NoTrade())
    assert _pending(loop) == [], "「不下单」也写入了经验条目"


def test_win_produces_review_that_reaches_the_prompt(loop):
    """完整闭环：下单信号 → win → 程序化复盘 → 注入 Stage 2 提示词。"""
    from pa_agent.ai.prompt_assembler import PromptAssembler
    from pa_agent.records.experience_reader import ExperienceReader
    from pa_agent.storage.experience_repo import get_entry, program_review

    entry_bars = _bars(n=_AT_ENTRY)
    _run_stage1(loop, bars=entry_bars)
    eid = _pending(loop)[0][0]

    future = _later(extra=10, tp_at=_AT_ENTRY + 5)
    summary = _settle(loop, future,
                      _FakeSource("BTCUSDT", "1h", "GATEIO", future))
    assert summary["checked"] == 1, f"结算没检查到记录：{summary}"
    assert summary["win"] == 1, f"触价应为 win：{summary}"

    assert get_entry(eid)["status"] == "win"

    review = program_review(eid)
    assert review is not None, "结算后必须自动生成程序化复盘"
    assert review["source"] == "program"
    assert review["verdict"], "复盘必须有结论"
    assert review["payload"]["bars_to_exit"] >= 1

    hits = ExperienceReader().read_for_stage2(
        "trending_tr", direction="bullish", patterns=["always_in"], user_id="admin")
    assert hits, "win 的条目必须能被检索端读到"

    out = PromptAssembler._render_experience(hits, max_chars_per_entry=400,
                                            user_id="admin")
    assert "<experience_review" in out, "复盘没有进入提示词"
    assert review["verdict"] in out

    for block in out.split("```json")[1:]:
        json.loads(block.split("```")[0])      # 案例块必须是合法 JSON


def test_loss_produces_review_with_facts(loop):
    """loss 分支同样要产出带 MFE/MAE 的确定性复盘。"""
    from pa_agent.storage.experience_repo import get_entry, program_review

    entry_bars = _bars(n=_AT_ENTRY)
    _run_stage1(loop, bars=entry_bars)
    eid = _pending(loop)[0][0]

    # 必须是**下跌**：上涨行情里 TP 永远先穿到，止损根本轮不到
    future = _later(extra=10, sl_at=_AT_ENTRY + 3, trend=-1, step=0.4)
    summary = _settle(loop, future,
                      _FakeSource("BTCUSDT", "1h", "GATEIO", future))
    assert summary["loss"] == 1, f"触价应为 loss：{summary}"
    assert get_entry(eid)["status"] == "loss"

    payload = program_review(eid)["payload"]
    assert payload["mae_pct"] > 0, "亏损单的 MAE 必须算出来"
    assert payload["bars_to_exit"] >= 1


def test_entry_outside_shared_scope_is_left_pending(loop):
    """范围外的记录**不得**拿共享源的 K 线判定 —— 宁可留在 pending。

    宁可保持 pending，也绝不用别的标的判定：凭空写出的胜负比没有胜负更糟。
    """
    entry_bars = _bars(n=_AT_ENTRY)
    _run_stage1(loop, bars=entry_bars)

    future = _later(extra=10, tp_at=_AT_ENTRY + 5)
    summary = _settle(loop, future,
                      _FakeSource("ETHUSDT", "1h", "GATEIO", future))  # 故意错标的
    assert summary["checked"] == 0, "范围外却检查了记录 —— 会拿错标的判定"
    assert summary["win"] == 0 and summary["loss"] == 0
    assert _pending(loop), "范围外的记录必须仍留在 pending"


def test_user_isolation_holds_across_the_whole_loop(loop):
    """整条链路都要按 user_id 隔离：bob 看不到 alice 的经验。"""
    from pa_agent.ai.prompt_assembler import PromptAssembler
    from pa_agent.records.experience_reader import ExperienceReader

    entry_bars = _bars(n=_AT_ENTRY)
    _run_stage1(loop, bars=entry_bars, user_id="alice")
    eid = _pending(loop)[0][0]
    future = _later(extra=10, tp_at=_AT_ENTRY + 5)
    _settle(loop, future, _FakeSource("BTCUSDT", "1h", "GATEIO", future))

    assert ExperienceReader().read_for_stage2(
        "trending_tr", direction="bullish", patterns=["always_in"],
        user_id="alice"), "alice 应当看得到自己那条"
    assert not ExperienceReader().read_for_stage2(
        "trending_tr", direction="bullish", patterns=["always_in"],
        user_id="bob"), "bob 不该看到 alice 的经验"
    assert not ExperienceReader().read_for_stage2(
        "trending_tr", direction="bullish", patterns=["always_in"],
        user_id=""), "未登录也不该看到 alice 的经验"

    # 且注入块本身也不能把 alice 的结论带给 bob
    out = PromptAssembler._render_experience([], max_chars_per_entry=400,
                                            user_id="bob")
    assert eid not in out

def test_success_is_not_logged_as_failure(loop, caplog):
    """写入成功时**不得**打出 "stage-1 failed"。

    回归守卫：成功路径上写着 ``staged.name``，而
    ``save_pending_if_resolvable`` 返回的是 entry_id（str）—— 于是**每次成功
    写入都在那一行抛 AttributeError**，掉进外层 except 被报成
    「experience stage-1 failed」。记录写进去了，日志却说失败，排查会被直接带偏。
    """
    import logging

    with caplog.at_level(logging.WARNING, logger="web.api.order_followup"):
        _run_stage1(loop, bars=_bars(n=_AT_ENTRY))

    assert _pending(loop), "前提：记录确实写成功了"
    assert not [r for r in caplog.records
                if "experience stage-1 failed" in r.getMessage()], (
        "成功写入被报成了失败")


def test_analyze_passes_the_live_exchange_not_the_frozen_one():
    """**回归守卫**：`routes_analyze` 必须把**本次分析的**交易所传下去。

    上面的用例直接调 ``spawn_post_order_followup``，绕过了这一跳 —— 而真机
    那条 ``GATEIO/NVDA`` 恰恰是在**这一跳**丢的：调用方刻意用本次分析的
    symbol/timeframe（注释明写"不能用全局订阅"），交易所却在函数内部从
    冻结的 ``settings.general.last_tradingview_exchange`` 读，两者不同源。

    **断言必须落在那一个调用块上**：早期版本只查 ``"exchange=view_exchange"
    in inspect.getsource(module)``，而该串在文件里出现 3 次（别的调用点早就在
    传），删掉出问题的那一处照样绿 —— 典型的「看起来测到了、其实没测到」。
    """
    import inspect
    import re

    from web.api import routes_analyze

    src = inspect.getsource(routes_analyze)
    calls = re.findall(r"spawn_post_order_followup\((.*?)\n            \)",
                       src, re.S)
    assert calls, "找不到 spawn_post_order_followup 的调用块"
    assert any("exchange=" in block for block in calls), (
        "调用点没有把本次分析的交易所透传下去")


# ── 取不到数：必须可见、必须退避 ────────────────────────────────────────────

def test_backoff_grows_and_caps():
    """取不到数要**指数退避**，不能每轮都去撞上游。

    真机上一条 `GATEIO/NVDA` 记录累计失败 **335 次** —— 调度器每轮都拿它去连
    一次 TradingView，永远失败、永远重试。既浪费上游配额，也让「失败次数」这个
    本该报警的信号淹没在噪声里。
    """
    from web.api.experience_verifier import BACKOFF_MAX_S, _backoff_seconds

    assert _backoff_seconds(0) == 0, "没失败过不该退避"
    assert _backoff_seconds(1) < _backoff_seconds(2) < _backoff_seconds(3), "必须递增"
    assert _backoff_seconds(99) == BACKOFF_MAX_S, "必须封顶，否则永远不再重试"


def test_no_data_records_reason_and_is_visible():
    """失败原因必须落库 —— 界面靠它告诉用户「为什么一直没结算」。"""
    from pa_agent.storage.db import get_hub
    from pa_agent.storage.experience_repo import upsert_entry
    from web.api import experience_verifier as ev

    upsert_entry({"symbol": "NVDA", "exchange": "NASDAQ", "timeframe": "1h"},
                 entry_id="admin_nd", cycle_position="trending_tr",
                 status="pending", symbol="NVDA", timeframe="1h")
    ev._note_no_data("admin_nd", {"symbol": "NVDA"}, __import__("logging").getLogger(),
                     reason="OSError: Network is unreachable")
    row = get_hub().connect().execute(
        "SELECT content_json FROM experience_entries WHERE entry_id='admin_nd'"
    ).fetchone()
    content = json.loads(row[0])
    assert content["_no_data_attempts"] == 1
    assert "Network is unreachable" in content["_last_error"]
    assert content["_last_attempt_ts"] > 0, "退避需要时间戳"


def test_repeated_failures_are_backed_off_not_retried_every_pass():
    """失败过的记录在退避窗口内**不得**再建专用源。"""
    import time

    from web.api import experience_verifier as ev

    made: list[int] = []

    class _W:
        def list_pending(self, limit, user_id=None):
            return [("e1", {"symbol": "NVDA", "exchange": "NASDAQ",
                            "timeframe": "1h", "entry_price": 238.0,
                            # 刚失败过 → 应当被退避挡下
                            "_no_data_attempts": 3,
                            "_last_attempt_ts": time.time()})]

        def finalize(self, *a, **k):
            raise AssertionError("退避中不得结算")

    def _factory():
        made.append(1)
        raise RuntimeError("should not be called")

    s = ev.verify_pending(shared_source=None, source_factory=_factory,
                          settings=None, scope=None, max_dedicated=3,
                          writer=_W())
    assert made == [], "退避窗口内仍然去建了专用源"
    assert s["skipped_backoff"] == 1, f"未计入退避：{s}"


def test_experience_payload_surfaces_the_settle_block_reason(loop):
    """**回归守卫**：`GET /api/experience` 必须把受阻状态与原因透给前端。

    此前它们只存在库里和一行服务端 ERROR 日志里，用户看到的永远是一张写着
    「待验证」的卡片 —— 分不清「还在等 K 线」和「根本取不到数」，于是反复点
    「验证」，真机上同一条记录累计失败 335 次仍无任何提示。
    """
    from fastapi.testclient import TestClient

    from pa_agent.storage.db import get_hub
    from pa_agent.storage.experience_repo import upsert_entry
    from web.api import experience_verifier as ev
    from web.server import app

    upsert_entry({"symbol": "NVDA", "exchange": "NASDAQ", "timeframe": "1h",
                  "summary": "受阻用例", "status": "pending"},
                 entry_id="admin_blocked", cycle_position="trending_tr",
                 status="pending", symbol="NVDA", timeframe="1h")
    for _ in range(ev.MAX_NO_DATA_ATTEMPTS):
        ev._note_no_data("admin_blocked", {}, __import__("logging").getLogger(),
                         reason="OSError: Network is unreachable")

    client = TestClient(app)
    r = client.get("/api/experience", params={"symbol": "NVDA", "timeframe": "1h"})
    if r.status_code in (401, 403):
        pytest.skip("该构建要求鉴权，跳过（字段由 _row_dict 直接保证）")
    assert r.status_code == 200, r.text
    rows = [x for x in r.json().get("entries", []) if x.get("filename") == "admin_blocked"]
    assert rows, f"找不到用例条目：{r.json().get('entries')}"
    row = rows[0]
    assert row["no_data_attempts"] >= ev.MAX_NO_DATA_ATTEMPTS
    assert row["settle_blocked"] is True, "受阻状态必须透出"
    assert "Network is unreachable" in row["settle_error"], "原因必须透出"


# ── 图上标注需要的时间戳（渲染层 bug 的根因）────────────────────────────

def test_settlement_records_the_exit_bar_timestamp(loop):
    """结算必须落下 `resolved_ts_open_ms`（**出场那根 K 线**的开盘时间）。

    **回归守卫**：该字段此前**全仓只有读、没有写** —— `resolve_exit` 只返回
    `exit_index`，`finalize` 也从没接受过这个参数。于是图上的「判定箭头」
    永远没有定位依据，界面上表现为「确认的 K 线上面没有箭头」。

    注意它与 `resolved_ts_ms` 不是一回事：后者是**结算动作**发生的时刻
    （可能是几天之后），前者是**行情上**的那一根。混淆会让箭头指错位置。
    """
    from pa_agent.storage.experience_repo import get_entry

    entry_bars = _bars(n=_AT_ENTRY)
    _run_stage1(loop, bars=entry_bars)
    eid = _pending(loop)[0][0]

    future = _later(extra=10, tp_at=_AT_ENTRY + 5)
    _settle(loop, future, _FakeSource("BTCUSDT", "1h", "GATEIO", future))

    e = get_entry(eid)
    assert e["status"] == "win"
    exit_ms = e.get("resolved_ts_open_ms")
    assert exit_ms, "出场 bar 的时间戳缺失 —— 图上画不出判定箭头"

    # 必须是**入场之后第一根真正触及止盈的那一根**，而不是窗口首尾或占位值。
    #
    # 不要写成「正好是 tp_at 那一根」：上涨趋势下价格在 tp_at 之前就可能穿过
    # TP（本 fixture 就是如此），断言会指向一个根本没成交的 bar —— 那样测试
    # 反而在验证一个假命题。
    anchor = _pending_anchor(entry_bars)
    # **必须升序**：``future`` 是最新在前（生产契约），不排序的话 ``next()``
    # 取到的是最新那根 —— 实测因此把断言指向了 3940 而非真正的成交那根 3340。
    # ``_bars_after()`` 的契约也是 oldest-first。
    after = sorted((b for b in future if b.ts_open > anchor),
                   key=lambda b: b.ts_open)
    first_touch = next(b for b in after if b.high >= 120.0)
    assert exit_ms == first_touch.ts_open, (
        f"判定时间戳 {exit_ms} 不是第一根触及止盈的 bar（{first_touch.ts_open}）")


def test_resolve_exit_reports_exit_bar_ts():
    """纯函数层：`resolve_exit` 必须报出场 bar 的 ts_open。"""
    from pa_agent.records.experience_writer import resolve_exit

    bars = [
        {"ts_open": 1000, "high": 101, "low": 99, "close": 100},
        {"ts_open": 1060, "high": 121, "low": 100, "close": 120},   # 触及止盈
    ]
    info = resolve_exit(bars, entry_price=100.0, take_profit_price=120.0,
                        stop_loss_price=90.0, is_long=True)
    assert info["exit_ts_open_ms"] == 1060
    assert info["exit_index"] == 1

    # 未触价：报到最后一根
    flat = [{"ts_open": 1000 + i * 60, "high": 101, "low": 99, "close": 100}
            for i in range(3)]
    info2 = resolve_exit(flat, entry_price=100.0, take_profit_price=120.0,
                         stop_loss_price=90.0, is_long=True)
    assert info2["exit_ts_open_ms"] == 1000 + 2 * 60


def test_replay_registers_overlays_in_the_shared_state():
    """**回归守卫**：经验回放必须把价格线/marker **登记进** overlay 状态。

    这两处登记各漏过一次，两次都是**视觉验收**抓到的，后端单测全绿：

    - marker：直接 ``series.setMarkers()`` 绕过状态层 → 连点 3 条叠了 3 组箭头
    - 价格线：调了 ``createPriceLine()`` 却从不 ``st.priceLines.push(...)``
      → ``_clearPriceLines()`` 遍历空数组，上一条的线一根都没清，
      价格轴上同时挂着两套入场/止盈/止损（实测 5 个标签）

    这类"忘了登记"无法用后端测试覆盖 —— 它验的是 JS 有没有把对象交还给
    状态层，所以只能对源码做结构断言。
    """
    import pathlib
    import re

    src = (pathlib.Path(__file__).resolve().parents[2]
           / "web" / "static" / "js" / "chart.js").read_text(encoding="utf-8")
    m = re.search(r"function setExperienceReplay\(.*?\n\}\n", src, re.S)
    assert m, "找不到 setExperienceReplay"
    body = m.group(0)

    assert re.search(r"\.priceLines\.push\s*\(", body), \
        "价格线没有登记进 st.priceLines —— 换记录时不会被清除"
    assert "_applyMarkers(series)" in body, \
        "marker 必须走 _applyMarkers，绕过状态层会导致切换记录时旧标记不消失"
    # 单位一致性：from 是毫秒，比较前必须折成秒
    assert re.search(r"fromSec|\bfrom\s*/\s*1000", body), \
        "入场时间(毫秒)与 marker 时间(秒)必须先统一单位再比较"


# ── G1/G2/G5/G6：前端纯逻辑。**必须跑真实源码**，不许在测试里重写一遍 ──────────

def _chart_js() -> str:
    import pathlib

    return (pathlib.Path(__file__).resolve().parents[2]
            / "web" / "static" / "js" / "chart.js").read_text(encoding="utf-8")


def _node(js: str):
    import json
    import subprocess

    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, f"node 执行失败：{out.stderr[:300]}"
    return json.loads(out.stdout.strip())


def _extract(src: str, pattern: str) -> str:
    import re

    m = re.search(pattern, src, re.S)
    assert m, f"源码里找不到：{pattern}"
    return m.group(0)


def test_logical_offset_scales_with_timeframe():
    """G1：视窗定位必须按**实际周期**换算，不能写死小时。

    此前写死 ``/3600``，只在 1h 下正确：5m 会偏 12 倍、15m 偏 4 倍、4h 反向偏
    4 倍，结果被 ``Math.max(0, ...)`` 夹到最左边 —— 定位到错误的区域却毫无报错。
    """
    src = _chart_js()
    # 依赖 TF_SECONDS，一起抽出 —— 单独抽函数会 ReferenceError，而那不是被测行为
    table = _extract(src, r"const TF_SECONDS = \{.*?\};")
    fn = _extract(src, r"function logicalOffsetFrom\(.*?\n\}")
    got = _node(table + "\n" + fn + """
      const D = 5 * 3600;   // 相距 5 小时
      console.log(JSON.stringify({
        '1h': logicalOffsetFrom(D,'1h'), '5m': logicalOffsetFrom(D,'5m'),
        '15m': logicalOffsetFrom(D,'15m'), '4h': logicalOffsetFrom(D,'4h'),
        '1d': logicalOffsetFrom(D,'1d'), '未知': logicalOffsetFrom(D,'7x'),
      }));
    """)
    assert got["1h"] == 5
    assert got["5m"] == 60, "5 小时的 5m bar 应是 60 根，而不是 5"
    assert got["15m"] == 20
    assert got["4h"] == 1, "5 小时的 4h bar 应是 1 根"
    assert got["1d"] == 0
    assert got["未知"] == 5, "未知周期按 1h 兜底"


def test_replay_guards_against_a_different_instrument():
    """G6：标的/周期不符时**必须拒绝绘制**。

    经验库筛选「默认跟随当前订阅」只是界面约定、不是不变量。一旦筛选被改动或
    将来支持跨标的浏览，就会在 A 的图上画出 B 的价格线 —— 看起来毫无破绽，
    却完全错误。宁可什么都不画。

    **跑 chart.js 里的真实函数**：早先版本把逻辑在测试里重写了一遍，于是反向
    验证时改真实实现、测试照样绿 —— 自己测自己，等于没测。
    """
    fn = _extract(_chart_js(), r"function experienceReplayMatches\(.*?\n\}")
    got = _node(fn + """
      console.log(JSON.stringify({
        same:    experienceReplayMatches({symbol:'BTCUSDT',timeframe:'1h'}, 'BTCUSDT', '1h'),
        diffSym: experienceReplayMatches({symbol:'NVDA',   timeframe:'1h'}, 'BTCUSDT', '1h'),
        diffTf:  experienceReplayMatches({symbol:'BTCUSDT',timeframe:'5m'}, 'BTCUSDT', '1h'),
        blank:   experienceReplayMatches({symbol:'',       timeframe:''},    'BTCUSDT', '1h'),
        none:    experienceReplayMatches(null, 'BTCUSDT', '1h'),
      }));
    """)
    assert got["same"] is True
    assert got["diffSym"] is False, "标的不符必须拒绝"
    assert got["diffTf"] is False, "周期不符必须拒绝"
    assert got["blank"] is True, "记录自身缺标的时不拦截（交给上层）"
    assert got["none"] is False


def test_marker_ownership_is_unified():
    """G5：marker 归属标记**必须只有一种**，否则清理必然漏。

    此前有三套字段名混在同一个 ``st.markers`` 数组里：seq 用 ``_isSeq``、
    经验回放用 ``__exp``、方向箭头用 ``_isDirection``。只清其中一种时另外两种
    必然残留 —— 「恰好互补」不是设计，是运气。

    **只查代码、不查注释**：注释里保留旧名是有意的，那段文字记录了「为什么要
    统一归属标记」，删掉就丢了这次改动的原因。
    """
    raw = _chart_js()
    src = "\n".join(l.split("//")[0] for l in raw.splitlines())
    for legacy in ("_isSeq", "_isDirection", "__exp"):
        assert legacy not in src, f"旧的 {legacy} 标记仍在代码里使用"
    made = {k: src.count(f"__src: MARKER_SRC.{k}") for k in ("SEQ", "DIR", "EXP")}
    assert all(v >= 1 for v in made.values()), f"有 marker 没标归属：{made}"
    assert src.count("_dropMarkers(st") >= 3, \
        "每类 marker 的清理都必须走 _dropMarkers，不能各写各的 filter"


def test_symbol_switch_clears_experience_overlay():
    """G2：切换品种必须清掉经验叠加层。

    ``loadBars() → applyBarsToChart()`` 全程不碰 overlay，而价格线/图例/箭头绑
    的是**上一个标的**的价位与时间 —— 实测切到 NVDA 后图例仍写着
    「BTCUSDT 1h · 入场 82709」。指标会清、叠加层不会。
    """
    import pathlib
    import re

    src = (pathlib.Path(__file__).resolve().parents[2]
           / "web" / "static" / "js" / "app.js").read_text(encoding="utf-8")
    body = re.search(r"async function applySubscribe\(.*?\n\}", src, re.S)
    assert body, "找不到 applySubscribe"
    b = body.group(0)
    # 断言**真的调用**，不是"标识符出现过"。只查标识符时，把
    # `window.clearExperienceReplay(candleSeries)` 换成空操作、只留下
    # `typeof window.clearExperienceReplay === 'function'` 那行守卫，测试照样绿。
    code = "\n".join(l.split("//")[0] for l in b.splitlines())
    assert "window.clearExperienceReplay(candleSeries)" in code, \
        "切品种没有真正调用 clearExperienceReplay"
    assert re.search(r"\bclearOverlays\(candleSeries\)", code), \
        "切品种没有真正调用 clearOverlays"
    # 两处都必须在切换**之前**（否则新 K 线先到、旧叠加层后清，会有闪一下）
    i_exp = code.index("window.clearExperienceReplay(candleSeries)")
    i_bars = code.find("loadBars(")
    assert i_exp < i_bars, "清理必须早于重载 K 线，否则会闪一帧旧叠加层"
    # 叠加层清空后画面就是新标的的实时行情，模式必须跟着回到实时 —— 否则
    # 副标还挂着「经验回放 · <旧标的>」而图上是新标的，且 replay 已停轮询、图会冻住。
    assert "isExperienceReplay" in code, "切品种未退出经验回放模式"
    assert re.search(r"if \(isExperienceReplay\)[\s\S]{0,200}setDataMode\('live'\)", code), \
        "切品种后没有把模式切回实时"


def test_viewport_range_is_absolute_not_relative():
    """点经验记录后 K 线必须跳到入场点附近，而不是夹到最左边。

    `setVisibleLogicalRange` 的索引是**从最老那根算起的绝对位置**；
    `logicalOffsetFrom` 给的是**相对最新那根**的偏移（历史记录为负）。
    此前直接 `Math.max(0, off - 10)` —— 48 根前的记录 off = -48，
    `from` 被夹成 0，视窗跳到最老的 80 根，入场点完全不在视野里。
    """
    src = _chart_js()
    table = _extract(src, r"const TF_SECONDS = \{.*?\};")
    helper = _extract(src, r"function logicalOffsetFrom\(.*?\n\}")
    fn = _extract(src, r"function experienceViewportRange\(.*?\n\}")
    got = _node(table + "\n" + helper + "\n" + fn + """
      const n = 300;
      const newest = 1791590400;                 // 最新那根的秒
      const anchor = newest - 48 * 3600;         // 48 根（1h）之前
      console.log(JSON.stringify({
        '1h_48根前': experienceViewportRange(anchor, newest, n, '1h'),
        '4小时_按5m': experienceViewportRange(newest - 4 * 3600, newest, n, '5m'),
        '锚点在范围外': experienceViewportRange(newest - 400 * 3600, newest, n, '1h'),
        '无锚点': experienceViewportRange(0, newest, n, '1h'),
        '判定在入场后40根': experienceViewportRange(newest - 100 * 3600, newest, n, '1h', newest - 60 * 3600),
      }));
    """)
    r = got["1h_48根前"]
    # 用相对偏移时 48 根前的记录算出 -48 → 越界 → 返回 None。这条断言必须带
    # 原因，否则反向验证时看到的是「NoneType 不可下标」，看不出为什么错。
    assert r is not None, \
        "锚点被算成负索引 → 函数返回 None —— 说明用的是相对偏移而不是绝对索引"
    assert r["idx"] == 251, f"绝对索引应是 299-48=251，实际 {r['idx']}"
    assert r["from"] == 241 and r["to"] == 281
    # 这条才是被测行为：写死相对偏移时 from 被夹成 0，画面跳到最老的 80 根
    assert r["from"] > 0, "from 被夹到 0 —— 视窗跳到最左边，入场点不在视野里"

    # 周期必须真的参与换算
    r5 = got["4小时_按5m"]
    assert r5["idx"] == 299 - 48, "4 小时的 5m bar 是 48 根，不是 4 根"

    # 锚点落在数据范围外：不硬夹到边界（会退化成两三根超宽 K 线）
    assert got["锚点在范围外"] is None
    assert got["无锚点"] is None

    # 判定发生在几十根之后时，视窗必须把它一起装进来 —— 否则箭头在视野外，
    # 用户看到入场箭头却看不到结论
    r100 = got["判定在入场后40根"]
    assert r100["idx"] == 199
    # 判定那根在 idx 239 —— 只按入场点画固定宽度（199+30=229）就把它留在视野外
    assert r100["to"] >= 239, f"判定那根（idx 239）没被装进视窗，to={r100['to']}"
    assert r100["from"] == 189


def test_app_calls_viewport_range_with_bar_count():
    """app.js 必须真的调用它并把 bar 数传进去 —— 只查标识符不算。"""
    import pathlib
    import re

    src = (pathlib.Path(__file__).resolve().parents[2]
           / "web" / "static" / "js" / "app.js").read_text(encoding="utf-8")
    m = re.search(r"const anchor = Number\(rec\.entry_ts_open_ms \|\| 0\);[\s\S]{0,900}?\n          \}", src)
    assert m, "找不到经验回放的视窗定位代码块"
    code = "\n".join(l.split("//")[0] for l in m.group(0).splitlines())
    assert "window.experienceViewportRange(" in code, "没有调用视窗函数"
    assert "barCount" in code, "没把 bar 数传进去 —— 没有 bar 数就算不出绝对索引"
    assert "setVisibleLogicalRange" in code, "没有真正设置视窗"
    # 旧的错误写法：把相对偏移当绝对索引
    assert "Math.max(0, off - 10)" not in code, "仍在用相对偏移当绝对索引"


def test_win_and_loss_arrow_drawn_on_resolved_bar():
    """判定那根 K 线必须有箭头 —— 跑真实 `setExperienceReplay`，只桩协作者。

    这条抓的是「毫秒当秒用」：`_hasBarAt` 收到的是秒，如果调用点把毫秒传进去
    （1790870400000 vs 1790870400），`bars.has(sec)` 选不中，marker 被静默丢弃，
    图上就没有箭头。后端单测验的是「库里有这个字段」，看不出图上有没有箭头。
    """
    src = _chart_js()
    fn = _extract(src, r"function setExperienceReplay\(.*?\n\}")
    harness = """
    const MARKER_SRC = {SEQ:'seq', EXP:'exp', DIR:'dir'};
    const state = {markers: [], priceLines: []};
    function _getOverlayState() { return state; }
    function _dropMarkers(st, s) { return st.markers.filter(m => m.__src !== s); }
    function _keepOnlyMarkers(st, s) { return st.markers.filter(m => m.__src === s); }
    function _applyMarkers() {}
    function _clearPriceLines() {}
    function clearTradeLegend() {}
    function clearExperienceLegend() {}
    function _renderExperienceLegend(e, l, il, d, em, xm, er, xr) {
        global.__legend = {entryMarked: em, exitMarked: xm, entryReason: er, exitReason: xr};
    }
    const bars = new Set();                       // 真实 bar（秒）
    function _hasBarAt(series, sec) { return bars.has(sec); }
    """
    got = _node(harness + fn + """
      const out = [];
      for (const rec of [
        {status:'loss', entry_ts_open_ms:1791561600000, resolved_ts_open_ms:1791568800000},
        {status:'win',  entry_ts_open_ms:1791401400000, resolved_ts_open_ms:1791466200000},
        {status:'loss', entry_ts_open_ms:1791315000000, resolved_ts_open_ms:0},
      ]) {
        state.markers = [];
        bars.clear();
        for (const ms of [rec.entry_ts_open_ms, rec.resolved_ts_open_ms]) {
          if (ms > 0) bars.add(Math.floor(ms / 1000));
        }
        setExperienceReplay({createPriceLine: () => ({})}, rec);
        out.push({status: rec.status,
                  markers: state.markers.map(m => ({t: m.time, shape: m.shape, src: m.__src})),
                  legend: global.__legend});
      }
      console.log(JSON.stringify(out));
    """)

    loss, win, noanchor = got
    assert len(loss["markers"]) == 2, "亏损记录只画了入场箭头，判定那根没有箭头"
    assert loss["markers"][1]["shape"] == "arrowDown", "亏损判定箭头方向不对"
    assert loss["markers"][1]["t"] == 1791568800, "判定箭头指的不是出场那根"
    assert loss["markers"][0]["src"] == "exp", "marker 必须归属经验回放，否则清不干净"

    assert len(win["markers"]) == 2, "盈利记录只画了入场箭头"
    assert win["markers"][1]["shape"] == "arrowUp", "盈利判定箭头方向不对"

    # 「字段为空」和「不在窗口内」是两件事，图例必须说清楚是哪一种
    assert noanchor["legend"]["exitMarked"] is False
    assert "没有判定 K 线锚点" in noanchor["legend"]["exitReason"], \
        "字段为空却报「不在当前范围内」—— 用户会以为数据在、只是没画"
