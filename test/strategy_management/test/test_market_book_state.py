"""MarketBook 只记住最近交易日。灯直接对应状态。"""

from zstock.strategy_management.market_book import MarketBook


def test_snapshot_restore_and_date_rollback():
    book = MarketBook()
    book._last_date = "2024-01-10"
    snap = book.snapshot()
    book2 = MarketBook()
    book2.restore(snap)
    assert book2._last_date == "2024-01-10"
    book2.restore(None)
    assert book2._last_date is None

    book3 = MarketBook()
    book3._last_date = "2024-01-10"
    book3.prepare_for_date("2024-01-05")
    assert book3._last_date is None


def test_green_is_attack_the_same_day():
    book = MarketBook()
    decision = book.step("2024-01-02", "green", style_regime="reversal")
    assert decision.state == "attack"
    assert decision.grade == "green"
    assert decision.weights is None
