"""监控页试跑按钮对应 premarket_review 的三种参数。"""

from web.backend.routers.monitor import review_flags


def test_review_flags_match_script_switches():
    assert review_flags("run")[:2] == (True, True)
    assert review_flags("no_push")[:2] == (True, False)
    assert review_flags("no_llm")[:2] == (False, False)
    try:
        review_flags("other")
    except ValueError:
        return
    raise AssertionError("未知 action 应拒绝")
