"""
stockdb 行情与资金流。

本地库默认 127.0.0.1:7899，SDK 在 D:\\stockdb\\pybao（stock_sdk.py）。
日线、分钟线走 rd.get_data，一次可传代码列表。
资金流走本地 rd.get(\"资金流\", code, YYYYMMDD).do()（见 a.123128.xyz 文档「股票资金流向【本地批量】」）。
本地净额单位是元，这里换算成万元，与现有因子落库约定一致。
不要用远端 get_money_flow（会打到 8.138.x:12328）。

数据更新不是查询接口。官方客户端是 D:\\stockdb\\数据更新.exe（GUI，v0.3.5）：
读 sync_url.txt，按 .sync_manifest.json 从数据源拉增量，结束后请求
http://127.0.0.1:7899/?cmd=reload&t= 。update_data() 用来代替手动双击。

现金流量表 cash_flow 不是这里的资金流。
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

from zstock.common.utils.common_utils import WAN_TO_YUAN, normalize_code, normalize_date

logger = logging.getLogger(__name__)

_DEFAULT_PYBAO = os.environ.get("STOCKDB_PYBAO", r"D:\stockdb\pybao")
_DEFAULT_STOCKDB_DIR = os.environ.get("STOCKDB_DIR", r"D:\stockdb")
_UPDATER_EXE_NAME = "数据更新.exe"
# 部分安装包里 GUI 标题/任务管理器显示为 stockdb.exe，实为同一步的更新客户端子进程。
_UPDATER_ORPHAN_IMAGES = (_UPDATER_EXE_NAME,)
_EXTRA_ORPHAN_IMAGE = os.environ.get("STOCKDB_EXTRA_ORPHAN_EXE", "").strip()
_MANIFEST_NAME = ".sync_manifest.json"
_FLOW_WORKERS = int(os.environ.get("STOCKDB_FLOW_WORKERS", "8"))
_RUN_AT_RE = re.compile(r"^(?:\d{4}|\d{6}|\d{2}:\d{2}|\d{2}:\d{2}:\d{2})$")

_BAR_FIELDS = {
    "date": "trade_date",
    "trade_date": "trade_date",
    "datetime": "trade_date",
    "time": "trade_date",
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",
    "vol": "volume",
    "amount": "amount",
    "money": "amount",
    "pre_close": "pre_close",
    "pct_chg": "pct_chg",
    "amplitude": "amplitude",
    "turnover": "turnover",
    "float_share": "float_share",
}


def _normalize_bar_timestamp(value) -> str:
    """日线 → YYYY-MM-DD；分钟线 → YYYY-MM-DD HH:MM:SS。

    stockdb 分钟线 date 常见为 int/str：20260916093500。
    """
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        try:
            # pandas/Timestamp / datetime
            if getattr(value, "hour", None) is not None or " " in str(value):
                return value.strftime("%Y-%m-%d %H:%M:%S")
            return value.strftime("%Y-%m-%d")
        except Exception:
            pass
    digits = "".join(ch for ch in str(value).strip() if ch.isdigit())
    if len(digits) >= 14:
        return (
            f"{digits[:4]}-{digits[4:6]}-{digits[6:8]} "
            f"{digits[8:10]}:{digits[10:12]}:{digits[12:14]}"
        )
    if len(digits) == 12:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]} {digits[8:10]}:{digits[10:12]}:00"
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return normalize_date(str(value))



class StockDbError(RuntimeError):
    """stockdb 不可用或返回了业务错误。"""


class StockDbClient:
    """stock_sdk 的薄封装。sdk 可注入，便于测试。"""

    def __init__(
        self,
        pybao_dir: Optional[str] = None,
        host: str = "127.0.0.1",
        port: int = 7899,
        sdk=None,
    ):
        self.pybao_dir = pybao_dir or _DEFAULT_PYBAO
        self.host = host
        self.port = port
        self._sdk = sdk
        self._ready = sdk is not None

    def connect(self) -> bool:
        if self._sdk is None:
            self._sdk = _load_sdk(self.pybao_dir)
        init = getattr(self._sdk, "init", None)
        if init is not None:
            init(host=self.host, port=self.port)
        self._ready = True
        logger.info("stockdb 已配置: %s:%s sdk=%s", self.host, self.port, self.pybao_dir)
        return True

    def _require(self):
        if not self._ready or self._sdk is None:
            raise StockDbError("stockdb 未连接，请先调用 connect()")
        return self._sdk

    def get_bars(
        self,
        codes: Sequence[str],
        start: str,
        end: str,
        frequency: str = "1d",
        fq: str = "qfq",
    ) -> Dict[str, pd.DataFrame]:
        """批量 K 线。返回 {6位代码: DataFrame}，列含 trade_date/open/high/low/close/volume。"""
        from zstock.common.utils.common_utils import is_index_code

        sdk = self._require()
        symbols = [normalize_code(code) for code in codes if normalize_code(code)]
        if not symbols:
            return {}
        # 本地 stockdb 多码一次 get_data 常返回空 list；单码稳定。
        # 因此按单码拉取，再拼结果（同步层仍可按批切股票列表）。
        out: Dict[str, pd.DataFrame] = {}
        start_c = _compact_date(start)
        end_c = _compact_date(end)
        for code in symbols:
            if is_index_code(code):
                # 2026-12-08 查实：rd.get_data 对指数代码（399300 这类）
                # 一直返回空 list，不是今天才断的——sync_ohlcv.py 的指数
                # 同步从 2026-09-18 起就已经取不到数据，静默跳过（见那边
                # "指数无数据，不用 ETF 外推收盘"的日志），期间有一次不在
                # 代码库里的人工/临时操作用 510300 ETF 代理值回填了缺口，
                # 和真实指数点位有 0.1~0.3% 的系统性偏差。
                # 指数要用 sdk.get_price + 交易所后缀（sdk.normalize_code
                # 查到的 "399300.XSHE"）才能取到数据，和个股走的 rd.get_data
                # 是两条不同接口，这里按代码类型分流，个股路径完全不变。
                out[code] = _index_bars_frame(sdk, code, start, end, frequency)
                continue
            # 一律取原始价。接口自带的 fq="qfq" 会把最近除权日之前的价格统一除以
            # 「上市以来累计因子」，除权后近期价格直接错一个数量级，不能用。
            raw = sdk.rd.get_data(
                [code],
                start=start_c,
                end=end_c,
                frequency=frequency,
                fq="none",
                as_df=False,
            )
            grouped = _group_bars(raw, [code])
            frame = _drop_suspended_placeholders(
                _bars_frame(code, grouped.get(code) or []), daily=frequency == "1d"
            )
            frame = _fix_volume_overflow(frame)
            if fq == "qfq" and not frame.empty:
                frame = _apply_ratio_adjustment(
                    frame, self._adjust_ratios(code, start), daily=frequency == "1d"
                )
            out[code] = frame
        return out

    def _adjust_ratios(self, code: str, start: str) -> List[tuple]:
        """start 起的除权比例 [(YYYY-MM-DD, ratio)]：该日之前的价格乘 ratio。"""
        sdk = self._require()
        fetch_from = (
            datetime.strptime(normalize_date(start), "%Y-%m-%d") - timedelta(days=60)
        ).strftime("%Y%m%d")
        raw = sdk.rd.get_data(
            [code],
            start=fetch_from,
            end=datetime.now().strftime("%Y%m%d"),
            frequency="1d",
            fq="none",
            as_df=False,
        )
        bars = _group_bars(raw, [code]).get(code) or []
        events: Dict[str, dict] = {}
        if callable(getattr(sdk.rd, "get", None)):
            for item in sdk.rd.get("复权", code).do() or []:
                if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], dict):
                    events[str(item[0]).split(":")[-1]] = item[1]
        return ex_right_ratios(bars, events)

    def get_billboard_list(self, start: str, end: str) -> List[dict]:
        """龙虎榜：全市场区间内所有上榜记录（stock_list=None 不限股票）。

        2026-12-09 实测：SDK 返回的是 list[dict]，不是官方文档宣称的
        pandas.DataFrame；也走远程接口（不是 127.0.0.1:7899 本地服务），
        延迟可能明显高于本地资金流/K线接口。这里不假设返回类型，是
        list[dict] 就按原样返回，是 DataFrame 就转成同样的结构，其它类型
        直接报错，不猜测字段含义。

        2026-12-16：新版 stock_sdk（本地版）已移除 get_billboard_list，
        且本地 rd 库无龙虎榜表。改走 akshare/东方财富降级（字段映射见
        _billboard_list_akshare），保持返回结构不变，调用方无需改动。
        """
        sdk = self._require()
        fn = getattr(sdk, "get_billboard_list", None)
        if fn is None:
            return _billboard_list_akshare(start, end)
        raw = fn(stock_list=None, start_date=start, end_date=end)
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict)]
        to_dict = getattr(raw, "to_dict", None)
        if callable(to_dict):
            return list(to_dict(orient="records"))
        raise StockDbError(f"get_billboard_list 返回了未预期的类型: {type(raw)!r}")

    def get_sector_rows(self) -> List[dict]:
        """板块与成分股全量快照（stockdb 本地表 `板块`）。

        本机 pybao 的 `bk` / BoardIndex 用 `rd.get("板块*")` 取板块索引，
        而本地库实际表名为 `板块`、键形如 `板块:申万二级_电力:801740.SL`，
        `get("板块*")` 返回空列表。这里按实际表名 `rd.get("板块", "*")` 读取，
        把 SDK 版本差异收敛在这一处，供 sync_sector.py 复用。

        返回 list[dict]，每条含 code/name/category/type/group/symbols 及原始
        key。该表是当前快照，没有 trade_date 历史时点。
        """
        sdk = self._require()
        rd = getattr(sdk, "rd", None)
        if rd is None:
            raise StockDbError("stock_sdk 无 rd，无法读取板块表")
        raw = rd.get("板块", "*").do()
        if not raw:
            return []
        rows: List[dict] = []
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], dict):
                rows.append({"key": str(item[0]), **item[1]})
            elif isinstance(item, dict):
                rows.append(dict(item))
        return rows

    def get_money_flow(
        self,
        codes: Sequence[str],
        start: str,
        end: str,
    ) -> Dict[str, pd.DataFrame]:
        """本地批量资金流。返回 main_net / xl_net 等，单位万元。"""
        sdk = self._require()
        rd = getattr(sdk, "rd", None)
        if rd is None:
            raise StockDbError("stock_sdk 无 rd，无法读本地资金流")
        symbols = [normalize_code(code) for code in codes if normalize_code(code)]
        if not symbols:
            return {}
        days = _trade_days(sdk, start, end)
        if not days:
            return {code: _empty_flow() for code in symbols}

        frames: Dict[str, List[dict]] = {code: [] for code in symbols}
        tasks = [(code, day) for code in symbols for day in days]
        workers = max(1, min(_FLOW_WORKERS, len(tasks)))

        def _one(code: str, day: str):
            raw = rd.get("资金流", code, day).do()
            if not raw:
                return code, None
            if isinstance(raw, dict) and raw.get("error"):
                raise StockDbError(str(raw["error"]))
            if isinstance(raw, list):
                return code, [_local_flow_row(code, row) for row in raw if isinstance(row, dict)]
            if isinstance(raw, dict):
                return code, [_local_flow_row(code, raw)]
            return code, None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_one, code, day) for code, day in tasks]
            for fut in as_completed(futures):
                code, rows = fut.result()
                if rows:
                    frames[code].extend(rows)

        out: Dict[str, pd.DataFrame] = {}
        for code, rows in frames.items():
            if not rows:
                out[code] = _empty_flow()
                continue
            frame = pd.DataFrame(rows)
            if "trade_date" in frame.columns:
                frame = frame.drop_duplicates(subset=["trade_date"], keep="last")
                frame = frame.sort_values("trade_date").reset_index(drop=True)
            out[code] = frame
        return out

    def update_data(self, **kwargs) -> dict:
        """拉取最新行情文件。stockdb 目录默认取 pybao 的上一级。"""
        if not kwargs.get("stockdb_dir"):
            kwargs["stockdb_dir"] = os.path.dirname(os.path.abspath(self.pybao_dir))
        return update_data(**kwargs)


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except Exception as e:
            logger.error("taskkill pid=%s 失败: %s", proc.pid, e)
            try:
                proc.kill()
            except Exception:
                pass
    else:
        proc.kill()
    try:
        proc.wait(timeout=30)
    except Exception:
        pass


def _manifest_mtime(path: str) -> Optional[float]:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _manifest_path(stockdb_dir: str) -> str:
    """返回数据更新.exe 真正写入的 manifest 路径。

    官方客户端工作目录是 D:\\stockdb，但库文件/增量 manifest 实际落在
    data/ 或 data1/ 子目录（取决于客户端版本，本机是 data1/）。旧代码只查
    根目录，这跟本机布局不符——manifest 变化检测形同虚设：程序其实同步成功
    并写了 data1/.sync_manifest.json，夜跑却因"看不到变化 + 退出码 1"误判失败、
    连带跳过影子账。这里按候选顺序取 mtime 最新的存在文件；全都不存在时回退
    到根目录路径（兼容旧布局与测试）。
    """
    candidates = [
        os.path.join(stockdb_dir, _MANIFEST_NAME),
        os.path.join(stockdb_dir, "data", _MANIFEST_NAME),
        os.path.join(stockdb_dir, "data1", _MANIFEST_NAME),
    ]
    existing = [(p, _manifest_mtime(p)) for p in candidates]
    existing = [(p, m) for p, m in existing if m is not None]
    if not existing:
        return candidates[0]
    return max(existing, key=lambda pm: pm[1])[0]


def _data_activity_mtime(stockdb_dir: str) -> Optional[float]:
    """数据目录（data1/data）里最近一次文件写入的 mtime。

    数据更新.exe 同步时先分块下载/写入大量 .ldb（含 *.part 分块文件），等全部
    写完最后才更新 .sync_manifest.json。manifest 未变不代表客户端在空转：
    只看 manifest 会在同步进行到一半时（>90s）把客户端误杀（2026-12-29 18:00
    事故：同步到 90s 时正分块下载 011974.ldb，manifest 尚未写，被 no-change
    规则强杀，留下 7 个 .part 文件、本地库无当日日线、18:00 任务判失败）。
    """
    latest: Optional[float] = None
    for sub in ("data1", "data"):
        try:
            entries = os.scandir(os.path.join(stockdb_dir, sub))
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if not entry.is_file():
                        continue
                    m = entry.stat().st_mtime
                except OSError:
                    continue
                if latest is None or m > latest:
                    latest = m
    return latest


def _process_has_active_conn(pid: int) -> bool:
    """进程是否有非回环 ESTABLISHED 的 TCP 连接（同步在等上游响应也算活动）。

    2026-12-29 18:47-18:54 实测：文件下载完后数据更新.exe 仍会长时间等上游
    响应/重试（期间 data1 无任何写入），但进程与远端保持连接；这时不能当成
    「库已最新、GUI 空转」杀掉。非 Windows 或查询失败一律按无活动处理。
    """
    if os.name != "nt":
        return False
    try:
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        return False
    text = (proc.stdout or b"").decode("mbcs", errors="ignore")
    pid_text = str(pid)
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[-1] != pid_text:
            continue
        if parts[3] == "ESTABLISHED" and not parts[2].startswith("127."):
            return True
    return False


# manifest 未变化、数据目录无写入、进程也无网络连接，持续这么久才认定为空转。
# 2026-12-29 实测一次正常同步：18:00:07 启动 → 18:00:51 起写文件 → 18:01:09 后
# 长时间等着上游响应/重试 → 18:54 才写 manifest，全程近 5 分钟无文件写入；
# 旧的 90s 硬阈值会把正在同步的客户端提前杀掉（18:00 任务因此失败）。
_NO_CHANGE_KILL_SECONDS = 480.0


def _wait_updater_process(
    proc: subprocess.Popen,
    *,
    stockdb_dir: str,
    timeout: Optional[float],
    kill_on_timeout: bool,
    idle_close_seconds: float,
) -> dict:
    """等数据更新客户端退出；GUI 同步完不关窗口时用 manifest 稳定判断后强杀。"""
    manifest = _manifest_path(stockdb_dir)
    start_mtime = _manifest_mtime(manifest)
    last_mtime = start_mtime
    seen_change = False
    stable_since = time.time()
    started = stable_since
    deadline = time.time() + timeout if timeout is not None else None
    poll_s = 2.0
    no_change_kill = max(float(idle_close_seconds), _NO_CHANGE_KILL_SECONDS)
    # manifest 未更新时不能只看"启动后多久"：同步过程中 data1 一直有文件写入
    # （.ldb 落盘 / .part 分块），有写入活动或有远端连接就说明客户端还在干活。
    last_activity_mtime = _data_activity_mtime(stockdb_dir)
    last_activity_at = started

    while True:
        rc = proc.poll()
        if rc is not None:
            # 进程自行退出：记录本次运行期间 manifest 是否真的被更新过。
            # 数据更新.exe 是 GUI，正常同步完自行退出时退出码常为 1（尤其库已
            # 最新/周末无增量），退出码本身不可靠；manifest mtime 变化才是
            # "确实拉到了数据并写了本地库"的可信证据，交给上层判定成败。
            end_mtime = _manifest_mtime(manifest)
            manifest_updated = (
                end_mtime is not None
                and start_mtime is not None
                and end_mtime != start_mtime
            ) or seen_change
            return {
                "running": False,
                "returncode": rc,
                "closed_after_idle": False,
                "manifest_updated": bool(manifest_updated),
            }

        now = time.time()
        if deadline is not None and now >= deadline:
            logger.error("数据更新超时 pid=%s（仍在运行=%s）", proc.pid, kill_on_timeout)
            if kill_on_timeout:
                _kill_process_tree(proc)
                return {
                    "running": False,
                    "returncode": proc.returncode,
                    "killed": True,
                    "closed_after_idle": False,
                }
            return {"running": True, "returncode": None, "closed_after_idle": False}

        mtime = _manifest_mtime(manifest)
        if mtime is not None and start_mtime is not None and mtime != start_mtime:
            seen_change = True
        if mtime != last_mtime:
            last_mtime = mtime
            stable_since = now
        elif seen_change and idle_close_seconds > 0 and (now - stable_since) >= idle_close_seconds:
            logger.info(
                "数据更新 manifest 已稳定 %.0fs，进程 pid=%s 仍未退出，结束客户端以便夜跑继续",
                idle_close_seconds,
                proc.pid,
            )
            _kill_process_tree(proc)
            return {
                "running": False,
                "returncode": proc.returncode,
                "closed_after_idle": True,
            }
        else:
            activity_mtime = _data_activity_mtime(stockdb_dir)
            if activity_mtime is not None and activity_mtime != last_activity_mtime:
                last_activity_mtime = activity_mtime
                last_activity_at = now
            elif _process_has_active_conn(proc.pid):
                last_activity_at = now
            if not seen_change and (now - last_activity_at) >= no_change_kill:
                logger.info(
                    "数据更新已运行 %.0fs 且 %.0fs 内 manifest、数据目录、网络连接均无活动"
                    "（可能库已最新），结束未退出的客户端 pid=%s",
                    now - started,
                    now - last_activity_at,
                    proc.pid,
                )
                _kill_process_tree(proc)
                return {
                    "running": False,
                    "returncode": proc.returncode,
                    "closed_after_idle": True,
                }

        time.sleep(poll_s)


def update_data(
    stockdb_dir: Optional[str] = None,
    *,
    run_at: Optional[str] = None,
    source_url: Optional[str] = None,
    threads: Optional[int] = None,
    retries: Optional[int] = None,
    secret: Optional[str] = None,
    verbose_ip: bool = False,
    no_keep_old: bool = False,
    wait: bool = True,
    timeout: Optional[float] = None,
    kill_on_timeout: bool = False,
    idle_close_seconds: Optional[float] = None,
) -> dict:
    """启动官方数据更新客户端，代替手动双击 数据更新.exe。

    这个程序是同步客户端，不是 HTTP 服务。它读取同目录 sync_url.txt
    （也可用 source_url / --url 覆盖），下载有变化的库文件，再通知本机
    stockdb 执行 /?cmd=reload。

    run_at 对应 -run，格式 HHMM、HH:MM、HHMMSS 或 HH:MM:SS，进程会停到下次同步。
    wait=False 时立即返回 pid，窗口自己跑完。
    夜跑默认 timeout=300（5 分钟），超时且 kill_on_timeout=True 时会结束进程树。
    Windows 上 manifest 稳定 idle_close_seconds 后也会主动结束未退出的 GUI。
    """
    directory = stockdb_dir or _DEFAULT_STOCKDB_DIR
    argv = _updater_argv(
        directory,
        run_at=run_at,
        source_url=source_url,
        threads=threads,
        retries=retries,
        secret=secret,
        verbose_ip=verbose_ip,
        no_keep_old=no_keep_old,
    )
    if idle_close_seconds is None:
        idle_close_seconds = float(os.environ.get("STOCKDB_IDLE_CLOSE_SECONDS", "20"))
    logger.info("启动 stockdb 数据更新: %s", _redact_argv(argv))
    popen_kwargs = {"cwd": directory, "args": argv}
    use_windows_idle_wait = wait and os.name == "nt"
    if wait and not use_windows_idle_wait:
        popen_kwargs["stdout"] = subprocess.PIPE
        popen_kwargs["stderr"] = subprocess.PIPE
    elif use_windows_idle_wait:
        popen_kwargs["stdout"] = subprocess.DEVNULL
        popen_kwargs["stderr"] = subprocess.DEVNULL
        popen_kwargs["stdin"] = subprocess.DEVNULL
    elif os.name == "nt":
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
        popen_kwargs["stdout"] = subprocess.DEVNULL
        popen_kwargs["stderr"] = subprocess.DEVNULL
        popen_kwargs["stdin"] = subprocess.DEVNULL
    proc = subprocess.Popen(**popen_kwargs)
    result = {
        "exe": argv[0],
        "args": argv[1:],
        "pid": proc.pid,
        "cwd": directory,
        "running": True,
        "returncode": None,
        "stdout": "",
        "stderr": "",
    }
    if not wait:
        return result
    if use_windows_idle_wait:
        waited = _wait_updater_process(
            proc,
            stockdb_dir=directory,
            timeout=timeout,
            kill_on_timeout=kill_on_timeout,
            idle_close_seconds=float(idle_close_seconds),
        )
        result.update(waited)
        logger.info(
            "数据更新结束 pid=%s code=%s idle_close=%s manifest_updated=%s",
            proc.pid,
            result.get("returncode"),
            result.get("closed_after_idle"),
            result.get("manifest_updated"),
        )
        terminate_stockdb_updater_orphans(directory)
        return result
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        result["stdout"] = _decode_output(exc.stdout)
        result["stderr"] = _decode_output(exc.stderr)
        logger.error("数据更新超时 pid=%s（仍在运行=%s）", proc.pid, not kill_on_timeout)
        if kill_on_timeout:
            try:
                proc.kill()
                proc.wait(timeout=30)
            except Exception as e:
                logger.error("终止数据更新进程失败 pid=%s: %s", proc.pid, e)
            else:
                logger.info("已终止超时未退出的数据更新 pid=%s", proc.pid)
            result["running"] = False
            result["killed"] = True
            result["returncode"] = proc.returncode
        return result
    result["running"] = False
    result["returncode"] = proc.returncode
    result["stdout"] = _decode_output(out)
    result["stderr"] = _decode_output(err)
    logger.info("数据更新结束 pid=%s code=%s", proc.pid, proc.returncode)
    return result


def terminate_stockdb_updater_orphans(stockdb_dir: Optional[str] = None) -> int:
    """结束可能残留的更新客户端（数据更新.exe / stockdb.exe），避免夜跑卡在准备步骤。"""
    if os.name != "nt":
        return 0
    directory = stockdb_dir or _DEFAULT_STOCKDB_DIR
    exe_path = os.path.join(directory, _UPDATER_EXE_NAME)
    if not os.path.isfile(exe_path):
        return 0
    images = list(_UPDATER_ORPHAN_IMAGES)
    if _EXTRA_ORPHAN_IMAGE:
        images.append(_EXTRA_ORPHAN_IMAGE)
    killed = 0
    for image in images:
        try:
            r = subprocess.run(
                ["taskkill", "/F", "/IM", image, "/T"],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except Exception as e:
            logger.error("终止残留 %s 失败: %s", image, e)
            continue
        if r.returncode == 0:
            logger.info("已终止残留的 %s", image)
            killed += 1
            continue
        msg = (r.stdout or "") + (r.stderr or "")
        if "128" in msg or "找不到" in msg or "not found" in msg.lower():
            continue
        logger.debug("taskkill %s: rc=%s %s", image, r.returncode, msg.strip()[:200])
    return killed


def _updater_argv(
    stockdb_dir: str,
    *,
    run_at: Optional[str],
    source_url: Optional[str],
    threads: Optional[int],
    retries: Optional[int],
    secret: Optional[str],
    verbose_ip: bool,
    no_keep_old: bool,
) -> List[str]:
    exe = os.path.join(stockdb_dir, _UPDATER_EXE_NAME)
    if not os.path.isfile(exe):
        raise StockDbError(f"找不到数据更新程序: {exe}")
    argv = [exe]
    if run_at:
        text = run_at.strip()
        if not _RUN_AT_RE.fullmatch(text):
            raise StockDbError("-run 需要 HHMM、HH:MM、HHMMSS 或 HH:MM:SS")
        argv.extend(["-run", text])
    if source_url:
        argv.extend(["--url", source_url])
    if threads is not None:
        argv.extend(["--threads", str(int(threads))])
    if retries is not None:
        argv.extend(["--retries", str(int(retries))])
    if secret:
        argv.extend(["--secret", secret])
    if verbose_ip:
        argv.append("--verbose-ip")
    if no_keep_old:
        argv.append("--no-keep-old")
    return argv


def _redact_argv(argv: Sequence[str]) -> List[str]:
    safe: List[str] = []
    hide_next = False
    for item in argv:
        if hide_next:
            safe.append("***")
            hide_next = False
            continue
        safe.append(item)
        if item == "--secret":
            hide_next = True
    return safe


def _decode_output(data) -> str:
    if not data:
        return ""
    if isinstance(data, str):
        return data
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _load_sdk(pybao_dir: str):
    if pybao_dir and pybao_dir not in sys.path:
        sys.path.insert(0, pybao_dir)
    try:
        import stock_sdk
    except ImportError as e:
        raise StockDbError(
            f"无法导入 stock_sdk。确认 STOCKDB_PYBAO 指向 pybao 目录，当前为 {pybao_dir}"
        ) from e
    return stock_sdk


def _compact_date(value: str) -> str:
    return normalize_date(value).replace("-", "")


def _group_bars(raw, symbols: Sequence[str]) -> Dict[str, list]:
    if isinstance(raw, dict) and "error" in raw and len(raw) == 1:
        raise StockDbError(str(raw["error"]))
    if isinstance(raw, dict):
        out = {}
        for code in symbols:
            rows = raw.get(code) or []
            # SDK 部分版本对代码做了去前导零处理（如 "000001" → "1"），
            # 用 int 比对而非 lstrip("0")，避免 "000010" 被截成 "10" 后误匹配 "0010"。
            if not rows:
                for key in raw:
                    try:
                        if int(key) == int(code):
                            rows = raw[key]
                            break
                    except (ValueError, TypeError):
                        continue
            out[code] = list(rows) if isinstance(rows, list) else _as_records(rows)
        return out
    if len(symbols) == 1:
        return {symbols[0]: _as_records(raw)}
    raise StockDbError("rd.get_data 批量返回值不是按代码分组的字典")


def _as_records(payload) -> List[dict]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if hasattr(payload, "to_dict"):
        rows = payload.to_dict(orient="records")
        return [row for row in rows if isinstance(row, dict)]
    return []


def ex_right_ratios(bars: Sequence[dict], events: Dict[str, dict]) -> List[tuple]:
    """由原始日线和除权表算每个除权日的等比复权比例（除权参考价 / 前收）。

    除权日优先用当日官方涨跌幅反推参考价（最准）；基金等没有涨跌幅的用
    (前收 − 每股派现) / (1 + 送股 + 转增)。除权表不记配股款，不能反过来覆盖涨跌幅。
    除权表没登记、但涨跌幅与原始价对不上（如配股）的日子也按涨跌幅折算。
    只用已有 K 线的除权日，公告了还没到的不提前折算。
    """
    out: List[tuple] = []
    prev = 0.0
    prev_day = ""
    ordered = sorted(
        (b for b in bars if isinstance(b, dict) and b.get("date")), key=lambda b: str(b["date"])
    )
    pending = sorted(events)
    for bar in ordered:
        day = str(bar["date"])[:8]
        try:
            close = float(bar.get("close") or 0.0)
        except (TypeError, ValueError):
            close = 0.0
        if close <= 0:
            continue
        if prev > 0:
            formula: Optional[float] = None
            # 停牌期间除权的，在复牌第一根 K 线上折算
            for key in pending:
                if prev_day < key <= day:
                    ev = events[key]
                    base = (formula if formula is not None else 1.0) * prev
                    ref = (base - float(ev.get("div") or 0.0)) / (
                        1.0 + float(ev.get("give") or 0.0) + float(ev.get("trans") or 0.0)
                    )
                    if ref > 0:
                        formula = ref / prev
            implied: Optional[float] = None
            pct = bar.get("pct_chg")
            if pct is not None and float(pct) > -99.0:
                implied = close / (1.0 + float(pct) / 100.0) / prev
            # 参考价是整分，偏差超过半分（加涨跌幅两位小数的舍入误差）就是真除权
            tol = 0.0075 + prev * 5e-5
            if implied is not None and abs(implied - 1.0) * prev > tol:
                ratio = implied
            elif formula is not None and (
                implied is None or abs(formula - 1.0) * prev > tol
            ):
                # 没有涨跌幅，或当天的涨跌幅漏扣了分红（2026-11-26 出现过）
                ratio = formula
            else:
                ratio = 1.0
            if abs(ratio - 1.0) > 1e-9:
                out.append((f"{day[:4]}-{day[4:6]}-{day[6:]}", ratio))
        prev, prev_day = close, day
    return out


def _drop_suspended_placeholders(frame: pd.DataFrame, *, daily: bool = True) -> pd.DataFrame:
    """去掉停牌占位行，停牌日统一表现为没有 K 线。

    两种写法：开高低为 0（会被当成跌到 0）；价格沿用前收但成交量为 0（ETF 拆分停牌日，
    会被当成可以成交）。分钟线里没有成交是正常的，只处理前一种。
    """
    if frame.empty or not {"open", "low", "volume"} <= set(frame.columns):
        return frame
    num = frame[["open", "low", "volume"]].apply(pd.to_numeric, errors="coerce")
    drop = (num.fillna(0.0) <= 0).all(axis=1)
    if daily:
        drop |= num["volume"] == 0
    return frame[~drop].reset_index(drop=True)


def _fix_volume_overflow(frame: pd.DataFrame) -> pd.DataFrame:
    """单根成交量超过 2^32 股时 stockdb 返回的是手数，还原成股。

    用成交均价 / 原始收盘价识别：正常约为 1，漏乘 100 时约为 100。必须在复权前调用。
    """
    if frame.empty or not {"volume", "amount", "close"} <= set(frame.columns):
        return frame
    volume = pd.to_numeric(frame["volume"], errors="coerce")
    amount = pd.to_numeric(frame["amount"], errors="coerce")
    close = pd.to_numeric(frame["close"], errors="coerce")
    in_hands = (amount / (volume * close)).between(50.0, 200.0) & (volume * 100.0 >= 2.0**32)
    if in_hands.any():
        frame["volume"] = volume.where(~in_hands, volume * 100.0)
    return frame


def _apply_ratio_adjustment(
    frame: pd.DataFrame, ratios: Sequence[tuple], *, daily: bool
) -> pd.DataFrame:
    """原始价 → 等比前复权价，并给出 adj_factor（入库价 / 原始价）。

    基准是 stockdb 里最新一根 K 线，不是查询区间的末尾，所以分段同步的结果可拼接。
    attrs["factor_before"]：区间第一根之前的历史应有的 adj_factor，
    同步层用它判断库里更早的历史要不要重写。
    """
    out = frame.sort_values("trade_date").reset_index(drop=True)
    days = out["trade_date"].astype(str).str[:10]
    factor = pd.Series(1.0, index=out.index)
    for day, ratio in ratios:
        factor[days < day] *= ratio
    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce") * factor
    out["adj_factor"] = factor
    if daily:
        # 接口的 pre_close 复权基准与 close 不一致，改用自己的前一根收盘
        out["pre_close"] = out["close"].shift(1)
        change = (out["close"] / out["pre_close"] - 1.0) * 100.0
        if "pct_chg" in out.columns:
            pct = pd.to_numeric(out["pct_chg"], errors="coerce")
            # 除权日官方涨跌幅漏扣分红的，改用复权后的涨跌幅
            ex_day = (factor / factor.shift(1) - 1.0).abs() > 1e-9
            out["pct_chg"] = pct.mask(ex_day & ((pct - change).abs() > 0.02)).fillna(change)
        else:
            out["pct_chg"] = change
    first = days.iloc[0]
    before = 1.0
    for day, ratio in ratios:
        if day >= first:
            before *= ratio
    out.attrs["factor_before"] = before
    return out


def _bars_frame(code: str, rows: list) -> pd.DataFrame:
    records = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = {"code": code}
        for key, value in row.items():
            target = _BAR_FIELDS.get(str(key))
            if target and target not in item:
                item[target] = value
        if "trade_date" in item:
            item["trade_date"] = _normalize_bar_timestamp(item["trade_date"])
        records.append(item)
    frame = pd.DataFrame(records)
    if frame.empty:
        return pd.DataFrame(
            columns=["code", "trade_date", "open", "high", "low", "close", "volume", "amount"]
        )
    return frame


def _billboard_list_akshare(start: str, end: str) -> List[dict]:
    """新版 stock_sdk 无 get_billboard_list 时的兜底：akshare 东方财富龙虎榜。

    2026-12-16 实测 stock_lhb_detail_em(start_date, end_date)（入参 YYYYMMDD）
    返回"股票+上榜原因"级记录，和旧 get_billboard_list 字段一一对应：
        代码 → code，上榜日 → day，上榜原因 → reason，
        龙虎榜买入额/卖出额/净买额 → buy_value/sell_value/net_value。

    只在这里做字段映射，聚合（同 code+day 多原因累加、算 net_buy_ratio）
    和落库仍由 sync_lhb.py 处理，口径与用 stockdb 时完全一致——这只是把
    "股票+上榜原因"这一层的数据来源换掉，不改变下游任何计算。

    返回空表表示降级源当天确实没有龙虎榜（非交易日/无上榜），不视为失败。
    """
    from zstock.common.utils.akshare_utils import _get_ak

    ak = _get_ak()
    fn = getattr(ak, "stock_lhb_detail_em", None)
    if not callable(fn):
        raise StockDbError("akshare 无 stock_lhb_detail_em，无法降级拉龙虎榜")
    raw = fn(start_date=_compact_date(start), end_date=_compact_date(end))
    if raw is None or getattr(raw, "empty", True):
        return []

    mapping = {
        "代码": "code",
        "上榜日": "day",
        "上榜原因": "reason",
        "龙虎榜买入额": "buy_value",
        "龙虎榜卖出额": "sell_value",
        "龙虎榜净买额": "net_value",
    }
    rows: List[dict] = []
    for record in raw.to_dict(orient="records"):
        item = {dst: record.get(src) for src, dst in mapping.items() if src in record}
        if item.get("code") and item.get("day"):
            rows.append(item)
    logger.info("龙虎榜降级 akshare: %s ~ %s  %d 条", start, end, len(rows))
    return rows


def _index_bars_frame(sdk, code: str, start: str, end: str, frequency: str) -> pd.DataFrame:
    """指数日线：sdk.get_price + 交易所后缀，字段名和个股路径（_bars_frame）
    对齐（trade_date/open/high/low/close/volume/amount），money→amount。

    get_price 打远端（默认 12328），连接重置时经常直接空返回或抛错。
    空结果和异常都重试几次，避免一次抖动把整次 OHLCV 同步打成失败。
    仍取不到时返回空表，让调用方按「无数据」处理，不编造。

    2026-12-16：新版 stock_sdk（本地版）已移除 normalize_code / get_price，
    这两个接口原本也走远端 12328。SDK 不具备能力时直接返回空表，走调用方
    sync_ohlcv.py 里现成的 akshare 降级，而不是在这里对 AttributeError
    重试三次刷 ERROR（降级本来就会成功，日志里只是徒增噪音）。
    """
    empty = pd.DataFrame(
        columns=["code", "trade_date", "open", "high", "low", "close", "volume", "amount"]
    )
    if not callable(getattr(sdk, "normalize_code", None)) or not callable(
        getattr(sdk, "get_price", None)
    ):
        return empty
    start_n = normalize_date(start)
    end_n = normalize_date(end)
    last_err: Optional[BaseException] = None
    for attempt in range(3):
        try:
            full_code = sdk.normalize_code(code)
            raw = sdk.get_price(
                full_code,
                start_date=start_n,
                end_date=end_n,
                frequency=frequency,
                fields=["open", "high", "low", "close", "volume", "money"],
            )
        except Exception as e:
            last_err = e
            logger.error(
                "指数 %s get_price 第 %s 次失败: %s", code, attempt + 1, e
            )
            time.sleep(0.4 * (attempt + 1))
            continue
        rows = _as_records(raw)
        if rows:
            records = []
            for row in rows:
                records.append(
                    {
                        "code": code,
                        "trade_date": _normalize_bar_timestamp(
                            row.get("index") or row.get("date")
                        ),
                        "open": row.get("open"),
                        "high": row.get("high"),
                        "low": row.get("low"),
                        "close": row.get("close"),
                        "volume": row.get("volume"),
                        "amount": row.get("money"),
                    }
                )
            return pd.DataFrame(records)
        last_err = None
        logger.error("指数 %s get_price 第 %s 次返回空", code, attempt + 1)
        time.sleep(0.4 * (attempt + 1))
    if last_err is not None:
        logger.error("指数 %s get_price 重试后仍失败: %s", code, last_err)
    return empty


def _trade_days(sdk, start: str, end: str) -> List[str]:
    """返回 YYYYMMDD 交易日列表。

    优先用本地 rd.get_data 抽日历，避免 get_trade_days 走远端 12328。
    """
    start_n = normalize_date(start)
    end_n = normalize_date(end)
    days: List[str] = []
    rd = getattr(sdk, "rd", None)
    if rd is not None and hasattr(rd, "get_data"):
        try:
            raw = rd.get_data(
                ["000001"],
                start=_compact_date(start_n),
                end=_compact_date(end_n),
                frequency="1d",
                fq="qfq",
                as_df=False,
            )
            rows = []
            if isinstance(raw, dict):
                rows = raw.get("000001") or raw.get("1") or []
                if not rows:
                    for key, val in raw.items():
                        try:
                            if int(key) == 1:
                                rows = val
                                break
                        except (TypeError, ValueError):
                            continue
            elif isinstance(raw, list):
                rows = raw
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                digits = "".join(
                    ch for ch in str(row.get("date") or row.get("trade_date") or "") if ch.isdigit()
                )
                if len(digits) >= 8:
                    days.append(digits[:8])
        except Exception as e:
            logger.error("本地交易日抽取失败，改用自然日: %s", e)
    if days:
        return sorted(set(days))
    # 本地行情抽不到时，只读已落库的 trade_calendar，不再按周一到周五凑交易日。
    try:
        from zstock.data_management.stores import calendar_store

        stored = calendar_store.days_between(start_n, end_n)
    except Exception as e:
        logger.error("交易日历读取失败: %s", e)
        stored = None
    if stored:
        return [day.replace("-", "") for day in stored]
    logger.error("交易日历未覆盖 %s~%s，无法列出交易日", start_n, end_n)
    return []


def _num_field(row: dict, *keys: str) -> float:
    for key in keys:
        if key not in row:
            continue
        value = row.get(key)
        if value is None or value == "":
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _local_flow_row(code: str, row: dict) -> dict:
    """本地 rd.get(\"资金流\") 单条 → 落库字段约定（净额万元）。

    2026-12-11 发现并修复：本地 ``rd.get("资金流", code, day)`` 的真实返回
    里压根没有百分比/占比字段——实测过一次真实返回，只有
    main_net/jumbo_net/big_net/mid_net/small_net/main_in/main_out/
    retail_in/retail_out，没有 main_net_pct/net_pct_main 这类 key。之前这里
    用 ``_num_field(row, "main_net_pct", "net_pct_main")`` 去查一个不存在的
    key，``_num_field`` 永远落到默认值 0.0——main_net_pct/main_net_ratio/
    xl_net_pct/xl_net_ratio 这四个字段从落库那一刻起就是假的 0，
    用户直接浏览 ``zstock_capital_flow`` 才注意到。
    这四个字段需要用 main_net/turnover 算占比，但 turnover（当日 OHLCV
    成交额）在这一层根本拿不到——它是 sync_capital_flow.py::_frames_to_df
    合并进来的，这里只能先占位成 NaN，交给那一层算完 turnover 之后再补上
    真实值（不用 0.0 占位：0.0 看起来像"真的没有资金流入"，会和"这里还
    没法算"混在一起，让人误以为是真实数据）。
    （策略侧 fcoop1_main_net_ratio 等合力因子一直是直接拿 main_net/turnover
    现算的，从没读过这四个字段，所以这个 bug 不影响选股结果，只影响浏览到
    的原始数据本身是假的。）
    """
    # 文档单位为元；因子侧约定万元。
    yuan_to_wan = 1.0 / WAN_TO_YUAN
    main_net = _num_field(row, "main_net") * yuan_to_wan
    xl_net = _num_field(row, "jumbo_net") * yuan_to_wan
    l_net = _num_field(row, "big_net") * yuan_to_wan
    m_net = _num_field(row, "mid_net") * yuan_to_wan
    s_net = _num_field(row, "small_net") * yuan_to_wan
    trade_date = row.get("date") or row.get("trade_date") or ""
    return {
        "code": code,
        "trade_date": normalize_date(str(trade_date)) if trade_date else "",
        "main_net": main_net,
        "xl_net": xl_net,
        "l_net": l_net,
        "m_net": m_net,
        "s_net": s_net,
        "main_buy_amount": _num_field(row, "main_in") * yuan_to_wan,
        "main_sell_amount": _num_field(row, "main_out") * yuan_to_wan,
        "main_net_pct": float("nan"),
        "xl_net_pct": float("nan"),
        "main_net_ratio": float("nan"),
        "xl_net_ratio": float("nan"),
    }


def _empty_flow() -> pd.DataFrame:
    return pd.DataFrame(columns=[
        "code", "trade_date", "main_net", "xl_net", "l_net", "m_net", "s_net",
        "main_net_pct", "xl_net_pct", "main_net_ratio", "xl_net_ratio",
    ])


# stockdb 本地服务（D:\stockdb\stockdb.exe）监听 127.0.0.1:7899；
# 与「数据更新.exe」是两回事：前者提供行情查询服务，后者负责拉取增量数据。
# 服务被关掉时，即使数据更新成功，日线/资金流同步也会全部连不上 7899。
_STOCKDB_SERVICE_EXE = os.environ.get(
    "STOCKDB_SERVICE_EXE", os.path.join(_DEFAULT_STOCKDB_DIR, "stockdb.exe")
)
_STOCKDB_SERVICE_PORT = int(os.environ.get("STOCKDB_SERVICE_PORT", "7899"))


def stockdb_service_alive(
    host: str = "127.0.0.1",
    port: int = _STOCKDB_SERVICE_PORT,
    timeout: float = 1.0,
) -> bool:
    """TCP 探测本地 stockdb 服务端口是否已监听（不依赖 SDK 初始化）。"""
    import socket

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _stockdb_service_process_running() -> bool:
    """Windows 下检查是否已有 stockdb.exe 进程，避免重复启动抢 7899。"""
    if os.name != "nt":
        return False
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq stockdb.exe"],
            capture_output=True,
            timeout=15,
        )
    except Exception as e:
        logger.debug("tasklist 检查 stockdb.exe 失败: %s", e)
        return False
    # tasklist 在中文 Windows 输出 OEM/GBK，按字节匹配 ASCII 进程名，避免解码报错
    return b"stockdb.exe" in ((r.stdout or b"") + (r.stderr or b"")).lower()


def ensure_stockdb_service(
    *,
    exe_path: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = _STOCKDB_SERVICE_PORT,
    wait_seconds: float = 30.0,
    poll_seconds: float = 0.5,
) -> Dict[str, Any]:
    """确保 stockdb.exe 本地服务已启动并监听 7899；已在跑则幂等跳过。

    工作目录必须是 D:\\stockdb（否则读不到 stockdb.conf / data）；用
    DETACHED_PROCESS 后台启动，父进程退出不影响服务。超时或 exe 缺失时
    抛 StockDbError，由调用方按对应步骤记入 failed_steps。
    """
    exe = exe_path or _STOCKDB_SERVICE_EXE
    if stockdb_service_alive(host, port):
        return {"ok": True, "started": False, "alive": True, "exe": exe, "port": port}
    if not os.path.isfile(exe):
        raise StockDbError(f"stockdb 服务程序不存在: {exe}")

    already = _stockdb_service_process_running()
    if not already:
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        try:
            proc = subprocess.Popen(
                [exe],
                cwd=os.path.dirname(exe),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
            )
        except Exception as e:
            raise StockDbError(f"启动 stockdb 服务失败: {exe}: {e}") from e
        logger.info("已启动 stockdb 服务 pid=%s exe=%s", proc.pid, exe)
    else:
        logger.info("stockdb.exe 进程已存在，等待 %s:%s 就绪", host, port)

    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        if stockdb_service_alive(host, port, timeout=0.5):
            return {
                "ok": True,
                "started": not already,
                "alive": True,
                "exe": exe,
                "port": port,
            }
        if time.monotonic() >= deadline:
            raise StockDbError(
                f"stockdb.exe 启动后在 {wait_seconds:.0f}s 内未监听 {host}:{port}（exe={exe}）"
            )
        time.sleep(max(0.05, poll_seconds))
