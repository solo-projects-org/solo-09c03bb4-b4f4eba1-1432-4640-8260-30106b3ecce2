"""码头水尺复核 Flask 应用工厂。"""
from __future__ import annotations

import os

from flask import Flask

from .db import close_db, init_db


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    default_db = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "data", "metrology.db")
    )
    app.config.update(
        DB_PATH=os.environ.get("METRO_DB", default_db),
        SECRET_KEY=os.environ.get("SECRET_KEY", "metro-draft-local-secret"),
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,  # CSV 上传上限 8 MB
    )
    if config:
        app.config.update(config)

    # 中文 JSON 不转义
    try:
        app.json.ensure_ascii = False
    except AttributeError:  # 老版本 Flask 兜底
        app.config["JSON_AS_ASCII"] = False

    # 启动即确保底数库与表结构存在
    init_db(app.config["DB_PATH"])

    app.teardown_appcontext(close_db)

    from .routes import bp  # 延迟导入，避免循环依赖

    app.register_blueprint(bp)

    @app.template_filter("f2")
    def fmt2(value):
        return _fmt(value, 2)

    @app.template_filter("f3")
    def fmt3(value):
        return _fmt(value, 3)

    @app.template_filter("f4")
    def fmt4(value):
        return _fmt(value, 4)

    @app.template_filter("f6")
    def fmt6(value):
        return _fmt(value, 6)

    @app.template_filter("dt")
    def fmt_dt(value):
        return value or "—"

    return app


def _fmt(value, digits: int) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return str(value)
