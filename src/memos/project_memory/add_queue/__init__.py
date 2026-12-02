"""Add queue: workers claim add_jobs stage by stage and run the steps.

- base_step  StepResult, BaseStep: what a stage implements
- worker     Worker: the thread pool of one stage
- queue      AddQueue: one worker per stage 1-4, start / stop
- settings   QueueSettings: PROJECT_MEMORY_ADD_* environment variables
- steps/     the four steps (S1-S4)
"""

from .base_step import BaseStep, StepResult
from .queue import AddQueue
from .settings import QueueSettings
from .worker import Worker


__all__ = ["AddQueue", "BaseStep", "QueueSettings", "StepResult", "Worker"]
