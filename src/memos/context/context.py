"""
Global request context management for trace_id and request-scoped data.

This module provides optional trace_id functionality that can be enabled
when using the API components. It uses ContextVar to ensure thread safety
and request isolation.
"""

import functools
import os
import threading

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar


T = TypeVar("T")

# Global context variable for request-scoped data
_request_context: ContextVar[dict[str, Any] | None] = ContextVar("request_context", default=None)
_model_log_fields: ContextVar[dict[str, str] | None] = ContextVar("model_log_fields", default=None)


def get_model_log_fields() -> dict[str, str]:
    """Extra labels for existing model timers, empty outside a labelled call."""
    return _model_log_fields.get() or {}


@contextmanager
def model_log_context(**fields: str) -> Iterator[None]:
    """Nest a model scope inside a request or worker scene, even across exceptions."""
    token = _model_log_fields.set({**get_model_log_fields(), **fields})
    try:
        yield
    finally:
        _model_log_fields.reset(token)


class RequestContext:
    """
    Request-scoped context object that holds trace_id and other request data.

    This provides a Flask g-like object for FastAPI applications.
    """

    def __init__(
        self,
        trace_id: str | None = None,
        api_path: str | None = None,
        env: str | None = None,
        user_type: str | None = None,
        user_name: str | None = None,
        source: str | None = None,
    ):
        self.trace_id = trace_id or "trace-id"
        self.api_path = api_path
        self.env = env
        self.user_type = user_type
        self.user_name = user_name
        self.source = source
        self._data: dict[str, Any] = {}

    def set(self, key: str, value: Any) -> None:
        """Set a value in the context."""
        self._data[key] = value

    def get(self, key: str, default: Any | None = None) -> Any:
        """Get a value from the context."""
        return self._data.get(key, default)

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_") or name in (
            "trace_id",
            "api_path",
            "env",
            "user_type",
            "user_name",
            "source",
        ):
            super().__setattr__(name, value)
        else:
            if not hasattr(self, "_data"):
                super().__setattr__(name, value)
            else:
                self._data[name] = value

    def __getattr__(self, name: str) -> Any:
        if hasattr(self, "_data") and name in self._data:
            return self._data[name]
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    def to_dict(self) -> dict[str, Any]:
        """Convert context to dictionary."""
        return {
            "trace_id": self.trace_id,
            "api_path": self.api_path,
            "env": self.env,
            "user_type": self.user_type,
            "user_name": self.user_name,
            "source": self.source,
            "data": self._data.copy(),
        }


def set_request_context(context: RequestContext | None) -> None:
    """
    Set the current request context.

    This is typically called by the API dependency injection system.
    """
    if context:
        _request_context.set(context.to_dict())
    else:
        _request_context.set(None)


def get_current_trace_id() -> str | None:
    """
    Get the current request's trace_id.

    Returns:
        The trace_id if available, None otherwise.
    """
    context = _request_context.get()
    if context:
        return context.get("trace_id")
    return None


def get_current_api_path() -> str | None:
    """
    Get the current request's api path.
    """
    context = _request_context.get()
    if context:
        return context.get("api_path")
    return None


def get_current_env() -> str | None:
    """
    Get the current request's env.
    """
    context = _request_context.get()
    if context:
        return context.get("env")
    return "prod"


def get_current_user_type() -> str | None:
    """
    Get the current request's user type.
    """
    context = _request_context.get()
    if context:
        return context.get("user_type")
    return "opensource"


def get_current_user_name() -> str | None:
    """
    Get the current request's user name.
    """
    context = _request_context.get()
    if context:
        return context.get("user_name")
    return "memos"


def get_current_source() -> str | None:
    """
    Get the current request's source (for example, 'server_api').
    """
    context = _request_context.get()
    if context:
        return context.get("source")
    return None


def get_current_context() -> RequestContext | None:
    """
    Get the current request context.

    Returns:
        The current RequestContext if available, None otherwise.
    """
    context_dict = _request_context.get()
    if context_dict:
        ctx = RequestContext(
            trace_id=context_dict.get("trace_id"),
            api_path=context_dict.get("api_path"),
            env=context_dict.get("env"),
            user_type=context_dict.get("user_type"),
            user_name=context_dict.get("user_name"),
            source=context_dict.get("source"),
        )
        ctx._data = context_dict.get("data", {}).copy()
        return ctx
    return None


def require_context() -> RequestContext:
    """
    Get the current request context, raising an error if not available.

    Returns:
        The current RequestContext.

    Raises:
        RuntimeError: If called outside of a request context.
    """
    context = get_current_context()
    if context is None:
        raise RuntimeError(
            "No request context available. This function must be called within a request handler."
        )
    return context


class ContextThread(threading.Thread):
    """
    Thread class that automatically propagates the main thread's trace_id to child threads.
    """

    def __init__(self, target, args=(), kwargs=None, **thread_kwargs):
        super().__init__(**thread_kwargs)
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

        self.main_trace_id = get_current_trace_id()
        self.main_api_path = get_current_api_path()
        self.main_env = get_current_env()
        self.main_user_type = get_current_user_type()
        self.main_user_name = get_current_user_name()
        self.main_context = get_current_context()

    def run(self):
        # Create a new RequestContext with the main thread's trace_id
        if self.main_context:
            # Copy the context data
            child_context = RequestContext(
                trace_id=self.main_trace_id,
                api_path=self.main_api_path,
                env=self.main_env,
                user_type=self.main_user_type,
                user_name=self.main_user_name,
            )
            child_context._data = self.main_context._data.copy()

            # Set the context in the child thread
            set_request_context(child_context)

        # Run the target function
        self.target(*self.args, **self.kwargs)


class ContextThreadPoolExecutor(ThreadPoolExecutor):
    """
    ThreadPoolExecutor that automatically propagates the main thread's trace_id to worker threads.
    """

    def submit(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> Any:
        """
        Submit a callable to be executed with the given arguments.
        Automatically propagates the current thread's context to the worker thread.
        """
        main_trace_id = get_current_trace_id()
        main_api_path = get_current_api_path()
        main_env = get_current_env()
        main_user_type = get_current_user_type()
        main_user_name = get_current_user_name()
        main_context = get_current_context()

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if main_context:
                # Create and set new context in worker thread
                child_context = RequestContext(
                    trace_id=main_trace_id,
                    api_path=main_api_path,
                    env=main_env,
                    user_type=main_user_type,
                    user_name=main_user_name,
                )
                child_context._data = main_context._data.copy()
                set_request_context(child_context)

            return fn(*args, **kwargs)

        return super().submit(wrapper, *args, **kwargs)

    def map(
        self,
        fn: Callable[..., T],
        *iterables: Any,
        timeout: float | None = None,
        chunksize: int = 1,
    ) -> Any:
        """
        Returns an iterator equivalent to map(fn, iter).
        Automatically propagates the current thread's context to worker threads.
        """
        main_trace_id = get_current_trace_id()
        main_api_path = get_current_api_path()
        main_env = get_current_env()
        main_user_type = get_current_user_type()
        main_user_name = get_current_user_name()
        main_context = get_current_context()

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if main_context:
                # Create and set new context in worker thread
                child_context = RequestContext(
                    trace_id=main_trace_id,
                    api_path=main_api_path,
                    env=main_env,
                    user_type=main_user_type,
                    user_name=main_user_name,
                )
                child_context._data = main_context._data.copy()
                set_request_context(child_context)

            return fn(*args, **kwargs)

        return super().map(wrapper, *iterables, timeout=timeout, chunksize=chunksize)


# Type for trace_id getter function
TraceIdGetter = Callable[[], str | None]

# Global variable to hold the trace_id getter function
_trace_id_getter: TraceIdGetter | None = None


def generate_trace_id() -> str:
    """Generate a random trace_id."""
    return os.urandom(16).hex()


def set_trace_id_getter(getter: TraceIdGetter) -> None:
    """
    Set a custom trace_id getter function.

    This allows the logging system to retrieve trace_id without importing
    API-specific general_modules.
    """
    global _trace_id_getter
    _trace_id_getter = getter


def get_trace_id_for_logging() -> str | None:
    """
    Get trace_id for logging purposes.

    This function is used by the logging system and will use either
    the custom getter function or fall back to the default context.
    """
    if _trace_id_getter:
        try:
            return _trace_id_getter()
        except Exception:
            pass
    return get_current_trace_id()


# Initialize the default trace_id getter
set_trace_id_getter(get_current_trace_id)
