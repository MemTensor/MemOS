import json
import time

from collections.abc import Generator
from typing import Any

import openai

from openai._types import NOT_GIVEN
from openai.types.chat.chat_completion_message_tool_call import ChatCompletionMessageToolCall

from memos.configs.llm import AzureLLMConfig, OpenAILLMConfig
from memos.context.context import get_model_log_fields
from memos.exceptions import ConfigurationError, LLMRateLimitError
from memos.llms import rate_limit
from memos.llms.base import BaseLLM
from memos.llms.usage import CHAT, record_usage
from memos.llms.utils import remove_thinking_tags
from memos.log import get_logger
from memos.types import MessageList
from memos.utils import timed_with_status


logger = get_logger(__name__)


def _merge_enable_thinking(extra_body: Any, enable_thinking: bool | None) -> Any:
    """Merge provider-specific thinking control into the SDK's extra request body."""
    if enable_thinking is None:
        return extra_body
    return {**(extra_body or {}), "enable_thinking": enable_thinking}


def _timer_fields(messages: MessageList) -> dict[str, Any]:
    """Project prompts can include entire conversations, rejected plans and evidence."""
    context = get_model_log_fields()
    if "scope" not in context:
        return {**context, "messages": messages}
    labels = ("scope", "scene", "episode_id", "task_id", "attempt")
    return {name: context[name] for name in labels if name in context}


class OpenAILLM(BaseLLM):
    """OpenAI LLM class via openai.chat.completions.create."""

    def __init__(self, config: OpenAILLMConfig):
        self.config = config
        self.client = openai.Client(
            api_key=config.api_key, base_url=config.api_base, default_headers=config.default_headers
        )
        self.use_backup_client = config.backup_client
        if self.use_backup_client:
            self.backup_client = openai.Client(
                api_key=config.backup_api_key,
                base_url=config.backup_api_base,
                default_headers=config.backup_headers,
            )
            logger.info(
                f"OpenAI LLM instance initialized with backup "
                f"(model={config.backup_model_name_or_path})"
            )
        else:
            self.backup_client = None
            logger.info("OpenAI LLM instance initialized")

    def _parse_response(self, response) -> str:
        """Extract text content from a chat completion response."""
        if not response.choices:
            logger.warning("OpenAI response has no choices")
            return ""

        tool_calls = getattr(response.choices[0].message, "tool_calls", None)
        if isinstance(tool_calls, list) and len(tool_calls) > 0:
            return self.tool_call_parser(tool_calls)
        response_content = response.choices[0].message.content
        reasoning_content = getattr(response.choices[0].message, "reasoning_content", None)
        if isinstance(reasoning_content, str) and reasoning_content:
            reasoning_content = f"<think>{reasoning_content}</think>"
        if self.config.remove_think_prefix:
            return remove_thinking_tags(response_content or "")
        if reasoning_content:
            return reasoning_content + (response_content or "")
        return response_content or ""

    def _build_request_body(self, messages: MessageList, **kwargs) -> dict:
        enable_thinking = kwargs.get("enable_thinking", self.config.enable_thinking)
        extra_body = _merge_enable_thinking(
            kwargs.get("extra_body", self.config.extra_body), enable_thinking
        )
        request_body = {
            "model": kwargs.get("model_name_or_path", self.config.model_name_or_path),
            "messages": messages,
            "temperature": kwargs.get("temperature", self.config.temperature),
            "max_tokens": kwargs.get("max_tokens", self.config.max_tokens),
            "top_p": kwargs.get("top_p", self.config.top_p),
            "extra_body": extra_body,
            "tools": kwargs.get("tools", NOT_GIVEN),
        }
        return request_body

    @timed_with_status(
        log_prefix="OpenAI LLM",
        log_extra_args=lambda self, messages, **kwargs: {
            "model_name_or_path": kwargs.get("model_name_or_path", self.config.model_name_or_path),
            **_timer_fields(messages),
        },
    )
    def generate(self, messages: MessageList, **kwargs) -> str:
        """Generate a response from OpenAI LLM, optionally overriding generation params."""
        request_body = self._build_request_body(messages, **kwargs)
        start_time = time.perf_counter()
        scoped = "scope" in get_model_log_fields()
        if not scoped:
            logger.info("OpenAI LLM Request body: %s", request_body)

        response = None
        try:
            response = rate_limit.create_completion(
                self.client, request_body, self.config.rate_limit
            )
            record_usage(CHAT, request_body["model"], getattr(response, "usage", None))
            cost_time = time.perf_counter() - start_time
            if not scoped:
                logger.info(
                    "Request body: %s, Response from OpenAI: %s, Cost time: %s",
                    request_body,
                    response.model_dump_json(),
                    cost_time,
                )
            return self._parse_response(response)
        except (LLMRateLimitError, ConfigurationError):
            raise
        except Exception as e:
            if response is None:  # A response that failed to parse was already recorded.
                record_usage(CHAT, request_body["model"], failed=True)
            if not self.use_backup_client:
                raise
            logger.warning(
                "Primary LLM request failed with %s: %s, falling back to backup client",
                type(e).__name__,
                "redacted" if scoped else e,
            )
            backup_body = {
                **request_body,
                "model": self.config.backup_model_name_or_path or request_body["model"],
            }
            try:
                backup_response = rate_limit.create_completion(
                    self.backup_client, backup_body, self.config.rate_limit
                )
            except (LLMRateLimitError, ConfigurationError):
                raise
            except Exception:
                record_usage(CHAT, backup_body["model"], failed=True)
                raise
            record_usage(CHAT, backup_body["model"], getattr(backup_response, "usage", None))
            cost_time = time.perf_counter() - start_time
            if not scoped:
                logger.info(
                    "Backup LLM request succeeded, Response: %s, Cost time: %s",
                    backup_response.model_dump_json(),
                    cost_time,
                )
            return self._parse_response(backup_response)

    @timed_with_status(
        log_prefix="OpenAI LLM Stream",
        log_extra_args=lambda self, messages, **kwargs: {
            "model_name_or_path": self.config.model_name_or_path
        },
    )
    def generate_stream(self, messages: MessageList, **kwargs) -> Generator[str, None, None]:
        """Stream response from OpenAI LLM with optional reasoning support."""
        if kwargs.get("tools"):
            logger.info("stream api not support tools")
            return

        request_body = self._build_request_body(messages, **kwargs)
        request_body["stream"] = True

        logger.info(f"OpenAI LLM Stream Request body: {request_body}")
        response = rate_limit.create_completion(self.client, request_body, self.config.rate_limit)

        reasoning_started = False
        try:
            for chunk in response:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta

                if hasattr(delta, "reasoning_content") and delta.reasoning_content:
                    if not reasoning_started and not self.config.remove_think_prefix:
                        yield "<think>"
                        reasoning_started = True
                    yield delta.reasoning_content
                elif hasattr(delta, "content") and delta.content:
                    if reasoning_started and not self.config.remove_think_prefix:
                        yield "</think>"
                        reasoning_started = False
                    yield delta.content

            if reasoning_started and not self.config.remove_think_prefix:
                yield "</think>"
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

    def tool_call_parser(self, tool_calls: list[ChatCompletionMessageToolCall]) -> list[dict]:
        """Parse tool calls from OpenAI response."""
        return [
            {
                "tool_call_id": tool_call.id,
                "function_name": tool_call.function.name,
                "arguments": json.loads(tool_call.function.arguments),
            }
            for tool_call in tool_calls
        ]


class AzureLLM(BaseLLM):
    """Azure OpenAI LLM class with singleton pattern."""

    def __init__(self, config: AzureLLMConfig):
        self.config = config
        self.client = openai.AzureOpenAI(
            azure_endpoint=config.base_url,
            api_version=config.api_version,
            api_key=config.api_key,
        )
        logger.info("Azure LLM instance initialized")

    def generate(self, messages: MessageList, **kwargs) -> str:
        """Generate a response from Azure OpenAI LLM."""
        enable_thinking = kwargs.get("enable_thinking", self.config.enable_thinking)
        request_body = {
            "model": self.config.model_name_or_path,
            "messages": messages,
            "temperature": kwargs.get("temperature", self.config.temperature),
            "max_tokens": kwargs.get("max_tokens", self.config.max_tokens),
            "top_p": kwargs.get("top_p", self.config.top_p),
            "tools": kwargs.get("tools", NOT_GIVEN),
            "extra_body": _merge_enable_thinking(
                kwargs.get("extra_body", self.config.extra_body), enable_thinking
            ),
        }
        response = self.client.chat.completions.create(**request_body)
        logger.info(f"Response from Azure OpenAI: {response.model_dump_json()}")
        if not response.choices:
            logger.warning("Azure OpenAI response has no choices")
            return ""

        if response.choices[0].message.tool_calls:
            return self.tool_call_parser(response.choices[0].message.tool_calls)
        response_content = response.choices[0].message.content
        if self.config.remove_think_prefix:
            return remove_thinking_tags(response_content or "")
        else:
            return response_content or ""

    def generate_stream(self, messages: MessageList, **kwargs) -> Generator[str, None, None]:
        """Stream response from Azure OpenAI LLM with optional reasoning support."""
        if kwargs.get("tools"):
            logger.info("stream api not support tools")
            return

        enable_thinking = kwargs.get("enable_thinking", self.config.enable_thinking)
        request_body = {
            "model": self.config.model_name_or_path,
            "messages": messages,
            "stream": True,
            "temperature": kwargs.get("temperature", self.config.temperature),
            "max_tokens": kwargs.get("max_tokens", self.config.max_tokens),
            "top_p": kwargs.get("top_p", self.config.top_p),
            "extra_body": _merge_enable_thinking(
                kwargs.get("extra_body", self.config.extra_body), enable_thinking
            ),
        }
        response = self.client.chat.completions.create(**request_body)

        reasoning_started = False

        for chunk in response:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta

            # Support for custom 'reasoning_content' (if present in OpenAI-compatible models like Qwen, DeepSeek)
            if hasattr(delta, "reasoning_content") and delta.reasoning_content:
                if not reasoning_started and not self.config.remove_think_prefix:
                    yield "<think>"
                    reasoning_started = True
                yield delta.reasoning_content
            elif hasattr(delta, "content") and delta.content:
                if reasoning_started and not self.config.remove_think_prefix:
                    yield "</think>"
                    reasoning_started = False
                yield delta.content

        # Ensure we close the <think> block if not already done
        if reasoning_started and not self.config.remove_think_prefix:
            yield "</think>"

    def tool_call_parser(self, tool_calls: list[ChatCompletionMessageToolCall]) -> list[dict]:
        """Parse tool calls from OpenAI response."""
        return [
            {
                "tool_call_id": tool_call.id,
                "function_name": tool_call.function.name,
                "arguments": json.loads(tool_call.function.arguments),
            }
            for tool_call in tool_calls
        ]
