"""報告書の選択と印刷用プレビュー。CSVも表示時点の同じデータを使う。"""

import sqlite3

from flask import Blueprint, current_app, make_response, render_template, request

from app import db
from app.routes.calculations import entry
from app.routes.stocks import identifier
from app.services import calculations, reports
from app.services.stocks import StockError


reports_bp = Blueprint("reports", __name__)


@reports_bp.after_request
def protect_report_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@reports_bp.get("/reports")
def report_page():
    kind = request.args.get("kind", "ward")
    options, report, warehouse_id = [], None, None
    error, status = None, 200
    try:
        fields = {"ward": set(), "warehouse": {"warehouse_id"}, "shelter": {"token", "run_id"}}
        if kind not in fields:
            kind = "ward"
            raise StockError("INVALID_REPORT", "報告書の種類を選び直してください。", status=400)
        args = request.args
        if any(key not in fields[kind] | {"kind"} or len(args.getlist(key)) != 1 for key in args):
            raise StockError("INVALID_REPORT", "報告書の出力条件を確認してください。", status=400)
        if kind == "ward":
            report = reports.ward_report(db.get_db())
        elif kind == "warehouse":
            connection = db.get_db()
            options = reports.warehouse_options(connection)
            if args.get("warehouse_id"):
                warehouse_id = identifier(args["warehouse_id"], "/query/warehouse_id")
            report = reports.warehouse_report(connection, warehouse_id)
        elif "token" in args and "run_id" in args:
            raise StockError("INVALID_REPORT", "試算または保存済み計算を1件指定してください。", status=400)
        elif "run_id" in args:
            run_id = identifier(args["run_id"], "/query/run_id")
            report = reports.shelter_report(calculations.get_saved(db.get_db(), run_id))
        elif "token" in args:
            result = calculations.validate_frozen(entry(args["token"])["frozen"])
            report = reports.shelter_report(result)
    except StockError as issue:
        error, status = issue.message, issue.status
    except (sqlite3.Error, OSError):
        current_app.logger.exception("報告書のデータを取得できませんでした。")
        error, status = "報告書のデータを取得できません。接続を確認して再表示してください。", 503
    return make_response(render_template(
        "reports.html", kind=kind, titles=reports.TITLES, options=options,
        warehouse_id=warehouse_id, report=report, error=error,
    ), status)
