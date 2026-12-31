"""Generate text and evaluate registered Jev questions.

write generates content from task prompts. When a Jev group is absent or fails,
prefilters return unsure and callers fold Topic creation, assignment and history
selection into generation requests.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import time

from collections import Counter
from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass
from threading import Lock
from typing import Any, Protocol

import requests

from memos.context.context import get_model_log_fields, model_log_context
from memos.llms.usage import CHAT, expect_usage
from memos.log import get_logger
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_memory import config
from memos.project_memory._input_language import INPUT_TERMS
from memos.utils import timed_stage

from .config import jev_configs
from .entry_budget import remaining
from .prompts import JUDGE_LLM


logger = get_logger(__name__)

YES, UNSURE, NO = "yes", "unsure", "no"
ROUTE_JEV, ROUTE_LLM = "jev", "llm"
# Settings this module replaces; a deployment still carrying them is told once at startup.
LEGACY_ENV = ("MEMOS_PROJECT_MEMORY_JUDGE_BACKEND",)

SCOPE_GROUP: dict[str, str] = {
    "episode.switch": "segment",
    "episode.boundary": "segment",
    "episode.chatter": "chatter",
    "episode.assign": "topic",
    "episode.formation.create": "topic",
    "dec.select": "merge.decision",
    "exp.relevant": "merge.experience",
}
TOPIC_JEV_CONFIDENCE = config.TOPIC_JEV_CONFIDENCE
_TOPIC_CHOICE_SCOPES = {"episode.assign", "episode.formation.create"}
_STRICT_CHOICE_SCOPES = _TOPIC_CHOICE_SCOPES | {"dec.select"}

# A group whose only purpose is saving calls must not spend one when Jev cannot answer.
PREFILTERS = {
    "episode.switch",
    "episode.boundary",
    "episode.chatter",
    "exp.relevant",
}
# Consecutive Jev failures that open a group, and how long it stays open.
JEV_FAILURES_BEFORE_OPEN = config.JEV_FAILURES_BEFORE_OPEN
JEV_COOLDOWN_SECONDS = config.JEV_COOLDOWN_SECONDS


@dataclass
class Answer:
    question: str
    value: str  # noul: yes, no or unsure. choice: option ID.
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
    """The scheduler can retry a failed call or an unparseable response."""


class ModelRequestError(ModelError):
    """Provider failed before returning a model response."""


class ModelOutputError(ModelError):
    """A returned model response cannot be decoded safely."""


def model_failure_category(error: ModelError | TimeoutError) -> str:
    """Summarize model errors across stages without relying on exception messages."""
    if isinstance(error, TimeoutError):
        return "stage_timeout"
    if isinstance(error, ModelOutputError):
        return "parse"
    if isinstance(error, ModelRequestError):
        return "request"
    return "validation"


def log_model_issue(
    scope: str,
    category: str,
    *,
    action: str,
    attempt: int = 1,
    error: Exception | None = None,
    field: str | None = None,
    index: int | None = None,
    count: int | None = None,
) -> None:
    """Only pass code-defined labels. Never include provider messages, answers or lease tokens."""
    ctx = get_model_log_fields()
    fields = {
        "task_id": ctx.get("task_id"),
        "episode_id": ctx.get("episode_id"),
        "attempt": ctx.get("attempt"),
        "field": field,
        "index": index,
        "count": count,
        "error_type": type(error).__name__ if error is not None else None,
    }
    if isinstance(error, ModelError) and error.__traceback__:
        location = error.__traceback__
        while location.tb_next:
            location = location.tb_next
        fields.update(operation=location.tb_frame.f_code.co_name, line=location.tb_lineno)
    if isinstance(error, json.JSONDecodeError):
        fields.update(line=error.lineno, column=error.colno)
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int):
        fields["http_status"] = status
    timed_stage.emit_now(
        "project_add",
        ctx.get("scene", "add"),
        event="model_issue",
        scope=scope,
        category=category,
        action=action,
        call_attempt=attempt,
        **{key: value for key, value in fields.items() if value is not None},
    )


def request_failure_category(error: Exception) -> str:
    timeout = (
        isinstance(error, TimeoutError | requests.Timeout)
        or type(error).__name__ == "APITimeoutError"
    )
    return "request_timeout" if timeout else "request"


def _backend_error(
    scope: str, err: Exception, *, parsing: bool, attempt: int = 1, retry: bool = False
) -> ModelError:
    if parsing:
        category = "parse"
        # Only our own parser exceptions carry literal, content-free details.
        detail = str(err) if isinstance(err, ModelOutputError) else type(err).__name__
        failure = ModelOutputError(f"{scope}: {detail}")
    else:
        category = request_failure_category(err)
        failure = ModelRequestError(f"{scope}: {type(err).__name__}")
    log_model_issue(
        scope, category, action="retry" if retry else "propagate", attempt=attempt, error=err
    )
    return failure


class Backend(Protocol):
    def answer(
        self, scope: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Answer]: ...

    def generate(
        self, scope: str, prompt: str, inputs: Any, placeholders: dict[str, str] | None = None
    ) -> dict[str, Any] | list[dict[str, Any]]: ...


# Response parsing


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ModelOutputError("Duplicate Decision JSON field")
    return fields


def _invalid_number(value: str) -> None:
    raise ModelOutputError("Non-finite Decision JSON number")


def _strict_json_object(text: str, scope: str) -> dict[str, Any]:
    """Never rescue a nested answer from a truncated or ambiguous write plan."""
    body = text.strip()
    if fenced := re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, re.DOTALL):
        body = fenced.group(1)
    result = json.loads(body, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
    if not isinstance(result, dict):
        label = "Formation" if scope == "episode.formation" else "Decision"
        raise ModelOutputError(f"Expected one complete {label} JSON object")
    return result


def parse_json(text: str) -> dict[str, Any]:
    """Read the first JSON object, allowing fences and surrounding prose."""
    if not text:
        raise ModelOutputError("Empty model output")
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
    raise ModelOutputError("Model output contains no JSON object")


def split_prompt(prompt: str) -> tuple[str, str]:
    """Split current or legacy prompt markers. Treat unmarked text as a user message."""
    if prompt.startswith("[system]\n") and "\n[user]\n" in prompt:
        system, user = prompt.removeprefix("[system]\n").split("\n[user]\n", 1)
        return system.strip(), user.strip()
    legacy_user = "[" + INPUT_TERMS["user_role"] + "]"
    if legacy_user in prompt:
        sys_part, user_part = prompt.split(legacy_user, 1)
        return sys_part.replace(
            "[" + INPUT_TERMS["system_role"] + "]", "", 1
        ).strip(), user_part.strip()
    return "", prompt.strip()


def fill(prompt: str, placeholders: dict[str, str]) -> str:
    """Replace placeholders literally so JSON examples keep their braces."""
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
            YES if v >= config.JEV_YES_THRESHOLD else NO if v <= config.JEV_NO_THRESHOLD else UNSURE
        )  # Default Jev probability thresholds (T1, appendix B.5)
    s = str(v or "").strip().lower()
    if s in ("yes", INPUT_TERMS["affirmative"], "true"):
        return YES
    if s in ("no", INPUT_TERMS["negative"], "false"):
        return NO
    return UNSURE


# Model backends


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
    """Use the configured MemOS model for judgments and generation."""

    def __init__(self, llm: Any, retries: int = config.LLM_RETRIES):
        self.llm = llm
        self.retries = retries

    def _call(self, scope: str, system: str, user: str) -> dict[str, Any] | list[dict[str, Any]]:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})
        last: ModelError | None = None
        model = getattr(getattr(self.llm, "config", None), "model_name_or_path", None)
        strict = scope in {
            "dec.select",
            "dec.status",
            "episode.review.decision",
            "episode.review.experience",
            "episode.formation",
        }
        # dec.select handles its own retry. Topic retries belong to the job or background scan.
        attempts = (
            1
            if scope
            in {
                "dec.select",
                "episode.assign",
                "episode.formation",
                "episode.extract.timeline",
                "episode.review.decision",
            }
            else self.retries + 1
        )
        bounded = remaining() is not None
        if bounded:
            strict = strict or scope in {"dec.status", "episode.metadata"}
            attempts = 1
        for attempt in range(1, attempts + 1):
            timeout = remaining()
            parsing = False
            try:
                # Backends that do not meter provider usage still count as a usage-less call.
                with (
                    model_log_context(scope=scope),
                    expect_usage(CHAT, model if isinstance(model, str) else None),
                ):
                    raw = _generate(self.llm, messages, timeout)
                parsing = True
                if strict:
                    return _strict_json_object(raw, scope)
                if scope == "exp.merge":
                    result = json.loads(
                        _FENCE.sub("", raw.strip()),
                        object_pairs_hook=_unique_fields,
                        parse_constant=_invalid_number,
                    )
                    if not isinstance(result, list) or not result:
                        raise ModelOutputError("exp.merge requires a non-empty array")
                    return result
                return parse_json(raw)
            except LeaseLostError:
                raise
            except Exception as e:
                if parsing and scope == "episode.metadata":
                    # The overview writer owns corrective prompts, including empty replies.
                    raise ModelOutputError("Invalid Topic overview JSON") from None
                last = _backend_error(
                    scope, e, parsing=parsing, attempt=attempt, retry=attempt < attempts
                )
        raise last or ModelRequestError(f"{scope}: no attempt")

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
    ) -> dict[str, Any] | list[dict[str, Any]]:
        ph = dict(placeholders or {})
        if inputs is not None:
            ph.setdefault("{inputs}", to_json_text(inputs))
        system, user = split_prompt(fill(prompt, ph))
        return self._call(scope, system, user)


class JevBackend:
    """Send a single HTTP request per judge(scope, state, questions) call.

    POST model, scope, state and questions to the configured URL. Questions use the
    ModelHub.judge format. The answers object maps each question ID to a noul
    probability or a choice ID. A flat mapping to probabilities also works.
    normalize_noul converts probabilities to yes, no or unsure.

    Jev handles judgments only. Generation always requires the LLM.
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
        timeout = min(self.timeout, remaining() or self.timeout)
        parsing = False
        try:
            response = requests.post(
                self.url,
                json=body,
                headers=headers,
                timeout=timeout,
            )
            response.raise_for_status()
            parsing = True
            if scope in _STRICT_CHOICE_SCOPES:
                payload = response.json(
                    object_pairs_hook=_unique_fields, parse_constant=_invalid_number
                )
            else:
                payload = response.json()
        except LeaseLostError:
            raise
        except Exception as exc:  # network, status, non-JSON body
            raise _backend_error(scope, exc, parsing=parsing) from None
        if not isinstance(payload, dict):
            raise ModelError(f"Jev judgment failed for {scope}: expected a response object")
        if scope in _STRICT_CHOICE_SCOPES:
            answers = payload.get("answers", payload)
            if not isinstance(answers, dict):
                raise ModelError(f"{scope} expects an answer map")
            if answers.keys() != questions.keys():
                raise ModelError(f"{scope} requires exactly the requested answers")
            for key in questions:
                answer = answers.get(key)
                choice = answer.get("choice") if isinstance(answer, dict) else answer
                if choice is not None and not isinstance(choice, str):
                    raise ModelError(f"{scope} expects a string choice")
                if (
                    scope in _TOPIC_CHOICE_SCOPES
                    and isinstance(answer, dict)
                    and "confidence" in answer
                    and _confidence(answer["confidence"]) is None
                ):
                    raise ModelError(f"{scope} invalid confidence")
        return to_answers(payload, questions)

    def generate(self, scope, prompt, inputs, placeholders=None):
        raise ModelError("Generation requires the LLM backend. Jev only answers judgments.")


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
                "[ProjectMemory] Jev group %s failed %d consecutive times. Using fallback for %d seconds.",
                group,
                failures,
                int(self.cooldown),
            )


def _warn_legacy(*prefixes: str) -> None:
    for prefix in prefixes:
        if any(key.startswith(prefix) for key in os.environ):
            logger.warning(
                "[ProjectMemory] Ignoring obsolete %s. Use PROJECT_MEMORY_JEV_* for judgments "
                "and PROJECT_MEMORY_LLM_* for generation.",
                prefix,
            )


class ModelHub:
    """Generate with the LLM and route judgments to a Jev group by scope.

    llm implements BaseLLM.generate(messages). jev accepts one shared backend or a
    mapping from groups to backends. By default, use jev_configs(). When no group
    is configured, the LLM is the only backend.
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
                "[ProjectMemory] PROJECT_MEMORY_JEV groups = %s",
                ", ".join(
                    f"{group}:{getattr(backend, 'model', '') or 'default'}"
                    for group, backend in sorted(self.jev_backends.items())
                ),
            )
        _warn_legacy(*LEGACY_ENV, "PROJECT_MEMORY_JUDGE_LLM_")

    def _require(self, b: Any) -> Any:
        if b is None:
            raise ModelError("Project memory requires an LLM in the plugin context")
        return b

    def _backend_for(self, group: str | None) -> Any:
        if self._single_jev is not None:
            return self._single_jev
        return self.jev_backends.get(group) if group else None

    @property
    def has_topic_jev(self) -> bool:
        return self._backend_for("topic") is not None

    @staticmethod
    def _fallback(scope: str, asked: dict[str, Any]) -> dict[str, Answer]:
        if scope not in PREFILTERS:
            raise ModelError(f"{scope} requires the business prompt without Jev")
        return {key: Answer(key, UNSURE, "jev_unavailable") for key in asked}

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
            raise ModelError(f"Unregistered Jev scope: {scope}")
        backend = self._backend_for(group)
        if backend is None or self._breakers.open(group):
            return self._fallback(scope, asked)
        started = time.monotonic()
        try:
            answers = backend.answer(scope, state, asked)
            if (
                not isinstance(answers, dict)
                or answers.keys() != asked.keys()
                or any(
                    not isinstance(a, Answer)
                    or (
                        scope in _TOPIC_CHOICE_SCOPES
                        and (
                            a.question != k
                            or (a.confidence is not None and _confidence(a.confidence) is None)
                        )
                    )
                    or not isinstance(a.value, str)
                    or a.value
                    not in ((YES, NO, UNSURE) if scope in PREFILTERS else asked[k]["criteria"])
                    for k, a in answers.items()
                )
            ):
                raise ModelError(f"{scope} requires one valid answer per question")
        except ModelError as exc:
            self._breakers.record(group, False)
            if not isinstance(exc, ModelRequestError | ModelOutputError):
                log_model_issue(
                    scope,
                    "validation",
                    action="fallback" if scope in PREFILTERS else "propagate",
                    error=exc,
                )
            logger.info(
                "[ProjectMemory] jev group=%s scope=%s model=%s ok=false ms=%d",
                group,
                scope,
                getattr(backend, "model", "") or "",
                int((time.monotonic() - started) * 1000),
            )
            if scope not in PREFILTERS:
                raise
            logger.warning(
                "[ProjectMemory] Jev prefilter failed for %s. Treating as unsure (%s)",
                scope,
                type(exc).__name__,
            )
            return self._fallback(scope, asked)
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
        result = self._require(self.llm_backend).generate(scope, prompt, inputs, placeholders)
        if scope == "episode.extract.decision" and isinstance(result, dict):
            # Import here because the extraction package itself depends on ModelHub.
            from .extract import decision

            drafts = result.get("drafts")
            if isinstance(drafts, list):
                rules = decision.expand_rules(drafts)
                kept, rejected = decision.filter_rules(result.get("clauses"), rules)
                # Only log fixed reason codes and counts, never the member's text.
                for reason, count in Counter(item["reason"] for item in rejected).items():
                    if reason in ("execution", "other"):
                        logger.info(
                            "[ProjectMemory] scope=%s action=filter field=clauses reason=%s count=%d",
                            scope,
                            reason,
                            count,
                        )
                    else:
                        log_model_issue(
                            scope, reason, action="filter", field="clauses", count=count
                        )
                # Only S2 owns retries. Pass structural errors through without
                # copying rejected text or treating execution as a failed decision.
                errors = []
                for item in rejected:
                    if item["reason"] in ("execution", "other"):
                        continue
                    rule = rules[item["rule_index"]]
                    mid = rule.get("message_id") if isinstance(rule, dict) else None
                    errors.append(
                        {
                            "kind": decision.KIND,
                            "reason": "clause_" + item["reason"],
                            "message_id": mid if isinstance(mid, str) else None,
                        }
                    )
                return {"drafts": kept, "clause_errors": errors} if errors else {"drafts": kept}
        return result


def one(answers: dict[str, Answer], q: str) -> Answer:
    return answers.get(q) or Answer(q, UNSURE)
