from unittest.mock import Mock

from memos.mem_scheduler.schemas.task_schemas import PROJECT_ADD_TASK_LABELS
from memos.mem_scheduler.task_schedule_modules.registry import SchedulerHandlerRegistry
from memos.plugins.hook_defs import H


def test_project_add_runs_on_its_own_queue_not_the_scheduler():
    """Project Add stages are claimed from add_jobs by the plugin's queue; the scheduler
    registers no handler or stage hook for them."""
    dispatch = SchedulerHandlerRegistry(Mock()).build_dispatch_map()
    assert not PROJECT_ADD_TASK_LABELS & set(dispatch)
    for name in ("PROCESS", "SPACE", "MERGE", "MERGE_RESULT"):
        assert not hasattr(H, f"PROJECT_MEMORY_{name}")
