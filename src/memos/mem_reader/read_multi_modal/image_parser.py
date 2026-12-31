"""Parser for image_url content parts."""

import json
import re

from typing import TYPE_CHECKING, Any

from memos.context.context import get_model_log_fields
from memos.embedders.base import BaseEmbedder
from memos.llms.base import BaseLLM
from memos.log import get_logger
from memos.memories.textual.item import (
    SourceMessage,
    TextualMemoryItem,
    TreeNodeTextualMemoryMetadata,
)
from memos.templates.mem_reader_prompts import IMAGE_ANALYSIS_PROMPT_EN, IMAGE_ANALYSIS_PROMPT_ZH
from memos.types.openai_chat_completion_types import ChatCompletionContentPartImageParam

from .base import BaseMessageParser, _derive_key
from .utils import detect_lang


if TYPE_CHECKING:
    from memos.types.general_types import UserContext


logger = get_logger(__name__)


def _log_detail(value: str | Exception) -> str:
    """Project Add errors can contain signed URLs, base64 images and message text."""
    if get_model_log_fields().get("scope") == "attachment.image":
        return type(value).__name__ if isinstance(value, Exception) else "redacted"
    return str(value)


def is_sendable_image_url(url: str) -> bool:
    """Return whether a vision API can accept this image address.

    Accepted forms are http(s) URLs and ``data:image/...;base64,...`` payloads.
    Relative paths such as ``images/<hash>.jpg`` are rejected.
    """
    candidate = url.strip().lower()
    if candidate.startswith(("http://", "https://")):
        return True
    return candidate.startswith("data:image/") and "base64," in candidate


class ImageParser(BaseMessageParser):
    """Parser for image_url content parts."""

    def __init__(self, embedder: BaseEmbedder, llm: BaseLLM | None = None):
        """
        Initialize ImageParser.

        Args:
            embedder: Embedder for generating embeddings
            llm: Optional LLM for fine mode processing
        """
        super().__init__(embedder, llm)

    def create_source(
        self,
        message: ChatCompletionContentPartImageParam,
        info: dict[str, Any],
    ) -> SourceMessage:
        """Create SourceMessage from image_url content part."""
        if isinstance(message, dict):
            image_url = message.get("image_url", {})
            if isinstance(image_url, dict):
                url = image_url.get("url", "")
                detail = image_url.get("detail", "auto")
                image_info = image_url
                return SourceMessage(
                    type="image",
                    content=url,
                    url=url,
                    detail=detail,
                    image_info=image_info,
                )
            else:
                url = str(image_url)
                detail = "auto"
                return SourceMessage(
                    type="image",
                    content=url,
                    url=url,
                    detail=detail,
                )
        return SourceMessage(type="image", content=str(message))

    def rebuild_from_source(
        self,
        source: SourceMessage,
    ) -> ChatCompletionContentPartImageParam:
        """Rebuild image_url content part from SourceMessage."""
        # Rebuild from source fields
        url = (
            getattr(source, "url", "")
            or getattr(source, "image_path", "")
            or (source.content or "").replace("[image_url]: ", "")
        )
        detail = getattr(source, "detail", "auto")
        image_id = ""
        image_info = source.image_info
        if image_info and isinstance(image_info, dict):
            image_id = image_info.get("image_id")
        return {
            "type": "image_url",
            "image_url": {
                "url": url,
                "detail": detail,
                "image_id": str(image_id),
            },
        }

    def parse_fast(
        self,
        message: ChatCompletionContentPartImageParam,
        info: dict[str, Any],
        **kwargs,
    ) -> list[TextualMemoryItem]:
        """Parse image_url in fast mode by preserving the source for fine mode."""
        if not isinstance(message, dict):
            logger.warning(f"[ImageParser] Expected dict, got {type(message)}")
            return []

        source = self.create_source(message, info)
        url = getattr(source, "url", None) or getattr(source, "content", "")
        if not url:
            logger.warning("[ImageParser] No image URL found in fast mode message")
            return []

        info_ = info.copy()
        user_id = info_.pop("user_id", "")
        session_id = info_.pop("session_id", "")
        content = f"[image_url]: {url}"
        need_emb = kwargs.get("need_emb", True)

        return [
            TextualMemoryItem(
                memory=content,
                metadata=TreeNodeTextualMemoryMetadata(
                    user_id=user_id,
                    session_id=session_id,
                    memory_type="UserMemory",
                    status="activated",
                    tags=["mode:fast", "multimodal:image"],
                    key=_derive_key(content),
                    embedding=self.embedder.embed([content])[0] if need_emb else None,
                    usage=[],
                    sources=[source],
                    background="",
                    confidence=0.99,
                    type="fact",
                    info=info_,
                ),
            )
        ]

    def parse_fine(
        self,
        message: ChatCompletionContentPartImageParam,
        info: dict[str, Any],
        **kwargs,
    ) -> list[TextualMemoryItem]:
        """
        Parse image_url in fine mode using vision models to extract information from images.

        Args:
            message: Image message to parse
            info: Dictionary containing user_id and session_id
            **kwargs: Additional parameters (e.g., context_items, custom_tags)

        Returns:
            List of TextualMemoryItem objects extracted from the image
        """
        if not self.llm:
            logger.warning("[ImageParser] LLM not available for fine mode processing")
            return []

        # Extract image information
        if not isinstance(message, dict):
            logger.warning(f"[ImageParser] Expected dict, got {type(message)}")
            return []

        image_url = message.get("image_url", {})
        if isinstance(image_url, dict):
            url = image_url.get("url", "")
            detail = image_url.get("detail", "auto")
        else:
            url = str(image_url)
            detail = "auto"

        if not url:
            logger.warning("[ImageParser] No image URL found in message")
            return []

        if not is_sendable_image_url(url):
            logger.warning(
                "[ImageParser] Skip image URL that cannot be sent to the vision model: %s",
                _log_detail(url[:200]),
            )
            return []

        # Create source for this image
        source = self.create_source(message, info)

        # Get context items if available
        context_items = kwargs.get("context_items")

        # Determine language: prioritize lang from context_items,
        # fallback to kwargs
        lang = kwargs.get("lang")
        if context_items:
            for item in context_items:
                if hasattr(item, "memory") and item.memory:
                    lang = detect_lang(item.memory)
                    source.lang = lang
                    break
        if not lang:
            lang = "en"
        if not hasattr(source, "lang") or source.lang is None:
            source.lang = lang

        # Select prompt based on language
        image_analysis_prompt = (
            IMAGE_ANALYSIS_PROMPT_ZH if lang == "zh" else IMAGE_ANALYSIS_PROMPT_EN
        )

        # Add context if available
        context_text = ""
        if context_items:
            for item in context_items:
                if hasattr(item, "memory") and item.memory:
                    context_text += f"{item.memory}\n"
        context_text = context_text.strip()

        # Inject context into prompt when possible
        image_analysis_prompt = image_analysis_prompt.replace("{context}", context_text)

        # Build messages with image content
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": image_analysis_prompt},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": url,
                            "detail": detail,
                        },
                    },
                ],
            }
        ]

        try:
            # Call LLM with vision model
            response_text = self.llm.generate(messages)
            if not response_text:
                logger.warning("[ImageParser] Empty response from LLM")
                return []

            # Parse JSON response
            response_json = self._parse_json_result(response_text)
            if not response_json:
                logger.warning(
                    "[ImageParser] Fail to parse response from LLM: %s", _log_detail(response_text)
                )
                return []

            # Extract memory items from response
            memory_items = []
            memory_list = response_json.get("memory list", [])

            if not memory_list:
                logger.warning("[ImageParser] No memory items extracted from image")
                # Fallback: create a simple memory item with the summary
                summary = response_json.get(
                    "summary", "Image analyzed but no specific memories extracted."
                )
                if summary:
                    memory_items.append(
                        self._create_memory_item(
                            value=summary,
                            info=info,
                            memory_type="LongTermMemory",
                            tags=["image", "visual"],
                            key=_derive_key(summary),
                            sources=[source],
                            background=summary,
                            **kwargs,
                        )
                    )
                return memory_items

            # Create memory items from parsed response
            for mem_data in memory_list:
                try:
                    # Normalize memory_type
                    memory_type = (
                        mem_data.get("memory_type", "LongTermMemory")
                        .replace("长期记忆", "LongTermMemory")
                        .replace("用户记忆", "UserMemory")
                    )
                    if memory_type not in ["LongTermMemory", "UserMemory"]:
                        memory_type = "LongTermMemory"

                    value = mem_data.get("value", "").strip()
                    if not value:
                        continue

                    tags = mem_data.get("tags", [])
                    if not isinstance(tags, list):
                        tags = []
                    # Add image-related tags
                    if "image" not in [t.lower() for t in tags]:
                        tags.append("image")
                    if "visual" not in [t.lower() for t in tags]:
                        tags.append("visual")

                    key = mem_data.get("key", "")
                    background = response_json.get("summary", "")

                    memory_item = self._create_memory_item(
                        value=value,
                        info=info,
                        memory_type=memory_type,
                        tags=tags,
                        key=key if key else _derive_key(value),
                        sources=[source],
                        background=background,
                        **kwargs,
                    )
                    memory_items.append(memory_item)
                except Exception as e:
                    logger.error("[ImageParser] Error creating memory item: %s", _log_detail(e))
                    continue

            return memory_items

        except Exception as e:
            logger.error("[ImageParser] Error processing image in fine mode: %s", _log_detail(e))
            # Fallback: create a simple memory item
            fallback_value = f"Image analyzed: {url}"
            return [
                self._create_memory_item(
                    value=fallback_value,
                    info=info,
                    memory_type="LongTermMemory",
                    tags=["image", "visual"],
                    key=_derive_key(fallback_value),
                    sources=[source],
                    background="Image processing encountered an error.",
                    **kwargs,
                )
            ]

    def _parse_json_result(self, response_text: str) -> dict:
        """
        Parse JSON result from LLM response.
        Similar to SimpleStructMemReader.parse_json_result.
        """
        s = (response_text or "").strip()

        # Try to extract JSON from code blocks
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, flags=re.I)
        s = (m.group(1) if m else s.replace("```", "")).strip()

        # Find first {
        i = s.find("{")
        if i == -1:
            return {}
        s = s[i:].strip()

        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass

        # Try to find the last } or ]
        j = max(s.rfind("}"), s.rfind("]"))
        if j != -1:
            try:
                return json.loads(s[: j + 1])
            except json.JSONDecodeError:
                pass

        # Try to close brackets
        def _cheap_close(t: str) -> str:
            t += "}" * max(0, t.count("{") - t.count("}"))
            t += "]" * max(0, t.count("[") - t.count("]"))
            return t

        t = _cheap_close(s)
        try:
            return json.loads(t)
        except json.JSONDecodeError as e:
            if "Invalid \\escape" in str(e):
                s = s.replace("\\", "\\\\")
                try:
                    return json.loads(s)
                except json.JSONDecodeError:
                    pass
            logger.warning(
                "[ImageParser] Failed to parse JSON: %s\nResponse: %s",
                _log_detail(e),
                _log_detail(response_text),
            )

    def _create_memory_item(
        self,
        value: str,
        info: dict[str, Any],
        memory_type: str,
        tags: list[str],
        key: str,
        sources: list[SourceMessage],
        background: str = "",
        **kwargs,
    ) -> TextualMemoryItem:
        """Create a TextualMemoryItem with the given parameters."""
        info_ = info.copy()
        user_id = info_.pop("user_id", "")
        session_id = info_.pop("session_id", "")

        # Extract manager_user_id and project_id from user_context
        user_context: UserContext | None = kwargs.get("user_context")
        manager_user_id = user_context.manager_user_id if user_context else None
        project_id = user_context.project_id if user_context else None

        return TextualMemoryItem(
            memory=value,
            metadata=TreeNodeTextualMemoryMetadata(
                user_id=user_id,
                session_id=session_id,
                memory_type=memory_type,
                status="activated",
                tags=tags,
                key=key,
                embedding=self.embedder.embed([value])[0],
                usage=[],
                sources=sources,
                background=background,
                confidence=0.99,
                type="fact",
                info=info_,
                manager_user_id=manager_user_id,
                project_id=project_id,
            ),
        )
