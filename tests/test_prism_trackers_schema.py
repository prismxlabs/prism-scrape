"""Offline tests for prism_trackers_schema DDL safety, key format, and loader SQL."""
import pytest

from prism_scrape import prism_trackers_schema as pts


def test_md5_fact_key_is_32_hex_and_deterministic():
    k1 = pts.md5_fact_key("order_win", "INE002A01018", "12345")
    k2 = pts.md5_fact_key("order_win", "INE002A01018", "12345")
    k3 = pts.md5_fact_key("order_win", "INE002A01018", "12346")
    assert len(k1) == 32 and k1 == k2 and k1 != k3


def test_ddl_statements_prefix_and_injection_guard():
    stmts = pts.ddl_statements("fwd_")
    assert len(stmts) == 16
    assert any("CREATE TABLE IF NOT EXISTS fwd_order_win" in s for s in stmts)
    assert any("CREATE TABLE IF NOT EXISTS fwd_record_filing" in s for s in stmts)
    with pytest.raises(ValueError, match="Unsafe table prefix"):
        pts.ddl_statements("bad;drop_")


def test_load_jsonl_dir_to_pg_idempotency_with_fake_cursor(tmp_path):
    (tmp_path / "nse_announcements.jsonl").write_text(
        '{"key":"INE002A01018:101","feed":"announcements","isin":"INE002A01018","filing_id":"101",'
        '"symbol":"RELIANCE","company":"Reliance","category":"Bagging/Receiving of orders/contracts",'
        '"summary":"Won order from NHAI worth Rs 120 crore","filed_at":"2026-12-31T10:00:00",'
        '"attachment_url":"https://nsearchives.nseindia.com/corporate/a.pdf",'
        '"trackers":["orders","government_contracts"],"doc_type":"announcement","source":"nse:corporate-announcements"}\n',
        encoding="utf-8",
    )
    executed = []

    class FakeCur:
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, params))

        def fetchone(self):
            return (42,)

    class FakeConn:
        def __init__(self):
            self.commits = 0

        def cursor(self):
            return FakeCur()

        def commit(self):
            self.commits += 1

    conn = FakeConn()
    res = pts.load_jsonl_dir_to_pg(conn, tmp_path, prefix="fwd_", create_tables=True)
    assert conn.commits == 1
    assert res["order_win"] == 1
    assert res["government_contract"] == 1
    assert res["record_filing"] == 2
    assert any("ON CONFLICT DO NOTHING" in sql for sql, _ in executed)
