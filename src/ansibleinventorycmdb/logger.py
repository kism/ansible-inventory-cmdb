"""Logging setup: a console handler on the root logger, and optionally a rotating file handler."""

import logging
from logging.handlers import RotatingFileHandler

from pydantic import BaseModel, ConfigDict

LOG_FORMAT = "%(asctime)s:%(levelname)s:%(name)s:%(message)s"  # This is the logging message format that I like.

logger = logging.getLogger(__name__)


class LoggingConfig(BaseModel):
    """Logging configuration, path is a file to log to, empty means console only."""

    model_config = ConfigDict(extra="forbid")

    level: str = "INFO"
    path: str = ""
    access_log_level: str = "DEBUG"  # uvicorn's per-request lines, logged at this level instead of its INFO


class _AccessLogLevel(logging.Filter):
    """Re-levels uvicorn's access records, and drops them below the configured logger's level.

    The drop is done here because a record propagating to the root's handlers isn't checked against the root's
    level again, so a re-levelled DEBUG record would otherwise still be printed at INFO.
    """

    level = logging.DEBUG
    target = logging.getLogger()

    def filter(self, record: logging.LogRecord) -> bool:
        record.levelno, record.levelname = self.level, logging.getLevelName(self.level)
        return self.target.isEnabledFor(self.level)


_access_log_level = _AccessLogLevel()  # One instance, so addFilter on a second setup_logger() is a no-op


def _parse_level(name: str) -> str:
    """The upper-cased level, or INFO with a warning if logging doesn't know it."""
    # getLevelNamesMapping() is the source of truth for what setLevel accepts, so there's no list to keep in sync.
    level = name.upper()
    if level not in logging.getLevelNamesMapping():
        logger.warning("❗ Invalid logging level: %s, defaulting to INFO", name)
        return "INFO"
    return level


def setup_logger(logging_conf: LoggingConfig, in_logger: logging.Logger | None = None) -> None:
    """Setup the logger, set configuration per logging_conf. Safe to call twice, handlers aren't duplicated.

    Args:
        logging_conf: The logging configuration.
        in_logger: Logger to configure, only passed when testing. Defaults to the root logger, so that uvicorn
            and every other module inherits this config.
    """
    in_logger = in_logger or logging.getLogger()
    formatter = logging.Formatter(LOG_FORMAT)
    # Exact types, not isinstance: RotatingFileHandler *is* a StreamHandler, so a file handler would otherwise
    # be mistaken for the console one and the console would never get a handler.
    existing = {type(handler) for handler in in_logger.handlers}

    if logging.StreamHandler not in existing:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        in_logger.addHandler(console_handler)

    level = _parse_level(logging_conf.level)
    in_logger.setLevel(level)

    if logging_conf.path and RotatingFileHandler not in existing:
        # The IsADirectoryError/PermissionError these raise already name the path, so don't reword them.
        file_handler = RotatingFileHandler(logging_conf.path, maxBytes=1000000, backupCount=5)
        file_handler.setFormatter(formatter)
        in_logger.addHandler(file_handler)
        logger.info("Logging to file: %s", logging_conf.path)

    # Configure modules that are external and have their own loggers
    logging.getLogger("uvicorn").setLevel(logging.INFO)  # Web server, info has useful info.
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)  # Logs incoming requests, re-levelled below.
    _access_log_level.level = logging.getLevelNamesMapping()[_parse_level(logging_conf.access_log_level)]
    _access_log_level.target = in_logger
    logging.getLogger("uvicorn.access").addFilter(_access_log_level)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # One INFO line per request

    logger.info("Logger configuration set, level %s", level)
