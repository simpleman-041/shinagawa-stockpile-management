"""2026-10-01の品川区公表備蓄を通常DBへ一度だけ登録する。"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import sqlite3

from app import create_app, db
from app.services import public_stockpile as source, stocks


ROLES = ("central", "logistics", "district", "local", "field", "responder", "school", "station")
PROFILES = {
    "staple":     (4, 4,  6, 7, 1, 4, 5, 3),
    "water":      (2, 3,  7, 7, 5, 1, 2, 4),
    "care":       (3, 1,  6, 7, 0, 2, 8, 1),
    "interior":   (4, 2,  6, 5, 0, 1, 8, 0),
    "bedding":    (6, 6,  6, 4, 1, 3, 5, 1),
    "outdoor":    (3, 1,  6, 3, 8, 4, 3, 2),
    "appliances": (4, 1,  6, 4, 0, 2, 7, 0),
    "toilet":     (5, 5,  6, 6, 4, 3, 6, 3),
    "hygiene":    (5, 3,  6, 7, 2, 4, 6, 3),
    "clothing":   (6, 8,  5, 4, 1, 3, 4, 3),
    "pets":       (3, 2,  5, 3, 7, 0, 0, 0),
    "light":      (3, 1,  5, 6, 6, 7, 5, 3),
    "team":       (4, 1,  6, 4, 3, 7, 6, 2),
    "central":    (1, 0,  0, 0, 0, 0, 0, 0),
    "generator":  (7, 2,  6, 0, 1, 0, 0, 0),
    "field":      (4, 2,  6, 0, 7, 4, 0, 0),
    "response":   (0, 0,  4, 6, 6, 4, 7, 3),
    "reserve":    (6, 5,  2, 0, 0, 0, 0, 0),
}
ZONES = {
    "staple": "食料棚", "water": "飲料区画", "care": "要配慮者用品棚",
    "interior": "屋内設営区画", "bedding": "寝具区画", "outdoor": "屋外設営区画",
    "appliances": "家電区画", "toilet": "トイレ用品区画", "hygiene": "衛生用品棚",
    "clothing": "衣類区画", "pets": "ペット用品区画", "light": "照明棚",
    "team": "救援班用区画", "central": "搬出待機区画", "generator": "機材区画",
    "field": "作業資機材区画", "battery": "電源機器区画", "lighting": "照明資機材区画",
}
UNPLACED = {
    "unplaced_fuel": "対応する保管条件を満たす登録倉庫を特定できない",
    "unplaced_medical": "医療救護所指定校用の保管先を登録倉庫から特定できない",
}
DEDICATED_NAME = "大崎備蓄倉庫"
DEDICATED_SHELTER = "品川学園"
# p.9を、登録済みの3避難所に限った初動用の上限の参考にする。
DEDICATED_AMOUNT = {1: 700, 2: 500, 3: 800, 4: 1316, 5: 480, 6: 300, 9: 8,
                    10: 2, 13: 120, 14: 20, 18: 65, 19: 300, 25: 3200,
                    26: 6, 34: 30, 43: 15, 47: 250, 50: 6, 53: 2500, 63: 15, 69: 1}
LINKS = {"御殿山倉庫": ("品川学園", "御殿山小学校"), "天王洲倉庫": ("台場小学校",)}
ASSIGNMENT_LIMITS = {
    "品川学園": {1: 350, 2: 250, 3: 400, 4: 700, 25: 1800, 50: 3},
    "御殿山小学校": {1: 250, 2: 200, 3: 300, 4: 850, 25: 2500, 50: 4, 69: 1},
    "台場小学校": {1: 300, 2: 250, 3: 350, 4: 1000, 25: 2600, 50: 4, 69: 1},
}
WATER_GUIDE = "https://www.maff.go.jp/j/zyukyu/foodstock/imadoki/imadoki02_10.html"
TOILET_GUIDE = "https://www.bousai.go.jp/kohou/kouhoubousai/r06/111/news_08.html"
FOOD_GUIDE = "https://gikai.city.shinagawa.tokyo.jp/wp-content/themes/shinagawakugikai/pdf/2026.06.08ken02.pdf"
GROUPS = (
    ("主食（演習）", "食", 0, 3, FOOD_GUIDE, "2026-06-08", {1: 100, 2: 100, 3: 100}),
    ("飲料水（演習）", "L", 1, 3, WATER_GUIDE, "2026-11-29参照", {4: 50}),
    ("携帯トイレ（演習）", "回", 0, 5, TOILET_GUIDE, "2026-11-29参照", {25: 100}),
)
ALIASES = {10: ("アレルギー用粉ミルク",)}


def read_catalog():
    records = source.read_rows("catalog.csv")
    numbers = [int(row["source_row"]) for row in records]
    if numbers != list(range(1, 78)):
        raise RuntimeError("公表資料の行番号が1〜77の連番ではありません。")
    return dict(zip(numbers, records, strict=True))


def split_units(quantity, warehouses, profile):
    weights = {name: Fraction(capacity) * profile[ROLES.index(role)]
               for name, (_, capacity, role) in warehouses.items() if role in ROLES}
    weights = {name: weight for name, weight in weights.items() if weight > 0}
    weight_sum = sum(weights.values())
    quotas = {name: quantity * weight / weight_sum for name, weight in weights.items()}
    placements = {name: int(quota) for name, quota in quotas.items()}
    order = sorted(quotas, key=lambda name: (-(quotas[name] - placements[name]), name))
    for name in order[:quantity - sum(placements.values())]:
        placements[name] += 1
    return {name: qty for name, qty in placements.items() if qty > 0}


def make_plan(connection, catalog):
    records = connection.execute("SELECT * FROM warehouses ORDER BY warehouse_id").fetchall()
    references, _ = source.volume_settings()
    if {source.key(row["name"]) for row in records} != set(references) or len(records) != len(references):
        raise RuntimeError("登録済み倉庫と配置台帳が一致しません。倉庫は変更していません。")
    warehouses = {}
    for row in records:
        settings = references[source.key(row["name"])]
        capacity = (source.exercise_capacity(settings) if row["capacity_m3"] is None
                    else Decimal(str(row["capacity_m3"])))
        warehouses[settings["name"]] = row, capacity, settings["role"]

    placements, used = {}, Counter()
    for number, item in catalog.items():
        rule = item["placement"]
        total = int(item["quantity"])
        dedicated = DEDICATED_AMOUNT.get(number, 0)
        if rule in UNPLACED:
            plan = {}
        elif rule in ("battery", "lighting"):
            # p.8の区民避難所向け数量を地域拠点の供給枠として使う。
            local = {"battery": 52, "lighting": 60}[rule] - dedicated
            regional = split_units(local, warehouses, PROFILES["response"])
            reserve = split_units(total - dedicated - local, warehouses, PROFILES["reserve"])
            plan = dict(Counter(regional) + Counter(reserve))
        else:
            plan = split_units(total - dedicated, warehouses, PROFILES[rule])
        if dedicated:
            plan[DEDICATED_NAME] = dedicated
        placements[number] = plan
        for name, qty in plan.items():
            used[name] += qty * Decimal(item["packed_litres"]) / 1000
        if sum(plan.values()) != (0 if rule in UNPLACED else total):
            raise RuntimeError(f"原表{number}の配置数量が一致しません。")
    if used.keys() != warehouses.keys():
        raise RuntimeError("在庫の配置がない登録済み倉庫があります。")
    overflow = [f"{name} {used[name]:.2f}/{capacity:.2f} m³"
                for name, (_, capacity, _) in warehouses.items() if used[name] > capacity]
    if overflow:
        raise RuntimeError("演習設定上の容量超過: " + ", ".join(overflow))
    return warehouses, placements


def configure_warehouses(connection, warehouses):
    shelters = {row["name"]: row["shelter_id"] for row in connection.execute("SELECT * FROM shelters")}
    if not set(ASSIGNMENT_LIMITS) <= shelters.keys():
        raise RuntimeError("演習対象の登録済み避難所が揃っていません。")
    dedicated_id = warehouses[DEDICATED_NAME][0]["warehouse_id"]
    if warehouses[DEDICATED_NAME][0]["allocation_mode"] != "dedicated" or list(map(tuple, connection.execute(
        "SELECT shelter_id FROM shelter_warehouses WHERE warehouse_id=?", (dedicated_id,)
    ))) != [(shelters[DEDICATED_SHELTER],)]:
        raise RuntimeError("既存の大崎備蓄倉庫と品川学園の専用対応を確認できません。")
    for name, (warehouse, capacity, _) in warehouses.items():
        wid = warehouse["warehouse_id"]
        if warehouse["capacity_m3"] is None:
            connection.execute("UPDATE warehouses SET capacity_m3=? WHERE warehouse_id=?", (stocks.stored_quantity(capacity), wid))
        if name == DEDICATED_NAME:
            continue
        old_links = {row[0] for row in connection.execute("SELECT shelter_id FROM shelter_warehouses WHERE warehouse_id=?", (wid,))}
        required = {shelters[target] for target in LINKS.get(name, ())}
        if (warehouse["allocation_mode"] not in (None, "shared") or old_links - required or
                connection.execute("SELECT 1 FROM stocks WHERE warehouse_id=? AND state='active' LIMIT 1", (wid,)).fetchone()):
            raise RuntimeError(f"{name}に既存の倉庫区分・対応または有効在庫があります。")
        if warehouse["allocation_mode"] is None:
            connection.execute("UPDATE warehouses SET allocation_mode='shared' WHERE warehouse_id=?", (wid,))
        connection.executemany("INSERT INTO shelter_warehouses(shelter_id,warehouse_id) VALUES(?,?)",
                               ((target, wid) for target in sorted(required - old_links)))
    return shelters


def configure_items(connection, catalog):
    existing = connection.execute("SELECT * FROM items").fetchall()
    item_ids = {}
    for number, item in catalog.items():
        names = {source.key(value) for value in (item["name"], *ALIASES.get(number, ()))}
        matches = [row for row in existing if source.key(row["name"]) in names]
        volume = (Decimal(item["packed_litres"]) / 1000).normalize()
        stored_volume = stocks.stored_quantity(volume) if volume.as_tuple().exponent >= -2 else None
        divisible = int(item["unit"] == "ℓ")
        if not matches:
            item_ids[number] = connection.execute(
                "INSERT INTO items(name,category,quantity_unit,unit_volume_m3,is_divisible,near_expiry_days) VALUES(?,?,?,?,?,?)",
                (item["name"], item["category"], item["unit"], stored_volume, divisible, 90 if number <= 13 else 60),
            ).lastrowid
            continue
        if (len(matches) != 1 or matches[0]["quantity_unit"] != item["unit"] or
                matches[0]["registration_state"] != "active" or matches[0]["is_divisible"] != divisible):
            raise RuntimeError(f"原表{number}に対応する既存品目の単位・状態を確認してください。")
        iid = matches[0]["item_id"]
        if connection.execute("SELECT 1 FROM stocks WHERE item_id=? LIMIT 1", (iid,)).fetchone():
            raise RuntimeError(f"原表{number}に対応する既存在庫があります。数量を上書きせず中止しました。")
        connection.execute("UPDATE items SET name=?,category=?,unit_volume_m3=coalesce(unit_volume_m3,?) WHERE item_id=?",
                           (item["name"], item["category"], stored_volume, iid))
        item_ids[number] = iid
    return item_ids


def configure_groups(connection, item_ids):
    if connection.execute("SELECT 1 FROM demand_groups LIMIT 1").fetchone():
        raise RuntimeError("既存の計算条件があります。演習条件で上書きしないため中止しました。")
    for name, unit, divisible, usage, url, edition, factors in GROUPS:
        group_id = connection.execute(
            "INSERT INTO demand_groups(name,calculation_unit,is_divisible,daily_usage,source_text,version_or_date,conditions) "
            "VALUES(?,?,?,?,?,?,?)",
            (name, unit, divisible, usage, url, edition, "演習上の1人1日量。公表在庫の達成目標とは区別する。"),
        ).lastrowid
        for number, factor in factors.items():
            note = "表示容量500mL÷1,000 = 0.50L/本" if number == 4 else "原表の1管理単位を計算上の1食または1回とする"
            connection.execute(
                "INSERT INTO item_conversions(item_id,group_id,factor_x100,source_text,version_or_date,conditions) VALUES(?,?,?,?,?,?)",
                (item_ids[number], group_id, factor, f"{source.SOURCE_URL} 原表{number}。{note}", source.REFERENCE_DATE,
                 "演習の主食・飲料水・携帯トイレに限って算入する。"),
            )


def insert_inventory(connection, catalog, warehouses, placements, item_ids, shelters):
    operator = connection.execute("INSERT INTO operators(name) VALUES(?)", (source.OPERATOR,)).lastrowid
    timestamp = stocks.timestamp()
    for number, plan in placements.items():
        item = catalog[number]
        expiry = item["expiry"]
        state, expiry_date = (expiry, None) if expiry in ("none", "unconfirmed") else ("dated", date.fromisoformat(expiry).isoformat())
        for name, value in plan.items():
            quantity = stocks.stored_quantity(value, item["unit"] == "ℓ")
            stock_id = connection.execute(
                "INSERT INTO stocks(warehouse_id,item_id,location,quantity,expiry_state,expiry_date) VALUES(?,?,?,?,?,?)",
                (warehouses[name][0]["warehouse_id"], item_ids[number], f"演習・{ZONES[item['placement']]}", quantity, state, expiry_date),
            ).lastrowid
            connection.execute(
                "INSERT INTO stock_movements(stock_id,operator_id,operator_name,kind,quantity,registered_at,reason,merge_generation) "
                "VALUES(?,?,?,'in',?,?,?,0)",
                (stock_id, operator, source.OPERATOR, quantity, timestamp, f"{source.REASON_PREFIX}{number:02d}"),
            )
            remaining = value
            for target in LINKS.get(name, ()):
                allocated = min(remaining, ASSIGNMENT_LIMITS[target].get(number, 0))
                if allocated:
                    connection.execute("INSERT INTO stock_allocations(stock_id,shelter_id,quantity) VALUES(?,?,?)",
                                       (stock_id, shelters[target], stocks.stored_quantity(allocated, item["unit"] == "ℓ")))
                    remaining -= allocated
    connection.executemany("UPDATE shelters SET setup_state='complete' WHERE shelter_id=?",
                           ((shelters[name],) for name in ASSIGNMENT_LIMITS))


def reconcile(connection, catalog, *, initial=False):
    placed, counts, seen, item_ids = Counter(), Counter(), set(), defaultdict(set)
    rows = connection.execute(
        "SELECT m.stock_id,m.quantity,m.reason,m.kind,s.item_id,s.quantity AS current_quantity,"
        "s.state,i.quantity_unit FROM stock_movements m JOIN stocks s USING(stock_id) JOIN items i USING(item_id) "
        "WHERE m.operator_name=? AND m.reason LIKE ? ORDER BY m.movement_id",
        (source.OPERATOR, source.REASON_PREFIX + "%"),
    )
    for row in rows:
        number = int(row["reason"].removeprefix(source.REASON_PREFIX))
        qty = Decimal(str(row["quantity"]))
        if (number not in catalog or row["kind"] != "in" or row["stock_id"] in seen or
                catalog[number]["unit"] != row["quantity_unit"] or qty <= 0 or qty != int(qty)):
            raise RuntimeError("初期配置履歴に不整合があります。")
        if initial and (int(qty) != row["current_quantity"] or row["state"] != "active"):
            raise RuntimeError(f"原表{number}の現在庫と登録数量が一致しません。")
        seen.add(row["stock_id"])
        item_ids[number].add(row["item_id"])
        placed[number] += int(qty)
        counts[number] += 1
    result = []
    for number, item in catalog.items():
        published = int(item["quantity"])
        reason = UNPLACED.get(item["placement"], "")
        unplaced = published if reason else 0
        if placed[number] + unplaced != published or len(item_ids[number]) != int(not reason):
            raise RuntimeError(f"原表{number}の公表数量と初期登録記録が一致しません。")
        if initial:
            registered = connection.execute("SELECT item_id FROM items WHERE name=? AND category=? AND quantity_unit=?",
                                            (item["name"], item["category"], item["unit"])).fetchall()
            if len(registered) != 1 or (not reason and registered[0][0] not in item_ids[number]):
                raise RuntimeError(f"原表{number}の登録品目名・分類・単位が一致しません。")
        result.append((number, item["category"], item["name"], item["unit"], published, placed[number], unplaced,
                       counts[number], reason, item["pdf_page"], source.REFERENCE_DATE, source.SOURCE_URL))
    if connection.execute(
        "SELECT 1 FROM stock_allocations a JOIN stocks s USING(stock_id) JOIN warehouses w USING(warehouse_id) "
        "LEFT JOIN shelter_warehouses sw ON sw.warehouse_id=w.warehouse_id AND sw.shelter_id=a.shelter_id "
        "WHERE s.state!='active' OR w.allocation_mode IS NOT 'shared' OR sw.shelter_id IS NULL "
        "UNION ALL SELECT 1 FROM stock_allocations JOIN stocks USING(stock_id) "
        "GROUP BY stock_id HAVING round(sum(stock_allocations.quantity),2)>stocks.quantity"
    ).fetchone():
        raise RuntimeError("共有在庫の割当上限または倉庫対応に不整合があります。")
    return result


def backup_database(path):
    timestamp = datetime.now(timezone(timedelta(hours=9))).strftime("%Y%m%d-%H%M%S-%f")
    backup = path.with_name(f"{path.stem}-before-public-stockpile-{timestamp}.sqlite3")
    with closing(db.connect_db(path)) as reader, closing(sqlite3.connect(backup)) as copy:
        reader.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"バックアップの整合性確認に失敗しました。{backup}")
    return backup


def run(path, *, apply=False, check=False):
    catalog = read_catalog()
    with closing(db.connect_db(path)) as connection, db.transaction(connection, write=apply):
        db.check_database(connection)
        if source.installed(connection):
            return "初期配置履歴を照合しました（追加登録なし）", reconcile(connection, catalog)
        if check:
            raise RuntimeError("本公表版の初期配置は未登録です。")
        warehouses, placements = make_plan(connection, catalog)
        if not apply:
            return f"配置計画 {len(catalog)}品目・{len(warehouses)}倉庫・{sum(map(len, placements.values()))}在庫行", None
        backup = backup_database(path)
        shelters = configure_warehouses(connection, warehouses)
        items = configure_items(connection, catalog)
        configure_groups(connection, items)
        insert_inventory(connection, catalog, warehouses, placements, items, shelters)
        results = reconcile(connection, catalog, initial=True)
        for name, (warehouse, _, _) in warehouses.items():
            row = connection.execute("SELECT * FROM warehouses WHERE warehouse_id=?", (warehouse["warehouse_id"],)).fetchone()
            estimate = source.capacity_estimate(connection, row)
            if estimate["state"] != "computed" or estimate["level"] == "over":
                raise RuntimeError(f"{name}の演習容量見積りを確認してください。")
        db.check_database(connection)
        return f"登録完了。バックアップ {backup}", results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path(create_app().config["DATABASE"]))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="バックアップを作成して登録する。指定なしでは配置計画のみ。")
    mode.add_argument("--check", action="store_true", help="登録済みの初期配置履歴を照合する。")
    parser.add_argument("--report", type=Path, help="照合結果をCSVファイルとして出力する。")
    args = parser.parse_args()
    target = args.database.resolve()
    report = args.report.resolve() if args.report is not None else None
    if report is not None and (report == target or report.suffix.lower() != ".csv" or not report.parent.is_dir()):
        parser.error("--report には既存ディレクトリ内のCSVパスを指定してください。")
    message, results = run(target, apply=args.apply, check=args.check)
    print(message)
    if results is not None:
        print(f"照合一致 {len(results)}/77行 / 初期在庫 {sum(row[7] for row in results)}件 / 未配置 {sum(row[6]>0 for row in results)}品目")
        if report is not None:
            with report.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(("原表番号", "種別", "品名", "単位", "公表数量", "初期配置数量", "未配置数量",
                                 "初期在庫行数", "未配置理由", "原本PDF頁", "基準日", "出典URL"))
                writer.writerows(results)


if __name__ == "__main__":
    main()
