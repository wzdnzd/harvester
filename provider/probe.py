#!/usr/bin/env python3

"""Provider-scoped completion probes used for credential validation"""

import json
import time
import traceback
from collections.abc import Mapping
from typing import Dict, Optional, Tuple

import requests

from constant.system import CHAT_RETRY_INTERVAL, DEFAULT_QUESTION, NO_RETRY_ERROR_CODES
from tools.http import http_error_message, http_error_status, request
from tools.logger import LogCategory, get_logger
from tools.patterns import redact_sensitive_data
from tools.utils import trim

logger = get_logger(LogCategory.PROVIDER)


def chat(
    url: str,
    headers: Mapping,
    model: str = "",
    params: Optional[Dict] = None,
    retries: int = 2,
    timeout: int = 10,
) -> Tuple[int, Optional[str]]:
    """Probe a provider completion endpoint with retry and provider-scoped logging"""

    def output(code: int, message: str, debug: bool = False) -> None:
        safe_headers = redact_sensitive_data(headers)
        text = (
            f"[chat] failed to request URL: {url}, headers: {safe_headers}, "
            f"status code: {code}, message: {message}"
        )
        if debug:
            logger.debug(text)
        else:
            logger.error(text)

    url, model = trim(url), trim(model)
    if not url:
        logger.error("[chat] url cannot be empty")
        return 400, None

    if not isinstance(headers, Mapping):
        logger.error("[chat] headers must be a mapping")
        return 400, None
    elif len(headers) == 0:
        headers = {"content-type": "application/json"}

    if not params or not isinstance(params, dict):
        if not model:
            logger.error("[chat] model cannot be empty")
            return 400, None

        params = {
            "model": model,
            "stream": False,
            "messages": [{"role": "user", "content": DEFAULT_QUESTION}],
        }

    payload = json.dumps(params).encode("utf8")
    timeout = max(1, timeout)
    retries = max(1, retries)
    code, message, attempt = 400, None, 0

    while attempt < retries:
        try:
            with request("POST", url, data=payload, headers=headers, timeout=timeout) as response:
                code = response.status_code
                message = response.text
                break
        except requests.exceptions.HTTPError as e:
            code = http_error_status(e)
            if code != 401:
                try:
                    message = http_error_message(e)
                    if not message.startswith("{") or not message.endswith("}"):
                        message = e.response.reason if e.response is not None else str(e)
                except Exception:
                    message = str(e)

                output(code=code, message=message, debug=False)

            if code in NO_RETRY_ERROR_CODES:
                break
        except Exception:
            output(code=code, message=traceback.format_exc(), debug=True)

        attempt += 1
        time.sleep(CHAT_RETRY_INTERVAL)

    return code, message