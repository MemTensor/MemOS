"""Evaluation polling reads project jobs without running Add or fetching task metrics."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from memos.project_dbs.item import AddStage
from memos.project_memory.routes import create_router
from memos.project_memory.service import ProjectMemoryService


PATH = "/product/scheduler/eval_status"


def client_for(db):
    app = FastAPI()
    plugin = SimpleNamespace(service=ProjectMemoryService(Mock(), db))
    app.include_router(create_router(plugin))
    return TestClient(app)


def test_eval_status_requires_its_own_switch(monkeypatch):
    monkeypatch.delenv("PROJECT_MEMORY_ENABLE_EVAL_STATUS", raising=False)
    monkeypatch.setenv("PROJECT_MEMORY_ENABLE_FLUSH", "true")
    db = Mock()
    client = client_for(db)
    assert PATH not in client.app.openapi()["paths"]
    assert client.get(PATH, params={"task_id": "t"}).status_code == 404
    db.get_task_jobs.assert_not_called()


@pytest.fixture
def evaluation(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_ENABLE_EVAL_STATUS", "true")
    monkeypatch.delenv("PROJECT_MEMORY_ENABLE_FLUSH", raising=False)
    db = Mock()
    return client_for(db), db


@pytest.mark.parametrize(
    ("stages", "expected"),
    [
        ([0], "episode_open"),
        ([1], "running"),
        ([2], "running"),
        ([3], "running"),
        ([4], "running"),
        ([5], "completed"),
        ([6], "failed"),
        ([5, 0], "episode_open"),
        ([5, 5], "completed"),
        ([6, 5], "failed"),
        ([6, 0], "episode_open"),
        ([6, 0, 2], "running"),
    ],
)
def test_eval_status_reports_every_episode(evaluation, stages, expected):
    client, db = evaluation
    db.get_task_jobs.return_value = [
        SimpleNamespace(episode_id=f"ep{i}", stage=AddStage(stage), drafts=["private"])
        for i, stage in enumerate(stages)
    ]
    response = client.get(PATH, params={"task_id": "t"})
    assert response.status_code == 200, response.text
    db.get_task_jobs.assert_called_once_with("t")
    (task,) = response.json()["data"]
    assert task == {
        "task_id": "t",
        "status": expected,
        "episodes": [
            {"episode_id": f"ep{i}", "stage": stage, "stage_name": AddStage(stage).name}
            for i, stage in enumerate(stages)
        ],
    }


def test_eval_status_rejects_missing_or_unknown_task(evaluation):
    client, db = evaluation
    for params in ({}, {"task_id": ""}, {"task_id": "  "}):
        assert client.get(PATH, params=params).status_code == 422
    db.get_task_jobs.assert_not_called()
    db.get_task_jobs.return_value = []
    assert client.get(PATH, params={"task_id": "unknown"}).status_code == 404
    db.get_task_jobs.assert_called_once_with("unknown")
