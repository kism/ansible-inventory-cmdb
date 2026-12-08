"""Logger unit tests."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

import pytest

from ansibleinventorycmdb.logger import LoggingConfig, setup_logger

if TYPE_CHECKING:
    from collections.abc import Generator


@pytest.fixture
def logger() -> Generator:
    """Logger to use in unit tests, including cleanup."""
    logger = logging.getLogger("TEST_LOGGER")

    assert len(logger.handlers) == 0  # Check the logger has no handlers

    yield logger

    # Reset the test object since it will persist.
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()


def test_handler_console_added(logger):
    """Test logging console handler."""
    logging_conf = LoggingConfig(level="INFO", path="")  # Test only console handler

    # TEST: Only one handler (console), should exist when no logging path provided
    setup_logger(logging_conf, logger)
    assert len(logger.handlers) == 1

    # TEST: If a console handler exists, another one shouldn't be created
    setup_logger(logging_conf, logger)
    assert len(logger.handlers) == 1


def test_handler_file_added(logger, tmp_path):
    """Test logging file handler."""
    logging_conf = LoggingConfig(level="INFO", path=os.path.join(tmp_path, "test.log"))  # Test file handler

    # TEST: Two handlers when logging to file expected
    setup_logger(logging_conf, logger)
    assert len(logger.handlers) == 2  # noqa: PLR2004 A console and a file handler are expected

    # TEST: Two handlers when logging to file expected, another one shouldn't be created
    setup_logger(logging_conf, logger)
    assert len(logger.handlers) == 2  # noqa: PLR2004 A console and a file handler are expected


def test_logging_to_a_directory_raises(logger, tmp_path):
    """TEST: Logging to a directory fails loudly, with the stdlib's own message naming the path."""
    with pytest.raises(IsADirectoryError):
        setup_logger(LoggingConfig(level="INFO", path=str(tmp_path)), logger)


@pytest.mark.parametrize(
    ("log_level_in", "log_level_expected"),
    [
        ("INFO", 20),
        ("warning", 30),
        ("INVALID", 20),
    ],
)
def test_set_log_level(log_level_in: str, log_level_expected: int, logger):
    """TEST: A valid level is applied, in any case; an invalid one falls back to INFO."""
    setup_logger(LoggingConfig(level=log_level_in), logger)
    assert logger.getEffectiveLevel() == log_level_expected


@pytest.mark.parametrize(
    ("level", "access_log_level", "shown"),
    [
        ("INFO", "DEBUG", False),  # The default: hidden
        ("DEBUG", "DEBUG", True),
        ("INFO", "INFO", True),
    ],
)
def test_access_log_level(level: str, access_log_level: str, shown: bool, logger):
    """TEST: uvicorn's access lines are logged at access_log_level, and only shown if the logger's level allows."""
    setup_logger(LoggingConfig(level=level, access_log_level=access_log_level), logger)
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "GET /", None, None)
    assert bool(logging.getLogger("uvicorn.access").filter(record)) is shown
    assert record.levelname == access_log_level
