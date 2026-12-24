#!/usr/bin/env python3

"""
Standardized category-based logging system for the async pipeline project.

Features:
- Color-coded console output with ANSI support
- One rotating file per log category (logs/<category>.log)
- Category isolation: main.log contains only main-category records
- API key and credential redaction for security
- Thread-safe, idempotent logger lifecycle
- Automatic log cleanup and rollover
- Structured context logging

Known log categories are defined by LogCategory. Each category writes only to its own file.
"""

import atexit
import copy
import ctypes
import json
import logging
import logging.handlers
import os
import platform
import shutil
import sys
import threading
import time
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional

from constant.system import DEFAULT_LOG_CLEANUP_DELETE
from core.models import LogFileInfo, LoggingStats

from .patterns import redact_api_keys_in_text, redact_sensitive_data

# ANSI color codes for different log levels
COLORS = {
    "DEBUG": "\033[34m",  # Blue
    "INFO": "\033[32m",  # Green
    "WARNING": "\033[33m",  # Yellow
    "ERROR": "\033[31m",  # Red
    "CRITICAL": "\033[1;31m",  # Bold Red
}


# Global color toggle for console output
_COLOR_ENABLED = True


def set_color_enabled(enabled: bool) -> None:
    """Enable or disable ANSI color in console logs."""
    global _COLOR_ENABLED
    _COLOR_ENABLED = bool(enabled)


# Enable ANSI support on Windows (safe mode)
try:
    if platform.system() == "Windows" and hasattr(sys.stdout, "isatty") and sys.stdout.isatty():
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
except Exception:
    # Silently ignore if console mode change is not supported
    pass


def _safe_redact(text: str) -> str:
    """Apply final-output redaction without allowing logging to fail."""
    try:
        return redact_api_keys_in_text(text)
    except Exception:
        return "[LOG_REDACTION_ERROR]"


def _should_skip_redaction(record: logging.LogRecord) -> bool:
    """Return whether a record explicitly opts out of log redaction."""
    return bool(getattr(record, "skip_redaction", False))


class ColoredFormatter(logging.Formatter):
    """Custom log formatter with color support and file location."""

    def format(self, record: logging.LogRecord) -> str:
        record_copy = copy.copy(record)
        color = COLORS.get(record_copy.levelname, "")
        if _COLOR_ENABLED and _is_tty():
            record_copy.levelname = f"{color}{record_copy.levelname}\033[0m"
        else:
            record_copy.levelname = str(record_copy.levelname)

        record_copy.fileloc = f"[{record_copy.filename}:{record_copy.lineno}]"
        formatted = super().format(record_copy)
        return formatted if _should_skip_redaction(record_copy) else _safe_redact(formatted)


class APIKeyRedactionFormatter(logging.Formatter):
    """Custom formatter that redacts API keys in log messages."""

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return formatted if _should_skip_redaction(record) else _safe_redact(formatted)


class JSONFormatter(logging.Formatter):
    """Structured JSON formatter for file logs."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            payload = {
                "ts": self.formatTime(record, datefmt="%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "file": record.filename,
                "line": record.lineno,
                "message": record.getMessage(),
            }
            for key, value in record.__dict__.items():
                if key not in payload and key != "skip_redaction" and not key.startswith("_"):
                    payload[key] = value
            formatted = json.dumps(payload, ensure_ascii=False)
            return formatted if _should_skip_redaction(record) else _safe_redact(formatted)
        except Exception:
            fallback = f"{record.levelname} {record.filename}:{record.lineno} {record.getMessage()}"
            return fallback if _should_skip_redaction(record) else _safe_redact(fallback)


def _is_tty() -> bool:
    """Detect if stdout is a TTY for safe color output."""
    try:
        return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
    except Exception:
        return False


class RedactionFilter(logging.Filter):
    """Filter that redacts credentials in log records before formatting."""

    _standard_attrs = None

    def __init__(self) -> None:
        super().__init__()
        if RedactionFilter._standard_attrs is None:
            baseline_record = logging.LogRecord(name="", level=0, pathname="", lineno=0, msg="", args=(), exc_info=None)
            RedactionFilter._standard_attrs = set(baseline_record.__dict__.keys())

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if _should_skip_redaction(record):
                return True

            record.msg = _safe_redact(record.getMessage())
            record.args = ()

            for key, value in list(record.__dict__.items()):
                if not key.startswith("_") and key not in self._standard_attrs:
                    setattr(record, key, redact_sensitive_data(value))
            return True
        except Exception:
            # Do not block logging if redaction encounters an unexpected value
            return True


# Log format with file location and fixed width
FORMATTER = ColoredFormatter("%(asctime)s | %(levelname)-17s | %(fileloc)-30s | %(message)s")
# Optional JSON formatter for file logs
FILE_FORMATTER_JSON = JSONFormatter()


# File log formatter mode: "text" or "json"
_FILE_LOG_FORMAT = "text"


def get_file_formatter() -> logging.Formatter:
    """Return the active formatter for file handlers based on configuration."""
    return FILE_FORMATTER_JSON if _FILE_LOG_FORMAT == "json" else FILE_FORMATTER


def set_file_log_format(fmt: str) -> None:
    """Set file logging format mode: "text" or "json" and refresh existing handlers."""
    global _FILE_LOG_FORMAT
    if fmt not in ("text", "json"):
        raise ValueError("file log format must be 'text' or 'json'")
    _FILE_LOG_FORMAT = fmt
    logger_class = globals().get("Logger")
    if logger_class is not None:
        logger_class._refresh_file_formatters()


class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Cross-platform safe rotating file handler with hybrid rollover strategy."""

    def __init__(self, filename, mode="a", max_bytes=0, backup_count=0, encoding=None):
        super().__init__(filename, mode, max_bytes, backup_count, encoding, delay=True)
        self._initialized = False
        self._rollover_retries = 3
        self._rollover_delay = 0.1
        self._rollover_stats = {"rename_success": 0, "copy_success": 0, "failures": 0}

    def _ensure_initialized(self):
        """Ensure file is created and handler is initialized before first write."""
        if not self._initialized:
            Logger._ensure_logs_directory()
            if not os.path.exists(self.baseFilename):
                os.makedirs(os.path.dirname(self.baseFilename), exist_ok=True)
                with open(self.baseFilename, "w", encoding=self.encoding):
                    pass
            self._initialized = True

    def emit(self, record: logging.LogRecord):
        """Ensure initialization before writing log record."""
        if not self._initialized:
            self._ensure_initialized()
        super().emit(record)

    def doRollover(self):
        """Perform safe rollover with hybrid strategy."""
        start_time = time.time()

        if self.stream:
            self.stream.close()
            self.stream = None

        success = self._try_rename_rollover()
        if success:
            self._rollover_stats["rename_success"] += 1
        else:
            success = self._try_copy_rollover()
            if success:
                self._rollover_stats["copy_success"] += 1

        if not success:
            self._truncate_current()
            self._rollover_stats["failures"] += 1

        if not self.delay:
            self.stream = self._open()

        duration = time.time() - start_time
        if duration > 1.0:
            print(f"Slow rollover detected: {duration:.2f}s for {self.baseFilename}")

    def _try_rename_rollover(self):
        """Try fast rename-based rollover."""
        for i in range(self._rollover_retries):
            try:
                backup_name = self._get_backup_name(1)
                if self.backupCount > 0:
                    self._rotate_backups()
                if os.path.exists(self.baseFilename):
                    os.rename(self.baseFilename, backup_name)
                return True
            except (OSError, PermissionError) as e:
                if i < self._rollover_retries - 1:
                    time.sleep(self._rollover_delay * (i + 1))
                    continue
                print(f"Rename rollover failed: {e}")
                return False

        return False

    def _try_copy_rollover(self):
        """Try copy+truncate rollover as a fallback."""
        try:
            backup_name = self._get_backup_name(1)
            if self.backupCount > 0:
                self._rotate_backups()
            if os.path.exists(self.baseFilename):
                shutil.copy2(self.baseFilename, backup_name)
                with open(self.baseFilename, "w", encoding=self.encoding) as f:
                    f.truncate(0)
                    f.flush()
            return True
        except Exception as e:
            print(f"Copy rollover failed: {e}")
            return False

    def _truncate_current(self):
        """Fallback: truncate current file."""
        try:
            with open(self.baseFilename, "w", encoding=self.encoding) as f:
                f.truncate(0)
                f.flush()
                os.fsync(f.fileno())
        except Exception as e:
            print(f"File truncation failed: {e}")

    def _get_backup_name(self, index):
        return f"{self.baseFilename}.{index}"

    def _rotate_backups(self):
        oldest = self._get_backup_name(self.backupCount)
        if os.path.exists(oldest):
            try:
                os.remove(oldest)
            except OSError:
                pass

        for i in range(self.backupCount - 1, 0, -1):
            old_name = self._get_backup_name(i)
            new_name = self._get_backup_name(i + 1)
            if os.path.exists(old_name):
                try:
                    os.rename(old_name, new_name)
                except OSError:
                    pass

    def get_stats(self):
        """Get handler statistics."""
        return {
            "rollover_stats": self._rollover_stats.copy(),
            "retries": self._rollover_retries,
            "delay": self._rollover_delay,
            "file": self.baseFilename,
        }


class FileFormatterWithRedaction(logging.Formatter):
    """File formatter that combines clean formatting with credential redaction."""

    def format(self, record: logging.LogRecord) -> str:
        record_copy = copy.copy(record)
        record_copy.fileloc = f"[{record.filename}:{record.lineno}]"
        formatted = super().format(record_copy)
        return formatted if _should_skip_redaction(record_copy) else _safe_redact(formatted)


FILE_FORMATTER = FileFormatterWithRedaction("%(asctime)s | %(levelname)-8s | %(fileloc)-30s | %(message)s")

# Log level mapping
LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}


class LogCategory(str, Enum):
    """Canonical log categories. Each category maps to logs/<value>.log."""

    MAIN = "main"
    MANAGER = "manager"
    PROVIDER = "provider"
    STAGE = "stage"
    STORAGE = "storage"
    STATE = "state"
    SEARCH = "search"
    REFINE = "refine"
    TOOLS = "tools"
    RESOURCES = "resources"
    RETRY = "retry"
    REGISTRY = "registry"


_LOGGER_NAMESPACE = "harvester"


def _normalize_category(category: LogCategory) -> str:
    if not isinstance(category, LogCategory):
        valid = ", ".join(item.value for item in LogCategory)
        raise TypeError(f"category must be a LogCategory, expected one of: {valid}")
    return category.value


def _logger_name(category: str) -> str:
    return f"{_LOGGER_NAMESPACE}.{category}"


class Logger:
    """Centralized category logger management system."""

    _loggers: Dict[str, logging.Logger] = {}
    _category_handlers: Dict[str, SafeRotatingFileHandler] = {}
    _console_handler: Optional[logging.Handler] = None
    _default_level = logging.INFO
    _logs_dir: Optional[Path] = None
    _prepared_directories: set = set()
    _active = False
    _lock = threading.RLock()

    @staticmethod
    def _configure_paths() -> Path:
        if Logger._logs_dir is None:
            Logger._logs_dir = Path("logs")
        return Logger._logs_dir

    @staticmethod
    def _ensure_logs_directory():
        """Create logs directory and apply startup cleanup/archive policy once per directory."""
        logs_dir = Logger._configure_paths()
        resolved = logs_dir.resolve()
        with Logger._lock:
            if resolved in Logger._prepared_directories:
                return

            logs_dir.mkdir(parents=True, exist_ok=True)
            if DEFAULT_LOG_CLEANUP_DELETE:
                Logger._delete_existing_logs()
            else:
                Logger._archive_existing_logs()
            Logger._prepared_directories.add(resolved)

    @staticmethod
    def _delete_existing_logs():
        """Delete existing current log files at startup."""
        if not Logger._logs_dir or not Logger._logs_dir.exists():
            return
        for log_file in Logger._logs_dir.glob("*.log"):
            try:
                log_file.unlink()
            except Exception as e:
                print(f"Failed to delete {log_file.name}: {e}")

    @staticmethod
    def _archive_existing_logs():
        """Archive existing current log files by adding a timestamp."""
        if not Logger._logs_dir or not Logger._logs_dir.exists():
            return

        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        for log_file in Logger._logs_dir.glob("*.log"):
            if "-" in log_file.stem and log_file.stem.split("-")[-1].isdigit():
                continue
            archived_name = log_file.stem + f"-{timestamp}.log"
            try:
                log_file.rename(Logger._logs_dir / archived_name)
                print(f"Archived existing log: {log_file.name} -> {archived_name}")
            except Exception as e:
                print(f"Failed to archive {log_file.name}: {e}")

    @staticmethod
    def _category_log_path(category: str) -> Path:
        return Logger._configure_paths() / f"{category}.log"

    @staticmethod
    def _get_or_create_console_handler() -> logging.Handler:
        if Logger._console_handler is None:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setFormatter(FORMATTER)
            console_handler.setLevel(logging.DEBUG)
            Logger._console_handler = console_handler
        if not any(isinstance(item, RedactionFilter) for item in Logger._console_handler.filters):
            Logger._console_handler.addFilter(RedactionFilter())
        return Logger._console_handler

    @staticmethod
    def _get_or_create_category_handler(category: str) -> logging.Handler:
        handler = Logger._category_handlers.get(category)
        if handler is not None:
            return handler

        handler = SafeRotatingFileHandler(
            Logger._category_log_path(category),
            max_bytes=20 * 1024 * 1024,
            backup_count=5,
            encoding="utf-8",
        )
        handler.setFormatter(get_file_formatter())
        handler.setLevel(logging.DEBUG)
        handler.addFilter(RedactionFilter())
        Logger._category_handlers[category] = handler
        return handler

    @staticmethod
    def _refresh_file_formatters() -> None:
        with Logger._lock:
            formatter = get_file_formatter()
            for handler in Logger._category_handlers.values():
                handler.setFormatter(formatter)


    @staticmethod
    def setup_logger(name: LogCategory, level: Optional[str] = None) -> logging.Logger:
        """Get or create a category logger with exactly one console and one category file handler."""
        category = _normalize_category(name)
        if level:
            log_level = LOG_LEVELS.get(level.lower(), logging.INFO)
        else:
            log_level = Logger._default_level

        with Logger._lock:
            Logger._configure_paths()
            console_handler = Logger._get_or_create_console_handler()
            console_handler.setFormatter(FORMATTER)
            category_handler = Logger._get_or_create_category_handler(category)

            logger_instance = logging.getLogger(_logger_name(category))
            logger_instance.setLevel(log_level)
            logger_instance.propagate = False

            desired_handlers = [console_handler, category_handler]
            if logger_instance.handlers != desired_handlers:
                for existing_handler in list(logger_instance.handlers):
                    logger_instance.removeHandler(existing_handler)
                for handler in desired_handlers:
                    logger_instance.addHandler(handler)

            Logger._loggers[category] = logger_instance
            return logger_instance

    @staticmethod
    def _reattach_known_loggers() -> None:
        """Reconnect category loggers already registered with stdlib logging."""
        registered = logging.Logger.manager.loggerDict
        for category in LogCategory:
            if isinstance(registered.get(_logger_name(category.value)), logging.Logger):
                Logger.setup_logger(category)

    @staticmethod
    def get_logger(name: LogCategory) -> Optional[logging.Logger]:
        """Get an existing logger by category."""
        category = _normalize_category(name)
        return Logger._loggers.get(category)

    @staticmethod
    def update_log_levels(log_level: str) -> None:
        """Update all existing loggers to the new log level."""
        new_level = LOG_LEVELS.get(log_level.lower(), logging.INFO)
        with Logger._lock:
            Logger._default_level = new_level
            for logger_instance in Logger._loggers.values():
                logger_instance.setLevel(new_level)

    @staticmethod
    def set_default_level(level: str) -> None:
        """Set the default log level for new loggers."""
        with Logger._lock:
            Logger._default_level = LOG_LEVELS.get(level.lower(), logging.INFO)

    @staticmethod
    def get_logs_directory() -> Optional[Path]:
        """Get the logs directory path."""
        return Logger._logs_dir

    @staticmethod
    def cleanup_old_logs(days: int = 7) -> None:
        """Clean up log files older than the specified number of days."""
        with Logger._lock:
            if not Logger._logs_dir or not Logger._logs_dir.exists():
                return

            cutoff_time = time.time() - (days * 24 * 60 * 60)
            for log_file in Logger._logs_dir.glob("*.log*"):
                try:
                    if log_file.stat().st_mtime < cutoff_time:
                        log_file.unlink()
                        print(f"Cleaned up old log file: {log_file}")
                except Exception as e:
                    print(f"Failed to clean up log file {log_file}: {e}")

    @staticmethod
    def flush_all_handlers() -> None:
        """Flush all managed handlers."""
        with Logger._lock:
            handlers = list(Logger._category_handlers.values())
            if Logger._console_handler is not None:
                handlers.append(Logger._console_handler)
        for handler in handlers:
            try:
                handler.flush()
            except Exception:
                pass

    @staticmethod
    def get_log_files_info() -> Dict[str, LogFileInfo]:
        """Get detailed information about current log files."""
        info = {}
        logs_dir = Logger._logs_dir
        if logs_dir and logs_dir.exists():
            for log_file in logs_dir.glob("*.log"):
                try:
                    stat = log_file.stat()
                    size_mb = stat.st_size / (1024 * 1024)
                    modified_time = datetime.fromtimestamp(stat.st_mtime)
                    info[log_file.name] = LogFileInfo(
                        filename=log_file.name,
                        size=f"{size_mb:.2f} MB",
                        modified=modified_time.strftime("%Y-%m-%d %H:%M:%S"),
                        path=str(log_file.absolute()),
                    )
                except Exception as e:
                    info[log_file.name] = LogFileInfo(
                        filename=log_file.name, size="Unknown", modified="Unknown", path="", error=str(e)
                    )
        return info

    @staticmethod
    def get_log_stats() -> LoggingStats:
        """Get logging system statistics."""
        return LoggingStats(
            active_loggers=len(Logger._loggers),
            log_files=Logger.get_log_files_info(),
            logs_directory=str(Logger._logs_dir) if Logger._logs_dir else None,
        )

    @staticmethod
    def configure_rollover(retries: int = 3, delay: float = 0.1) -> None:
        """Configure rollover behavior for all category handlers."""
        with Logger._lock:
            for handler in Logger._category_handlers.values():
                if isinstance(handler, SafeRotatingFileHandler):
                    handler._rollover_retries = retries
                    handler._rollover_delay = delay

    @staticmethod
    def get_rollover_stats():
        """Get rollover performance statistics per category."""
        stats = {}
        with Logger._lock:
            for category, handler in sorted(Logger._category_handlers.items()):
                if isinstance(handler, SafeRotatingFileHandler):
                    stats[category] = handler._rollover_stats.copy()
        return stats


def configure_logging_from_env() -> None:
    """Configure file format and color from environment variables.

    Supported variables:
      - LOG_FILE_FORMAT: "text" or "json"
      - LOG_COLOR: "1"/"0" or "true"/"false" (case-insensitive)
    """

    fmt = os.getenv("LOG_FILE_FORMAT")
    if fmt and fmt.lower() in ("text", "json"):
        set_file_log_format(fmt.lower())

    color = os.getenv("LOG_COLOR")
    if color is not None:
        normalized = color.strip().lower()
        set_color_enabled(normalized in ("1", "true", "yes", "on"))


class ContextLoggerAdapter(logging.LoggerAdapter):
    """LoggerAdapter that injects common context fields into log records."""

    def process(self, msg, kwargs):
        extra = kwargs.get("extra", {})
        merged = {**self.extra, **extra}
        kwargs["extra"] = merged
        return msg, kwargs


def get_context_logger(category: LogCategory, **context) -> ContextLoggerAdapter:
    """Get a logger with pre-attached context fields."""
    return ContextLoggerAdapter(get_logger(category), context)


def attach_context(logger: logging.Logger, **context) -> ContextLoggerAdapter:
    """Wrap an existing logger with additional context fields."""
    return ContextLoggerAdapter(logger, context)


class ErrorAggregator:
    """Aggregates similar errors to reduce log noise."""

    def __init__(self, window_sec: int = 60, max_count: int = 10):
        self.window_sec = window_sec
        self.max_count = max_count
        self._errors: Dict[str, Dict[str, Any]] = {}

    def should_log(self, error_key: str) -> tuple[bool, int]:
        """Check if an error should be logged and return the current count."""
        now = time.time()
        if error_key not in self._errors:
            self._errors[error_key] = {"count": 1, "first_seen": now, "last_seen": now}
            return True, 1

        error_info = self._errors[error_key]
        error_info["count"] += 1
        error_info["last_seen"] = now

        if now - error_info["first_seen"] > self.window_sec:
            self._errors[error_key] = {"count": 1, "first_seen": now, "last_seen": now}
            return True, 1

        should_log = error_info["count"] == 1 or error_info["count"] % self.max_count == 0
        return should_log, error_info["count"]


_error_aggregator = ErrorAggregator()


def log_aggregated_error(logger: logging.Logger, error_key: str, message: str, *args, **kwargs):
    """Log an error with aggregation to reduce repeated noise."""
    should_log, count = _error_aggregator.should_log(error_key)
    if should_log:
        if count > 1:
            message = f"{message} (occurred {count} times)"
        logger.error(message, *args, **kwargs)


def get_logger(category: LogCategory) -> logging.Logger:
    """Get or create a canonical category logger."""
    return Logger.setup_logger(category)


def init_logging(
    level: str = "INFO",
    cleanup_days: int = 7,
    file_format: str = "text",
    rollover_retries: int = 3,
    rollover_delay: float = 0.1,
):
    """Initialize the logging system with one isolated file per category."""
    with Logger._lock:
        was_active = Logger._active
        Logger._configure_paths()
        set_file_log_format(file_format)
        Logger._ensure_logs_directory()
        Logger.cleanup_old_logs(cleanup_days)
        Logger.update_log_levels(level)
        Logger._reattach_known_loggers()
        Logger.configure_rollover(rollover_retries, rollover_delay)
        Logger._active = True

    _setup_exit_handlers()

    if not was_active:
        logger = get_logger(LogCategory.MAIN)
        logger.info(f"Logging system initialized - Level: {level.upper()}")
        logger.info(f"Logs directory: {Logger.get_logs_directory()}")
        logger.info(f"Log cleanup: keeping files for {cleanup_days} days")
        logger.info(f"Rollover config: {rollover_retries} retries, {rollover_delay}s delay")


_exit_handler_registered = False


def _setup_exit_handlers():
    """Register the logging shutdown handler exactly once."""
    global _exit_handler_registered
    if not _exit_handler_registered:
        atexit.register(shutdown_logging)
        _exit_handler_registered = True


def get_current_log_files():
    """Get detailed information about current log files."""
    return Logger.get_log_files_info()


def get_logging_stats() -> LoggingStats:
    """Get comprehensive logging system statistics."""
    return Logger.get_log_stats()


def cleanup_logs(days: int = 7):
    """Clean up log files older than the specified number of days."""
    Logger.cleanup_old_logs(days)


def flush_logs():
    """Flush all log handlers to ensure data is written to files."""
    Logger.flush_all_handlers()


def get_rollover_health():
    """Get rollover health summary."""
    stats = Logger.get_rollover_stats()
    health = {}

    for name, stat in stats.items():
        total = stat["rename_success"] + stat["copy_success"] + stat["failures"]
        if total > 0:
            success_rate = (stat["rename_success"] + stat["copy_success"]) / total * 100
            health[name] = {
                "success_rate": f"{success_rate:.1f}%",
                "total_rollovers": total,
                "rename_success": stat["rename_success"],
                "copy_fallback": stat["copy_success"],
                "failures": stat["failures"],
            }

    return health


def shutdown_logging():
    """Gracefully shut down logging, detach handlers, and allow clean re-initialization."""
    Logger.flush_all_handlers()

    with Logger._lock:
        category_handlers = list(Logger._category_handlers.values())
        console_handler = Logger._console_handler

        for logger_instance in list(Logger._loggers.values()):
            for handler in list(logger_instance.handlers):
                logger_instance.removeHandler(handler)
            for filter_item in list(logger_instance.filters):
                if isinstance(filter_item, RedactionFilter):
                    logger_instance.removeFilter(filter_item)

        Logger._loggers.clear()
        Logger._category_handlers.clear()
        Logger._console_handler = None
        Logger._logs_dir = None
        Logger._active = False

    for handler in category_handlers:
        try:
            handler.close()
        except Exception:
            pass

    if console_handler is not None:
        try:
            console_handler.close()
        except Exception:
            pass


def setup_access_logging():
    """Configure access logging with credential redaction."""
    access_logger = logging.getLogger("uvicorn.access")

    for handler in access_logger.handlers[:]:
        access_logger.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    access_formatter = APIKeyRedactionFormatter("%(asctime)s | %(levelname)-8s | %(message)s")
    handler.setFormatter(access_formatter)

    access_logger.addHandler(handler)
    access_logger.setLevel(logging.INFO)
    access_logger.propagate = False

    return access_logger


if __name__ == "__main__":
    init_logging("DEBUG")

    main_logger = get_logger(LogCategory.MAIN)
    search_logger = get_logger(LogCategory.SEARCH)
    provider_logger = get_logger(LogCategory.PROVIDER)

    main_logger.info("Main logger test - this should appear only in main.log")
    search_logger.info("Search logger test - this should appear only in search.log")
    provider_logger.debug("Provider logger test - this should appear only in provider.log")
    main_logger.error("Main error test - this should appear only once in main.log")

    provider_logger.info("Testing API key redaction: sk-1234567890abcdefghij1234567890abcdefghij")
    provider_logger.info("Testing Gemini key: AIza1234567890abcdefghij1234567890abcde")
    provider_logger.info(
        "Testing Bearer token",
        extra={"headers": {"Authorization": "Bearer 0123456789abcdef0123456789abcdef"}},
    )

    flush_logs()

    stats = get_logging_stats()
    print("\n=== Logging System Statistics ===")
    print(f"Active loggers: {stats.active_loggers}")
    print(f"Logs directory: {stats.logs_directory}")

    print("\n=== Log Files ===")
    for filename, info in stats.log_files.items():
        if info.error is None:
            print(f"  - {filename}")
            print(f"    Size: {info.size}")
            print(f"    Modified: {info.modified}")
        else:
            print(f"  - {filename} (Error: {info.error})")
