"""Run the public conversion API behind the KSR HTTPS proxy."""

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path

import uvicorn


if __name__ == "__main__":
    os.environ["MARKITDOWN_PUBLIC"] = "1"
    log_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "All-to-Markdown"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_dir / "public.log", maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
    logging.basicConfig(handlers=[handler], level=logging.INFO)
    uvicorn.run(
        "backend.app:app", host="127.0.0.1", port=18764, log_config=None,
        access_log=False, limit_concurrency=14, timeout_keep_alive=4,
    )
