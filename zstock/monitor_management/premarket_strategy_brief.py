"""盘前 AI 用的策略摘要：从 strategy_params SSOT 生成，避免模型不知道红灯/影子仓语义。"""

from __future__ import annotations

from typing import Any, Dict, List

from zstock.common.book_codes import BOND, BOND30, GOLD, INDEX_CODE
from zstock.common.config.strategy_config import load_strategy_params
from zstock.common.utils.common_utils import normalize_code


def _holding_label(code: str) -> str:
    c = normalize_code(code).split(".")[0]
    known = {
        normalize_code(BOND30).split(".")[0]: "30年国债ETF(511090)",
        normalize_code(BOND).split(".")[0]: "10年国债ETF(511260)",
        normalize_code(GOLD).split(".")[0]: "黄金ETF(518880)",
        "512800": "银行ETF(512800)",
        INDEX_CODE: "沪深300指数(399300)",
    }
    return known.get(c, c)


def describe_holdings_for_ai(holdings: List[Dict[str, Any]]) -> List[str]:
    lines: List[str] = []
    for h in holdings or []:
        code = str(h.get("code") or "")
        if not code:
            continue
        w = float(h.get("weight") or 0)
        pct = w * 100 if w <= 1.0 else w
        lines.append(f"- {code} ({_holding_label(code)}) 目标权重 {pct:.1f}%")
    return lines or ["- （空仓）"]


def build_strategy_brief() -> str:
    """给 LLM 的固定策略上下文（每日相同，来自配置）。"""
    params = load_strategy_params()
    book = params.get("book_regime") or {}
    idx = str(book.get("index_code") or INDEX_CODE)
    lines = [
        "## 策略核心（智股 ZStock，与夜跑/影子账同源）",
        "",
        "### 市场灯（M1）",
        f"- 基准：指数 {idx} 收盘价相对 120 日均线距离；连续 5 个交易日确认后才换灯。",
        "- **绿灯 attack**：允许股票截面 + 行业 ETF 按预算进攻。",
        "- **黄灯 neutral**：股票/ETF 按灯×风格公式缩仓，其余低波填充。",
        "- **红灯 defense**：**清仓股票与行业 ETF**，目标仓以低波为主：",
        "  30年国债 35% + 10年国债 35% + 剩余 30% 优先黄金，否则在银行/两只国债间分配。",
        "",
        "### 影子账含义",
        "- `trade_date`：今天实盘要执行的标签日（09:25 早盘读 shadow/{今天}.json）。",
        "- `signal_trade_date`：昨晚选股用的**行情截止日**；应不落后全市场最新行情日，否则 09:25 会拒绝下单。",
        "- 持仓是 **code + weight**，09:25 按影子目标对券商持仓调仓；盘中浮盈保护、14:00 撤挂、14:56 避险为独立任务。",
        "",
        "### 今日盘前你必须对照检查",
        "1. 灯色 + book_state + regime 与目标持仓是否一致（红灯却重仓个股 = 异常；红灯全债基 = 符合防守）。",
        "2. signal_trade_date 是否等于或仅慢 1 个交易日于昨晚成功夜跑；日志里更早的 ERROR 可能是白天手动重跑残留。",
        "3. 夜跑调度 last_status=ok 且存在当天影子文件，比日志堆里的历史 Traceback 更关键。",
        "4. 09:25 前 QMT HTTP 桥可用；09:30 首拍会核对 9:25 委托是否进柜台。",
        "5. 快讯仅作背景，勿用盘中重复快讯替代系统/影子账事实。",
        "",
    ]
    return "\n".join(lines)


def expected_posture_hint(
    market_grade: str | None,
    book_state: str | None,
    holdings: List[Dict[str, Any]],
) -> str:
    """规则层一句话提示，帮助模型对齐策略。"""
    grade = str(market_grade or "").lower()
    state = str(book_state or "").lower()
    codes = {normalize_code(str(h.get("code") or "")).split(".")[0] for h in (holdings or [])}
    bondish = {"511090", "511260", "511010", "518880", "511520"}
    has_equity = any(c and c not in bondish and not c.startswith("399") for c in codes if c)

    if grade == "red" or state == "defense":
        if has_equity:
            return "⚠️ 红灯/防守态但影子含股票或股票型 ETF，请重点判断是否为脏数据或夜跑异常。"
        if codes and codes <= bondish:
            return "红灯防守：目标以国债/黄金等低波为主，与策略一致。"
        return "红灯防守：预期低波填充；若空仓请结合夜跑是否成功。"
    if grade == "green" or state == "attack":
        return "绿灯进攻：可出现股票截面 + 行业 ETF；确认权重加总与 sleeve 预算合理。"
    return "黄灯中性：股票/ETF 预算受限，低波占比可能升高；对照权重是否匹配。"
