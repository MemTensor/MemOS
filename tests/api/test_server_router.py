"""
Unit tests for server_router input/output format validation.

This module tests that the server_router endpoints correctly validate
input request formats and return properly formatted responses.
"""

from threading import Event
from unittest.mock import Mock, patch

import pytest

from fastapi.testclient import TestClient

from memos.api.product_models import (
    APIADDRequest,
    APIChatCompleteRequest,
    APISearchRequest,
    MemoryResponse,
    SearchResponse,
    SuggestionResponse,
)
from memos.project_memory.retrieval import ProjectRetrieval
from memos.project_memory.store import MissingSpaceError, RetrievalStore


# Patch init_server so we can import server_api without starting the full MemOS stack,
# and keep sklearn and other core dependencies untouched for other tests.
@pytest.fixture(scope="module")
def mock_init_server():
    """Mock init_server before importing server_api."""
    # Create mock components
    mock_components = {
        "graph_db": Mock(),
        "mem_reader": Mock(),
        "llm": Mock(),
        "embedder": Mock(),
        "reranker": Mock(),
        "internet_retriever": Mock(),
        "memory_manager": Mock(),
        "default_cube_config": Mock(),
        "mos_server": Mock(),
        "mem_scheduler": Mock(),
        "feedback_server": Mock(),
        "naive_mem_cube": Mock(),
        "searcher": Mock(),
        "api_module": Mock(),
        "vector_db": None,
        "pref_extractor": None,
        "pref_adder": None,
        "pref_retriever": None,
        "pref_mem": None,
        "online_bot": None,
        "chat_llms": Mock(),
        "redis_client": Mock(),
        "deepsearch_agent": Mock(),
    }

    with patch("memos.api.handlers.init_server", return_value=mock_components):
        # Import after patching
        from memos.api import server_api

        yield server_api.app


@pytest.fixture
def client(mock_init_server):
    """Create test client for server_api."""
    return TestClient(mock_init_server)


@pytest.fixture
def mock_handlers():
    """Mock all handlers used by server_router."""
    with (
        patch("memos.api.routers.server_router.search_handler") as mock_search,
        patch("memos.api.routers.server_router.add_handler") as mock_add,
        patch("memos.api.routers.server_router.chat_handler") as mock_chat,
        patch("memos.api.routers.server_router.handlers.suggestion_handler") as mock_suggestion,
        patch("memos.api.routers.server_router.handlers.memory_handler") as mock_memory,
    ):
        # Set up default return values
        mock_search.handle_search_memories.return_value = SearchResponse(
            message="Search completed successfully",
            data={"text_mem": [], "act_mem": [], "para_mem": []},
        )

        mock_add.handle_add_memories.return_value = MemoryResponse(
            message="Memory added successfully", data=[]
        )

        mock_chat.handle_chat_complete.return_value = {
            "message": "Chat completed successfully",
            "data": {"response": "test response", "references": []},
        }

        mock_suggestion.handle_get_suggestion_queries.return_value = SuggestionResponse(
            message="Suggestions retrieved successfully", data={"query": ["suggestion1"]}
        )

        mock_memory.handle_get_all_memories.return_value = MemoryResponse(
            message="Memories retrieved successfully", data=[]
        )

        mock_memory.handle_get_subgraph.return_value = MemoryResponse(
            message="Memories retrieved successfully", data=[]
        )

        yield {
            "search": mock_search,
            "add": mock_add,
            "chat": mock_chat,
            "suggestion": mock_suggestion,
            "memory": mock_memory,
        }


class TestServerRouterSearch:
    """Test /search endpoint input/output format."""

    def test_search_valid_input_output(self, mock_handlers, client):
        """Test search endpoint with valid input returns correct output format."""
        request_data = {
            "query": "test query",
            "user_id": "test_user",
            "mem_cube_id": "test_cube",
            "top_k": 10,
        }

        response = client.post("/product/search", json=request_data)

        assert response.status_code == 200
        data = response.json()

        # Validate response structure
        assert "code" in data
        assert "message" in data
        assert "data" in data
        assert data["code"] == 200
        assert isinstance(data["data"], dict)

        # Verify handler was called with correct request type
        mock_handlers["search"].handle_search_memories.assert_called_once()
        call_args = mock_handlers["search"].handle_search_memories.call_args[0][0]
        assert isinstance(call_args, APISearchRequest)
        assert call_args.query == "test query"
        assert call_args.user_id == "test_user"

    def test_search_invalid_input_missing_query(self, mock_handlers, client):
        """Test search endpoint with missing required field."""
        request_data = {
            "user_id": "test_user",
        }

        response = client.post("/product/search", json=request_data)

        # Should return validation error
        assert response.status_code == 422

    def test_search_response_format(self, mock_handlers, client):
        """Test search endpoint returns SearchResponse format."""
        mock_handlers["search"].handle_search_memories.return_value = SearchResponse(
            message="Search completed successfully",
            data={
                "text_mem": [{"cube_id": "test_cube", "memories": []}],
                "act_mem": [],
                "para_mem": [],
            },
        )

        request_data = {
            "query": "test query",
            "user_id": "test_user_id",
            "mem_cube_id": "test_cube",
        }

        response = client.post("/product/search", json=request_data)

        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Search completed successfully"
        assert isinstance(data["data"], dict)
        assert "text_mem" in data["data"]


@pytest.fixture
def project_store(client, monkeypatch):
    store = Mock(spec=RetrievalStore)
    store.validate.side_effect = lambda scope: scope
    store.recall.return_value = ([], False)
    store.search_messages.return_value = []
    store.search_episodes.return_value = []
    service = ProjectRetrieval(store)
    monkeypatch.setattr(client.app.state, "project_retrieval", service, raising=False)
    try:
        yield store
    finally:
        service.close()


def _search_project(client, *other_views):
    return client.post(
        "/product/search",
        json={
            "user_id": "test_user",
            "query": "sample",
            "space_ids": ["test_space"],
            "include_memory_view": ["project", *other_views],
        },
    )


def test_project_deadline_differs_from_successful_empty_search(client, project_store, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    release = Event()
    try:
        with (
            patch.object(project_store, "recall", side_effect=lambda *_: release.wait(2)),
            patch.object(project_store, "search_messages", side_effect=lambda *_: release.wait(2)),
            patch.object(project_store, "search_episodes", side_effect=lambda *_: release.wait(2)),
        ):
            failed = _search_project(client)
    finally:
        release.set()

    assert failed.status_code == 500
    assert failed.json() == {"code": 500, "message": "Project retrieval timed out", "data": None}
    recovered = _search_project(client)
    assert recovered.status_code == 200
    body = recovered.json()
    assert body["code"] == 200 and body["message"] == "ok"
    assert "degraded" not in body
    assert not any(body["data"]["project_mem"].values())


def test_all_channels_failed_or_mixed_with_personal_success(client, project_store, mock_handlers):
    project_store.recall.side_effect = ValueError("private detail")
    project_store.search_messages.side_effect = TimeoutError
    project_store.search_episodes.side_effect = TimeoutError
    failed = _search_project(client)
    assert failed.status_code == 500
    assert failed.json() == {"code": 500, "message": "Project retrieval unavailable", "data": None}

    personal = [{"cube_id": "cube", "memories": [{"id": "one", "memory": "sample"}]}]
    mock_handlers["search"].handle_search_memories.return_value = SearchResponse(
        message="ok", data={"text_mem": personal}
    )
    mixed = _search_project(client, "detail_factual")
    assert mixed.status_code == 200
    assert mixed.json()["data"]["text_mem"] == personal
    assert set(mixed.json()["degraded"]) == {"project", "evidence", "episodes"}


@pytest.mark.parametrize("messages", [[], [{"message_id": "m", "relativity": 0.9}]])
def test_completed_channel_counts_even_with_no_hits(client, project_store, messages):
    project_store.recall.side_effect = TimeoutError
    project_store.search_episodes.side_effect = TimeoutError
    project_store.search_messages.return_value = messages
    response = _search_project(client)
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 200 and body["message"] != "ok"
    assert set(body["degraded"]) == {"project", "episodes"}
    assert body["data"]["project_mem"]["messages"] == messages


def test_scope_errors_keep_their_status(client, project_store):
    project_store.validate.side_effect = MissingSpaceError
    missing = _search_project(client)
    assert missing.status_code == 404
    assert missing.json()["reason"] == "SPACE_NOT_FOUND"
    project_store.validate.side_effect = TimeoutError
    timeout = _search_project(client)
    assert timeout.status_code == 500
    assert timeout.json() == {"code": 500, "message": "Project retrieval timed out", "data": None}
    project_store.recall.assert_not_called()


class TestServerRouterAdd:
    """Test /add endpoint input/output format."""

    def test_add_valid_input_output(self, mock_handlers, client):
        """Test add endpoint with valid input returns correct output format."""
        request_data = {
            "mem_cube_id": "test_cube",
            "user_id": "test_user",
            "memory_content": "test memory content",
        }

        response = client.post("/product/add", json=request_data)

        assert response.status_code == 200
        data = response.json()

        # Validate response structure
        assert "code" in data
        assert "message" in data
        assert "data" in data
        assert data["code"] == 200
        assert isinstance(data["data"], list)

        # Verify handler was called with correct request type
        mock_handlers["add"].handle_add_memories.assert_called_once()
        call_args = mock_handlers["add"].handle_add_memories.call_args[0][0]
        assert isinstance(call_args, APIADDRequest)
        assert call_args.mem_cube_id == "test_cube"
        assert call_args.user_id == "test_user"

    def test_add_response_format(self, mock_handlers, client):
        """Test add endpoint returns MemoryResponse format."""
        mock_handlers["add"].handle_add_memories.return_value = MemoryResponse(
            message="Memory added successfully",
            data=[{"cube_id": "test_cube", "memories": []}],
        )

        request_data = {
            "mem_cube_id": "test_cube",
            "memory_content": "test memory content",
        }

        response = client.post("/product/add", json=request_data)

        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Memory added successfully"
        assert isinstance(data["data"], list)


class TestServerRouterChatComplete:
    """Test /chat/complete endpoint input/output format."""

    def test_chat_complete_valid_input_output(self, mock_handlers, client):
        """Test chat/complete endpoint with valid input returns correct output format."""
        request_data = {
            "user_id": "test_user",
            "query": "test query",
            "mem_cube_id": "test_cube",
        }

        response = client.post("/product/chat/complete", json=request_data)

        assert response.status_code == 200
        data = response.json()

        # Validate response structure
        assert "message" in data
        assert "data" in data
        assert isinstance(data["data"], dict)
        assert "response" in data["data"]
        assert "references" in data["data"]

        # Verify handler was called with correct request type
        mock_handlers["chat"].handle_chat_complete.assert_called_once()
        call_args = mock_handlers["chat"].handle_chat_complete.call_args[0][0]
        assert isinstance(call_args, APIChatCompleteRequest)
        assert call_args.user_id == "test_user"
        assert call_args.query == "test query"

    def test_chat_complete_invalid_input_missing_user_id(self, mock_handlers, client):
        """Test chat/complete endpoint with missing required field."""
        request_data = {
            "query": "test query",
        }

        response = client.post("/product/chat/complete", json=request_data)

        # Should return validation error
        assert response.status_code == 422

    def test_chat_complete_response_format(self, mock_handlers, client):
        """Test chat/complete endpoint returns correct format."""
        mock_handlers["chat"].handle_chat_complete.return_value = {
            "message": "Chat completed successfully",
            "data": {"response": "test response", "references": [{"id": "ref1"}]},
        }

        request_data = {
            "user_id": "test_user",
            "query": "test query",
        }

        response = client.post("/product/chat/complete", json=request_data)

        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Chat completed successfully"
        assert isinstance(data["data"]["response"], str)
        assert isinstance(data["data"]["references"], list)


class TestServerRouterSuggestions:
    """Test /suggestions endpoint input/output format."""

    def test_suggestions_valid_input_output(self, mock_handlers, client):
        """Test suggestions endpoint with valid input returns correct output format."""
        request_data = {
            "user_id": "test_user",
            "mem_cube_id": "test_cube",
            "language": "zh",
        }

        response = client.post("/product/suggestions", json=request_data)

        assert response.status_code == 200
        data = response.json()

        # Validate response structure
        assert "code" in data
        assert "message" in data
        assert "data" in data
        assert data["code"] == 200

        # Verify handler was called
        mock_handlers["suggestion"].handle_get_suggestion_queries.assert_called_once()

    def test_suggestions_invalid_input_missing_user_id(self, mock_handlers, client):
        """Test suggestions endpoint with missing required field."""
        request_data = {
            "mem_cube_id": "test_cube",
        }

        response = client.post("/product/suggestions", json=request_data)

        # Should return validation error
        assert response.status_code == 422

    def test_suggestions_response_format(self, mock_handlers, client):
        """Test suggestions endpoint returns SuggestionResponse format."""
        mock_handlers["suggestion"].handle_get_suggestion_queries.return_value = SuggestionResponse(
            message="Suggestions retrieved successfully",
            data={"query": ["suggestion1", "suggestion2"]},
        )

        request_data = {
            "user_id": "test_user",
            "mem_cube_id": "test_cube",
            "language": "en",
        }

        response = client.post("/product/suggestions", json=request_data)

        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Suggestions retrieved successfully"
        assert isinstance(data["data"], dict)
        assert "query" in data["data"]


class TestServerRouterGetAll:
    """Test /get_all endpoint input/output format."""

    def test_get_all_valid_input_output(self, mock_handlers, client):
        """Test get_all endpoint with valid input returns correct output format."""
        request_data = {
            "user_id": "test_user",
            "memory_type": "text_mem",
        }

        response = client.post("/product/get_all", json=request_data)

        assert response.status_code == 200
        data = response.json()

        # Validate response structure
        assert "code" in data
        assert "message" in data
        assert "data" in data
        assert data["code"] == 200
        assert isinstance(data["data"], list)

    def test_get_all_with_search_query(self, mock_handlers, client):
        """Test get_all endpoint with search_query uses subgraph handler."""
        request_data = {
            "user_id": "test_user",
            "memory_type": "text_mem",
            "search_query": "test query",
        }

        response = client.post("/product/get_all", json=request_data)

        assert response.status_code == 200
        # Verify subgraph handler was called
        mock_handlers["memory"].handle_get_subgraph.assert_called_once()

    def test_get_all_invalid_input_missing_user_id(self, mock_handlers, client):
        """Test get_all endpoint with missing required field."""
        request_data = {
            "memory_type": "text_mem",
        }

        response = client.post("/product/get_all", json=request_data)

        # Should return validation error
        assert response.status_code == 422

    def test_get_all_response_format(self, mock_handlers, client):
        """Test get_all endpoint returns MemoryResponse format."""
        mock_handlers["memory"].handle_get_all_memories.return_value = MemoryResponse(
            message="Memories retrieved successfully",
            data=[{"cube_id": "test_cube", "memories": []}],
        )

        request_data = {
            "user_id": "test_user",
            "memory_type": "text_mem",
        }

        response = client.post("/product/get_all", json=request_data)

        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Memories retrieved successfully"
        assert isinstance(data["data"], list)


def test_project_reads_without_database_do_not_return_sample_data(mock_init_server, monkeypatch):
    with TestClient(mock_init_server) as http:
        response = http.post("/product/get_memory", json={"space_id": "unconfigured"})
        assert response.status_code == 500
        assert response.json() == {
            "code": 500,
            "message": "Project retrieval is not configured",
            "data": None,
        }
        assert not hasattr(mock_init_server.state, "project_retrieval")


@pytest.mark.parametrize("endpoint", ["add", "search"])
@pytest.mark.parametrize(
    ("views", "mode"),
    [(None, "personal"), (["project"], "project"), (["project", "preference"], "mixed")],
)
def test_request_memory_mode(client, mock_handlers, endpoint, views, mode):
    payload = {"user_id": "u", "mem_cube_id": "cube"}
    if endpoint == "add":
        payload["messages"] = [{"role": "user", "content": "test"}]
        view_field = "allow_memory_view"
    else:
        payload["query"] = "test"
        view_field = "include_memory_view"
    if views:
        payload.update(space_ids=["space"], **{view_field: views})
    with (
        patch("memos.api.middleware.request_context.logger") as logger,
        patch(
            "memos.api.routers.server_router.search_project",
            return_value=SearchResponse(message="ok", data={}),
        ),
    ):
        response = client.post(f"/product/{endpoint}", json=payload)
    assert response.status_code == 200
    message, *args = logger.info.call_args.args
    assert f"memory_mode={mode}" in message % tuple(args)


def test_request_memory_mode_validation_and_unrelated_routes(client):
    with patch("memos.api.middleware.request_context.logger") as logger:
        assert client.post("/product/search", json={}).status_code == 422
        message, *args = logger.error.call_args.args
        assert "memory_mode=unknown" in message % tuple(args)
        logger.reset_mock()
        client.get("/health")
        assert "memory_mode" not in str(logger.mock_calls)


def test_request_error_keeps_original_handling(client, mock_handlers):
    payload = {
        "user_id": "u",
        "allow_memory_view": ["project"],
        "space_ids": ["sp"],
        "messages": [{"role": "user", "content": "test"}],
    }
    handler = mock_handlers["add"].handle_add_memories
    with patch("memos.api.middleware.request_context.logger") as logger:
        handler.side_effect = ValueError("invalid")
        assert client.post("/product/add", json=payload).status_code == 400
        message, *args = logger.error.call_args.args
        assert "memory_mode=project" in message % tuple(args)
        logger.reset_mock()
        handler.side_effect = RuntimeError("test")
        with pytest.raises(RuntimeError):
            client.post("/product/add", json=payload)
        logger.error.assert_not_called()


@pytest.mark.parametrize(
    ("llm_response", "expected_status"),
    [("malformed extraction", 500), ("{}", 200), ('{"memory list": []}', 200)],
)
def test_sync_add_distinguishes_parse_failure_from_empty_result(
    mock_init_server, monkeypatch, llm_response, expected_status
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from memos.api.handlers.add_handler import AddHandler
    from memos.api.handlers.base_handler import HandlerDependencies
    from memos.mem_reader.simple_struct import SimpleStructMemReader

    reader = SimpleStructMemReader.__new__(SimpleStructMemReader)
    reader.config = SimpleNamespace(remove_prompt_example=False)
    reader.llm = MagicMock()
    reader.llm.generate.return_value = llm_response
    reader.chat_window_max_tokens = 1024
    reader._count_tokens = len
    reader.save_rawfile = False
    reader.memory_version_switch = "off"
    cube = MagicMock()
    cube.text_mem.add.return_value = []
    scheduler = MagicMock()
    handler = AddHandler(
        HandlerDependencies(
            naive_mem_cube=cube,
            mem_reader=reader,
            mem_scheduler=scheduler,
            feedback_server=MagicMock(),
        )
    )
    monkeypatch.setattr("memos.api.routers.server_router.add_handler", handler)

    response = TestClient(mock_init_server, raise_server_exceptions=False).post(
        "/product/add",
        json={
            "user_id": "synthetic-user",
            "writable_cube_ids": ["synthetic-cube"],
            "messages": [{"role": "user", "content": "Synthetic input"}],
            "async_mode": "sync",
            "mode": "fine",
        },
    )

    assert response.status_code == expected_status
    assert response.json()["code"] == expected_status
    if expected_status == 500:
        cube.text_mem.add.assert_not_called()
        scheduler.submit_messages.assert_not_called()
    else:
        assert response.json()["data"] == []
        assert cube.text_mem.add.call_args.args[0] == []
