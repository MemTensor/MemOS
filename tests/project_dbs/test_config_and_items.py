from datetime import datetime, timezone

import pytest

from pydantic import ValidationError

from memos.configs.project_db import PostgresProjectDBConfig, ProjectDBConfigFactory
from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.item import (
    ConflictCard,
    Decision,
    DecisionCard,
    DecisionExtra,
    EntrySource,
    EntryStatus,
    Experience,
    ExperienceCard,
    ExperienceExtra,
    JsonPart,
    MessageAttachment,
    Source,
    SourceMessage,
    Space,
    Topic,
    TopicChangeSet,
    TopicCreate,
    TopicFilter,
    TopicUpdate,
)


NOW = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
CARD = {"task": "压测", "problem": "慢", "apply_steps": "先压测"}


def test_config_factory_builds_postgres_config():
    factory = ProjectDBConfigFactory.model_validate(
        {
            "backend": "postgres",
            "config": {"host": "h", "user": "u", "password": "p", "db_name": "d"},
        }
    )
    assert isinstance(factory.config, PostgresProjectDBConfig)
    assert factory.config.port == 5432
    assert factory.config.schema_name == "project_memory"


@pytest.mark.parametrize("name", ["Bad-Schema", "1abc", "", "a b", "Upper"])
def test_config_schema_name_must_be_a_lowercase_identifier(name):
    with pytest.raises(ValidationError):
        PostgresProjectDBConfig(host="h", user="u", password="p", db_name="d", schema_name=name)
    ok = PostgresProjectDBConfig(host="h", user="u", password="p", db_name="d", schema_name="pm_2")
    assert ok.schema_name == "pm_2"


def test_build_project_db_config_reads_the_add_schema(monkeypatch):
    from memos.api.handlers.config_builders import build_project_db_config

    monkeypatch.setenv("PROJECT_DB_HOST", "pg")
    monkeypatch.delenv("PROJECT_MEMORY_POSTGRES_SCHEMA", raising=False)
    assert build_project_db_config().config.schema_name == "project_memory"
    monkeypatch.setenv("PROJECT_MEMORY_POSTGRES_SCHEMA", "pm_custom")
    assert build_project_db_config().config.schema_name == "pm_custom"


def test_config_factory_rejects_unknown_backend():
    with pytest.raises(ValidationError):
        ProjectDBConfigFactory.model_validate({"backend": "mysql", "config": {}})


def test_build_project_db_config_requires_host(monkeypatch):
    from memos.api.handlers.config_builders import build_project_db_config

    monkeypatch.setenv("PROJECT_DB_BACKEND", "postgres")
    monkeypatch.delenv("PROJECT_DB_HOST", raising=False)
    with pytest.raises(ValueError, match="PROJECT_DB_HOST is required"):
        build_project_db_config()


def test_decision_defaults_and_embedding_excluded():
    d = Decision(content="采用方案B", chat_time=NOW, user_ids=["user_a"], embedding=[0.1, 0.2])
    dumped = d.model_dump()
    assert dumped["entry_type"] == "decision" and dumped["status"] == EntryStatus.ACTIVE == 0
    assert dumped["history"] == [] and dumped["conflicts"] == []
    assert dumped["extra"] == {"citations": [], "sources": [], "user_labels": {}}
    assert "embedding" not in dumped
    card = DecisionCard(content="A", chat_time=NOW, user_ids=[], embedding=[0.1])
    assert "embedding" not in card.model_dump()


@pytest.mark.parametrize("model", [DecisionCard, ConflictCard])
def test_decision_child_subject_is_read_only(model):
    card = model(id="child", content="Delay", chat_time=NOW, user_ids=[], subject="Release")
    assert card.subject == "Release"
    assert "subject" not in card.model_dump()


def test_topic_assembles_entries():
    topic = Topic(
        id="topic_1",
        space_id="space_1",
        topic_name="存储选型",
        topic_summary="s",
        topic_description="d",
        decisions=[
            Decision(
                id="decision_1",
                content="采用方案B",
                chat_time=NOW,
                user_ids=["user_b"],
                history=[DecisionCard(content="采用方案A", chat_time=NOW, user_ids=["user_a"])],
            )
        ],
        first_chat_time=NOW,
        last_chat_time=NOW,
        create_time=NOW,
        update_time=NOW,
    )
    assert topic.decisions[0].history[0].content == "采用方案A"
    assert (topic.first_chat_time, topic.last_chat_time) == (NOW, NOW)


def test_change_set_parses_creates_updates_and_entry_union():
    change_set = TopicChangeSet.model_validate(
        {
            "space_id": "s",
            "accept_time": NOW,
            "creates": [
                {
                    "topic_name": "n",
                    "topic_summary": "s",
                    "topic_description": "d",
                    "first_chat_time": NOW,
                    "last_chat_time": NOW,
                    "entries": [
                        {
                            "entry_type": "timeline",
                            "content": "完成评审",
                            "chat_time": NOW,
                            "user_ids": [],
                        },
                        {
                            "entry_type": "experience",
                            "content": "先压测",
                            "chat_time": NOW,
                            "user_ids": [],
                            "extra": {"card": CARD},
                        },
                    ],
                }
            ],
            "updates": [{"topic_id": "t", "expected_version": 2, "topic_summary": "新摘要"}],
        }
    )
    assert [e.entry_type for e in change_set.creates[0].entries] == ["timeline", "experience"]
    update = change_set.updates[0]
    assert (update.topic_description, update.upsert_entries) == (None, [])
    assert update.last_chat_time is None


def test_topic_filter_groups():
    f = TopicFilter.model_validate({"create_time": {"gte": NOW}, "update_time": {"lt": NOW}})
    assert f.create_time.gte == NOW and f.update_time.lt == NOW
    assert TopicFilter().create_time is None
    assert TopicFilter.model_validate({"update_time": {"eq": NOW}}).update_time.eq == NOW


def test_base_is_abstract():
    with pytest.raises(TypeError):
        BaseProjectDB()


def test_build_project_db_config_from_env(monkeypatch):
    from memos.api.handlers.config_builders import build_project_db_config

    monkeypatch.setenv("PROJECT_DB_HOST", "pg")
    monkeypatch.setenv("PROJECT_DB_PORT", "5433")
    monkeypatch.setenv("EMBEDDING_DIMENSION", "768")
    config = build_project_db_config().config
    assert (config.host, config.port, config.embedding_dimension) == ("pg", 5433, 768)


def test_project_db_pool_defaults_to_twenty_connections(monkeypatch):
    """The Add queue's worker threads share the project_db pool with the API."""
    from memos.api.handlers.config_builders import build_project_db_config

    monkeypatch.setenv("PROJECT_DB_HOST", "pg")
    monkeypatch.delenv("PROJECT_DB_MAX_CONN", raising=False)
    assert build_project_db_config().config.maxconn == 20
    assert PostgresProjectDBConfig(host="h", user="u", password="p", db_name="d").maxconn == 20


def test_config_rejects_minconn_above_maxconn():
    with pytest.raises(ValidationError):
        PostgresProjectDBConfig(host="h", user="u", password="p", db_name="d", minconn=5, maxconn=2)


def test_entry_without_type_is_rejected():
    with pytest.raises(ValidationError):
        TopicUpdate.model_validate(
            {
                "topic_id": "t",
                "expected_version": 1,
                "upsert_entries": [{"content": "x", "chat_time": NOW, "user_ids": []}],
            }
        )


def test_topic_filter_rejects_unknown_keys():
    with pytest.raises(ValidationError):
        TopicFilter.model_validate({"user_ids": ["a"]})
    with pytest.raises(ValidationError):
        TopicFilter.model_validate({"update_time": {"after": NOW}})


@pytest.mark.parametrize("parser", ["zhparser", "simple"])
def test_rendered_ddl_keeps_text_search_config_executable(parser):
    from memos.project_dbs.postgres import PostgresProjectDB

    store = PostgresProjectDB.__new__(PostgresProjectDB)  # render only, no connection
    store.config = PostgresProjectDBConfig(
        host="h", user="u", password="p", db_name="d", text_search_parser=parser
    )
    ddl = store._render_ddl()
    assert "{" + "text_search_config}" not in ddl and "{" + "embedding_dimension}" not in ddl
    lines = [line for line in ddl.splitlines() if "TEXT SEARCH CONFIGURATION" in line]
    assert lines and not any(line.lstrip().startswith("--") for line in lines)
    assert ddl.index("CREATE SCHEMA") < ddl.index("TEXT SEARCH CONFIGURATION")
    assert ("PARSER = zhparser" in ddl) == (parser == "zhparser")


def test_build_project_db_config_normalizes_parser(monkeypatch):
    from memos.api.handlers.config_builders import build_project_db_config

    monkeypatch.setenv("PROJECT_DB_HOST", "pg")
    monkeypatch.setenv("PROJECT_DB_TEXT_SEARCH_PARSER", " Simple ")
    assert build_project_db_config().config.text_search_parser == "simple"
    monkeypatch.setenv("PROJECT_DB_TEXT_SEARCH_PARSER", "")
    assert build_project_db_config().config.text_search_parser == "zhparser"


def test_json_parts_keep_unknown_keys_and_strict_models_reject_them():
    extra = DecisionExtra.model_validate({"sources": [{"quote": "q", "pos": 3}], "x": 1})
    assert extra.model_dump()["x"] == 1 and extra.sources[0].model_dump()["pos"] == 3
    assert JsonPart.model_validate({"a": [1]}).model_dump() == {"a": [1]}
    with pytest.raises(ValidationError):
        TopicUpdate.model_validate({"topic_id": "t", "expected_version": 1, "typo": 1})
    with pytest.raises(ValidationError):
        TopicChangeSet.model_validate({"space_id": "s", "accepted_at": NOW})  # old name


def test_topic_create_requires_chat_times():
    base = {"topic_name": "n", "topic_summary": "s", "topic_description": "d"}
    with pytest.raises(ValidationError):
        TopicCreate(**base)
    with pytest.raises(ValidationError):  # modification times are written by storage
        TopicCreate(**base, create_time=NOW, update_time=NOW)
    create = TopicCreate(**base, first_chat_time=NOW, last_chat_time=NOW)
    assert (create.first_chat_time, create.last_chat_time) == (NOW, NOW)
    with pytest.raises(ValidationError):  # renamed to last_chat_time
        TopicUpdate(topic_id="t", expected_version=1, update_time=NOW)
    assert TopicUpdate(topic_id="t", expected_version=1, last_chat_time=NOW).last_chat_time == NOW


def test_experience_requires_a_card_and_bounds_confidence():
    with pytest.raises(ValidationError):
        Experience(content="x", chat_time=NOW, user_ids=[])
    exp = Experience(content="x", chat_time=NOW, user_ids=[], extra={"card": CARD})
    assert (exp.extra.exp_status, exp.extra.confidence) == ("candidate", 0.5)
    assert isinstance(exp.extra.card, ExperienceCard)
    for bad in (0.05, 0.99):
        with pytest.raises(ValidationError):
            ExperienceExtra(card=CARD, confidence=bad)
    with pytest.raises(ValidationError):
        ExperienceExtra(card=CARD, exp_status="retired")


def test_experience_card_normalizes_legacy_fields_without_changing_input():
    raw = {
        "task_intent": "export",
        "problem": "timeout",
        "principle": "paginate",
        "technical_context": "nightly",
        "failed_shape": "fullscan",
        "anchors": ["export.py"],
        "note": "retained",
    }
    card = ExperienceExtra.model_validate({"card": raw}).card
    assert card.model_dump(exclude_none=True) == {
        "task": "export",
        "problem": "timeout",
        "apply_steps": "paginate",
        "apply_conditions": "nightly",
        "failed_attempt": "fullscan",
        "anchors": ["export.py"],
        "note": "retained",
    }
    assert "task" not in raw and raw["task_intent"] == "export"


def test_experience_card_prefers_current_fields_and_drops_duplicate_aliases():
    current = {**CARD, "apply_conditions": "new", "failed_attempt": "new"}
    mixed = {
        **current,
        "task_intent": "old",
        "principle": "old",
        "technical_context": "old",
        "failed_shape": "old",
    }
    assert ExperienceCard.model_validate(mixed).model_dump(exclude_unset=True) == current
    partial = ExperienceCard.model_validate({**mixed, "apply_steps": None, "failed_attempt": None})
    assert partial.apply_steps == "old" and partial.failed_attempt is None
    with pytest.raises(ValidationError):
        ExperienceCard.model_validate({"task_intent": "export", "problem": "timeout"})


def test_source_and_space_shapes():
    assert Source().model_dump() == {"conversation_id": None, "user_ids": [], "agent_id": None}
    with pytest.raises(ValidationError):
        Source(user_ids="u1")
    space = Space(id="s", project_id="p", space_name="n", create_time=NOW, update_time=NOW)
    assert space.clear_time is None


def test_conflict_card_carries_id_and_source():
    card = ConflictCard(
        id="c1", content="C", chat_time=NOW, user_ids=["b"], sources=[EntrySource(message_id="m")]
    )
    # The list input is the compatibility form; the card stores the single source it maps to.
    assert card.model_dump()["source"]["message_id"] == "m"


def test_message_attachment_items():
    """messages.attachments: one item per image or file part, parsed in the background."""
    image = MessageAttachment(part_index=1, type="image", url="https://x/a.png")
    assert (image.status, image.attempt, image.text, image.locations) == ("pending", 0, None, [])
    done = MessageAttachment.model_validate(
        {"part_index": 0, "type": "file", "filename": "a.md", "inline_text": "# A",
         "status": "done", "text": "# A", "locations": [{"page": 1, "start": 0}],
         "update_time": NOW.isoformat()}
    )  # fmt: skip
    assert done.locations[0].model_dump() == {"page": 1, "start": 0}
    for bad in ({"type": "audio"}, {"status": "parsing"}):
        with pytest.raises(ValidationError):
            MessageAttachment.model_validate({"part_index": 0, "type": "image", **bad})
    message = SourceMessage(
        project_id="p", conversation_key="c", message_id="m", message_seq=1, role="user",
        content="", chat_time=NOW, accept_time=NOW, task_id="t",
        attachments=[image],
    )  # fmt: skip
    assert message.attachments == [image]
    assert (
        SourceMessage.model_validate({**message.model_dump(), "attachments": []}).attachments == []
    )


@pytest.mark.parametrize(
    ("minimum", "maximum", "expected"), [(None, 20, 4), (None, 2, 2), (1, 20, 1)]
)
def test_api_pool_prewarm_respects_explicit_configuration(monkeypatch, minimum, maximum, expected):
    from memos.api.config import APIConfig

    monkeypatch.setenv("PROJECT_DB_HOST", "pg")
    monkeypatch.setenv("PROJECT_DB_MAX_CONN", str(maximum))
    monkeypatch.delenv("PROJECT_DB_MIN_CONN", raising=False)
    if minimum is not None:
        monkeypatch.setenv("PROJECT_DB_MIN_CONN", str(minimum))
    assert APIConfig.get_project_postgres_config()["minconn"] == expected
