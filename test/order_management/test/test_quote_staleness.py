"""broker._quote_date_is_stale：真实桥的 time 字段是 epoch 毫秒整数（已用真实
账户数据核实），不是之前假设的 YYYYMMDDHHMMSS 数字字符串。修前这个检查对真实
数据永远返回 False（不陈旧），即便行情确实是旧的。"""

from __future__ import annotations

from datetime import datetime, timedelta

from zoneinfo import ZoneInfo

from zstock.order_management.broker import _quote_date_is_stale

_TZ = ZoneInfo("Asia/Shanghai")


def _epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def test_today_epoch_ms_is_not_stale():
    now = datetime.now(_TZ)
    assert _quote_date_is_stale(_epoch_ms(now)) is False


def test_yesterday_epoch_ms_is_stale():
    yesterday = datetime.now(_TZ) - timedelta(days=1)
    assert _quote_date_is_stale(_epoch_ms(yesterday)) is True


def test_real_bridge_sample_value_from_2026_12_09_shape_is_not_stale_on_that_day(monkeypatch):
    """2026-12-09 从真实桥拿到的样本值：1796799349000 对应 2026-12-09 14:55:49。

    2026-12-11 修复：_quote_date_is_stale 内部用 datetime.now(tz) 和"真实
    现在"比较（这正是它该做的事——拿行情日期和当前日期比，不是和某个写
    测试时的固定日期比）。这条测试之前把"2026-12-09"硬编码成好像永远是
    "今天"，一旦跑测试的日期past过了 12-09（比如现在是 12-11），
    同一个值就会被（正确地）判定为陈旧，断言失败——不是函数错了，是测试
    自己埋了一个会随时间自然失效的"定时炸弹"。这里把 broker.py 里的
    datetime 换成一个固定在 2026-12-09 的假时钟，让"今天"不再随运行时刻
    变化，测试才能稳定复现当初要验证的那个 bug（13 位毫秒戳被旧实现误判
    成 8 位日期字符串）。
    """
    import zstock.order_management.broker as broker_mod

    sample_day = datetime.fromtimestamp(1796799349000 / 1000.0, tz=_TZ).strftime("%Y%m%d")
    fixed_now = datetime.strptime(sample_day, "%Y%m%d").replace(hour=20, tzinfo=_TZ)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(broker_mod, "datetime", _FixedDatetime)

    # 修复前的旧实现会把这个值的前 8 位数字("17967993")当日期，
    # startswith(("19","20")) 必然为假，永远判不出陈旧——这里验证新实现
    # 真的识别出了这是 2026-12-09 这一天。
    same_day_as_sample = _epoch_ms(datetime.strptime(sample_day, "%Y%m%d").replace(tzinfo=_TZ))
    other_day = _epoch_ms(datetime.strptime(sample_day, "%Y%m%d").replace(tzinfo=_TZ) - timedelta(days=3))
    assert _quote_date_is_stale(same_day_as_sample) is False
    assert _quote_date_is_stale(other_day) is True


def test_timetag_string_today_and_yesterday():
    today_str = datetime.now(_TZ).strftime("%Y%m%d %H:%M:%S")
    yesterday_str = (datetime.now(_TZ) - timedelta(days=1)).strftime("%Y%m%d %H:%M:%S")
    assert _quote_date_is_stale(today_str) is False
    assert _quote_date_is_stale(yesterday_str) is True


def test_none_empty_and_garbage_are_not_stale_fail_open():
    assert _quote_date_is_stale(None) is False
    assert _quote_date_is_stale("") is False
    assert _quote_date_is_stale("not-a-date") is False
    assert _quote_date_is_stale(0) is False
