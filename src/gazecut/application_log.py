from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

from gazecut.application_directories import (
    ensure_private_application_directory,
    protect_private_application_file,
)

LOGGER_NAME = "gazecut"
LOG_FILE_NAME = "gazecut.log"
LOG_MAX_BYTES = 2_000_000
LOG_BACKUP_COUNT = 3


class _PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self) -> TextIO:
        stream = super()._open()
        protect_private_application_file(Path(self.baseFilename))
        return stream


def configure_application_logging(log_directory: Path | None = None) -> Path:
    """Configure one bounded local application log and return its path."""
    if log_directory is None:
        from gazecut.application_directories import resolve_application_directories

        directories = resolve_application_directories()
        ensure_private_application_directory(directories.state)
        log_directory = directories.logs

    ensure_private_application_directory(log_directory)
    log_path = (log_directory / LOG_FILE_NAME).resolve()
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename) == log_path:
            protect_private_application_file(log_path)
            return log_path

    handler = _PrivateRotatingFileHandler(
        log_path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    logger.addHandler(handler)
    return log_path


def close_application_logging() -> None:
    logger = logging.getLogger(LOGGER_NAME)
    for handler in tuple(logger.handlers):
        if not isinstance(handler, RotatingFileHandler):
            continue
        handler.flush()
        handler.close()
        logger.removeHandler(handler)
