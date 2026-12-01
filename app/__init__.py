"""离线 DeFi 借贷池核销/申赎/回款/领款演示应用。"""
import os

from flask import Flask

from .db import close_db, get_db, init_db
from .sample import seed_sample


def create_app(database: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DATABASE"] = database or os.environ.get(
        "DEFI_DB", os.path.join(os.getcwd(), "pool.db")
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-offline-key")

    app.teardown_appcontext(close_db)

    from .routes import bp

    app.register_blueprint(bp)

    with app.app_context():
        init_db()
        # 空库自动灌入内置合成样例（已有数据则不动）
        seed_sample(get_db())

    return app
