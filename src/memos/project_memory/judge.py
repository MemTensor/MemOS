"""判定与生成的统一接口：`judge()` / `write()`，后端可换。

口径（T1 §2.2）：业务代码只调这两个函数——
- `judge(scope, state, questions)`：答一批是非题（noul）或选择题（choice）；是非题统一换成三档「是 / 拿不准 / 否」；
- `write(scope, prompt, inputs)`：按提示词生成一个 JSON。

一个部署只有两个模型，全程不变：
- 大模型：`PROJECT_MEMORY_LLM_*`，负责全部生成，以及 Jev 做不好的判定；
- Jev：`PROJECT_MEMORY_JEV_URL` 等，只答判定题。

每道判定题在注册时用 `route` 标明由谁答（见 `route_of`）：
- `jev`：状态短、判据明确的是非题，Jev 能稳定答好；
- `llm`（默认）：Jev 做不了，或勉强能做但效果没把握的题。读长消息、要综合多段证据的判定
  一律用大模型，不为了省开销先试 Jev。

降级链：`jev` 题先走 Jev；Jev 没配或调用失败，退到大模型按 `pm-judge-llm-v0.1` 协议答。
`write()` 只做生成，固定走大模型。
"""

from __future__ import annotations

import json
import logging
import os
import re

from dataclasses import dataclass
from typing import Any, Protocol

import requests

from memos.llms.usage import CHAT, expect_usage

from .config import jev_config
from .prompts import JUDGE_LLM


logger = logging.getLogger(__name__)

YES, UNSURE, NO = "yes", "unsure", "no"
ROUTE_JEV, ROUTE_LLM = "jev", "llm"
# Settings this module replaces; a deployment still carrying them is told once at startup.
LEGACY_ENV = ("MEMOS_PROJECT_MEMORY_JUDGE_BACKEND",)


@dataclass
class Answer:
    question: str
    value: str  # noul: yes|no|unsure；choice: 选项 id
    reason: str = ""

    @property
    def is_yes(self) -> bool:
        return self.value == YES


class ModelError(RuntimeError):
    """模型调用失败或输出解析不了。调度层据此把任务记为失败、可重试。"""


class Backend(Protocol):
    def answer(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]: ...

    def generate(
        self, scope: str, prompt: str, inputs: Any, placeholders: dict[str, str] | None = None
    ) -> dict[str, Any]: ...


# ── 解析 ───────────────────────────────────────────────────────────────────


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def parse_json(text: str) -> dict[str, Any]:
    """从模型输出里取出第一个 JSON 对象。容忍代码围栏与前后多余文字。"""
    if not text:
        raise ModelError("模型输出为空")
    body = _FENCE.sub("", text.strip())
    try:
        out = json.loads(body)
        if isinstance(out, dict):
            return out
    except json.JSONDecodeError:
        pass
    start = body.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(body)):
            if body[i] == "{":
                depth += 1
            elif body[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        out = json.loads(body[start : i + 1])
                        if isinstance(out, dict):
                            return out
                    except json.JSONDecodeError:
                        break
        start = body.find("{", start + 1)
    raise ModelError(f"模型输出不是 JSON：{text[:200]}")


def split_prompt(prompt: str) -> tuple[str, str]:
    """「[系统] … [用户] …」两段式提示词拆成 system / user 两条消息；没有标记就整段作 user。"""
    if "[用户]" in prompt:
        sys_part, user_part = prompt.split("[用户]", 1)
        return sys_part.replace("[系统]", "", 1).strip(), user_part.strip()
    return "", prompt.strip()


def fill(prompt: str, placeholders: dict[str, str]) -> str:
    """只做字面替换（提示词里有 JSON 样例，不能用 str.format）。"""
    out = prompt
    for k, v in placeholders.items():
        out = out.replace(k, v)
    return out


def to_json_text(obj: Any) -> str:
    return obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1)


def normalize_noul(v: Any) -> str:
    if isinstance(v, dict):
        v = v.get("noul", v.get("value"))
    if isinstance(v, int | float) and not isinstance(v, bool):
        return (
            YES if v >= 0.7 else NO if v <= 0.3 else UNSURE
        )  # Jev 类后端给概率时的初值（T1 附录 B.5）
    s = str(v or "").strip().lower()
    if s in ("yes", "是", "true"):
        return YES
    if s in ("no", "否", "false"):
        return NO
    return UNSURE


# ── 后端 ───────────────────────────────────────────────────────────────────


class LLMBackend:
    """用 MemOS 已配置的大模型答判别题、做生成。"""

    def __init__(self, llm: Any, retries: int = 1):
        self.llm = llm
        self.retries = retries

    def _call(self, scope: str, system: str, user: str) -> dict[str, Any]:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})
        last: Exception | None = None
        model = getattr(getattr(self.llm, "config", None), "model_name_or_path", None)
        for _ in range(self.retries + 1):
            try:
                # Backends that do not meter provider usage still count as a usage-less call.
                with expect_usage(CHAT, model if isinstance(model, str) else None):
                    raw = self.llm.generate(messages)
                return parse_json(raw)
            except Exception as e:
                last = e
                logger.warning("[ProjectMemory] %s 调用失败，重试：%s", scope, e)
        raise ModelError(f"{scope}: {last}")

    def answer(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]:
        system, user = split_prompt(
            fill(
                JUDGE_LLM, {"{state}": to_json_text(state), "{questions}": to_json_text(questions)}
            )
        )
        return to_answers(self._call(scope, system, user), questions)

    def generate(
        self, scope: str, prompt: str, inputs: Any, placeholders: dict[str, str] | None = None
    ) -> dict[str, Any]:
        ph = dict(placeholders or {})
        if inputs is not None:
            ph.setdefault("{inputs}", to_json_text(inputs))
        system, user = split_prompt(fill(prompt, ph))
        return self._call(scope, system, user)


class JevBackend:
    """Jev 判定服务：`judge(scope, state, questions)` 的一次 HTTP 往返。

    请求 `POST {url}`：`{"model", "scope", "state", "questions"}`，`questions` 与
    `ModelHub.judge` 的入参一致。响应 `{"answers": {q: {"noul": 0..1} 或 {"choice": id}}}`，
    也接受 `{q: 概率}` 的扁平写法。是非题的概率按 `normalize_noul` 换成三档。

    Jev 只答判定题；生成固定走大模型，所以 `generate` 一律报错。
    """

    def __init__(
        self,
        url: str,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float = 30.0,
    ):
        self.url = url
        self.api_key = api_key
        self.model = model or ""
        self.timeout = float(timeout)

    def answer(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body: dict[str, Any] = {"scope": scope, "state": state, "questions": questions}
        if self.model:
            body["model"] = self.model
        try:
            response = requests.post(self.url, json=body, headers=headers, timeout=self.timeout)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # network, status, non-JSON body
            raise ModelError(f"Jev 判定失败（{scope}）：{exc}") from exc
        if not isinstance(payload, dict):
            raise ModelError(f"Jev 判定失败（{scope}）：响应不是对象")
        return to_answers(payload, questions)

    def generate(self, scope, prompt, inputs, placeholders=None):
        raise ModelError("Jev 不做生成；生成固定走大模型")


def to_answers(payload: dict[str, Any], questions: dict[str, Any]) -> dict[str, Answer]:
    """The backend's `{"answers": {...}}` (or a bare answer map) as `Answer`s."""
    answers = payload.get("answers") if isinstance(payload.get("answers"), dict) else payload
    result: dict[str, Answer] = {}
    for q, spec in questions.items():
        got = answers.get(q)
        if spec.get("type") == "choice":
            val = got.get("choice") if isinstance(got, dict) else got
            if val not in (spec.get("criteria") or {}):
                val = ""
            result[q] = Answer(q, str(val or ""))
        else:
            reason = got.get("reason") if isinstance(got, dict) else ""
            result[q] = Answer(q, normalize_noul(got), str(reason or ""))
    return result


def route_of(spec: dict[str, Any]) -> str:
    """Who answers one question: `route` if given, the LLM otherwise.

    The default stays the LLM on purpose: a new question never silently starts using Jev
    before someone has checked that Jev answers it well.
    """
    return ROUTE_JEV if spec.get("route") == ROUTE_JEV else ROUTE_LLM


def _warn_legacy(*prefixes: str) -> None:
    for prefix in prefixes:
        if any(key.startswith(prefix) for key in os.environ):
            logger.warning(
                "[ProjectMemory] %s 已不再使用：判定只走 PROJECT_MEMORY_JEV_*，"
                "生成和 Jev 降级都用 PROJECT_MEMORY_LLM_*",
                prefix,
            )


class ModelHub:
    """模型的唯一入口：生成走大模型，判定按每道题的 `route` 分给 Jev 或大模型。

    - `llm`：大模型（`BaseLLM.generate(messages)`）；
    - `jev`：Jev 后端；不传时按 `PROJECT_MEMORY_JEV_URL` 构建，没配就只有大模型。
    """

    def __init__(self, llm: Any | None = None, jev: Any | None = None):
        self.llm_backend = LLMBackend(llm) if llm is not None else None
        if jev is None:
            config = jev_config()
            jev = JevBackend(**config) if config else None
        self.jev_backend = jev
        _warn_legacy(*LEGACY_ENV, "PROJECT_MEMORY_JUDGE_LLM_")

    def _require(self, b: Any) -> Any:
        if b is None:
            raise ModelError("项目记忆没有可用的大模型：插件上下文里没有 llm")
        return b

    def judge(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]:
        """Answer every question; a Jev failure falls back to the LLM's judge protocol."""
        # The routing hint is ours, not the backend's.
        asked = {
            q: {key: value for key, value in spec.items() if key != "route"}
            for q, spec in questions.items()
        }
        to_jev = {q: spec for q, spec in asked.items() if route_of(questions[q]) == ROUTE_JEV}
        to_llm = {q: spec for q, spec in asked.items() if q not in to_jev}
        answers: dict[str, Answer] = {}
        if to_jev:
            if self.jev_backend is None:
                to_llm.update(to_jev)
            else:
                try:
                    answers.update(self.jev_backend.answer(scope, state, to_jev))
                except ModelError as exc:
                    logger.warning("[ProjectMemory] %s 的 Jev 判定失败，改用大模型：%s", scope, exc)
                    to_llm.update(to_jev)
        if to_llm:
            answers.update(self._require(self.llm_backend).answer(scope, state, to_llm))
        return answers

    def write(
        self,
        scope: str,
        prompt: str,
        inputs: Any | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return self._require(self.llm_backend).generate(scope, prompt, inputs, placeholders)


def one(answers: dict[str, Answer], q: str) -> Answer:
    return answers.get(q) or Answer(q, UNSURE)
