"""Compatibility entry point for the extract package.

Tune the summary and each entry type independently in the following modules.
- `extract/summary.py`
- `extract/decision.py`
- `extract/experience.py`
- `extract/timeline.py`
common.py handles input assembly, windowing and validation. episode.py orchestrates calls.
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
