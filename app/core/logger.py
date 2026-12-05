import sys
from pathlib import Path

from loguru import logger

from app.core.settings import settings


def setup_logger():
    """Configure Loguru logging for development and production."""

    logger.remove()

    project_root = Path(__file__).resolve().parents[2]
    log_directory = project_root / "logs"
    log_directory.mkdir(parents=True, exist_ok=True)
    log_file = log_directory / "app.log"

    is_development = settings.ENV == "development"

    # ---------------------------------------------------------
    # Console
    # ---------------------------------------------------------
    # Development:
    #   DEBUG and above
    #
    # Production:
    #   WARNING and above
    #
    # Production WARNING logs can be collected by
    # Docker/systemd/Gunicorn/etc. without filling app.log.
    # ---------------------------------------------------------

    console_level = "DEBUG" if is_development else "INFO"

    logger.add(
        sink=sys.stderr,
        level=console_level,
        colorize=is_development,
        backtrace=is_development,
        diagnose=is_development,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "{message}"
        ),
    )

    # ---------------------------------------------------------
    # Persistent application error log
    # ---------------------------------------------------------
    # Development:
    #   DEBUG and above
    #
    # Production:
    #   ERROR and CRITICAL only
    # ---------------------------------------------------------

    file_level = "DEBUG" if is_development else "ERROR"

    logger.add(
        str(log_file),
        level=file_level,
        rotation="10 MB",
        retention="7 days",
        compression=None,
        encoding="utf-8",
        enqueue=False,
        backtrace=is_development,
        diagnose=is_development,
        format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {message}",
    )

    logger.info("File logging initialized: {}", log_file)
    return logger
