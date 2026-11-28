"""品川区の公表値を使った演習データの出典と補助容量見積り。"""

import csv
from decimal import Decimal, ROUND_HALF_UP, localcontext
from functools import lru_cache
from pathlib import Path
from unicodedata import normalize


REFERENCE_DATE = "2026-10-01"
SOURCE_URL = "https://www.city.shinagawa.tokyo.jp/_res/projects/default_project/_page_/001/011/497/bussilist.pdf"
OPERATOR = "公開備蓄データ整備（演習）"
REASON_PREFIX = f"品川区備蓄物資一覧 {REFERENCE_DATE} 演習初期配置 #"
DATA = Path(__file__).resolve().parents[2] / "data" / "public-stockpile" / REFERENCE_DATE


def key(value):
    return "".join(normalize("NFKC", value).split())


def read_rows(filename):
    with (DATA / filename).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@lru_cache(maxsize=1)
def volume_settings():
    warehouses = {key(row["name"]): row for row in read_rows("warehouses.csv")}
    items = {(key(row["name"]), row["unit"]): Decimal(row["packed_litres"]) / 1000
             for row in read_rows("catalog.csv")}
    return warehouses, items


def installed(connection):
    return connection.execute(
        "SELECT 1 FROM operators WHERE name=?", (OPERATOR,)
    ).fetchone() is not None


def exercise_capacity(row):
    # 延床面積を基準に、棚・動線を含む演習モデルで一律1.2 m³/m²を仮定する。
    return (Decimal(row["floor_m2"]) * Decimal("1.2")).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def capacity_estimate(connection, warehouse):
    if not installed(connection):
        return None
    warehouse_settings, unit_estimates = volume_settings()
    if key(warehouse["name"]) not in warehouse_settings:
        return None
    recorded_capacity = warehouse["capacity_m3"]
    if not recorded_capacity:
        return {"state": "unavailable", "issues": [{"message": "保管可能容量が未設定または0です。"}]}
    with localcontext() as context:
        context.prec = 1000
        capacity = Decimal(str(recorded_capacity))
        used = Decimal(0)
        missing_volumes = set()
        for row in connection.execute(
            "SELECT i.name,i.quantity_unit,i.unit_volume_m3,s.quantity FROM stocks s JOIN items i USING(item_id) "
            "WHERE s.warehouse_id=? AND s.state='active'", (warehouse["warehouse_id"],),
        ):
            volume = row["unit_volume_m3"]
            volume = (unit_estimates.get((key(row["name"]), row["quantity_unit"])) if volume is None
                      else Decimal(str(volume)))
            if volume is None:
                missing_volumes.add(row["name"])
            else:
                used += Decimal(str(row["quantity"])) * volume
        if missing_volumes:
            return {"state": "unavailable", "issues": [
                {"message": f"{name}の単位容積が未設定です。"} for name in sorted(missing_volumes)
            ]}

        def display(value):
            return format(value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP), "f")

        return {"state": "computed", "used_volume_m3": display(used), "capacity_m3": display(capacity),
                "usage_rate": display(used / capacity * 100),
                "level": "over" if used > capacity else "full" if used == capacity else "available", "issues": []}
