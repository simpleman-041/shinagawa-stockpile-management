from contextlib import closing
from decimal import Decimal

import pytest

from app import create_app, db
from app.services import public_stockpile as source
from tools import seed_public_stockpile as seed


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "public-stockpile.sqlite3"
    app = create_app({"DATABASE": path, "TESTING": True})
    with app.app_context():
        db.init_db()
    with closing(db.connect_db(path)) as connection, db.transaction(connection):
        for row in source.read_rows("warehouses.csv"):
            dedicated = row["role"] == "dedicated"
            connection.execute(
                "INSERT INTO warehouses(name,facility_type,address,capacity_m3,allocation_mode) VALUES(?,?,?,?,?)",
                (row["name"], "試験用", "試験用住所", 100 if dedicated else None, "dedicated" if dedicated else None),
            )
        connection.executemany("INSERT INTO shelters(name,address) VALUES(?,?)",
                               [(name, "試験用住所") for name in seed.ASSIGNMENT_LIMITS])
        connection.execute(
            "INSERT INTO shelter_warehouses(shelter_id,warehouse_id) "
            "SELECT shelter_id,warehouse_id FROM shelters,warehouses WHERE shelters.name=? AND warehouses.name=?",
            (seed.DEDICATED_SHELTER, seed.DEDICATED_NAME),
        )
    return path, app


def test_initial_totals_idempotence_and_current_stock(database):
    path, app = database
    _, report = seed.run(path, apply=True)
    assert len(report) == 77
    assert [(r[0], r[6]) for r in report if r[6]] == [(61, 480), (65, 13)]
    assert all(row[4] == row[5] + row[6] for row in report)

    with closing(db.connect_db(path)) as connection:
        assert connection.execute("SELECT count(DISTINCT warehouse_id) FROM stocks").fetchone()[0] == 29
        water = connection.execute(
            "SELECT s.stock_id,s.quantity,s.warehouse_id FROM stocks s JOIN items i USING(item_id) "
            "JOIN warehouses w USING(warehouse_id) WHERE i.name=? AND w.name=?",
            ("飲料水（500ml）", "大崎備蓄倉庫"),
        ).fetchone()
        assert connection.execute("SELECT factor_x100 FROM item_conversions JOIN items USING(item_id) WHERE name=?",
                                  ("飲料水（500ml）",)).fetchone()[0] == 50
        actor = connection.execute("SELECT operator_id FROM operators").fetchone()[0]
        initial_rows = connection.execute("SELECT count(*) FROM stock_movements").fetchone()[0]

    url = f"/api/v1/stocks/{water['stock_id']}"
    client = app.test_client()
    response = client.post(f"{url}/movements", json={"kind": "in", "quantity": "1", "operator_id": str(actor)})
    assert response.status_code == 201
    assert seed.run(path, apply=True)[1] == report
    current = client.get(url).json["data"]["stock"]
    assert Decimal(current["quantity"]) == Decimal(str(water["quantity"])) + 1
    summary = client.get(f"/api/v1/warehouses/{water['warehouse_id']}/summary").json["data"]
    assert summary["capacity"]["state"] == "unavailable"
    assert summary["exercise_capacity"]["state"] == "computed"
    assert "公開数量に基づく演習データ" in client.get("/stocks").get_data(as_text=True)

    with closing(db.connect_db(path)) as connection:
        assert connection.execute("SELECT count(*) FROM stock_movements").fetchone()[0] == initial_rows + 1
        assert db.check_database(connection) == db.EXPECTED_SCHEMA_COUNTS
        with db.transaction(connection):
            connection.execute("UPDATE warehouses SET capacity_m3=NULL WHERE warehouse_id=?", (water["warehouse_id"],))
    summary = client.get(f"/api/v1/warehouses/{water['warehouse_id']}/summary").json["data"]
    assert summary["exercise_capacity"]["state"] == "unavailable"
    assert len(list(path.parent.glob("*-before-public-stockpile-*.sqlite3"))) == 1


def test_conflict_rolls_back_warehouse_settings(database):
    path, _ = database
    with closing(db.connect_db(path)) as connection, db.transaction(connection):
        connection.execute("INSERT INTO demand_groups(name) VALUES(?)", ("既存の計算条件",))
    with pytest.raises(RuntimeError, match="既存の計算条件"):
        seed.run(path, apply=True)
    with closing(db.connect_db(path)) as connection:
        assert connection.execute("SELECT count(*) FROM items").fetchone()[0] == 0
        assert not source.installed(connection)
        assert connection.execute("SELECT count(*) FROM warehouses WHERE allocation_mode IS NULL AND capacity_m3 IS NULL").fetchone()[0] == 28
        assert connection.execute("SELECT count(*) FROM shelter_warehouses").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM demand_groups").fetchone()[0] == 1
