import os

from app import app
from services.processing_diagnostics import configure_processing_diagnostics
from services.storage_service import ensure_storage


if __name__ == "__main__":
    # 桌面版以 import app 的方式启动，app.py 的 __main__ 分支不会执行。
    # 在此配置处理诊断，确保安装包同样写入 logs/lecture-processing.log。
    configure_processing_diagnostics()
    ensure_storage()
    port = int(os.getenv("APP_PORT") or os.getenv("PORT", "5123"))
    app.run(host="127.0.0.1", port=port, debug=False)
