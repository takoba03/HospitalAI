from contextlib import contextmanager
import logging
from logging.handlers import TimedRotatingFileHandler


@contextmanager
def running_log(path, days):
    logger = logging.Logger("hospital-ai")
    handler = TimedRotatingFileHandler(path, when="midnight", backupCount=days, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.close()
