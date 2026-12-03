"""The snapshot cache: a miss fetches once and stores, a hit replays without the network."""
import io

import polars as pl
import pytest

import cache
from lib.cr_client import CetaResearch


@pytest.fixture
def api(monkeypatch):
    """A fake API behind the real CetaResearch.query: counts submits, serves parquet or JSON."""
    calls = {"submit": 0, "task": {"status": "completed", "rowCount": 3}}
    frame = pl.DataFrame({"symbol": ["A", "A", "B"], "date_epoch": [1, 2, 1], "close": [1.5, 2.5, 3.5]})

    def submit(self, sql, timeout=300, limit=100000, format="json", **kw):
        calls["submit"] += 1
        return "task-1"

    def poll(self, task_id, timeout=300, verbose=False):
        return dict(calls["task"])

    def download(self, task, format="json"):
        if format == "parquet":
            buf = io.BytesIO()
            frame.write_parquet(buf)
            return buf.getvalue()
        return frame.to_dicts()

    monkeypatch.setattr(CetaResearch, "_submit", submit)
    monkeypatch.setattr(CetaResearch, "_poll", poll)
    monkeypatch.setattr(CetaResearch, "_download", download)
    monkeypatch.setenv("CR_API_KEY", "test")
    calls["frame"] = frame
    return calls


def test_miss_stores_and_hit_replays_identical_bytes(api, tmp_path):
    with cache.installed(tmp_path) as stats:
        first = CetaResearch().query("SELECT 1", limit=10, format="parquet", memory_mb=16384, threads=6)
        second = CetaResearch().query("SELECT 1", limit=10, format="parquet", timeout=5)
    assert api["submit"] == 1
    assert first == second
    assert pl.read_parquet(io.BytesIO(second)).equals(api["frame"])
    assert stats["misses"] == 1 and stats["hits"] == 1


def test_json_rows_replay(api, tmp_path):
    with cache.installed(tmp_path):
        first = CetaResearch().query("SELECT 2", limit=10)
        second = CetaResearch().query("SELECT 2", limit=10)
    assert first == second == api["frame"].to_dicts()
    assert api["submit"] == 1


def test_key_ignores_resources_but_not_sql_format_or_limit():
    k = cache.key("SELECT 1", "parquet", 10)
    assert k == cache.key("SELECT 1", "parquet", 10)
    assert len({k, cache.key("SELECT 2", "parquet", 10), cache.key("SELECT 1", "json", 10),
                cache.key("SELECT 1", "parquet", 11)}) == 4


def test_replay_only_refuses_a_miss(api, tmp_path):
    with cache.installed(tmp_path, replay_only=True):
        with pytest.raises(cache.CacheMiss):
            CetaResearch().query("SELECT 1", limit=10, format="parquet")
    assert api["submit"] == 0


def test_cold_fetch_at_a_row_cap_fails_and_stores_nothing(api, tmp_path):
    api["task"] = {"status": "completed", "rowCount": 3, "rowLimitApplied": True}
    with cache.installed(tmp_path):
        with pytest.raises(cache.RowCapHit):
            CetaResearch().query("SELECT 1", limit=10, format="parquet")
    assert not list(tmp_path.iterdir())


def test_rows_at_the_requested_limit_count_as_capped(api, tmp_path):
    with cache.installed(tmp_path):
        with pytest.raises(cache.RowCapHit):
            CetaResearch().query("SELECT 1", limit=3, format="parquet")


def test_server_row_count_above_rows_returned_counts_as_capped(api, tmp_path):
    api["task"] = {"status": "completed", "rowCount": 99}
    with cache.installed(tmp_path):
        with pytest.raises(cache.RowCapHit):
            CetaResearch().query("SELECT 1", limit=1000, format="parquet")


def test_uninstall_restores_the_client(api, tmp_path):
    original = CetaResearch.query
    with cache.installed(tmp_path):
        assert CetaResearch.query is not original
    assert CetaResearch.query is original


def test_entry_metadata_names_sql_rows_and_fetch_time(api, tmp_path):
    with cache.installed(tmp_path) as stats:
        CetaResearch().query("SELECT 1", limit=10, format="parquet")
    meta = cache.entry_meta(tmp_path, stats["keys"][0])
    assert meta["sql"] == "SELECT 1" and meta["rows"] == 3 and meta["server_row_count"] == 3
    assert meta["format"] == "parquet" and meta["fetched_utc"].endswith("Z")
