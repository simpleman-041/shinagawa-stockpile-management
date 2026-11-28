"""既存の在庫と計算時点の結果から、画面とCSVで共用する報告書を作る。"""

import csv
import io
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext

from app import db
from app.services import stocks, warehouse_summary


TITLES = {
    "ward": "区全体の備蓄物資一覧",
    "warehouse": "倉庫別備蓄状況報告書",
    "shelter": "避難所別備蓄充足状況報告書",
}
JST = timezone(timedelta(hours=9))
EXERCISE = "演習用データ（公開情報を反映した項目と演習上の設定を含みます）"
UNSET = "未設定"
UNAVAILABLE = "計算不可"
EXPIRY = {
    "valid": "期限内", "near": "期限接近", "expired": "期限切れ",
    "none": "期限不要", "unconfirmed": "期限未確認",
}
RESULT_STATES = {"computed": "計算済み", "partial": "一部計算不可", "unavailable": UNAVAILABLE}
WAREHOUSE_MODES = {"dedicated": "専用", "shared": "共有", None: UNSET}


@dataclass
class Table:
    title: str
    headers: tuple
    rows: list


@dataclass
class Report:
    kind: str
    exported_at: datetime
    metadata: list
    tables: list[Table]

    @property
    def title(self):
        return TITLES[self.kind]

    @property
    def filename(self):
        return f"{self.title}_{self.exported_at.date().isoformat()}.csv"

    def csv_text(self):
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(("項目", "内容"))
        writer.writerows(csv_row(row) for row in self.metadata)
        for table in self.tables:
            writer.writerow(())
            writer.writerow(table.headers)
            writer.writerows(csv_row(row) for row in table.rows)
        return "\ufeff" + buffer.getvalue()


def csv_row(row):
    # 引用符で囲む処理はcsv.writerに委ねる。入力された文字列だけ数式評価を防ぐ。
    for cell in row:
        if isinstance(cell, str):
            normalized = unicodedata.normalize("NFKC", cell)
            prefix = normalized.lstrip("\ufeff \t\r\n\v\f")
            if normalized.startswith(("\t", "\r", "\n")) or prefix.startswith(("=", "+", "-", "@")):
                cell = "'" + cell
        yield cell


def quantity(value, missing=UNAVAILABLE):
    return Decimal(value) if value is not None else missing


def local_time(value):
    return value.astimezone(JST).isoformat(sep=" ", timespec="milliseconds")


def metadata(kind, base_date, exported_at):
    return [
        ("報告書名", TITLES[kind]), ("データ区分", EXERCISE),
        ("集計基準日" if kind != "shelter" else "計算基準日", base_date),
        ("出力日時（日本時間）", local_time(exported_at)),
    ]


def ward_report(connection):
    # 避難所の対応・割当を結合せず、各現物在庫行を一度だけ集計する。
    with db.transaction(connection, write=False), localcontext() as context:
        context.prec = 650
        at = datetime.now(JST)
        totals = defaultdict(Decimal)
        for row in connection.execute(
            "SELECT i.item_id,i.category,i.name,i.quantity_unit,s.quantity "
            "FROM stocks s JOIN items i USING(item_id) WHERE s.state='active' "
            "ORDER BY i.category,i.name,i.item_id,i.quantity_unit"
        ):
            key = (row["item_id"], row["category"], row["name"], row["quantity_unit"])
            totals[key] += Decimal(str(row["quantity"]))
    rows = [(index, category, name, total, unit)
            for index, ((_, category, name, unit), total) in enumerate(totals.items(), 1)]
    info = metadata("ward", at.date().isoformat(), at) + [
        ("用途", "公表資料の作成支援"),
        ("集計対象", "全倉庫の有効な在庫明細。品目・管理単位別に現物数量を集計。"),
        ("期限の取扱い", "期限切れ・期限未確認を含む保有数量。"),
    ]
    return Report("ward", at, info, [
        Table("品目別保有数量", ("番号", "種別", "品名", "備蓄数", "単位"), rows),
    ])


def warehouse_options(connection):
    return connection.execute(
        "SELECT warehouse_id,name FROM warehouses ORDER BY name,warehouse_id"
    ).fetchall()


def warehouse_report(connection, warehouse_id):
    for _ in range(3):
        # WH05が倉庫ごとに読取トランザクションを開くため、既存処理を
        # 再利用しつつ他接続の書込みや日付越えを検知し、全体を読み直す。
        version = connection.execute("PRAGMA data_version").fetchone()[0]
        at = datetime.now(JST)
        base = at.date()
        with db.transaction(connection, write=False):
            selected = (
                warehouse_options(connection) if warehouse_id is None else
                [stocks.reference(connection, "warehouses", "warehouse_id", warehouse_id)]
            )
            names = {row["warehouse_id"]: row["name"] for row in selected}
            sql = ("SELECT s.stock_id,i.category FROM stocks s JOIN items i USING(item_id) "
                   "WHERE s.state='active'")
            if warehouse_id is None:
                stock_rows = connection.execute(sql + " ORDER BY s.warehouse_id,s.stock_id")
            else:
                stock_rows = connection.execute(
                    sql + " AND s.warehouse_id=? ORDER BY s.stock_id", (warehouse_id,)
                )
            details = []
            for row in stock_rows:
                view = stocks.view(connection, row["stock_id"], base)
                stock = view["stock"]
                status = view["expiry_status"]
                details.append((
                    "#" + stock["warehouse_id"], names[int(stock["warehouse_id"])], view["item_name"], row["category"],
                    quantity(stock["quantity"]), view["quantity_unit"], stock["location"],
                    stock["expiry_date"] or EXPIRY[status], EXPIRY[status],
                ))
        summaries = [warehouse_summary.summary(connection, wid) for wid in names]
        if (all(summary["base_date"] == base.isoformat() for summary in summaries)
                and connection.execute("PRAGMA data_version").fetchone()[0] == version):
            break
    else:
        raise stocks.StockError("REPORT_SOURCE_CHANGED", "在庫データが更新されました。もう一度表示してください。", status=409)

    capacity_rows = []
    for summary in summaries:
        warehouse, capacity = summary["warehouse"], summary["capacity"]
        level = {"unknown": UNAVAILABLE, "over": "容量超過", "full": "満杯", "available": "空きあり"}
        capacity_rows.append((
            "#" + warehouse["warehouse_id"], warehouse["name"], warehouse["facility_type"],
            WAREHOUSE_MODES[warehouse["allocation_mode"]],
            quantity(capacity["capacity_m3"], UNSET), quantity(capacity["used_volume_m3"]),
            quantity(capacity["usage_rate"]), level[capacity["level"]],
            "\n".join(dict.fromkeys(issue["message"] for issue in capacity["issues"])),
        ))
    info = metadata("warehouse", base.isoformat(), at) + [
        ("対象倉庫", "全倉庫" if warehouse_id is None else names[warehouse_id]),
        ("集計対象", "有効な在庫明細。現物数量と使用容量には期限切れ・期限未確認を含みます。"),
    ]
    return Report("warehouse", at, info, [
        Table("倉庫と容量", ("倉庫ID", "倉庫名", "施設種別", "計算区分", "最大容量（m³）", "使用容量（m³）",
                         "容量使用率（%）", "容量状態", "容量の確認事項"), capacity_rows),
        Table("在庫明細", ("倉庫ID", "倉庫名", "品名", "種別", "在庫数量", "単位", "保管場所", "使用期限", "期限状態"), details),
    ])


def shelter_report(data):
    at = datetime.now(JST)
    saved = "run" in data
    header = data["run"] if saved else data["header"]
    groups = {g["group_id"]: g for g in data["groups"]}
    items = {i["item_id"]: i for i in data["items"]}
    warehouses = {w["warehouse_id"]: w for w in data["warehouses"]}
    names_by_group = defaultdict(list)
    for item in items.values():
        names_by_group[item["group_id"]].append(f'{item["item_name"]}（{item["quantity_unit"]}）')

    # 計算済みスナップショットの換算量を出所別に表示する。
    # 算入・換算の判定と、正式な合計・充足指標は既存計算結果を使用する。
    subtotals = defaultdict(Decimal)
    stock_rows = []
    period_warning = False
    selection = {
        "dedicated": "専用全量", "shared": "共有割当", "unallocated": "共有未割当",
        "expired": "期限切れ除外", "unresolved": "帰属未確定",
    }
    with localcontext() as context:
        context.prec = 650
        for stock in data["stocks"]:
            item = items[stock["item_id"]]
            warehouse = warehouses[stock["warehouse_id"]]
            reason = stock["selection_reason"]
            converted = quantity(stock["converted_quantity"])
            if reason in ("dedicated", "shared") and isinstance(converted, Decimal):
                subtotals[item["group_id"], reason] += converted
            expires = stock["expires_in_period"] and Decimal(stock["included_quantity"]) > 0
            period_warning |= expires
            warnings = []
            if stock["unknown_expiry_warning"]:
                warnings.append("期限未確認を暫定算入")
            if expires:
                warnings.append("目標期間内に期限到来")
            stock_rows.append((
                warehouse["warehouse_name"], item["item_name"], item["quantity_unit"],
                quantity(stock["included_quantity"]), converted,
                stock["expiry_date"] or EXPIRY[stock["expiry_state"]], selection[reason], "、".join(warnings),
            ))

    info = metadata("shelter", header["base_date"], at) + [
        ("避難所名", header["shelter_name"]), ("想定人数", header["target_people"]),
        ("対象日数", header["target_days"]),
        ("計算日時（日本時間）", local_time(datetime.fromisoformat(header["calculated_at"]))),
        ("計算式の版", header["formula_version"]),
        ("結果の出所", f'保存済み計算 #{header["run_id"]}' if saved else "未保存の試算"),
        ("計算状態", RESULT_STATES[header["result_state"]]),
        ("総合の対応可能人数", quantity(header["min_people"])),
        ("総合の対応可能日数", quantity(header["min_days"])),
        ("算入範囲", "期限切れを除外。専用倉庫は対象在庫の全量、共有倉庫は対象避難所への割当分を算入。"),
    ]
    if saved:
        info.append(("保存日時（日本時間）", local_time(datetime.fromisoformat(header["saved_at"]))))
    if header["has_unknown_expiry"]:
        info.append(("警告", "期限未確認の在庫を暫定算入しています。"))
    if period_warning:
        info.append(("警告", "目標期間内に期限が到来する算入在庫があります。"))

    results, basis, split, limits_and_warnings = [], [], [], []
    for gid, group in groups.items():
        name, unit = group["group_name"], group["calculation_unit"] or UNSET
        values = [quantity(group[key]) for key in (
            "required_quantity", "covered_quantity", "coverage_rate", "shortage_quantity", "people", "days"
        )]
        results.append((name, unit, *values, RESULT_STATES[group["result_state"]]))
        basis.append((name, quantity(group["daily_usage"], UNSET), unit, group["source_text"] or UNSET,
                      group["version_or_date"] or UNSET, group["conditions"] or UNSET))
        included = group["included_quantity"]
        split.append((
            name, unit,
            subtotals[gid, "dedicated"] if included is not None else UNAVAILABLE,
            subtotals[gid, "shared"] if included is not None else UNAVAILABLE,
            quantity(included), quantity(group["reference_quantity"]),
        ))
        limits = [label for key, label in (("limits_people", "人数"), ("limits_days", "日数")) if group[key]]
        notes = ["期限未確認を暫定算入"] if group["has_unknown_expiry"] else []
        if group["unavailable_reason"]:
            notes.append(group["unavailable_reason"])
        if limits or notes:
            limits_and_warnings.append((name, "・".join(limits), "、".join(names_by_group[gid]) if limits else "", "\n".join(notes)))

    conversions = [
        (item["item_name"], groups[item["group_id"]]["group_name"], item["quantity_unit"],
         Decimal(item["factor_x100"]).scaleb(-2) if item["factor_x100"] is not None else UNSET,
         item["source_text"] or UNSET, item["version_or_date"] or UNSET, item["conditions"] or UNSET)
        for item in items.values()
    ]
    return Report("shelter", at, info, [
        Table("充足状況", ("需要", "単位", "必要量", "充足量", "充足率（%）", "不足量",
                       "対応可能人数", "対応可能日数", "状態"), results),
        Table("計算対象在庫（需要ごとの共通単位）",
              ("需要", "単位", "専用倉庫の算入量", "共有倉庫からの割当算入量", "計算対象在庫量の合計", "参考量"), split),
        Table("制約と警告", ("需要", "制約となる指標", "制約需要の対象品目", "警告・計算不可理由"), limits_and_warnings),
        Table("使用量基準", ("需要", "1人1日当たり使用量", "単位", "出典", "版・日付", "適用条件"), basis),
        Table("対象品目と換算", ("品目", "需要", "管理単位", "換算係数", "換算の出典", "版・日付", "適用条件"), conversions),
        Table("在庫の算入根拠", ("倉庫名", "品目", "管理単位", "算入量（管理単位）", "換算量（共通単位）",
                              "使用期限", "算入・除外理由", "警告"), stock_rows),
    ])
