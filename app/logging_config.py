"""요청 로그: 한 줄에 JSON 하나, stdout과 파일에 동시에 기록한다."""

import json
import logging
import os
import sys
from datetime import datetime, timezone

from app.config import settings
from app.rotating_log import LockedRotatingFileHandler


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "pid": record.process,
            "message": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("coupon")
    if logger.handlers:
        return logger

    os.makedirs(os.path.dirname(settings.log_file) or ".", exist_ok=True)
    handlers = [
        logging.StreamHandler(sys.stdout),
        LockedRotatingFileHandler(settings.log_file, settings.log_max_bytes, settings.log_backup_count),
    ]
    for handler in handlers:
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger
