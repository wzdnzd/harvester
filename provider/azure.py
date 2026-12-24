#!/usr/bin/env python3

"""
Azure OpenAI provider implementation.
"""

import re
from typing import Dict, List, Optional

from core.enums import ErrorReason
from core.models import CheckResult, Condition
from tools.coordinator import get_user_agent
from tools.logger import LogCategory, get_logger
from tools.utils import trim

from .probe import chat
from .openai_like import OpenAILikeProvider
from .registry import register_provider

logger = get_logger(LogCategory.PROVIDER)


class AzureOpenAIProvider(OpenAILikeProvider):
    """Azure OpenAI provider implementation."""

    def __init__(self, conditions: List[Condition], **kwargs):
        # Set Azure specific defaults
        self.defaults(
            kwargs,
            {
                "name": "azure",
                "model_path": "/models",
                "default_model": "gpt-4o",
            },
        )

        kwargs["completion_path"] = "/chat/completions"
        if not kwargs.get("base_url"):
            kwargs["base_url"] = ["https://fake.openai.azure.com/"]

        for condition in conditions:
            if not condition or not condition.patterns:
                continue

            if not condition.patterns.address_pattern:
                condition.patterns.address_pattern = r"https://[a-zA-Z0-9_\-\.]+.openai.azure.com/openai/"

            if not condition.patterns.endpoint_pattern:
                condition.patterns.endpoint_pattern = r"/deployments/([a-zA-Z0-9_\-]+)/chat"

        api_version = trim(kwargs.get("api_version", ""))

        super().__init__(conditions=conditions, **kwargs)

        self.api_version = api_version or "2024-10-21"

    def _get_headers(self, token: str, additional: Optional[Dict] = None) -> Optional[Dict]:
        """Get headers for Azure OpenAI API requests."""
        token = trim(token)
        if not token:
            return None

        headers = {
            "accept": "application/json",
            "api-key": token,
            "content-type": "application/json",
            "user-agent": get_user_agent(),
        }
        return self._merge_headers(headers, additional)

    def _judge(self, code: int, message: str) -> CheckResult:
        """Judge Azure OpenAI API response."""
        if code == 404:
            message = trim(message)
            if re.finditer(r"The API deployment for this resource does not exist", message, flags=re.I):
                return CheckResult.fail(ErrorReason.NO_MODEL)

            return CheckResult.fail(ErrorReason.INVALID_KEY)

        return super()._judge(code, message)

    def __generate_address(self, address: str = "", endpoint: str = "", model: str = "") -> str:
        """Generate Azure OpenAI API address."""
        address = trim(address).removesuffix("/")
        if not address:
            return ""

        if re.findall(
            r"(xxx|YOUR_RESOURCE_NAME|your_service|YOUR_AZURE_OPENAI_NAME|YOUR-INSTANCE|YOUR_ENDPOINT_NAME|RESOURCE_NAME|YOURAOAIINSTANCE|yourname|YOUR_NAME|YOUR_AOAI_SERVICE|COMPANY|your-deployment-name|YOUR_AOI_SERVICE_NAME|YOUR_AI_ENDPOINT_NAME|YOUR-APP|YOUR-RESOURCE-NAME).openai.azure.com",
            address,
            flags=re.I,
        ):
            return ""

        model = trim(endpoint) or trim(model) or self._default_model
        return f"{address}/deployments/{model}/{self.completion_path}?api-version={self.api_version}"

    def check(self, token: str, address: str = "", endpoint: str = "", model: str = "") -> CheckResult:
        """Check Azure OpenAI token validity."""
        token = trim(token)
        if not token:
            return CheckResult.fail(ErrorReason.INVALID_KEY)

        request_model = trim(endpoint) or trim(model) or self._default_model

        def request(base_url: str):
            url = self.__generate_address(address=base_url, endpoint=endpoint, model=model)
            if not url:
                return 400, "", "", {}

            headers = self._get_headers(token=token)
            if not headers:
                return 400, "", url, {}

            code, message = chat(
                url=url,
                headers=headers,
                model=request_model,
                retries=self._get_retries(default=2),
                timeout=self._get_timeout(default=10),
            )
            return code, message, url, headers

        return self._run_check_candidates(address=address, request=request)

    def inspect(self, token: str, address: str = "", endpoint: str = "") -> List[str]:
        """List available Azure OpenAI models."""
        domain = self._resolve_base_url(address).removesuffix("/")
        if not domain:
            return []

        headers = self._get_headers(token=token)
        if not headers or not self.model_path:
            return []

        url = f"{domain}/{self.model_path}?api-version={self.api_version}"
        return self._fetch_models(url=url, headers=headers)


register_provider("azure", AzureOpenAIProvider)
