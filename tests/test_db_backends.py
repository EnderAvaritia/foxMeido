from __future__ import annotations

from plugins.config import url_with_filter
from plugins.db import noco_backend, sqlite


def test_url_with_filter_encodes_values():
    url = url_with_filter("tbl", "(gameName,eq,'A & B #1')", sort="created_at")
    assert "where=" in url
    assert "A+%26+B" in url or "A%20%26%20B" in url
    assert "%231" in url
    assert "sort=created_at" in url


def test_sqlite_crud_pagination_and_timestamps(monkeypatch, tmp_path):
    db_path = tmp_path / "nested" / "test.db"
    monkeypatch.setattr(sqlite, "SQLITE_PATH", str(db_path))
    monkeypatch.setattr(sqlite, "_INITIALIZED_PATHS", set())

    backend = sqlite.SqliteBackend()
    created = backend.create_record("remain", {"gameId": 1, "gameName": "A", "totalCount": 2})
    assert "id" in created
    assert created["created_at"]
    assert created["updated_at"]

    backend.create_record("remain", {"gameId": 2, "gameName": "B", "totalCount": 1})
    backend.create_record("remain", {"gameId": 3, "gameName": "C", "totalCount": 1})

    fetched = backend.get_records("remain", sort="-id", limit=2, offset=1)
    assert fetched["pageInfo"]["totalRows"] == 3
    assert [row["gameId"] for row in fetched["list"]] == [2, 1]

    updated = backend.update_record("remain", created["id"], {"canBeClaimed": 2})
    assert updated["canBeClaimed"] == 2
    assert backend.get_record("remain", [("gameId", "eq", 999)]) == ""
    assert "error" in backend.update_record("remain", 9999, {"gameName": "X"})


def test_sqlite_path_without_directory_and_migration(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sqlite, "SQLITE_PATH", "plain.db")
    monkeypatch.setattr(sqlite, "_INITIALIZED_PATHS", set())

    # 旧库缺少后加的列，连接初始化时应通过 ALTER TABLE 补齐
    import sqlite3

    old = sqlite3.connect(tmp_path / "plain.db")
    old.execute("CREATE TABLE account (id INTEGER PRIMARY KEY, steamId INTEGER)")
    old.commit()
    old.close()

    conn = sqlite._get_conn()
    try:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(account)").fetchall()}
        assert "account" in columns
        assert "nickname" in columns
    finally:
        conn.close()


def test_noco_build_where_escapes_and_rejects_injection():
    where = noco_backend._build_where(
        [("gameName", "eq", "A&B, C'D"), ("gameId", "gt", 10), ("flag", "ne", None)]
    )
    assert "(gameName,eq,'A&B, C''D')" in where
    assert "(gameId,gt,10)" in where
    assert "(flag,ne,null)" in where

    try:
        noco_backend._build_where([("bad field", "eq", 1)])
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")


def test_noco_get_records_paginates_all_pages(monkeypatch):
    monkeypatch.setattr(noco_backend, "_TABLE_IDS", {"account": "tbl"})
    calls: list[str] = []

    def fake_get(url: str):
        calls.append(url)
        if "offset=0" in url:
            return {
                "list": [{"id": 1}, {"id": 2}],
                "pageInfo": {"totalRows": 3, "isLastPage": False},
            }
        return {
            "list": [{"id": 3}],
            "pageInfo": {"totalRows": 3, "isLastPage": True},
        }

    monkeypatch.setattr(noco_backend, "_do_get", fake_get)
    result = noco_backend.NocoBackend().get_records("account")
    assert [item["id"] for item in result["list"]] == [1, 2, 3]
    assert result["pageInfo"]["totalRows"] == 3
    assert len(calls) == 2


def test_noco_get_respects_verify_and_timeout(monkeypatch):
    monkeypatch.setattr(noco_backend, "_TABLE_IDS", {"account": "tbl"})
    monkeypatch.setattr(
        noco_backend,
        "request_kwargs",
        lambda: {"headers": {}, "verify": True, "timeout": 5},
    )
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"list": [{"id": 1}]}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return FakeResponse()

    monkeypatch.setattr(noco_backend.requests, "get", fake_get)
    result = noco_backend.NocoBackend().get_record("account")
    assert result == {"id": 1}
    assert captured["kwargs"]["verify"] is True
    assert captured["kwargs"]["timeout"] == 5
    assert "limit=1" in captured["url"]
