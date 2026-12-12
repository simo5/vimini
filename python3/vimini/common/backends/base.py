from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from vimini.common.config import (
    DEFAULT_USE_STATEFUL_API,
    normalize_use_stateful_api,
)


def resolve_use_stateful_api(
    explicit: Optional[bool] = None,
    backend_config: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Resolves use_stateful_api for a backend instance without reading disk config.
    Precedence: explicit argument > backend_config['use_stateful_api'] > DEFAULT_USE_STATEFUL_API.
    """
    if explicit is not None:
        return bool(explicit)
    if (
        isinstance(backend_config, dict)
        and backend_config.get("use_stateful_api") is not None
    ):
        normalized = normalize_use_stateful_api(backend_config.get("use_stateful_api"))
        if normalized is not None:
            return normalized
    return DEFAULT_USE_STATEFUL_API


class TypeEnum:
    def __init__(self, name: str):
        self.name = name

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"Type.{self.name}"

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, str):
            return self.name.lower() == other.lower()
        if hasattr(other, "name"):
            return self.name.lower() == str(other.name).lower()
        return False

    def __hash__(self) -> int:
        return hash(self.name.lower())


class Type:
    OBJECT = TypeEnum("OBJECT")
    STRING = TypeEnum("STRING")
    INTEGER = TypeEnum("INTEGER")
    BOOLEAN = TypeEnum("BOOLEAN")
    ARRAY = TypeEnum("ARRAY")


@dataclass
class Schema:
    type: str = Type.OBJECT
    description: Optional[str] = None
    properties: Optional[Dict[str, Any]] = None
    required: Optional[List[str]] = None
    enum: Optional[List[str]] = None
    items: Optional[Any] = None


@dataclass
class FunctionDeclaration:
    name: str
    description: Optional[str] = None
    parameters: Optional[Schema] = None


@dataclass
class Tool:
    function_declarations: List[FunctionDeclaration] = field(default_factory=list)


@dataclass
class ToolCall:
    name: str
    args: Dict[str, Any] = field(default_factory=dict)
    call_id: Optional[str] = None


@dataclass
class ToolResponse:
    name: str
    response: Any
    call_id: Optional[str] = None


def safe_int(value: Any) -> int:
    """
    Safely coerces a provider numeric field to a non-negative int.
    Ignores booleans, None, and non-numeric objects (e.g., mocks).
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    return 0


def estimate_tokens_from_chars(char_count: int) -> int:
    """Lightweight heuristic token estimate (~4 characters per token)."""
    if char_count <= 0:
        return 0
    return max(1, char_count // 4)


def measure_payload_chars(obj: Any) -> int:
    """
    Cheaply estimates the serialized character size of nested message payloads
    (strings, dicts, lists, or SDK content objects) without full JSON encoding.
    """
    if obj is None:
        return 0
    if isinstance(obj, str):
        return len(obj)
    if isinstance(obj, bytes):
        return len(obj)
    if isinstance(obj, (int, float, bool)):
        return len(str(obj))
    if isinstance(obj, dict):
        total = 0
        for k, v in obj.items():
            total += len(k) if isinstance(k, str) else len(str(k))
            total += measure_payload_chars(v)
        return total
    if isinstance(obj, (list, tuple)):
        return sum(measure_payload_chars(item) for item in obj)
    # SDK objects (e.g., google.genai.types.Content / Part)
    parts = getattr(obj, "parts", None)
    if isinstance(parts, (list, tuple)):
        return sum(measure_payload_chars(p) for p in parts)
    total = 0
    text = getattr(obj, "text", None)
    if isinstance(text, str):
        total += len(text)
    fc = getattr(obj, "function_call", None)
    if fc is not None:
        name = getattr(fc, "name", None)
        if isinstance(name, str):
            total += len(name)
        args = getattr(fc, "args", None)
        if args is not None:
            total += measure_payload_chars(args)
    fr = getattr(obj, "function_response", None)
    if fr is not None:
        name = getattr(fr, "name", None)
        if isinstance(name, str):
            total += len(name)
        resp = getattr(fr, "response", None)
        if resp is not None:
            total += measure_payload_chars(resp)
    return total


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    total_tokens: int = 0
    estimated: bool = False

    def has_data(self) -> bool:
        return any(
            (
                self.input_tokens,
                self.output_tokens,
                self.thought_tokens,
                self.cache_read_tokens,
                self.cache_creation_tokens,
                self.total_tokens,
            )
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "thought_tokens": self.thought_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "total_tokens": self.total_tokens,
            "estimated": self.estimated,
        }


@dataclass
class StreamChunk:
    text: str = ""
    thought: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    usage: Optional[TokenUsage] = None


class BaseChatSession(ABC):
    @abstractmethod
    def send_message_stream(
        self, prompt_or_tool_responses: Any
    ) -> Iterator[StreamChunk]:
        """
        Sends a prompt or tool responses to the model and yields StreamChunk instances.
        """
        pass

    @abstractmethod
    def has_history(self) -> bool:
        """
        Returns whether the chat session supports history export.
        """
        pass

    @abstractmethod
    def get_history(self) -> List[Any]:
        """
        Retrieves serializable chat history if supported.
        """
        pass

    def get_history_stats(self) -> Dict[str, Any]:
        """
        Returns lightweight local statistics about the current conversation history:
        {
            "message_count": int,
            "approx_chars": int,
            "role_counts": Dict[str, int],
        }
        """
        return {"message_count": 0, "approx_chars": 0, "role_counts": {}}

    def get_session_mode(self) -> str:
        """
        Returns the active API mode for this chat session (for example,
        'stateless', 'stateful (responses)', 'stateful (interactions)',
        or 'stateful (threads)').
        """
        return "stateless"


class BaseClient(ABC):
    _last_usage: Optional[TokenUsage] = None

    def get_last_usage(self) -> Optional[TokenUsage]:
        """
        Returns the TokenUsage recorded by the most recent non-streaming
        generate_content call on this client, if available.
        """
        return getattr(self, "_last_usage", None)

    @abstractmethod
    def list_models(self) -> List[Dict[str, Any]]:
        """
        Returns standardized model records:
        [
            {
                "name": str,
                "display_name": str,
                "description": str,
                "supported_actions": List[str],
            },
            ...
        ]
        """
        pass

    @abstractmethod
    def generate_content(
        self,
        prompt: str,
        model: str,
        system_instruction: Optional[str] = None,
        config: Optional[Any] = None,
    ) -> str:
        """
        Non-streaming content generation.
        """
        pass

    @abstractmethod
    def generate_content_stream(
        self,
        prompt: Any,
        model: str,
        system_instruction: Optional[str] = None,
        verbose: bool = False,
        response_schema: Optional[Any] = None,
        config: Optional[Any] = None,
    ) -> Iterator[StreamChunk]:
        """
        Streaming content generation yielding StreamChunk instances.
        """
        pass

    @abstractmethod
    def create_chat(
        self,
        model: str,
        system_instruction: Optional[str] = None,
        tools: Optional[Any] = None,
        history: Optional[Any] = None,
        verbose: bool = False,
        config: Optional[Any] = None,
    ) -> BaseChatSession:
        """
        Creates and returns a BaseChatSession for multi-turn chat.
        """
        pass

    def upload_context_files(
        self,
        logger: Any,
        file_paths_to_include: Optional[List[str]] = None,
        project_root: Optional[str] = None,
        buffers: Optional[List[Any]] = None,
        display_cb: Optional[Any] = None,
    ) -> List[Any]:
        """
        Uploads or processes context files if supported by backend.
        """
        return []
