"""報告書の表示・CSVを実SQLiteと既存在庫・計算APIに照合する。"""

import csv
import io
import json
import re
from datetime import timedelta
from decimal import Decimal
from xml.etree import ElementTree

import pytest

from app import create_app, db
from app.services import stocks, warehouse_summary


@pytest.fixture
def app(tmp_path):
    application = create_app({"TESTING": True, "DATABASE": tmp_path / "reports.sqlite3"})
    base = stocks.today()
    with application.app_context():
        db.init_db()
        with db.transaction(db.get_db()) as c:
            c.execute("INSERT INTO operators VALUES(1,'試験担当')")
            c.execute(
                "INSERT INTO warehouses(warehouse_id,name,facility_type,address,capacity_m3,allocation_mode) "
                "VALUES(1,'試験専用倉庫','防災倉庫','架空住所',5,'dedicated'),"
                "(2,'試験共有倉庫','防災倉庫','架空住所',NULL,'shared'),"
                "(3,'在庫なし倉庫','保管庫','架空住所',0,NULL)"
            )
            c.execute(
                "INSERT INTO shelters(shelter_id,name,address,target_people,target_days,setup_state) "
                "VALUES(1,'試験避難所A','架空住所',100,2,'complete'),(2,'試験避難所B','架空住所',100,2,'complete')"
            )
            c.execute("INSERT INTO shelter_warehouses VALUES(1,1),(1,2),(2,2)")
            c.execute(
                "INSERT INTO items(item_id,name,category,quantity_unit,unit_volume_m3,is_divisible,near_expiry_days,registration_state) "
                "VALUES(1,'試験飲料','飲料','L',0.1,1,7,'active'),(2,'試験飲料','飲料','箱',0.2,0,7,'closed'),"
                "(3,'予備品','その他','個',NULL,0,7,'active')"
            )
            c.execute("INSERT INTO demand_groups VALUES(1,'飲料水','L',1,3,'試験出典','試験版','演習専用')")
            c.execute(
                "INSERT INTO item_conversions VALUES(1,1,100,'試験換算','試験版','演習専用'),"
                "(2,1,125,'試験換算','試験版','演習専用')"
            )
            c.executemany(
                "INSERT INTO stocks(stock_id,warehouse_id,item_id,location,quantity,expiry_state,expiry_date,state) "
                "VALUES(?,?,?,?,?,?,?,?)",
                [
                    (1, 1, 1, '試験棚,"甲"\n上段', 20, "dated", str(base), "active"),
                    (2, 1, 1, "旧棚", 10, "dated", str(base - timedelta(days=1)), "active"),
                    (3, 1, 2, "箱棚", 2, "unconfirmed", None, "active"),
                    (4, 2, 1, "共有棚", 100, "none", None, "active"),
                    (5, 2, 3, ' \t＝1+1', 0, "unconfirmed", None, "active"),
                    (6, 1, 1, "削除棚", 200, "none", None, "deleted"),
                    (7, 1, 1, "通常棚", 30, "dated", str(base + timedelta(days=30)), "active"),
                ],
            )
            c.execute(
                "UPDATE stocks SET quantity=0,state='merged',merged_into_stock_id=1,"
                "merged_at='2026-11-28T00:00:00.000Z',merged_by=1 WHERE stock_id=6"
            )
            c.execute(
                "INSERT INTO stocks(stock_id,warehouse_id,item_id,location,quantity,expiry_state,state) "
                "VALUES(8,1,1,'削除棚',200,'none','deleted')"
            )
            c.execute("INSERT INTO stock_allocations VALUES(4,1,35),(4,2,25)")
    return application


def update(app, sql, params=()):
    with app.app_context(), db.transaction(db.get_db()) as connection:
        connection.execute(sql, params)


def read_report(response):
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    html = response.get_data(as_text=True)
    content = json.loads(re.search(r'id="report-csv">(.*?)</script>', html).group(1))
    assert content.encode("utf-8").startswith(b"\xef\xbb\xbf")
    assert "\r\n" in content
    csv_sections = [[]]
    for row in csv.reader(io.StringIO(content[1:], newline="")):
        if row:
            csv_sections[-1].append(row)
        else:
            csv_sections.append([])
    meta_rows, *csv_tables = csv_sections
    html_tables = [ElementTree.fromstring(table) for table in re.findall(r"<table .*?</table>", html, re.S)]
    for csv_table, html_table in zip((t for t in csv_tables if len(t) > 1), html_tables, strict=True):
        # 数式対策のアポストロフィだけはCSV固有。HTMLは元の値をエスケープして表示する。
        expected = [[cell.removeprefix("'") if cell.startswith("'") else cell for cell in row] for row in csv_table]
        assert [[cell.text or "" for cell in row] for row in html_table.findall(".//tr")] == expected
    assert meta_rows[0] == ["項目", "内容"]
    assert "演習用データ" in dict(meta_rows)["データ区分"]
    assert re.search(r'data-filename="[^"]+_\d{4}-\d{2}-\d{2}\.csv"', html)
    return dict(meta_rows), csv_tables


def calculate(client, shelter_id="1"):
    result = client.post("/api/v1/calculations", json={"shelter_id": shelter_id})
    assert result.status_code == 200, result.json
    return result.json["data"]


def test_ward_physical_units_scope_and_privacy(app):
    client = app.test_client()
    meta, (items,) = read_report(client.get("/reports"))
    assert "期限切れ" in meta["期限の取扱い"]
    assert items[0] == ["番号", "種別", "品名", "備蓄数", "単位"]
    assert {(row[2], row[4]): Decimal(row[3]) for row in items[1:]} == {
        ("試験飲料", "L"): Decimal(160),
        ("試験飲料", "箱"): Decimal(2),
        ("予備品", "個"): Decimal(0),
    }
    report = client.get("/reports").get_data(as_text=True)
    for internal in ("試験共有倉庫", "旧棚", "共有棚", "保管場所", "使用期限", "割当", "試験避難所A"):
        assert internal not in report


def test_warehouse_api_parity_and_expiry_capacity_states(app):
    client = app.test_client()
    meta, (capacity, details) = read_report(client.get("/reports?kind=warehouse"))
    assert meta["対象倉庫"] == "全倉庫"
    by_id = {row[0]: row for row in capacity[1:]}
    assert by_id["#1"][4:8] == ["5.00", "6.40", "128.00", "容量超過"]
    assert by_id["#2"][4:8] == ["未設定", "計算不可", "計算不可", "計算不可"]
    assert by_id["#3"][4:8] == ["0.00", "0.00", "計算不可", "計算不可"]
    by_location = {row[6]: row for row in details[1:]}
    assert by_location["旧棚"][8] == "期限切れ"
    assert by_location["箱棚"][7:9] == ["期限未確認", "期限未確認"]
    assert by_location['試験棚,"甲"\n上段'][8] == "期限接近"
    assert by_location["通常棚"][8] == "期限内"
    assert by_location["共有棚"][7:9] == ["期限不要", "期限不要"]
    assert by_location["' \t＝1+1"][4] == "0.0"
    assert "削除棚" not in by_location
    for stock in client.get("/api/v1/stocks").json["data"]:
        row = stock["stock"]
        assert Decimal(by_location.get(row["location"], by_location.get("'" + row["location"]))[4]) == Decimal(row["quantity"])
    api_capacity = client.get("/api/v1/warehouses/1/summary").json["data"]["capacity"]
    assert by_id["#1"][4:7] == [api_capacity[key] for key in ("capacity_m3", "used_volume_m3", "usage_rate")]

    meta, (one_capacity, one_details) = read_report(client.get("/reports?kind=warehouse&warehouse_id=1"))
    assert meta["対象倉庫"] == "試験専用倉庫"
    assert one_capacity[1:] == [by_id["#1"]]
    assert one_details[1:] == [row for row in details[1:] if row[0] == "#1"]


def test_shelter_api_parity_split_and_saved_snapshot(app):
    client = app.test_client()
    first = calculate(client)
    second = calculate(client, "2")
    expect = first["groups"][0]
    preview = "/reports?kind=shelter&token=" + first["calculation_token"]
    preview_meta, tables = read_report(client.get(preview))
    assert preview_meta["想定人数"] == str(first["header"]["target_people"])
    assert preview_meta["計算基準日"] == first["header"]["base_date"]
    assert tables[0][1][2:8] == [
        str(expect[key]) for key in ("required_quantity", "covered_quantity", "coverage_rate", "shortage_quantity", "people", "days")
    ]
    assert tables[1][1][2:5] == ["52.50", "35.00", expect["included_quantity"]]
    assert tables[2][1][1:3] == ["人数・日数", "試験飲料（L）、試験飲料（箱）"]
    assert tables[3][1][:4] == ["飲料水", "3.00", "L", "試験出典"]
    assert tables[4][2][3] == "1.25"
    assert any(row[6] == "期限切れ除外" and Decimal(row[3]) == 0 for row in tables[5][1:])
    _, second_tables = read_report(client.get("/reports?kind=shelter&token=" + second["calculation_token"]))
    assert second_tables[1][1][2:5] == ["0", "25.00", "25.00"]

    saved = client.post("/api/v1/calculation-runs", json={"calculation_token": first["calculation_token"]})
    assert saved.status_code == 201
    run_path = "/reports?kind=shelter&run_id=" + saved.json["data"]["run"]["run_id"]
    saved_meta, saved_tables = read_report(client.get(run_path))
    assert saved_tables == tables
    assert saved_meta["結果の出所"] == "保存済み計算 #1"
    update(app, "UPDATE stocks SET quantity=99 WHERE stock_id=1")
    update(app, "UPDATE demand_groups SET daily_usage=2,source_text='更新後' WHERE group_id=1")
    update(app, "UPDATE shelters SET name='更新後避難所',target_people=200 WHERE shelter_id=1")
    saved_meta_after, saved_tables_after = read_report(app.test_client().get(run_path))
    assert {k: v for k, v in saved_meta_after.items() if not k.startswith("出力日時")} == {
        k: v for k, v in saved_meta.items() if not k.startswith("出力日時")
    }
    assert read_report(client.get(preview))[1] == saved_tables_after == saved_tables
    assert calculate(client)["groups"][0]["required_quantity"] != expect["required_quantity"]
    with app.app_context():
        connection = db.get_db()
        assert connection.execute("SELECT count(*) FROM calculation_runs").fetchone()[0] == 1
        assert connection.execute("SELECT quantity FROM stocks WHERE stock_id=1").fetchone()[0] == 99


def test_zero_and_unavailable_are_distinct(app):
    client = app.test_client()
    update(app, "DELETE FROM stock_allocations WHERE shelter_id=2")
    zero = calculate(client, "2")
    _, tables = read_report(client.get("/reports?kind=shelter&token=" + zero["calculation_token"]))
    assert tables[1][1][2:5] == ["0", "0", "0.00"]
    assert tables[0][1][8] == "計算済み"
    update(app, "UPDATE demand_groups SET daily_usage=NULL")
    unknown = calculate(client, "2")
    _, tables = read_report(client.get("/reports?kind=shelter&token=" + unknown["calculation_token"]))
    assert tables[1][1][2:5] == ["計算不可"] * 3
    assert tables[3][1][1] == "未設定"
    assert "DAILY_USAGE_MISSING" in tables[2][1][3]


def test_warehouse_uses_same_version_for_details_and_capacity(app, monkeypatch):
    original = warehouse_summary.summary
    attempts = 0

    def summary_after_concurrent_update(connection, warehouse_id):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            other = db.connect_db(app.config["DATABASE"])
            try:
                with db.transaction(other):
                    other.execute("UPDATE stocks SET quantity=40 WHERE stock_id=1")
            finally:
                other.close()
        return original(connection, warehouse_id)

    monkeypatch.setattr(warehouse_summary, "summary", summary_after_concurrent_update)
    _, (capacity, details) = read_report(app.test_client().get("/reports?kind=warehouse&warehouse_id=1"))
    assert attempts == 2
    assert capacity[1][5] == "8.40"
    assert details[1][4] == "40.0"


def test_full_export_and_empty_and_invalid_targets(app):
    client = app.test_client()
    with app.app_context(), db.transaction(db.get_db()) as connection:
        connection.executemany(
            "INSERT INTO stocks(stock_id,warehouse_id,item_id,location,quantity,expiry_state) VALUES(?,2,1,?,1,'none')",
            ((stock_id, f"追加入庫{stock_id}") for stock_id in range(100, 1100)),
        )
    assert len(client.get("/api/v1/stocks?limit=200").json["data"]) == 200
    _, (_, rows) = read_report(client.get("/reports?kind=warehouse"))
    assert len(rows[1:]) == 1006
    assert rows[-1][6] == "追加入庫1099"
    _, (_, empty) = read_report(client.get("/reports?kind=warehouse&warehouse_id=3"))
    assert len(empty) == 1

    for path, status in (
        ("?kind=missing", 400), ("?kind=ward&base_date=2026-10-01", 400),
        ("?kind=warehouse&warehouse_id=999", 404), ("?kind=warehouse&warehouse_id=-1", 422),
        ("?kind=shelter&token=missing", 409), ("?kind=shelter&run_id=999", 404),
        ("?kind=shelter&run_id=1&token=1", 400), ("?kind=ward&kind=shelter", 400),
    ):
        response = client.get("/reports" + path)
        assert response.status_code == status
        assert b'role="alert"' in response.data and b'id="report-csv"' not in response.data


def test_missing_database_returns_read_failure_without_creating_db(tmp_path):
    database = tmp_path / "missing.sqlite3"
    app = create_app({"TESTING": True, "DATABASE": database})
    response = app.test_client().get("/reports")
    assert response.status_code == 503
    assert "接続を確認して再表示してください" in response.get_data(as_text=True)
    assert b'id="report-csv"' not in response.data
    assert not database.exists()
