"""The scheduler process builds the plugin context with the shared project_db."""

from unittest.mock import MagicMock, patch

from memos.mem_scheduler.general_modules import init_components_for_scheduler as module


def test_scheduler_components_give_plugins_a_project_db():
    project_db = object()
    patched = {
        name: MagicMock()
        for name in (
            "APIConfig",
            "GraphStoreFactory",
            "LLMFactory",
            "EmbedderFactory",
            "MemReaderFactory",
            "RerankerFactory",
            "InternetRetrieverFactory",
            "MemoryManager",
            "SimpleTreeTextMemory",
            "NaiveMemCube",
            "SimpleMemFeedback",
            "FastTokenizer",
            "plugin_manager",
            "build_graph_db_config",
            "build_llm_config",
            "build_feedback_llm_config",
            "build_embedder_config",
            "build_nli_client_config",
            "build_mem_reader_config",
            "build_reranker_config",
            "build_feedback_reranker_config",
            "build_internet_retriever_config",
            "_get_default_memory_size",
            "build_project_db_config",
            "ProjectDBFactory",
        )
    }
    patched["ProjectDBFactory"].from_config.return_value = project_db
    with (
        patch.multiple(module, **patched),
        patch(
            "memos.mem_scheduler.orm_modules.api_redis_model.APIRedisDBManager"
            ".load_redis_engine_from_env",
            return_value=None,
        ),
    ):
        module.init_components()
    patched["ProjectDBFactory"].from_config.assert_called_once_with(
        patched["build_project_db_config"].return_value
    )
    (context,), _ = patched["plugin_manager"].init_components.call_args
    assert context["shared"]["project_db"] is project_db
