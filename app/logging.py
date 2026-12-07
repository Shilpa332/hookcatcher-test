"""Logging setup using only the standard library.

Kept deliberately small: a single format and level so every module logs the
same way. Request correlation IDs are added in a later milestone.
"""

from __future__ import annotations

import logging

_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s %(message)s"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging once per process.

    ``basicConfig`` is a no-op when handlers already exist (for example under
    pytest), so this never fights the test runner for log capture.
    """
    logging.basicConfig(
        level=level.upper(),
        format=_LOG_FORMAT,
        datefmt=_DATE_FORMAT,
    )
