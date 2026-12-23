#!/usr/bin/env python3

"""
Shared Regex Patterns - Centralized regex compilation for performance
"""

import re
from collections.abc import Mapping
from typing import Any, List, Pattern

# API key patterns for redaction
API_KEY_PATTERNS = [
    r"\bAIza[0-9A-Za-z_-]{35}",  # Google API keys (Gemini)
    r"\bsk-(?:proj-)?[0-9A-Za-z_-]{20,}",  # OpenAI and sk- prefixed keys
    r"\banthrop[0-9A-Za-z_-]{20,}",  # Anthropic keys
    r"\bgsk_[0-9A-Za-z_-]{20,}",  # GooeyAI keys
    r"\bstab_[0-9A-Za-z_-]{20,}",  # StabilityAI keys
    r"\bAKIA[0-9A-Z]{16}\b",  # AWS access keys
    r"\beyJ[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{10,}\b",  # JWTs
    r"\b[0-9a-f]{32}\.[A-Za-z0-9_-]{16,}\b",  # Ollama keys
    r"\b(?:gh[pousr]|github_pat)_[0-9A-Za-z_]{20,}\b",  # GitHub tokens
]

# Structured redaction patterns - group 1 is context and group 2 is a secret
AUTHORIZATION_PATTERN = (
    r"(?i)(\bauthorization\b['\"]?\s*[:=]\s*['\"]?(?:(?:bearer|basic)\s+)?)([^\s'\"&,;}]{8,})"
)
SENSITIVE_KEY_COMPONENT = (
    r"(?:[a-z0-9]+[_-]+)*(?:authorization|cookie|api[-_]?key|user_session|session[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token|"
    r"client[_-]?secret|secret[_-]?key|password|passwd|token|secret|credential|key)"
)
SENSITIVE_ASSIGNMENT_PATTERN = (
    rf"(?i)(\b{SENSITIVE_KEY_COMPONENT}\b['\"]?\s*[:=]\s*['\"]?)([^\s'\"&,;}}]{{8,}})"
)
BEARER_PATTERN = r"(?i)(\b(?:bearer|basic)\s+)([A-Za-z0-9._~+/=-]{16,})"

# Structured log context fields whose values should always be masked
SENSITIVE_FIELD_PATTERN = re.compile(
    rf"(?i)^{SENSITIVE_KEY_COMPONENT}$"
)

# Query parsing patterns
GITHUB_QUERY_PATTERN = r"/([^/]+)/"

# Pre-compiled patterns for performance
COMPILED_API_KEY_PATTERNS: List[Pattern[str]] = [re.compile(pattern) for pattern in API_KEY_PATTERNS]
COMPILED_AUTHORIZATION_PATTERN: Pattern[str] = re.compile(AUTHORIZATION_PATTERN)
COMPILED_SENSITIVE_ASSIGNMENT_PATTERN: Pattern[str] = re.compile(SENSITIVE_ASSIGNMENT_PATTERN)
COMPILED_BEARER_PATTERN: Pattern[str] = re.compile(BEARER_PATTERN)

COMPILED_GITHUB_QUERY_PATTERN: Pattern[str] = re.compile(GITHUB_QUERY_PATTERN)


def redact_api_key(key: str) -> str:
    """Redact API key for safe logging (show first 6 and last 6 characters)."""
    if not key or "..." in key or set(key) == {"*"}:
        return key
    if len(key) <= 12:
        return "*" * len(key)
    return f"{key[:6]}...{key[-6:]}"


def redact_api_keys_in_text(text: str) -> str:
    """Redact API keys and common credential forms found in text."""
    if not text:
        return text

    result = text
    result = COMPILED_AUTHORIZATION_PATTERN.sub(
        lambda match: f"{match.group(1)}{redact_api_key(match.group(2))}",
        result,
    )
    result = COMPILED_BEARER_PATTERN.sub(
        lambda match: f"{match.group(1)}{redact_api_key(match.group(2))}",
        result,
    )
    result = COMPILED_SENSITIVE_ASSIGNMENT_PATTERN.sub(
        lambda match: f"{match.group(1)}{redact_api_key(match.group(2))}",
        result,
    )

    for pattern in COMPILED_API_KEY_PATTERNS:
        result = pattern.sub(lambda match: redact_api_key(match.group(0)), result)

    return result


def _redact_named_value(value: str) -> str:
    """Mask a value stored under a sensitive field name."""
    text = value.strip()
    if not text:
        return value

    match = re.match(r"(?i)^(bearer|basic)\s+(.+)$", text)
    if match:
        return f"{match.group(1)} {redact_api_key(match.group(2))}"
    return redact_api_key(text)


def redact_sensitive_data(value: Any) -> Any:
    """Recursively redact secrets from structured log context without mutating the source."""
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if isinstance(item, str) and isinstance(key, str) and SENSITIVE_FIELD_PATTERN.search(key):
                result[key] = _redact_named_value(item)
            else:
                result[key] = redact_sensitive_data(item)
        return result
    if isinstance(value, list):
        return [redact_sensitive_data(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_sensitive_data(item) for item in value)
    if isinstance(value, str):
        return redact_api_keys_in_text(value)
    return value


def extract_github_query_pattern(query: str) -> str:
    """Extract regex pattern from GitHub search query format"""
    match = COMPILED_GITHUB_QUERY_PATTERN.search(query)
    return match.group(1) if match else ""