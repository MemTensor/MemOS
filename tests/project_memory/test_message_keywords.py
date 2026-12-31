"""Bound the message lexical query without trimming the user's semantic query."""

from unittest.mock import Mock

import pytest

from memos.project_memory import message_keywords


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("   ", ""),
        ("  cache server  ", "server cache"),
        ("cache db log", "cache log db"),
        ("cache servers", "servers cache"),
        ("one two three four five six seven eight", "three seven eight four five one two six"),
        (
            "one two three four five six seven eight nine",
            "three seven eight four five nine one two six",
        ),
        ("client's retry policy", "client policy retry"),
        ("the and", "the and"),
    ],
)
def test_message_keyword_budget_and_weighting(query, expected):
    assert message_keywords.message_fulltext_query(query) == expected


@pytest.mark.parametrize(
    ("size", "limit"),
    [
        (1, 1),
        (8, 8),
        (16, 16),
        (17, 17),
        (20, 17),
        (21, 18),
        (24, 18),
        (32, 20),
        (44, 23),
        (45, 24),
        (48, 24),
        (500, 24),
    ],
)
def test_dynamic_budget_counts_unique_terms_after_stopwords(monkeypatch, size, limit):
    tags = [f"term{i:03}" for i in range(size)]
    query = " ".join(["the", *tags, "TERM000", "and"])
    assert message_keywords.message_fulltext_query(query).split() == tags[:limit]
    extract = Mock(return_value=["内容", *tags, "TERM000"])
    monkeypatch.setattr(message_keywords, "chinese_extractor", lambda: extract)
    assert message_keywords.message_fulltext_query("查询项目配置").split() == tags[:limit]


def test_chinese_budget_includes_identifiers_only_once(monkeypatch):
    tags = ["HTTP_409", *[f"tag{i}" for i in range(20)]]
    monkeypatch.setattr(message_keywords, "chinese_extractor", lambda: Mock(return_value=tags))
    terms = message_keywords.message_fulltext_query("处理 HTTP_409 超时并解决连接失败").split()
    assert len(terms) == 18
    assert terms.count("http_409") == 1


def test_fallback_does_not_expand_long_or_query(monkeypatch):
    monkeypatch.setattr(message_keywords, "chinese_extractor", lambda: None)
    query = " ".join(f"检索词{i}" for i in range(80))
    assert len(message_keywords.message_fulltext_query(query).split()) <= 24


@pytest.mark.parametrize("extractor", [None, Mock(return_value=[]), Mock(side_effect=ValueError)])
def test_chinese_keywords_keep_plain_text_when_extraction_is_unavailable(monkeypatch, extractor):
    query = "如何调整缓存配置"
    monkeypatch.setattr(message_keywords, "chinese_extractor", lambda: extractor)
    assert message_keywords.message_fulltext_query(query) == query


def test_chinese_keywords_remove_stopwords_and_case_duplicates(monkeypatch):
    tags = ["内容", "Redis", "REDIS", "缓存", "队列"]
    extract = Mock(side_effect=lambda text, **kwargs: tags[: kwargs["topK"]])
    monkeypatch.setattr(message_keywords, "chinese_extractor", lambda: extract)
    assert message_keywords.message_fulltext_query("缓存查询") == "redis 缓存 队列"


def test_mixed_query_with_installed_chinese_tokenizer():
    pytest.importorskip("jieba.analyse")
    keywords = message_keywords.message_fulltext_query("如何升级 PostgreSQL 实例并配置自动备份？")
    assert set(keywords.split()) == {"postgresql", "备份", "实例", "升级", "自动", "配置"}
    assert set(message_keywords.message_fulltext_query("连接池超时").split()) == {"连接池", "超时"}


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("Please check HTTP_409 retry retry", {"http_409", "retry", "check"}),
        ("Inspect load_config startup failure", {"load_config", "inspect", "startup", "failure"}),
        ("HTTP503 gateway failure", {"http503", "gateway", "failure"}),
        ("Redis refresh policy Refresh cache", {"redis", "refresh", "cache", "policy"}),
        ("Redis connection timeout", {"redis", "connection", "timeout"}),
        ("Redis or PostgreSQL migration", {"redis", "postgresql", "migration"}),
    ],
)
def test_identifiers_and_products_are_plain_deduplicated_terms(query, words):
    terms = message_keywords.message_fulltext_query(query).split()
    assert len(terms) == len(words)
    assert set(terms) == words


def test_repeated_chinese_action_keeps_or(monkeypatch):
    extract = Mock(return_value=["关联", "Atlas", "CLI", "workspace", "文件夹"])
    monkeypatch.setattr(message_keywords, "chinese_extractor", lambda: extract)
    terms = message_keywords.message_fulltext_query(
        "Atlas CLI 如何关联文件夹？能否自动关联 workspace？"
    )
    assert terms == "关联 atlas cli workspace 文件夹"


def test_known_product_keeps_or_with_repeated_chinese_action(monkeypatch):
    extract = Mock(return_value=["刷新", "Redis", "缓存", "队列"])
    monkeypatch.setattr(message_keywords, "chinese_extractor", lambda: extract)
    terms = message_keywords.message_fulltext_query("Redis 如何刷新缓存？能否自动刷新队列？")
    assert terms == "刷新 redis 缓存 队列"


def test_chinese_query_preserves_a_compound_identifier():
    pytest.importorskip("jieba.analyse")
    words = message_keywords.message_fulltext_query("修复 get_report 函数引发的内存溢出").split()
    assert "get_report" in words
    assert not ({"get", "report"} & set(words))
