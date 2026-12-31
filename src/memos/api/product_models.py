import uuid

from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

# Import message types from core types module
from memos.api.project_fields import ProjectAddFields, ProjectSearchFields
from memos.log import get_logger
from memos.project_memory.types import ProjectTaskStatus
from memos.types import MessageList, MessagesType, PermissionDict, SearchMode


logger = get_logger(__name__)
T = TypeVar("T")
_ADD_CONTENT_PART_TYPES = frozenset({"text", "image_url", "input_audio", "file", "refusal"})


class BaseRequest(BaseModel):
    """Base model for all requests."""


class BaseResponse(BaseModel, Generic[T]):
    """Base model for all responses."""

    code: int = Field(200, description="Response status code")
    message: str = Field(..., description="Response message")
    data: T | None = Field(None, description="Response data")


# Product API Models
class UserRegisterRequest(BaseRequest):
    """Request model for user registration."""

    user_id: str = Field(
        default_factory=lambda: str(uuid.uuid4()), description="User ID for registration"
    )
    mem_cube_id: str | None = Field(None, description="Cube ID for registration")
    user_name: str | None = Field(None, description="User name for registration")
    interests: str | None = Field(None, description="User interests")


class GetMemoryPlaygroundRequest(BaseRequest):
    """Request model for getting memories."""

    user_id: str = Field(..., description="User ID")
    memory_type: Literal["text_mem", "act_mem", "param_mem", "para_mem"] = Field(
        ..., description="Memory type"
    )
    mem_cube_ids: list[str] | None = Field(None, description="Cube IDs")
    search_query: str | None = Field(None, description="Search query")
    search_type: Literal["embedding", "fulltext"] = Field("fulltext", description="Search type")


# Start API Models
class Message(BaseModel):
    role: str = Field(..., description="Role of the message (user or assistant).")
    content: str = Field(..., description="Message content.")


class MemoryCreate(BaseRequest):
    user_id: str = Field(..., description="User ID")
    messages: MessageList | None = Field(None, description="List of messages to store.")
    memory_content: str | None = Field(None, description="Content to store as memory")
    doc_path: str | None = Field(None, description="Path to document to store")
    mem_cube_id: str | None = Field(None, description="ID of the memory cube")


class MemCubeRegister(BaseRequest):
    mem_cube_name_or_path: str = Field(..., description="Name or path of the MemCube to register.")
    mem_cube_id: str | None = Field(None, description="ID for the MemCube")


class CreateCubeRequest(BaseRequest):
    """Request model for creating a new memory cube."""

    cube_name: str = Field(..., description="Human-readable name for the memory cube")
    owner_id: str = Field(..., description="User ID of the cube owner")
    cube_path: str | None = Field(
        None, description="File system path where cube data will be stored"
    )
    cube_id: str | None = Field(
        None,
        description=(
            "Custom unique identifier for the cube. If not provided, one will be generated. "
            "Note: cube_id is also referred to as mem_cube_id throughout the API."
        ),
    )


class CreateCubeResponseData(BaseModel):
    """Data model for cube creation response."""

    cube_id: str = Field(..., description="The created cube ID (also called mem_cube_id)")
    cube_name: str = Field(..., description="Name of the created cube")
    owner_id: str = Field(..., description="Owner user ID")


class CreateCubeResponse(BaseResponse[CreateCubeResponseData]):
    """Response model for cube creation."""

    message: str = "Cube created successfully"


class RegisterCubeRequest(BaseRequest):
    """Request model for registering an existing memory cube.

    This allows loading a cube from disk or creating a new one if the path doesn't exist.
    """

    mem_cube_name_or_path: str = Field(
        ..., description="File path to the memory cube or name for a new cube"
    )
    mem_cube_id: str | None = Field(
        None,
        description=(
            "Custom identifier for the cube (also called cube_id). "
            "If not provided, one will be generated."
        ),
    )
    user_id: str | None = Field(
        None, description="User ID to associate with the cube. If not provided, uses default user"
    )


class RegisterCubeResponseData(BaseModel):
    """Data model for cube registration response."""

    cube_id: str = Field(..., description="The registered cube ID (also called mem_cube_id)")
    cube_name_or_path: str = Field(..., description="Name or path of the registered cube")


class RegisterCubeResponse(BaseResponse[RegisterCubeResponseData]):
    """Response model for cube registration."""

    message: str = "Cube registered successfully"


class ChatRequest(BaseRequest):
    """Request model for chat operations.

    This model is used as the algorithm-facing chat interface, while also
    remaining backward compatible with older developer-facing APIs.
    """

    # ==== Basic identifiers ====
    user_id: str = Field(..., description="User ID")
    query: str = Field(..., description="Chat query message")
    readable_cube_ids: list[str] | None = Field(
        None, description="List of cube IDs user can read for multi-cube chat"
    )
    writable_cube_ids: list[str] | None = Field(
        None, description="List of cube IDs user can write for multi-cube chat"
    )
    history: MessageList | None = Field(None, description="Chat history")
    mode: SearchMode = Field(SearchMode.FAST, description="search mode: fast, fine, or mixture")
    system_prompt: str | None = Field(None, description="Base system prompt to use for chat")
    top_k: int = Field(10, description="Number of results to return")
    session_id: str | None = Field(None, description="Session ID for soft-filtering memories")
    include_preference: bool = Field(True, description="Whether to handle preference memory")
    pref_top_k: int = Field(6, description="Number of preference results to return")
    model_name_or_path: str | None = Field(None, description="Model name to use for chat")
    max_tokens: int | None = Field(None, description="Max tokens to generate")
    temperature: float | None = Field(None, description="Temperature for sampling")
    top_p: float | None = Field(None, description="Top-p (nucleus) sampling parameter")
    add_message_on_answer: bool = Field(True, description="Add dialogs to memory after chat")
    manager_user_id: str | None = Field(None, description="Manager User ID")
    project_id: str | None = Field(None, description="Project ID")
    relativity: float = Field(
        0.45,
        ge=0,
        description=(
            "Relevance threshold for recalled memories. "
            "Only memories with metadata.relativity >= relativity will be returned. "
            "Use 0 to disable threshold filtering. Default: 0.45."
        ),
    )

    # ==== Filter conditions ====
    filter: dict[str, Any] | None = Field(
        None,
        description=(
            "Optional metadata filter applied to recalled memories. Supports nested "
            '"and" / "or" conditions and comparison operators such as "gt" for fields '
            'like "id", "created_at", or other indexed metadata. Example: '
            '{"and": [{"id": "uuid-xxx"}, {"created_at": {"gt": "2024-01-01"}}]}'
        ),
    )

    # ==== Extended capabilities ====
    internet_search: bool = Field(False, description="Whether to use internet search")
    threshold: float = Field(0.5, description="Threshold for filtering references")

    # ==== Backward compatibility ====
    moscube: bool = Field(
        False,
        description="(Deprecated) Whether to use legacy MemOSCube pipeline.",
    )

    mem_cube_id: str | None = Field(
        None,
        description=(
            "(Deprecated) Single cube ID to use for chat. "
            "Prefer `readable_cube_ids` / `writable_cube_ids` for multi-cube chat."
        ),
    )

    @model_validator(mode="after")
    def _convert_deprecated_fields(self):
        """
        Normalize fields for algorithm interface while preserving backward compatibility.

        Rules:
        - mem_cube_id → readable_cube_ids / writable_cube_ids if they are missing
        - moscube: log warning when True (deprecated)
        """

        # ---- mem_cube_id backward compatibility ----
        if self.mem_cube_id is not None:
            logger.warning(
                "ChatRequest.mem_cube_id is deprecated and will be removed in a future version. "
                "Please migrate to `readable_cube_ids` / `writable_cube_ids`."
            )
            if not self.readable_cube_ids:
                self.readable_cube_ids = [self.mem_cube_id]
            if not self.writable_cube_ids:
                self.writable_cube_ids = [self.mem_cube_id]

        # ---- Deprecated moscube flag ----
        if self.moscube:
            logger.warning(
                "ChatRequest.moscube is deprecated. Legacy MemOSCube pipeline "
                "will be removed in a future version."
            )

        return self


class ChatPlaygroundRequest(ChatRequest):
    """Request model for chat operations in playground."""

    beginner_guide_step: str | None = Field(
        None, description="Whether to use beginner guide, option: [first, second]"
    )


class ChatBusinessRequest(ChatRequest):
    """Request model for chat operations for business user."""

    business_key: str = Field(..., description="Business User Key")
    need_search: bool = Field(False, description="Whether to need search before chat")


class ChatCompleteRequest(BaseRequest):
    """Request model for chat operations. will (Deprecated), instead use APIChatCompleteRequest."""

    user_id: str = Field(..., description="User ID")
    query: str = Field(..., description="Chat query message")
    mem_cube_id: str | None = Field(None, description="Cube ID to use for chat")
    history: MessageList | None = Field(None, description="Chat history")
    internet_search: bool = Field(False, description="Whether to use internet search")
    system_prompt: str | None = Field(None, description="Base prompt to use for chat")
    top_k: int = Field(10, description="Number of results to return")
    threshold: float = Field(0.5, description="Threshold for filtering references")
    session_id: str | None = Field(None, description="Session ID for soft-filtering memories")
    include_preference: bool = Field(True, description="Whether to handle preference memory")
    pref_top_k: int = Field(6, description="Number of preference results to return")
    filter: dict[str, Any] | None = Field(
        None,
        description="Optional metadata filter applied to memories used for chat recall.",
    )
    model_name_or_path: str | None = Field(None, description="Model name to use for chat")
    max_tokens: int | None = Field(None, description="Max tokens to generate")
    temperature: float | None = Field(None, description="Temperature for sampling")
    top_p: float | None = Field(None, description="Top-p (nucleus) sampling parameter")
    add_message_on_answer: bool = Field(True, description="Add dialogs to memory after chat")

    base_prompt: str | None = Field(None, description="(Deprecated) Base prompt alias")
    moscube: bool = Field(
        False, description="(Deprecated) Whether to use legacy MemOSCube pipeline"
    )


class UserCreate(BaseRequest):
    user_name: str | None = Field(None, description="Name of the user")
    role: str = Field("USER", description="Role of the user")
    user_id: str = Field(..., description="User ID")


class CubeShare(BaseRequest):
    target_user_id: str = Field(..., description="Target user ID to share with")


# Response Models
class SimpleResponse(BaseResponse[None]):
    """Simple response model for operations without data return."""


class UserRegisterResponse(BaseResponse[dict]):
    """Response model for user registration."""


class MemoryResponse(BaseResponse[list]):
    """Response model for memory operations."""


class SuggestionResponse(BaseResponse[list]):
    """Response model for suggestion operations."""

    data: dict[str, list[str]] | None = Field(None, description="Response data")


class AddStatusResponse(BaseResponse[dict]):
    """Response model for add status operations."""


class ConfigResponse(BaseResponse[None]):
    """Response model for configuration endpoint."""


DegradedChannels = Annotated[
    list[str] | SkipJsonSchema[None],
    Field(
        default_factory=lambda: None,
        description="Unavailable or incomplete search channels. Omitted for complete results.",
    ),
]


class SearchResponse(BaseResponse[dict]):
    """Response model for search operations."""

    degraded: DegradedChannels


class ChatResponse(BaseResponse[str]):
    """Response model for chat operations."""


class GetMemoryResponse(BaseResponse[dict]):
    """Response model for getting memories."""


class DeleteMemoryResponse(BaseResponse[dict]):
    """Response model for deleting memories."""


class UserResponse(BaseResponse[dict]):
    """Response model for user operations."""


class UserListResponse(BaseResponse[list]):
    """Response model for user list operations."""


class MemoryCreateRequest(BaseRequest):
    """Request model for creating memories."""

    user_id: str = Field(..., description="User ID")
    messages: str | MessagesType | None = Field(None, description="List of messages to store.")
    memory_content: str | None = Field(None, description="Memory content to store")
    doc_path: str | None = Field(None, description="Path to document to store")
    mem_cube_id: str | None = Field(None, description="Cube ID")
    source: str | None = Field(None, description="Source of the memory")
    user_profile: bool = Field(False, description="User profile memory")
    session_id: str | None = Field(None, description="Session id")
    task_id: str | None = Field(None, description="Task ID for monitoring async tasks")


class SearchRequest(BaseRequest):
    """Request model for searching memories."""

    user_id: str = Field(..., description="User ID")
    query: str = Field(..., description="Search query")
    mem_cube_id: str | None = Field(None, description="Cube ID to search in")
    top_k: int = Field(10, description="Number of results to return")
    session_id: str | None = Field(None, description="Session ID for soft-filtering memories")


class APISearchRequest(BaseRequest, ProjectSearchFields):
    """Request model for searching memories."""

    # ==== Basic inputs ====
    query: str = Field(
        ...,
        description="User search query",
    )
    user_id: str = Field(..., description="User ID")

    # Project fields are supplied by ProjectSearchFields.

    # ==== Cube scoping ====
    readable_cube_ids: list[str] | None = Field(
        None,
        description=(
            "List of cube IDs that are readable for this request. "
            "Required for algorithm-facing API; optional for developer-facing API."
        ),
    )

    # ==== Search mode ====
    mode: SearchMode = Field(
        SearchMode.FAST,
        description="Search mode: fast, fine, or mixture.",
    )

    session_id: str | None = Field(
        None,
        description=(
            "Session ID used as a soft signal to prioritize more relevant memories. "
            "Only used for weighting, not as a hard filter."
        ),
    )

    # ==== Result control ====
    top_k: int = Field(
        10,
        ge=1,
        description="Number of textual memories to retrieve (top-K). Default: 10.",
    )

    relativity: float = Field(
        0.45,
        ge=0,
        description=(
            "Relevance threshold for recalled memories. "
            "Only memories with metadata.relativity >= relativity will be returned. "
            "Use 0 to disable threshold filtering. Default: 0.45."
        ),
    )

    dedup: Literal["no", "sim", "mmr"] | None = Field(
        "mmr",
        description=(
            "Optional dedup option for textual memories. "
            "Use 'no' for no dedup, 'sim' for similarity dedup, 'mmr' for MMR-based dedup. "
            "If None, default exact-text dedup is applied."
        ),
    )

    rerank: bool = Field(
        True,
        description=(
            "Whether to apply the textual memory reranker during search. "
            "Set false to return retrieval-order candidates before post-search dedup/formatting."
        ),
    )

    pref_top_k: int = Field(
        6,
        ge=0,
        description="Number of preference memories to retrieve (top-K). Default: 6.",
    )

    include_preference: bool = Field(
        True,
        description=(
            "Whether to retrieve preference memories along with general memories. "
            "If enabled, the system will automatically recall user preferences "
            "relevant to the query. Default: True."
        ),
    )

    search_tool_memory: bool = Field(
        True,
        description=(
            "Whether to retrieve tool memories along with general memories. "
            "If enabled, the system will automatically recall tool memories "
            "relevant to the query. Default: True."
        ),
    )

    tool_mem_top_k: int = Field(
        6,
        ge=0,
        description="Number of tool memories to retrieve (top-K). Default: 6.",
    )

    include_skill_memory: bool = Field(
        True,
        description="Whether to retrieve skill memories along with general memories. "
        "If enabled, the system will automatically recall skill memories "
        "relevant to the query. Default: True.",
    )
    skill_mem_top_k: int = Field(
        3,
        ge=0,
        description="Number of skill memories to retrieve (top-K). Default: 3.",
    )

    context_format: str = Field(
        "memory",
        description="Optional search context format passed through to installed plugins.",
    )

    # ==== Filter conditions ====
    filter: dict[str, Any] | None = Field(
        None,
        description=(
            "Optional metadata filter applied to memory search results. Supports nested "
            '"and" / "or" conditions and comparison operators such as "gt" for fields '
            'like "id", "created_at", or other indexed metadata. Example: '
            '{"and": [{"id": "uuid-xxx"}, {"created_at": {"gt": "2024-01-01"}}]}'
            " Project memory supports only created_at and updated_at with ISO dates or timestamps, "
            "eq/gt/gte/lt/lte, and nested and/or conditions. "
            "Each result is filtered by its own stored timestamps."
        ),
    )

    # ==== Extended capabilities ====
    internet_search: bool = Field(
        False,
        description=(
            "Whether to enable internet search in addition to memory search. "
            "Primarily used by internal algorithms. Default: False."
        ),
    )

    # Inner user, not supported in API yet
    threshold: float | None = Field(
        None,
        description=(
            "Internal similarity threshold for searching plaintext memories. "
            "If None, default thresholds will be applied."
        ),
    )
    # Internal field for search memory type
    search_memory_type: str = Field(
        "All",
        description=(
            "Memory category to search. Supported values include All, WorkingMemory, "
            "LongTermMemory, UserMemory, OuterMemory, ToolSchemaMemory, "
            "ToolTrajectoryMemory, RawFileMemory, AllSummaryMemory, SkillMemory, "
            "and PreferenceMemory. Default: All."
        ),
    )

    # ==== Context ====
    reference_time: str | None = Field(
        None,
        description=(
            "Optional reference time for time-sensitive search parsing. "
            "If omitted, search uses the current server time."
        ),
    )

    chat_history: MessageList | None = Field(
        None,
        description=(
            "Historical chat messages used internally by algorithms. "
            "If None, internal stored history may be used; "
            "if provided (even an empty list), this value will be used as-is."
        ),
    )

    # ==== Backward compatibility ====
    mem_cube_id: str | None = Field(
        None,
        description=(
            "(Deprecated) Single cube ID to search in. "
            "Prefer `readable_cube_ids` for multi-cube search."
        ),
    )

    moscube: bool = Field(
        False,
        description="(Deprecated / internal) Whether to use legacy MemOSCube path.",
    )

    operation: list[PermissionDict] | None = Field(
        None,
        description="(Internal) Operation definitions for multi-cube read permissions.",
    )

    # ==== Source for  plugin ====
    source: str | None = Field(
        None,
        description=(
            "Origin of the search request. Plugin callers can use this value to route "
            "different search behavior without changing the query payload."
        ),
    )

    neighbor_discovery: bool = Field(
        False,
        description="Whether to enable neighbor discovery. "
        "If enabled, the system will automatically recall neighbor chunks "
        "relevant to the query. Default: False.",
    )

    @model_validator(mode="after")
    def _convert_deprecated_fields(self) -> "APISearchRequest":
        """
        Convert deprecated fields to new fields for backward compatibility.
        Ensures full backward compatibility:
            - mem_cube_id → readable_cube_ids
            - moscube is ignored with warning
            - operation ignored
        """
        # Convert mem_cube_id to readable_cube_ids (new field takes priority)
        if self.mem_cube_id is not None:
            if not self.readable_cube_ids:
                self.readable_cube_ids = [self.mem_cube_id]
            logger.warning(
                "Deprecated field `mem_cube_id` is used in APISearchRequest. "
                "It will be removed in a future version. "
                "Please migrate to `readable_cube_ids`."
            )

        # Reject moscube if set to True (no longer supported)
        if self.moscube:
            logger.warning(
                "Deprecated field `moscube` is used in APISearchRequest. "
                "Legacy MemOSCube pipeline will be removed soon."
            )

        # Warn about operation (internal)
        if self.operation:
            logger.warning(
                "Internal field `operation` is provided in APISearchRequest. "
                "This field is deprecated and ignored."
            )

        return self


class APIADDRequest(BaseRequest, ProjectAddFields):
    """Request model for creating memories."""

    # Model-level example so the interactive docs (/docs) show a copy-paste-ready
    # payload. Without it, Swagger UI renders the leading `str` branch of the
    # `messages` union as `"string"` (see issue #1505). This only affects the
    # generated OpenAPI schema, not validation or runtime behaviour.
    model_config = {
        "json_schema_extra": {
            "example": {
                "user_id": "8736b16e-1d20-4163-980b-a5063c3facdc",
                "writable_cube_ids": ["b32d0977-435d-4828-a86f-4f47f8b55bca"],
                "messages": [{"role": "user", "content": "I am learning ggplot2 in R."}],
                "async_mode": "async",
            }
        }
    }

    # ==== Basic identifiers ====
    user_id: str = Field(None, description="User ID")
    session_id: str | None = Field(
        None,
        description="Session ID. If not provided, a default session will be used.",
    )
    task_id: str | None = Field(None, description="Task ID for monitoring async tasks")
    manager_user_id: str | None = Field(None, description="Manager User ID")
    project_id: str | None = Field(None, description="Project ID")

    # ==== Multi-cube writing ====
    writable_cube_ids: list[str] | None = Field(
        None, description="List of cube IDs user can write for multi-cube add"
    )

    # ==== Async control ====
    async_mode: Literal["async", "sync"] = Field(
        "async",
        description=(
            "Whether to add memory in async mode. "
            "Use 'async' to enqueue background add (non-blocking), "
            "or 'sync' to add memories in the current call. "
            "Default: 'async'."
        ),
    )

    mode: Literal["fast", "fine"] | None = Field(
        None,
        description=(
            "(Internal) Add mode used only when async_mode='sync'. "
            "If set to 'fast', the handler will use a fast add pipeline. "
            "Ignored when async_mode='async'."
        ),
    )

    # ==== Business tags & info ====
    custom_tags: list[str] | None = Field(
        None,
        description=(
            "Custom tags for this add request, e.g. ['Travel', 'family']. "
            "These tags can be used as filters in search."
        ),
    )

    info: dict[str, Any] | None = Field(
        None,
        description=(
            "Additional metadata for the add request. "
            "All keys can be used as filters in search. "
            "Example: "
            "{'agent_id': 'xxxxxx', "
            "'app_id': 'xxxx', "
            "'source_type': 'web', "
            "'source_url': 'https://www.baidu.com', "
            "'source_content': '西湖是杭州最著名的景点'}."
        ),
    )

    # ==== Input content ====
    messages: MessagesType | None = Field(
        None,
        description=(
            "List of messages to store. Supports: "
            "- system / user / assistant messages with 'content' and 'chat_time'; "
            "- tool messages including: "
            "  * tool_description (name, description, parameters), "
            "  * tool_input (call_id, name, argument), "
            "  * raw tool messages where content is str or list[str], "
            "  * tool_output with structured output items "
            "    (input_text / input_image / input_file, etc.). "
            "Also supports pure input items when there is no dialog."
        ),
    )

    # ==== Chat history ====
    chat_history: MessageList | None = Field(
        None,
        description=(
            "Historical chat messages used internally by algorithms. "
            "If None, internal stored history will be used; "
            "if provided (even an empty list), this value will be used as-is."
        ),
    )

    # ==== Feedback flag ====
    is_feedback: bool = Field(
        False,
        description=("Whether this request represents user feedback. Default: False."),
    )

    # ==== Upload skill flag ====
    is_upload_skill: bool = Field(
        False,
        description=(
            "Whether this request is an upload skill request. "
            "When True, the messages field should contain file items "
            "with zip file download URLs for pre-built skill packages. "
            "Default: False."
        ),
    )

    # ==== Backward compatibility fields (will delete later) ====
    mem_cube_id: str | None = Field(
        None,
        description="(Deprecated) Target cube ID for this add request (optional for developer API).",
    )

    memory_content: str | None = Field(
        None,
        description="(Deprecated) Plain memory content to store. Prefer using `messages`.",
    )
    doc_path: str | None = Field(
        None,
        description="(Deprecated / internal) Path to document to store.",
    )
    source: str | None = Field(
        None,
        description=(
            "(Deprecated) Simple source tag of the memory. "
            "Prefer using `info.source_type` / `info.source_url`."
        ),
    )
    operation: list[PermissionDict] | None = Field(
        None,
        description="(Internal) Operation definitions for multi-cube write permissions.",
    )

    @field_validator("messages", mode="wrap")
    @classmethod
    def _validate_project_content_parts(
        cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
    ) -> Any:
        """Validate known content parts, leaving new part types to project ingestion."""
        if not info.data.get("project_view_flag") or not isinstance(value, list):
            return handler(value)

        messages = list(value)
        original_parts = {}
        for index, message in enumerate(value):
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            parts = [content] if isinstance(content, dict) else content
            if not isinstance(parts, list):
                continue
            known = [
                part
                for part in parts
                if not (
                    isinstance(part, dict)
                    and isinstance(part.get("type"), str)
                    and part["type"] not in _ADD_CONTENT_PART_TYPES
                )
            ]
            if len(known) != len(parts):
                messages[index] = {**message, "content": known}
                original_parts[index] = content

        validated = handler(messages)
        if info.data.get("project_view_only_flag"):
            # The raw part indices locate attachments in the submitted project message.
            for index, content in original_parts.items():
                validated[index]["content"] = content
        return validated

    @model_validator(mode="after")
    def _convert_deprecated_fields(self) -> "APIADDRequest":
        """
        Convert deprecated fields to new fields for backward compatibility.
        This keeps the API fully backward-compatible while allowing
        internal logic to use only the new fields.

        Rules:
            - mem_cube_id → writable_cube_ids
            - memory_content → messages
            - doc_path → messages (input_file)
            - source → info["source"]
            - operation → merged into writable_cube_ids (ignored otherwise)
        """
        # ---- async_mode / mode relationship ----
        if self.async_mode == "async" and self.mode is not None:
            logger.warning(
                "APIADDRequest.mode is ignored when async_mode='async'. "
                "Fast add pipeline is only available in sync mode."
            )
            self.mode = None

        # Convert mem_cube_id to writable_cube_ids (new field takes priority)
        if self.mem_cube_id:
            logger.warning(
                "APIADDRequest.mem_cube_id is deprecated and will be removed in a future version. "
                "Please use `writable_cube_ids` instead."
            )
            if not self.writable_cube_ids:
                self.writable_cube_ids = [self.mem_cube_id]

        # Handle deprecated operation field
        if self.operation:
            logger.warning(
                "APIADDRequest.operation is deprecated and will be removed. "
                "Use `writable_cube_ids` for multi-cube writes."
            )

        # Convert memory_content to messages (new field takes priority)
        if self.memory_content:
            logger.warning(
                "APIADDRequest.memory_content is deprecated. "
                "Use `messages` with a structured message instead."
            )
            if self.messages is None:
                self.messages = []
            self.messages.append(
                {
                    "type": "text",
                    "text": self.memory_content,
                }
            )

        # Handle deprecated doc_path
        if self.doc_path:
            logger.warning(
                "APIADDRequest.doc_path is deprecated. "
                "Use `messages` with an input_file item instead."
            )
            if self.messages is None:
                self.messages = []
            self.messages.append(
                {
                    "type": "file",
                    "file": {"path": self.doc_path},
                }
            )

        # Convert source to info.source_type (new field takes priority)
        if self.source:
            logger.warning(
                "APIADDRequest.source is deprecated. "
                "Use `info['source_type']` / `info['source_url']` instead."
            )
            if self.info is None:
                self.info = {}
            self.info.setdefault("source", self.source)

        return self


class APIFeedbackRequest(BaseRequest):
    """Request model for processing feedback info."""

    user_id: str = Field(..., description="User ID")
    session_id: str | None = Field(
        "default_session", description="Session ID for soft-filtering memories"
    )
    task_id: str | None = Field(None, description="Task ID for monitoring async tasks")
    history: MessageList | None = Field(..., description="Chat history")
    retrieved_memory_ids: list[str] | None = Field(
        None, description="Retrieved memory ids at last turn"
    )
    feedback_content: str | None = Field(..., description="Feedback content to process")
    feedback_time: str | None = Field(None, description="Feedback time")
    writable_cube_ids: list[str] | None = Field(
        None, description="List of cube IDs user can write for multi-cube add"
    )
    async_mode: Literal["sync", "async"] = Field(
        "async", description="feedback mode: sync or async"
    )
    corrected_answer: bool = Field(False, description="Whether need return corrected answer")
    info: dict[str, Any] | None = Field(
        None,
        description=(
            "Additional metadata for the add request. "
            "All keys can be used as filters in search. "
            "Example: "
            "{'agent_id': 'xxxxxx', "
            "'app_id': 'xxxx', "
            "'source_type': 'web', "
            "'source_url': 'https://www.baidu.com', "
            "'source_content': 'West Lake is the most famous scenic spot in Hangzhou'}."
        ),
    )
    # ==== mem_cube_id is NOT enabled====
    mem_cube_id: str | None = Field(
        None,
        description=(
            "(Deprecated) Single cube ID to search in. "
            "Prefer `readable_cube_ids` for multi-cube search."
        ),
    )


class APIChatCompleteRequest(BaseRequest):
    """Request model for chat operations."""

    user_id: str = Field(..., description="User ID")
    query: str = Field(..., description="Chat query message")
    readable_cube_ids: list[str] | None = Field(
        None, description="List of cube IDs user can read for multi-cube chat"
    )
    writable_cube_ids: list[str] | None = Field(
        None, description="List of cube IDs user can write for multi-cube chat"
    )
    history: MessageList | None = Field(None, description="Chat history")
    mode: SearchMode = Field(SearchMode.FAST, description="search mode: fast, fine, or mixture")
    system_prompt: str | None = Field(None, description="Base system prompt to use for chat")
    top_k: int = Field(10, description="Number of results to return")
    session_id: str | None = Field(None, description="Session ID for soft-filtering memories")
    include_preference: bool = Field(True, description="Whether to handle preference memory")
    pref_top_k: int = Field(6, description="Number of preference results to return")
    model_name_or_path: str | None = Field(None, description="Model name to use for chat")
    max_tokens: int | None = Field(None, description="Max tokens to generate")
    temperature: float | None = Field(None, description="Temperature for sampling")
    top_p: float | None = Field(None, description="Top-p (nucleus) sampling parameter")
    add_message_on_answer: bool = Field(True, description="Add dialogs to memory after chat")
    manager_user_id: str | None = Field(None, description="Manager User ID")
    project_id: str | None = Field(None, description="Project ID")
    relativity: float = Field(
        0.45,
        ge=0,
        description=(
            "Relevance threshold for recalled memories. "
            "Only memories with metadata.relativity >= relativity will be returned. "
            "Use 0 to disable threshold filtering. Default: 0.45."
        ),
    )

    # ==== Filter conditions ====
    filter: dict[str, Any] | None = Field(
        None,
        description=(
            "Optional metadata filter applied to recalled memories. Supports nested "
            '"and" / "or" conditions and comparison operators such as "gt" for fields '
            'like "id", "created_at", or other indexed metadata. Example: '
            '{"and": [{"id": "uuid-xxx"}, {"created_at": {"gt": "2024-01-01"}}]}'
        ),
    )

    # ==== Extended capabilities ====
    internet_search: bool = Field(False, description="Whether to use internet search")
    threshold: float = Field(0.5, description="Threshold for filtering references")

    # ==== Backward compatibility ====
    mem_cube_id: str | None = Field(None, description="Cube ID to use for chat")
    moscube: bool = Field(
        False, description="(Deprecated) Whether to use legacy MemOSCube pipeline"
    )


class AddStatusRequest(BaseRequest):
    """Request model for checking add status."""

    mem_cube_id: str = Field(..., description="Cube ID")
    user_id: str | None = Field(None, description="User ID")
    session_id: str | None = Field(None, description="Session ID")


ProjectTimeFilter = Annotated[
    dict[str, Any] | None,
    Field(
        description=(
            "Filter the returned topics or entries by their own stored created_at or updated_at timestamps. "
            "Supports ISO dates or timestamps, eq/gt/gte/lt/lte, and nested and/or conditions."
        )
    ),
]


class ProjectPageRequest(BaseRequest):
    model_config = {"extra": "forbid"}

    # Recognize conflicting scopes for the existing INVALID_PARAM response.
    mem_cube_id: SkipJsonSchema[str | None] = Field(None, exclude=True)
    user_id: SkipJsonSchema[str | None] = Field(None, exclude=True)
    agent_id: SkipJsonSchema[str | None] = Field(None, exclude=True)
    page: int = Field(1, ge=1)
    page_size: int = Field(
        10,
        ge=1,
        le=50,
        validation_alias=AliasChoices("page_size", "size"),
        description="Number of items per page. Also accepts size. When both are provided, page_size takes precedence.",
    )
    filter: ProjectTimeFilter = None

    @model_validator(mode="before")
    @classmethod
    def _prefer_page_size(cls, values: Any) -> Any:
        if isinstance(values, dict) and "page_size" in values and "size" in values:
            return {key: value for key, value in values.items() if key != "size"}
        return values


class ProjectListRequest(ProjectPageRequest):
    space_id: str


class ProjectEntryListRequest(ProjectPageRequest):
    topic_id: str = Field(min_length=1)
    type: Literal["decision", "experience", "timeline"]


class GetMemoryRequest(BaseRequest):
    """Request model for getting memories."""

    mem_cube_id: str = Field(..., description="Cube ID")
    user_id: str | None = Field(None, description="User ID")
    include_preference: bool = Field(True, description="Whether to return preference memory")
    include_tool_memory: bool = Field(True, description="Whether to return tool memory")
    include_skill_memory: bool = Field(True, description="Whether to return skill memory")
    filter: dict[str, Any] | None = Field(
        None,
        description="Optional metadata filter applied when retrieving memories.",
    )
    page: int | None = Field(
        None,
        description="Page number (starts from 1). If None, exports all data without pagination.",
    )
    page_size: int | None = Field(
        None,
        validation_alias=AliasChoices("page_size", "size"),
        description="Number of items per page. Also accepts size. If None, exports all data without pagination.",
    )


class GetMemoryDashboardRequest(GetMemoryRequest):
    """Request model for getting memories for dashboard."""

    mem_cube_id: str | None = Field(None, description="Cube ID")


class DeleteMemoryRequest(BaseRequest):
    """Request model for deleting memories."""

    writable_cube_ids: list[str] | None = Field(None, description="Writable cube IDs")
    memory_ids: list[str] | None = Field(
        None,
        description=(
            "Memory IDs. When all of them start with `topic_`, those project memory topics "
            "are deleted. Cannot be used together with space_id."
        ),
    )
    file_ids: list[str] | None = Field(None, description="File IDs")
    filter: dict[str, Any] | None = Field(
        None,
        description="Optional metadata filter applied when selecting memories for deletion.",
    )
    user_id: str | None = Field(
        None,
        description="Quick delete condition: remove memories for this user_id.",
    )
    session_id: str | None = Field(
        None,
        description="Quick delete condition: remove memories for this session_id.",
    )
    conversation_id: str | None = Field(
        None,
        description="Alias of session_id for backward compatibility.",
    )
    auto_cleanup_working: bool | None = Field(
        False,
        description=(
            "(Internal) Whether to automatically delete related WorkingMemory nodes "
            "based on working_binding metadata when deleting by memory_ids."
        ),
    )
    space_id: str | None = Field(
        None,
        description=(
            "Project memory: clear all topics of this space (keeps the space and its domains). "
            "Cannot be used together with memory_ids, file_ids, filter, user_id or session_id."
        ),
    )

    @model_validator(mode="after")
    def normalize_session_alias(self) -> "DeleteMemoryRequest":
        """Normalize conversation_id to session_id."""
        if self.conversation_id and self.session_id and self.conversation_id != self.session_id:
            raise ValueError("conversation_id and session_id must be the same when both are set")
        if self.session_id is None and self.conversation_id is not None:
            self.session_id = self.conversation_id
        return self


class SuggestionRequest(BaseRequest):
    """Request model for getting suggestion queries."""

    user_id: str = Field(..., description="User ID")
    mem_cube_id: str = Field(..., description="Cube ID")
    language: Literal["zh", "en"] = Field("zh", description="Language for suggestions")
    message: MessagesType | None = Field(None, description="List of messages to store.")


# ─── MemOS Client Response Models ──────────────────────────────────────────────


class MessageDetail(BaseModel):
    """Individual message detail model based on actual API response."""

    model_config = {"extra": "allow"}


class MemoryDetail(BaseModel):
    """Individual memory detail model based on actual API response."""

    model_config = {"extra": "allow"}


class FileDetail(BaseModel):
    """Individual file detail model based on actual API response."""

    model_config = {"extra": "allow"}


class GetMessagesData(BaseModel):
    """Data model for get messages response based on actual API."""

    message_detail_list: list[MessageDetail] = Field(
        default_factory=list, alias="message_detail_list", description="List of message details"
    )


class GetCreateKnowledgebaseData(BaseModel):
    """Data model for create knowledgebase response based on actual API."""

    id: str = Field(..., description="Knowledgebase id")


class ProjectSearchSource(BaseModel):
    user_ids: list[str] = Field(
        default_factory=list, description="Member IDs for this evidence record"
    )
    episode_id: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    conversation_id: str | None
    message_id: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)


class ProjectRankedHit(BaseModel):
    content: str
    relativity: float = Field(ge=0, le=1)


class ProjectStructuredHit(ProjectRankedHit):
    id: str
    space_id: str
    create_time: str
    user_ids: list[str]
    sources: list[ProjectSearchSource]


class ProjectTopicHit(ProjectStructuredHit):
    update_time: str
    topic_name: str
    topic_description: str


class ProjectEntryHit(ProjectStructuredHit):
    topic_ids: list[str]


class ProjectStatement(BaseModel):
    sources: list[ProjectSearchSource] = Field(default_factory=list)
    content: str
    create_time: str
    user_ids: list[str]


class ProjectHistoryStatement(ProjectStatement):
    change_sources: list[ProjectSearchSource] = Field(default_factory=list)
    reason: str | None


class ProjectDecisionHit(ProjectEntryHit):
    history: list[ProjectHistoryStatement] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    conflicts: list[ProjectStatement] | SkipJsonSchema[None] = Field(default_factory=lambda: None)


class ProjectExperienceHit(ProjectEntryHit):
    task_intent: str
    exp_status: Literal["verified", "candidate", "failed_attempt"]
    confidence: float
    lifecycle: Literal["active", "stale"]


class ProjectTimelineHit(ProjectEntryHit):
    create_time: str = Field(description="Stored entry creation time used by the created_at filter")
    chat_time: str = Field(description="Source message time shown as time in the timeline detail")


class ProjectEpisodeHit(ProjectRankedHit):
    id: str
    topic_ids: list[str]
    space_id: str
    create_time: str


class ProjectMessageHit(ProjectRankedHit):
    episode_id: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    conversation_id: str
    message_id: str


class ProjectMem(BaseModel):
    topics: list[ProjectTopicHit]
    decisions: list[ProjectDecisionHit]
    experiences: list[ProjectExperienceHit]
    timelines: list[ProjectTimelineHit]
    episodes: list[ProjectEpisodeHit]
    messages: list[ProjectMessageHit]


class SearchMemoryBucket(BaseModel):
    cube_id: str
    memories: list[dict[str, Any]]
    total_nodes: int | SkipJsonSchema[None] = Field(default_factory=lambda: None)


class ProjectSearchData(BaseModel):
    text_mem: list[SearchMemoryBucket] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    pref_mem: list[SearchMemoryBucket] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    tool_mem: list[SearchMemoryBucket] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    skill_mem: list[SearchMemoryBucket] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    profile_mem: list[SearchMemoryBucket] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    event_mem: list[SearchMemoryBucket] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    project_mem: ProjectMem | SkipJsonSchema[None] = Field(default_factory=lambda: None)


class ProjectSearchResponse(BaseModel):
    code: Literal[200]
    message: str
    data: ProjectSearchData
    degraded: DegradedChannels


class ProjectSearchErrorResponse(BaseModel):
    code: Literal[500]
    message: str
    data: None


class SearchMemoryData(ProjectSearchData):
    """Data model for search memory response based on actual API."""

    memory_detail_list: list[MemoryDetail] = Field(
        default_factory=list, alias="memory_detail_list", description="List of memory details"
    )
    message_detail_list: list[MessageDetail] | None = Field(
        None, alias="message_detail_list", description="List of message details (usually None)"
    )
    preference_detail_list: list[MessageDetail] | None = Field(
        None,
        alias="preference_detail_list",
        description="List of preference details (usually None)",
    )
    tool_memory_detail_list: list[MessageDetail] | None = Field(
        None,
        alias="tool_memory_detail_list",
        description="List of tool_memor details (usually None)",
    )
    skill_detail_list: list[MemoryDetail] | None = Field(
        None, alias="skill_detail_list", description="List of skill memory details"
    )
    profile_detail_list: list[MemoryDetail] | None = Field(
        None, alias="profile_detail_list", description="List of profile memory details"
    )
    event_detail_list: list[MemoryDetail] | None = Field(
        None, alias="event_detail_list", description="List of event memory details"
    )
    preference_note: str = Field(
        None, alias="preference_note", description="String of preference_note"
    )


class GetKnowledgebaseFileData(BaseModel):
    """Data model for search memory response based on actual API."""

    file_detail_list: list[FileDetail] = Field(
        default_factory=list, alias="file_detail_list", description="List of files details"
    )
    total: int | None = Field(None, description="Total number of matching files")
    page: int | None = Field(None, description="Current page number")
    page_size: int | None = Field(None, alias="page_size", description="Page size")


class GetMemoryData(BaseModel):
    """Data model for search memory response based on actual API."""

    topic_detail_list: list[MemoryDetail] = Field(default_factory=list)
    entry_detail_list: list[MemoryDetail] = Field(default_factory=list)
    space_id: str | None = None
    memory_detail_list: list[MemoryDetail] = Field(
        default_factory=list, alias="memory_detail_list", description="List of memory details"
    )
    preference_detail_list: list[MessageDetail] | None = Field(
        None, alias="preference_detail_list", description="List of preference detail"
    )
    tool_memory_detail_list: list[MemoryDetail] | None = Field(
        None, alias="tool_memory_detail_list", description="List of tool memory details"
    )
    profile_detail_list: list[MemoryDetail] | None = Field(
        None, alias="profile_detail_list", description="List of profile memory details"
    )
    event_detail_list: list[MemoryDetail] | None = Field(
        None, alias="event_detail_list", description="List of event memory details"
    )
    skill_detail_list: list[MemoryDetail] | None = Field(
        None, alias="skill_detail_list", description="List of skill memory details"
    )
    total: int | None = Field(None, description="Total number of memories")
    size: int | None = Field(None, description="Page size")
    current: int | None = Field(None, description="Current page number")
    pages: int | None = Field(None, description="Total number of pages")


class AddMessageData(BaseModel):
    """Data model for add message response based on actual API."""

    success: bool = Field(..., description="Operation success status")
    task_id: str = Field(..., description="Operation task_id")
    status: str = Field(..., description="Operation task status")


class DeleteMessageData(BaseModel):
    """Data model for delete  Message based on actual API."""

    success: bool = Field(..., description="Operation success status")


class ChatMessageData(BaseModel):
    """Data model for chat  Message based on actual API."""

    response: str = Field(..., description="Operation response")


class GetTaskStatusMessageData(BaseModel):
    """Data model for task status Message based on actual API."""

    status: str = Field(..., description="Operation task status")


class GetTaskStatusData(BaseModel):
    """Current OpenMem task status response data."""

    task_id: str = Field(..., description="Task identifier")
    status: str = Field(..., description="Operation task status")
    memory_views: dict[str, Any] | None = Field(
        None, alias="memory_views", description="Memory view changes produced by the task"
    )


# ─── MemOS Response Models (Similar to OpenAI ChatCompletion) ──────────────────


class MemOSGetMessagesResponse(BaseModel):
    """Response model for get messages operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: GetMessagesData = Field(..., description="Messages data")

    @property
    def messages(self) -> list[MessageDetail]:
        """Convenient access to message list."""
        return self.data.message_detail_list


class MemOSSearchResponse(BaseModel):
    """Response model for search memory operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: SearchMemoryData = Field(..., description="Search results data")

    @property
    def memories(self) -> list[MemoryDetail]:
        """Convenient access to memory list."""
        return self.data.memory_detail_list

    @property
    def preferences(self) -> list[MemoryDetail]:
        """Convenient access to preference list."""
        return self.data.preference_detail_list

    @property
    def tool_memories(self) -> list[MemoryDetail]:
        """Convenient access to tool_memory list."""
        return self.data.tool_memory_detail_list


class MemOSDeleteKnowledgebaseResponse(BaseModel):
    """Response model for delete knowledgebase operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: DeleteMessageData = Field(..., description="delete results data")

    @property
    def success(self) -> bool:
        """Convenient access to success status."""
        return self.data.success


class MemOSDeleteMemoryResponse(BaseModel):
    """Response model for delete knowledgebase operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: DeleteMessageData = Field(..., description="delete results data")

    @property
    def success(self) -> bool:
        """Convenient access to success status."""
        return self.data.success


class MemOSChatResponse(BaseModel):
    """Response model for chat operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: ChatMessageData = Field(..., description="chat results data")

    @property
    def response(self) -> str:
        """Convenient access to success status."""
        return self.data.response


class MemOSGetTaskStatusResponse(BaseModel):
    """Response model for get task status operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: GetTaskStatusData = Field(..., description="Task status data")

    @property
    def messages(self) -> list[GetTaskStatusData]:
        """Backward-compatible list access to task status data."""
        return [self.data]


class MemOSCreateKnowledgebaseResponse(BaseModel):
    """Response model for create knowledgebase operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: GetCreateKnowledgebaseData = Field(..., description="Messages data")

    @property
    def knowledgebase_id(self) -> str:
        """Convenient access to knowledgebase id."""
        return self.data.id


class MemOSAddKnowledgebaseFileResponse(BaseModel):
    """Response model for add knowledgebase-file operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: list[dict[str, Any]]

    @property
    def memories(self) -> list[dict[str, Any]]:
        """Convenient access to memory list."""
        return self.data


class MemOSGetMemoryResponse(BaseModel):
    """Response model for get memory operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: GetMemoryData = Field(..., description="Get results data")

    @property
    def memories(self) -> list[MemoryDetail]:
        """Convenient access to memory list."""
        return self.data.memory_detail_list

    @property
    def preferences(self) -> list[MessageDetail] | None:
        """Convenient access to preference list."""
        return self.data.preference_detail_list


class MemOSGetKnowledgebaseFileResponse(BaseModel):
    """Response model for get KnowledgebaseFile operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: GetKnowledgebaseFileData = Field(..., description="Get results data")

    @property
    def files(self) -> list[FileDetail]:
        """Convenient access to file list."""
        return self.data.file_detail_list


class MemOSAddResponse(BaseModel):
    """Response model for add message operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: AddMessageData = Field(..., description="Add operation data")

    @property
    def success(self) -> bool:
        """Convenient access to success status."""
        return self.data.success

    @property
    def task_id(self) -> str:
        """Convenient access to task_id status."""
        return self.data.task_id

    @property
    def status(self) -> str:
        """Convenient access to status status."""
        return self.data.status


class MemOSAddFeedBackResponse(BaseModel):
    """Response model for add feedback operation based on actual API."""

    code: int = Field(..., description="Response status code")
    message: str = Field(..., description="Response message")
    data: AddMessageData = Field(..., description="Add operation data")

    @property
    def success(self) -> bool:
        """Convenient access to success status."""
        return self.data.success

    @property
    def task_id(self) -> str:
        """Convenient access to task_id status."""
        return self.data.task_id

    @property
    def status(self) -> str:
        """Convenient access to status status."""
        return self.data.status


# ─── Scheduler Status Models ───────────────────────────────────────────────────


class StatusRequest(BaseRequest):
    """Request model for querying scheduler task status."""

    user_id: str = Field(..., description="User ID")
    task_id: str | None = Field(None, description="Optional Task ID to query a specific task")


class StatusResponseItem(BaseModel):
    """Individual task status item."""

    task_id: str = Field(..., description="The ID of the task")
    status: Literal["in_progress", "completed", "waiting", "failed", "cancelled"] = Field(
        ..., description="The current status of the task"
    )


class StatusResponse(BaseResponse[list[ProjectTaskStatus | StatusResponseItem]]):
    """Response model for scheduler status operations."""

    message: str = "Memory get status successfully"


class TaskQueueData(BaseModel):
    """Queue-level metrics for scheduler tasks."""

    user_id: str = Field(..., description="User ID the query is scoped to")
    user_name: str | None = Field(None, description="User name if available")
    mem_cube_id: str | None = Field(
        None, description="MemCube ID if a single cube is targeted; otherwise None"
    )
    stream_keys: list[str] = Field(..., description="Matched Redis stream keys for this user")
    users_count: int = Field(..., description="Distinct users currently present in queue streams")
    pending_tasks_count: int = Field(
        ..., description="Count of pending (delivered, not acked) tasks"
    )
    remaining_tasks_count: int = Field(..., description="Count of enqueued tasks (xlen)")
    pending_tasks_detail: list[str] = Field(
        ..., description="Per-stream pending counts, formatted as '{stream_key}:{count}'"
    )
    remaining_tasks_detail: list[str] = Field(
        ..., description="Per-stream remaining counts, formatted as '{stream_key}:{count}'"
    )


class TaskQueueResponse(BaseResponse[TaskQueueData]):
    """Response model for scheduler task queue status."""

    message: str = "Scheduler task queue status retrieved successfully"


class TaskSummary(BaseModel):
    """Aggregated counts of tasks by status."""

    waiting: int = Field(0, description="Number of tasks waiting to run")
    in_progress: int = Field(0, description="Number of tasks currently running")
    pending: int = Field(
        0, description="Number of tasks fetched by workers but not yet acknowledged"
    )
    completed: int = Field(0, description="Number of tasks completed")
    failed: int = Field(0, description="Number of tasks failed")
    cancelled: int = Field(0, description="Number of tasks cancelled")
    total: int = Field(0, description="Total number of tasks counted")


class AllStatusResponseData(BaseModel):
    """Aggregated scheduler status metrics."""

    scheduler_summary: TaskSummary = Field(
        ..., description="Aggregated status for scheduler-managed tasks"
    )
    all_tasks_summary: TaskSummary = Field(
        ..., description="Aggregated status for all tracked tasks"
    )


class AllStatusResponse(BaseResponse[AllStatusResponseData]):
    """Response model for full scheduler status operations."""

    message: str = "Scheduler status summary retrieved successfully"


# ─── Internal API Endpoints Models (for internal use) ───────────────────────────────────────────────────


class GetUserNamesByMemoryIdsRequest(BaseRequest):
    """Request model for getting user names by memory ids."""

    memory_ids: list[str] = Field(..., description="Memory IDs")


class GetUserNamesByMemoryIdsResponse(BaseResponse[dict[str, str | None]]):
    """Response model for getting user names by memory ids."""


class ExistMemCubeIdRequest(BaseRequest):
    """Request model for checking if mem cube id exists."""

    mem_cube_id: str = Field(..., description="Mem cube ID")


class ExistMemCubeIdResponse(BaseResponse[dict[str, bool]]):
    """Response model for checking if mem cube id exists."""


class DeleteMemoryByRecordIdRequest(BaseRequest):
    """Request model for deleting memory by record id."""

    mem_cube_id: str = Field(..., description="Mem cube ID")
    record_id: str = Field(..., description="Record ID")
    hard_delete: bool = Field(False, description="Hard delete")


class DeleteMemoryByRecordIdResponse(BaseResponse[dict]):
    """Response model for deleting memory by record id."""


class RecoverMemoryByRecordIdRequest(BaseRequest):
    """Request model for recovering memory by record id."""

    mem_cube_id: str = Field(..., description="Mem cube ID")
    delete_record_id: str = Field(..., description="Delete record ID")


class RecoverMemoryByRecordIdResponse(BaseResponse[dict]):
    """Response model for recovering memory by record id."""
