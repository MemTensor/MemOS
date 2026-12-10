"""抽取的兼容入口：实现已拆到 `extract/` 包。

摘要、decision、experience、timeline 各有自己的提示词文件，可以分别调优：
- `extract/summary.py`
- `extract/decision.py`
- `extract/experience.py`
- `extract/timeline.py`
共享的输入组装、窗口切分与核验在 `extract/common.py`，编排在 `extract/episode.py`。
"""

from .extract.common import (  # noqa: F401
    _EXPERIENCE_NOTE,
    AGENT_NOTE,
    DISABLED_NOTE,
    _shorten,
    experience_notes,
    jsonable,
)
from .extract.episode import extract_episode, extraction_prompt  # noqa: F401


_EXTRACT = extraction_prompt(("decision", "experience", "timeline"))
