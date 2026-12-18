"""判定与生成的统一接口：`judge()` / `write()`，后端可换。

口径（T1 §2.2）：业务代码只调这两个函数——
- `judge(scope, state, questions)`：答一批是非题（noul）或选择题（choice）；是非题统一换成三档「是 / 拿不准 / 否」；
- `write(scope, prompt, inputs)`：按提示词生成一个 JSON。

一个部署有一个大模型与一到多个 Jev：
- 大模型：`PROJECT_MEMORY_LLM_*`，负责全部生成，以及没有 Jev 分组或 Jev 故障时的判定回退；
- Jev：按用途分组（`PROJECT_MEMORY_JEV_<GROUP>_*`，缺项逐项回退 `PROJECT_MEMORY_JEV_*`），只答判定题。

判定归属由 `SCOPE_GROUP` 决定：scope 在表里就用对应的 Jev 分组，不在表里就走大模型并告警一次，
所以新判定题不会悄悄开始用 Jev。分组可以声明 `unsure` 回退（`GROUP_FALLBACK`）：这类题只为省
调用，Jev 不可用时不再花一次大模型。Topic 归属只在没有配置 Jev 时调用大模型，
已配置的 Jev 失败后由任务重试。`write()` 只做生成，固定走大模型。
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import time

from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass
from threading import Lock
from typing import Any, Protocol

import requests

from memos.context.context import model_log_context
from memos.llms.usage import CHAT, expect_usage

from .config import all_decisions, decision_partial_enabled, decision_selection_enabled, jev_configs
from .decision_prompts import CHECK, CHECK_SCOPES
from .entry_budget import remaining
from .prompts import JUDGE_LLM


logger = logging.getLogger(__name__)

YES, UNSURE, NO = "yes", "unsure", "no"
ROUTE_JEV, ROUTE_LLM = "jev", "llm"
# Settings this module replaces; a deployment still carrying them is told once at startup.
LEGACY_ENV = ("MEMOS_PROJECT_MEMORY_JUDGE_BACKEND",)

# Which Jev group answers a scope. A scope absent here is answered by the LLM on purpose: a new
# question starts using Jev only when it is added to this table.
SCOPE_GROUP: dict[str, str] = {
    "episode.switch": "segment",
    "episode.boundary": "segment",
    "episode.quote.semantic.timeline": "segment",
    "episode.content.witnessed.timeline": "segment",
    "episode.chatter": "chatter",
    "episode.gate.decision": "gate.decision",
    "episode.gate.timeline": "gate.decision",
    "episode.quote.semantic.decision": "gate.decision",
    "episode.content.witnessed.decision": "gate.decision",
    "episode.gate.experience": "gate.experience",
    "episode.quote.semantic.experience": "gate.experience",
    "episode.content.witnessed.experience": "gate.experience",
    "episode.experience.validation": "gate.experience",
    "episode.assign": "topic",
    "dec.select": "merge.decision",
    "dec.retained": "merge.decision",
    "dec.explicit_change": "merge.decision",
    "dec.same_object": "merge.decision",
    "dec.relevant": "merge.decision",
    "dec.gate": "merge.decision",
    "exp.relevant": "merge.experience",
    "exp.gate": "merge.experience",
}
# A group whose only purpose is saving calls must not spend one when Jev cannot answer.
GROUP_FALLBACK = {"chatter": "unsure"}
# Consecutive Jev failures that open a group, and how long it stays open.
JEV_FAILURES_BEFORE_OPEN = 3
JEV_COOLDOWN_SECONDS = 60.0

_UNMAPPED_WARNED: set[str] = set()
_UNMAPPED_WARNED_LOCK = Lock()


@dataclass
class Answer:
    question: str
    value: str  # noul: yes|no|unsure；choice: 选项 id
    reason: str = ""
    # A choice backend may report how sure it is; absent means "confident enough to use".
    confidence: float | None = None

    @property
    def is_yes(self) -> bool:
        return self.value == YES


def noul(question: str) -> dict[str, str]:
    """Build a yes/no/unsure question for the configured judge."""
    return {"type": "noul", "question": question}


def answered_yes(answers: Mapping[str, Answer], key: str, *, default: bool) -> bool:
    """Use the caller's fallback only for missing or uncertain answers."""
    answer = answers.get(key)
    return default if answer is None or answer.value == UNSURE else answer.is_yes


class ModelError(RuntimeError):
    """模型调用失败或输出解析不了。调度层据此把任务记为失败、可重试。"""


class JevCircuitOpenError(ModelError):
    """A configured Topic judge is cooling down. Requeue without spending an attempt."""


class Backend(Protocol):
    def answer(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]: ...

    def generate(
        self, scope: str, prompt: str, inputs: Any, placeholders: dict[str, str] | None = None
    ) -> dict[str, Any] | list[dict[str, Any]]: ...


# ── 解析 ───────────────────────────────────────────────────────────────────


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ModelError("Duplicate Decision JSON field")
    return fields


def _invalid_number(value: str) -> None:
    raise ModelError("Non-finite Decision JSON number")


def _decision_json(text: str) -> dict[str, Any]:
    """Never rescue a nested answer from a truncated or ambiguous write plan."""
    body = text.strip()
    if fenced := re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, re.DOTALL):
        body = fenced.group(1)
    result = json.loads(body, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
    if not isinstance(result, dict):
        raise ModelError("Expected one complete Decision JSON object")
    return result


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
    """Split [system]/[user] or [系统]/[用户] templates. Unmarked text is a user message."""
    if prompt.startswith("[system]\n") and "\n[user]\n" in prompt:
        system, user = prompt.removeprefix("[system]\n").split("\n[user]\n", 1)
        return system.strip(), user.strip()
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


def _generate(llm: Any, messages: list, seconds: float | None) -> str:
    if seconds is None:
        return llm.generate(messages)
    # MemOS OpenAI adapters build a fixed request body. Scope SDK options to
    # a private wrapper so concurrent non-entry calls keep their own policy.
    if type(llm).__module__ in {"memos.llms.openai", "memos.llms.openai_new"}:
        llm = copy(llm)
        for name in ("client", "backup_client"):
            client = getattr(llm, name, None)
            if client is not None and hasattr(client, "with_options"):
                timeout = getattr(client, "timeout", None)
                read = getattr(timeout, "read", timeout)
                limit = (
                    min(seconds, read) if isinstance(read, float | int) and read > 0 else seconds
                )
                setattr(llm, name, client.with_options(timeout=limit, max_retries=0))
        return llm.generate(messages)
    try:
        inspect.signature(llm.generate).bind(messages, timeout=seconds)
    except (TypeError, ValueError):
        # The outer watchdog still fences a synchronous adapter with no timeout argument.
        return llm.generate(messages)
    return llm.generate(messages, timeout=seconds)


class LLMBackend:
    """用 MemOS 已配置的大模型答判别题、做生成。"""

    def __init__(self, llm: Any, retries: int = 1):
        self.llm = llm
        self.retries = retries

    def _call(self, scope: str, system: str, user: str) -> dict[str, Any] | list[dict[str, Any]]:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})
        last: Exception | None = None
        model = getattr(getattr(self.llm, "config", None), "model_name_or_path", None)
        strict = scope == "dec.select" or (
            scope == "dec.status" and (decision_selection_enabled() or decision_partial_enabled())
        )
        # dec.select handles its own retry. Topic retries belong to the job or background scan.
        attempts = (
            1
            if scope in {"dec.select", "episode.assign", "episode.formation"}
            else self.retries + 1
        )
        bounded = remaining() is not None
        if bounded:
            strict = strict or scope in {"dec.status", "dec.update", "episode.metadata"}
            attempts = 1
        for _ in range(attempts):
            remaining()
            try:
                # Backends that do not meter provider usage still count as a usage-less call.
                with (
                    model_log_context(scope=scope),
                    expect_usage(CHAT, model if isinstance(model, str) else None),
                ):
                    raw = _generate(self.llm, messages, remaining())
                if strict:
                    return _decision_json(raw)
                if scope == "exp.merge":
                    result = json.loads(
                        _FENCE.sub("", raw.strip()),
                        object_pairs_hook=_unique_fields,
                        parse_constant=_invalid_number,
                    )
                    if not isinstance(result, list) or not result:
                        raise ModelError("exp.merge requires a non-empty array")
                    return result
                return parse_json(raw)
            except Exception as e:
                last = e
                logger.warning(
                    "[ProjectMemory] %s 调用失败：%s", scope, type(e).__name__ if bounded else e
                )
        raise ModelError(f"{scope}: {last}")

    def answer(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]:
        if scope == "dec.select":
            from .decision_select import expand_selection, selection_prompt

            system, user = selection_prompt(state)
            return to_answers(
                expand_selection(self._call(scope, system, user), questions), questions
            )
        if scope in CHECK_SCOPES and all_decisions():
            system = CHECK
            user = to_json_text({"evidence": state, "questions": questions})
        else:
            system, user = split_prompt(
                fill(
                    JUDGE_LLM,
                    {"{state}": to_json_text(state), "{questions}": to_json_text(questions)},
                )
            )
        return to_answers(self._call(scope, system, user), questions)

    def generate(
        self, scope: str, prompt: str, inputs: Any, placeholders: dict[str, str] | None = None
    ) -> dict[str, Any] | list[dict[str, Any]]:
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
            response = requests.post(
                self.url,
                json=body,
                headers=headers,
                timeout=min(self.timeout, remaining() or self.timeout),
            )
            response.raise_for_status()
            if scope in {"dec.select", "episode.assign"}:
                payload = response.json(
                    object_pairs_hook=_unique_fields, parse_constant=_invalid_number
                )
            else:
                payload = response.json()
        except Exception as exc:  # network, status, non-JSON body
            raise ModelError(f"Jev 判定失败（{scope}）：{exc}") from exc
        if not isinstance(payload, dict):
            raise ModelError(f"Jev 判定失败（{scope}）：响应不是对象")
        if scope in {"dec.select", "episode.assign"}:
            answers = payload.get("answers", payload)
            if not isinstance(answers, dict):
                raise ModelError(f"{scope} expects an answer map")
            if scope == "episode.assign" and answers.keys() != questions.keys():
                raise ModelError("episode.assign requires exactly the requested Topics")
            for key in questions:
                answer = answers.get(key)
                choice = answer.get("choice") if isinstance(answer, dict) else answer
                if choice is not None and not isinstance(choice, str):
                    raise ModelError(f"{scope} expects a string choice")
                if (
                    scope == "episode.assign"
                    and isinstance(answer, dict)
                    and "confidence" in answer
                    and _confidence(answer["confidence"]) is None
                ):
                    raise ModelError("episode.assign invalid confidence")
        return to_answers(payload, questions)

    def generate(self, scope, prompt, inputs, placeholders=None):
        raise ModelError("Jev 不做生成；生成固定走大模型")


def _confidence(value: Any) -> float | None:
    """A backend's optional choice confidence, when it is a number in 0..1."""
    if isinstance(value, int | float) and not isinstance(value, bool) and 0.0 <= value <= 1.0:
        return float(value)
    return None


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
            confidence = _confidence(got.get("confidence")) if isinstance(got, dict) else None
            result[q] = Answer(q, str(val or ""), "", confidence)
        else:
            reason = got.get("reason") if isinstance(got, dict) else ""
            result[q] = Answer(q, normalize_noul(got), str(reason or ""))
    return result


class _Breakers:
    """Per-group consecutive-failure gate for Jev.

    A failed Jev call costs the request timeout before the fallback runs; three failures in a
    row open the group for a minute so the rest of an Add does not pay that timeout again."""

    def __init__(
        self,
        failures: int = JEV_FAILURES_BEFORE_OPEN,
        cooldown: float = JEV_COOLDOWN_SECONDS,
    ):
        self.failures = failures
        self.cooldown = cooldown
        # group -> [consecutive failures, monotonic time the group opens until]
        self._state: dict[str, list[float]] = {}
        self._lock = Lock()

    def open(self, group: str | None) -> bool:
        if group is None:
            return False
        with self._lock:
            _failures, until = self._state.get(group, [0.0, 0.0])
            if not until:
                return False
            if time.monotonic() < until:
                return True
            self._state.pop(group, None)
            return False

    def record(self, group: str | None, ok: bool) -> None:
        if group is None:
            return
        until = 0.0
        failures = 0
        with self._lock:
            if ok:
                self._state.pop(group, None)
                return
            failures = int(self._state.get(group, [0, 0.0])[0]) + 1
            until = time.monotonic() + self.cooldown if failures >= self.failures else 0.0
            self._state[group] = [failures, until]
        if until:
            logger.warning(
                "[ProjectMemory] Jev 分组 %s 连续失败 %d 次，%d 秒内改走降级",
                group,
                failures,
                int(self.cooldown),
            )


def _warn_unmapped(scope: str) -> None:
    with _UNMAPPED_WARNED_LOCK:
        if scope in _UNMAPPED_WARNED:
            return
        _UNMAPPED_WARNED.add(scope)
    logger.warning("[ProjectMemory] %s 没有 Jev 分组，判定走大模型", scope)


def _fallback_name(group: str | None) -> str:
    return GROUP_FALLBACK.get(group or "", "llm")


def _warn_legacy(*prefixes: str) -> None:
    for prefix in prefixes:
        if any(key.startswith(prefix) for key in os.environ):
            logger.warning(
                "[ProjectMemory] %s 已不再使用：判定只走 PROJECT_MEMORY_JEV_*，"
                "生成和 Jev 降级都用 PROJECT_MEMORY_LLM_*",
                prefix,
            )


class ModelHub:
    """模型的唯一入口：生成走大模型，判定按 scope 的 Jev 分组分给 Jev 或大模型。

    - `llm`：大模型（`BaseLLM.generate(messages)`）；
    - `jev`：一个后端（所有分组共用），或 `{group: backend}`；不传时按 `jev_configs()` 构建，
      一个分组都没有就只有大模型。
    """

    def __init__(self, llm: Any | None = None, jev: Any | None = None):
        self.llm_backend = LLMBackend(llm) if llm is not None else None
        self._single_jev: Any | None = None
        self.jev_backends: dict[str, Any] = {}
        if isinstance(jev, Mapping):
            self.jev_backends = dict(jev)
        elif jev is not None:
            self._single_jev = jev
        else:
            # One service and model can answer several groups: build it once and share it.
            built: dict[tuple, JevBackend] = {}
            for group, config in jev_configs().items():
                key = (
                    config["url"],
                    config.get("api_key"),
                    config.get("model"),
                    config.get("timeout"),
                )
                if key not in built:
                    built[key] = JevBackend(**config)
                self.jev_backends[group] = built[key]
        # Whether Jev exists at all, for callers and logs that only need that.
        self.jev_backend = self._single_jev or next(iter(self.jev_backends.values()), None)
        self._breakers = _Breakers()
        if self.jev_backends:
            logger.info(
                "[ProjectMemory] PROJECT_MEMORY_JEV 分组 = %s",
                ", ".join(
                    f"{group}:{getattr(backend, 'model', '') or 'default'}"
                    for group, backend in sorted(self.jev_backends.items())
                ),
            )
        _warn_legacy(*LEGACY_ENV, "PROJECT_MEMORY_JUDGE_LLM_")

    def _require(self, b: Any) -> Any:
        if b is None:
            raise ModelError("项目记忆没有可用的大模型：插件上下文里没有 llm")
        return b

    def _backend_for(self, group: str | None) -> Any:
        if self._single_jev is not None:
            return self._single_jev
        return self.jev_backends.get(group) if group else None

    @property
    def has_topic_jev(self) -> bool:
        return self._backend_for("topic") is not None

    def _fallback(
        self, group: str | None, scope: str, state: dict[str, Any], asked: dict[str, Any]
    ) -> dict[str, Answer]:
        """What answers a Jev question Jev cannot: the LLM, or a fixed conservative answer."""
        if _fallback_name(group) == "unsure":
            return {
                q: Answer(q, "") if spec.get("type") == "choice" else Answer(q, UNSURE)
                for q, spec in asked.items()
            }
        return self._require(self.llm_backend).answer(scope, state, asked)

    def judge(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]:
        """Answer every question through the scope's Jev group, falling back when it cannot."""
        # The routing hint is ours, not the backend's; scopes predating SCOPE_GROUP still carry it.
        remaining()
        asked = {
            q: {key: value for key, value in spec.items() if key != "route"}
            for q, spec in questions.items()
        }
        group = SCOPE_GROUP.get(scope)
        if group is None:
            _warn_unmapped(scope)
            return self._require(self.llm_backend).answer(scope, state, asked)
        backend = self._backend_for(group)
        if backend is None or self._breakers.open(group):
            if scope == "episode.assign" and backend is not None:
                raise JevCircuitOpenError("Topic Jev is cooling down")
            return self._fallback(group, scope, state, asked)
        started = time.monotonic()
        try:
            answers = backend.answer(scope, state, asked)
            if scope == "episode.assign" and (
                not isinstance(answers, dict)
                or answers.keys() != asked.keys()
                or any(
                    not isinstance(a, Answer)
                    or not isinstance(a.value, str)
                    or a.value not in asked[k]["criteria"]
                    for k, a in answers.items()
                )
            ):
                raise ModelError("episode.assign requires one valid choice per Topic")
        except ModelError as exc:
            self._breakers.record(group, False)
            logger.info(
                "[ProjectMemory] jev group=%s scope=%s model=%s ok=false ms=%d",
                group,
                scope,
                getattr(backend, "model", "") or "",
                int((time.monotonic() - started) * 1000),
            )
            if scope == "episode.assign":
                raise
            logger.warning(
                "[ProjectMemory] %s 的 Jev 判定失败，按 %s 回退：%s",
                scope,
                _fallback_name(group),
                type(exc).__name__ if remaining() is not None else exc,
            )
            return self._fallback(group, scope, state, asked)
        self._breakers.record(group, True)
        logger.info(
            "[ProjectMemory] jev group=%s scope=%s model=%s ok=true ms=%d",
            group,
            scope,
            getattr(backend, "model", "") or "",
            int((time.monotonic() - started) * 1000),
        )
        return answers

    def write(
        self,
        scope: str,
        prompt: str,
        inputs: Any | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        return self._require(self.llm_backend).generate(scope, prompt, inputs, placeholders)


def one(answers: dict[str, Answer], q: str) -> Answer:
    return answers.get(q) or Answer(q, UNSURE)
