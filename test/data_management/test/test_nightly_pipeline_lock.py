from zstock.data_management.script.nightly_pipeline_lock import NightlyPipelineLock


def test_pipeline_lock_exclusive(tmp_path):
    path = tmp_path / "pipeline.lock"
    a = NightlyPipelineLock(path)
    b = NightlyPipelineLock(path)
    assert a.acquire() is True
    assert b.acquire() is False
    a.release()
    assert b.acquire() is True
    b.release()

