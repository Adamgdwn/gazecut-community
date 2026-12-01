from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from owner_only_modes import (
    assert_owner_only_directory_on_posix,
    assert_owner_only_file_on_posix,
)

from gazecut.application_log import (
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    LOGGER_NAME,
    close_application_logging,
    configure_application_logging,
)


def test_application_log_is_local_bounded_and_idempotent(tmp_path) -> None:
    try:
        first_path = configure_application_logging(tmp_path)
        second_path = configure_application_logging(tmp_path)
        logger = logging.getLogger(LOGGER_NAME)
        logger.info("synthetic preview test event")
        for handler in logger.handlers:
            handler.flush()

        assert first_path == second_path
        owned_handlers = [
            handler for handler in logger.handlers if isinstance(handler, RotatingFileHandler)
        ]
        assert len(owned_handlers) == 1
        handler = owned_handlers[0]
        assert handler.maxBytes == LOG_MAX_BYTES
        assert handler.backupCount == LOG_BACKUP_COUNT
        assert first_path.parent == tmp_path
        assert "synthetic preview test event" in first_path.read_text(encoding="utf-8")
        assert_owner_only_directory_on_posix(tmp_path)
        assert_owner_only_file_on_posix(first_path)

        handler.doRollover()
        logger.info("event after rotation")
        handler.flush()
        assert_owner_only_file_on_posix(first_path)
        assert_owner_only_file_on_posix(first_path.with_name("gazecut.log.1"))
    finally:
        close_application_logging()
