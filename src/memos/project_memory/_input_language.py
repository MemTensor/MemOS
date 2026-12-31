"""Multilingual input vocabulary and legacy storage tokens for project memory Add.

Keep source-language matches independent of the language used for prompts and diagnostics.
The bundled patterns are trusted, fixed expressions. Callers supply their own regex flags.
"""

from importlib.resources import files
from typing import Any

import yaml


_data = yaml.safe_load(
    files(__package__).joinpath("input_language.yaml").read_text(encoding="utf-8")
)
INPUT_PATTERNS: dict[str, str] = _data["patterns"]
INPUT_TERMS: dict[str, Any] = _data["terms"]
