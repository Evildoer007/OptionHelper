"""In-process App adapters for the fixed Recommender workflow.

This module deliberately does not expose Recommender freeform to OptChat.  It
adapts the existing typed ports to App-owned identity, task, context and Tool
Gateway boundaries without a localhost HTTP hop.
"""

from __future__ import annotations

import json

import hashlib
import math
import re
import sys
from dataclasses import replace
from datetime import datetime
from runpy import run_path
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import RLock, Timer, Event, Thread
from typing import Any, Callable
from uuid import uuid4

_CORE_SRC = Path(__file__).resolve().parents[4] / "core" / "src"
if str(_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(_CORE_SRC))

from modules.recommender.models import (
    RECOMMENDATION_SET_SCHEMA,
    ModelCapability,
    RecommendationCandidate,
    RecommendationCase,
    RecommendationSet,
)
from modules.recommender.agent_steps import canonical_hash, EVALUATION_MODULES
from modules.recommender.ports import AgentPort, AgentRunReceipt, AgentStepResult, KnowledgePort, ToolPort
from modules.recommender.service import RecommendationInputRequired, RecommenderService
from modules.recommender.config import RecommenderConfig
from modules.recommender.interaction import (
    apply_pricing_assumptions,
    confirmed_pricing_assumptions,
    confirmed_term_overrides,
    merge_confirmed_constraints,
    requested_candidate_count_from_text,
)
from runtime.protocol.models import ModuleRunRef

from ..errors import AuthorizationError, UnavailableCapabilityError, UserActionError, ValidationError
from ..identity.session_identity import SessionIdentity
from runtime.workflow_policy import recommendation_execution_mode, decide_workflow, is_consultation_request
from ..model_gateway.request_control import ModelRequestControl, ModelRequestCancelled
from ..model_gateway.gateway import ModelGateway
from ..settings.settings_models import ModelSelection
from ..page_registry import PageRegistry
from ..stores.result_store import ResultStore
from ..task_runtime.task_service import PENDING_RECOMMENDATION_SCHEMA_ID, TaskService
from .tool_dispatcher import ToolDispatcher
from .redaction import redact_text
from .multi_agent import (
    AgentRunConcurrencyGate,
    AgentRunSettlementRegistry,
    LifecycleProjection,
    OneShotAgentRuntime,
    resolve_recommendation_preset,
)
from .runtime_recommender import RuntimeBackedAgentPort, ShadowRuntimeAgentPort
from .runtime_tool_bridge import RuntimeToolBridge


_REPORT_MODULES = ("payoff", "pricing", "backtest")
_REPORT_TO_COMPUTE_MODULE = {"payoff": "payoffer", "pricing": "pricer", "backtest": "backtester"}
from runtime.research_policy import role_tools, preset_definitions
_RUNTIME_ROLE_TOOLS = {key: role_tools(key) for key in preset_definitions()}

_MODULE_RUN_REF_FIELDS = (
    "module", "tenant_id", "task_id", "run_id",
    "expected_result_file_hash", "expected_artifact_manifest_hash",
)

_REASONING_BATCH_CHUNKS = 128
_REASONING_BATCH_CHARACTERS = 4_096
_REASONING_FLUSH_INTERVAL_SECONDS = 0.4
_REASONING_REQUEST_MAX_CHARACTERS = 512_000
_REASONING_REQUEST_MAX_EVENTS = 4_096
_REASONING_EVENT_MAX_CHARACTERS = 64_000


class RuntimeEventPersistenceSink:
    """Persist provider reasoning in bounded, run-isolated batches.

    Runtime transport delivery remains per chunk. Only the durable projection
    is coalesced. The lock and run-specific key prevent parallel Mode3 roles
    from sharing text. Persistence failures are diagnostics-only and never
    alter the authoritative Recommender result.
    """

    _TERMINAL_TYPES = frozenset({
        "turn.completed", "turn.failed", "turn.cancelled",
        "agent.completed", "agent.failed", "agent.cancelled",
        "workflow.completed", "workflow.failed", "workflow.cancelled",
        "runtime.closed", "runtime.error",
    })

    def __init__(
        self,
        persist: Callable[[Any], object],
        *,
        batch_chunks: int = _REASONING_BATCH_CHUNKS,
        batch_characters: int = _REASONING_BATCH_CHARACTERS,
        max_characters: int = _REASONING_REQUEST_MAX_CHARACTERS,
        max_events: int = _REASONING_REQUEST_MAX_EVENTS,
        flush_interval_seconds: float = _REASONING_FLUSH_INTERVAL_SECONDS,
        timer_factory: Callable[[float, Callable[[], None]], Any] = Timer,
    ) -> None:
        if min(batch_chunks, batch_characters, max_characters, max_events) < 1:
            raise ValueError("Reasoning持久化边界必须是正整数")
        if not callable(timer_factory) or not math.isfinite(flush_interval_seconds) or flush_interval_seconds <= 0:
            raise ValueError("Reasoning持久化时间窗口必须是有限正数")
        self._persist = persist
        self._batch_chunks = batch_chunks
        self._batch_characters = batch_characters
        self._max_characters = max_characters
        self._max_events = max_events
        self._flush_interval_seconds = float(flush_interval_seconds)
        self._timer_factory = timer_factory
        self._lock = RLock()
        self._states: dict[tuple[object, ...], dict[str, Any]] = {}
        self._closed = False
        self.persistence_failures = 0

    def __call__(self, event: Any) -> None:
        with self._lock:
            if self._closed:
                return
            if event.type == "assistant.reasoning_delta":
                self._append_reasoning(event)
                return
            if event.type in self._TERMINAL_TYPES:
                if event.agent_run_id:
                    self._flush_run(event, terminal=True)
                else:
                    self._flush_all(terminal=True)
            else:
                self._flush_key(self._key(event), terminal=False)
            self._safe_persist(event)

    def flush(self) -> None:
        with self._lock:
            self._flush_all(terminal=True)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._flush_all(terminal=True)
            self._closed = True

    @property
    def active_timer_count(self) -> int:
        with self._lock:
            return sum(1 for state in self._states.values() if state.get("timer") is not None)

    @staticmethod
    def _key(event: Any) -> tuple[object, ...]:
        return (
            event.workflow_id, event.session_id, event.agent_run_id,
            event.turn, event.step,
        )

    def _append_reasoning(self, event: Any) -> None:
        key = self._key(event)
        state = self._states.setdefault(key, {
            "template": event,
            "parts": [],
            "chunks": 0,
            "accepted_chars": 0,
            "provider_chars": 0,
            "persisted_events": 0,
            "available": False,
            "truncated": False,
            "timer": None,
        })
        state["template"] = event
        text = str(event.payload.get("delta", ""))
        state["provider_chars"] += len(text)
        state["available"] = state["available"] or event.payload.get("available") is True or bool(text)
        remaining = max(0, self._max_characters - state["accepted_chars"])
        accepted = text[:remaining]
        if accepted:
            state["parts"].append(accepted)
            state["accepted_chars"] += len(accepted)
        if len(accepted) < len(text):
            state["truncated"] = True
        state["chunks"] += 1
        buffered = sum(len(part) for part in state["parts"])
        if (
            state["persisted_events"] < self._max_events - 1
            and (
                state["chunks"] >= self._batch_chunks
                or buffered >= self._batch_characters
            )
        ):
            self._flush_key(key, terminal=False)
        elif state["persisted_events"] < self._max_events - 1:
            self._schedule_timer(key, state)

    def _schedule_timer(self, key: tuple[object, ...], state: dict[str, Any]) -> None:
        if self._closed or state.get("timer") is not None:
            return
        holder: dict[str, Any] = {}
        timer: Any = None

        def fire() -> None:
            self._timer_fired(key, holder["timer"])

        try:
            timer = self._timer_factory(self._flush_interval_seconds, fire)
            holder["timer"] = timer
            if hasattr(timer, "daemon"):
                timer.daemon = True
            state["timer"] = timer
            timer.start()
        except Exception:
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            state["timer"] = None
            self.persistence_failures += 1

    def _timer_fired(self, key: tuple[object, ...], timer: Any) -> None:
        with self._lock:
            state = self._states.get(key)
            if self._closed or state is None or state.get("timer") is not timer:
                return
            state["timer"] = None
            self._flush_key(key, terminal=False)

    def _cancel_timer(self, state: dict[str, Any]) -> None:
        timer = state.get("timer")
        state["timer"] = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                self.persistence_failures += 1

    def _flush_all(self, *, terminal: bool) -> None:
        for key in tuple(self._states):
            self._flush_key(key, terminal=terminal)

    def _flush_run(self, event: Any, *, terminal: bool) -> None:
        prefix = (event.workflow_id, event.session_id, event.agent_run_id)
        for key in tuple(self._states):
            if key[:3] == prefix:
                self._flush_key(key, terminal=terminal)

    def _flush_key(self, key: tuple[object, ...], *, terminal: bool) -> None:
        state = self._states.get(key)
        if state is None:
            return
        self._cancel_timer(state)
        content = "".join(state["parts"])
        state["parts"] = []
        state["chunks"] = 0
        reserved_terminal_slot = 0 if terminal else 1
        slots = max(0, self._max_events - state["persisted_events"] - reserved_terminal_slot)
        pieces = [
            content[index:index + _REASONING_EVENT_MAX_CHARACTERS]
            for index in range(0, len(content), _REASONING_EVENT_MAX_CHARACTERS)
        ]
        selected_pieces = pieces[:slots]
        deferred_content = "".join(pieces[slots:])
        if terminal and deferred_content:
            state["truncated"] = True
        elif deferred_content:
            state["parts"] = [deferred_content]
        for index, piece in enumerate(selected_pieces):
            is_last_slot = index == len(selected_pieces) - 1
            self._persist_batch(state, piece, terminal=terminal and is_last_slot)
        if (
            terminal
            and not pieces
            and state["available"]
            and (state["truncated"] or state["persisted_events"] == 0)
            and state["persisted_events"] < self._max_events
        ):
            self._persist_batch(state, "", terminal=True)
        if terminal:
            self._states.pop(key, None)
        elif state["parts"] and state["persisted_events"] < self._max_events - 1:
            self._schedule_timer(key, state)

    def _persist_batch(self, state: dict[str, Any], content: str, *, terminal: bool) -> None:
        template = state["template"]
        payload: dict[str, Any] = {
            "available": state["available"],
            "chars": len(content),
        }
        block_index = template.payload.get("index")
        if isinstance(block_index, int) and not isinstance(block_index, bool) and block_index >= 0:
            payload["index"] = block_index
        if content:
            payload["delta"] = content
        if terminal and state["truncated"]:
            payload["truncated"] = True
            payload["provider_chars"] = state["provider_chars"]
        state["persisted_events"] += 1
        self._safe_persist(replace(
            template,
            event_id=f"reasoning-batch-{uuid4().hex}",
            payload=payload,
        ))

    def _safe_persist(self, event: Any) -> None:
        try:
            self._persist(event)
        except Exception:
            self.persistence_failures += 1


class ConversationEventPersistenceSink(RuntimeEventPersistenceSink):
    """Persist complete Chat text in short ordered batches, without changing raw runtime events."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._text_pending = None
        self._text_timer = None

    def __call__(self, event):
        with self._lock:
            if self._closed:
                return
            payload = event.payload
            compatible = event.type == 'assistant.text_delta' and isinstance(payload.get('delta'), str) and ('text' not in payload or payload['text'] == payload['delta'])
            if not compatible:
                self._flush_text()
                return super().__call__(event)
            self._flush_all(terminal=False)
            metadata = {key: value for key, value in payload.items() if key not in {'delta', 'text'}}
            key = (self._key(event), metadata, 'text' in payload)
            pending = self._text_pending
            if pending is not None and (pending['key'] != key or pending['chars'] + len(payload['delta']) > min(self._batch_characters, 64000)):
                self._flush_text()
                pending = None
            if pending is None:
                pending = {'key': key, 'template': event, 'parts': [], 'chars': 0}
                self._text_pending = pending
            pending['template'] = event
            pending['parts'].append(payload['delta'])
            pending['chars'] += len(payload['delta'])
            if len(pending['parts']) >= self._batch_chunks or pending['chars'] >= self._batch_characters:
                self._flush_text()
            elif self._text_timer is None:
                holder = {}
                try:
                    timer = self._timer_factory(self._flush_interval_seconds, lambda: self._flush_text_timer(holder['timer']))
                    holder['timer'] = timer
                    if hasattr(timer, 'daemon'):
                        timer.daemon = True
                    self._text_timer = timer
                    timer.start()
                except Exception:
                    self.persistence_failures += 1
                    self._flush_text()

    def _flush_text_timer(self, timer):
        with self._lock:
            if not self._closed and self._text_timer is timer:
                self._flush_text()

    def _flush_text(self):
        timer, self._text_timer = (self._text_timer, None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                self.persistence_failures += 1
        pending, self._text_pending = (self._text_pending, None)
        if pending is None:
            return
        template = pending['template']
        content = ''.join(pending['parts'])
        payload = {**template.payload, 'delta': content}
        if 'text' in payload:
            payload['text'] = content
        self._safe_persist(replace(template, event_id='text-batch-' + uuid4().hex, payload=payload))

    def flush(self):
        with self._lock:
            self._flush_text()
            super().flush()

    def close(self):
        with self._lock:
            self._flush_text()
            super().close()

    @property
    def active_timer_count(self):
        with self._lock:
            return super().active_timer_count + int(self._text_timer is not None)

class SingleAgentRecommendationPort:
    """One conversation model performs sequential phases without child Agents."""

    def __init__(self, gateway, identity, task_id, selection=None, *, is_cancelled=None, progress=None):
        self.gateway, self.identity, self.task_id = gateway, identity, task_id
        self.selection = selection
        self.progress = progress or (lambda *args: None)
        self.is_cancelled = is_cancelled or (lambda *_: False)
        self.session_id = f"single-recommendation-{uuid4().hex}"
        self.history = []
        self.closed = False
        self.cancelled_reason = None

    def capability(self):
        value = (self.gateway.capability_for(self.identity) if self.selection is None
                 else self.gateway.capability_for(self.identity, selection=self.selection))
        return ModelCapability.from_mapping({**value, "multi_agent": False,
                                            "max_parallel_agents": 1, "independent_child_sessions": False})

    def run_step(self, role, payload):
        if self.closed or self.is_cancelled(self.identity, self.task_id):
            raise UnavailableCapabilityError("单Agent推荐", "本次推荐已取消。")
        request = _safe_model_payload(payload)
        phase = {"Interpreter": "正在整理研究条件", "Selector": "正在筛选候选结构", "Reviewer": "正在复核候选与风险"}.get(role.rsplit(".", 1)[-1], "正在分析候选结构")
        self.progress("agent_run", "started", phase)
        control = ModelRequestControl(90)
        done = Event()
        def watch_cancel():
            while not done.wait(.1):
                if self.is_cancelled(self.identity, self.task_id):
                    control.cancel("用户取消推荐")
                    return
        watcher = Thread(target=watch_cancel, daemon=True)
        watcher.start()
        try:
            response = self.gateway.decide_for(self.identity, self.task_id, {
                "operation": "recommender_fixed_step",
                "workflow": "optionhelper.recommender", "execution_mode": "single_agent",
                "role": role, "input": request, "previous_steps": list(self.history),
                "rule": "你是同一个推荐助手，依次完成需求理解、筛选和复核。只返回{action:'final',result:{...}}，遵守input中的required_output；不得编造产品或计算数值。",
            }, selection=self.selection, request_control=control)
            control.raise_if_cancelled()
            if self.is_cancelled(self.identity, self.task_id):
                raise UnavailableCapabilityError("单Agent推荐", "本次推荐已取消。")
            if not isinstance(response, Mapping) or response.get("action") != "final" or not isinstance(response.get("result"), Mapping):
                raise ValidationError("单Agent推荐未返回有效结构化结果")
            result = dict(response["result"])
            hidden_field = _hidden_model_field(result)
            if hidden_field:
                raise ValidationError(f"推荐结果不得包含推理或Secret字段：{hidden_field}")
            self.history.append({"phase": role, "result": result})
            self.progress("agent_run", "completed", phase.replace("正在", "已完成", 1))
            return AgentStepResult(receipt=AgentRunReceipt(
                agent_run_id=f"single-step-{uuid4().hex}", child_session_id=self.session_id,
                role=role, input_hash=canonical_hash(request), output_hash=canonical_hash(result),
            ), result=result)
        except ModelRequestCancelled as error:
            self.cancelled_reason = str(error)
            self.progress("agent_run", "cancelled", "本次推荐已取消")
            raise
        except Exception:
            self.progress("agent_run", "failed", phase.replace("正在", "未完成", 1))
            raise
        finally:
            done.set()
            watcher.join(timeout=1)

    def close(self):
        self.closed = True


class AppAgentPort(AgentPort):
    """Maps Recommender's typed step requests to the provider-neutral gateway."""

    def __init__(
        self,
        gateway: ModelGateway,
        identity: SessionIdentity,
        task_id: str,
        selection: ModelSelection | None = None,
        *,
        preset_id: str = "sequential-deliberation",
        is_cancelled: Callable[[SessionIdentity, str], bool] | None = None,
        lifecycle_projection: LifecycleProjection | None = None,
        host_multi_agent: bool = True,
        task_service: TaskService | None = None,
        concurrency_gate: AgentRunConcurrencyGate | None = None,
        execution_ids: Mapping[str, str] | None = None,
        settlement_registry: AgentRunSettlementRegistry | None = None,
    ) -> None:
        self._gateway = gateway
        self._identity = identity
        self._task_id = task_id
        self._selection = selection
        self._preset_id = preset_id
        self._is_cancelled = is_cancelled
        self._lifecycle_projection = lifecycle_projection
        self._host_multi_agent = host_multi_agent
        self._task_service = task_service
        self._execution_ids = dict(execution_ids or {})
        request_id = str(self._execution_ids.get("request_id") or "").strip() or None
        visible_event_sink = (
            lambda event_type, status, summary: task_service.append_visible_process_event(
                identity, task_id, request_id, event_type, status, summary,
            )
            if task_service is not None and request_id is not None
            else None
        )
        self._runtime = OneShotAgentRuntime(
            gateway,
            identity,
            task_id,
            preset=resolve_recommendation_preset(preset_id),
            selection=selection,
            is_cancelled=is_cancelled,
            lifecycle_projection=lifecycle_projection,
            host_multi_agent=host_multi_agent,
            role_model_defaults=(
                gateway.multi_agent_role_model_selections_for(identity, preset_id)
                if hasattr(gateway, "multi_agent_role_model_selections_for") else {}
            ),
            event_log=task_service.session_event_log if task_service is not None else None,
            parent_session_id=(
                task_service.conversation_session_id(identity, task_id)
                if task_service is not None else None
            ),
            concurrency_gate=concurrency_gate,
            workflow_run_id=(execution_ids or {}).get("workflow_run_id"),
            execution_id=(execution_ids or {}).get("execution_id"),
            step_id_namespace=(execution_ids or {}).get("step_id_namespace"),
            settlement_registry=settlement_registry,
            visible_event_sink=visible_event_sink if task_service is not None and request_id is not None else None,
        )

    def capability(self) -> ModelCapability:
        capability = (
            self._gateway.capability_for(self._identity)
            if self._selection is None
            else self._gateway.capability_for(self._identity, selection=self._selection)
        )
        # The App owns child orchestration. This is not a provider claim.
        return ModelCapability.from_mapping({
            **capability,
            "multi_agent": self._host_multi_agent,
            "max_parallel_agents": 3 if self._host_multi_agent else 1,
            "independent_child_sessions": self._host_multi_agent,
        })

    def fresh_single_agent_port(self) -> "AppAgentPort":
        """Create a distinct fallback executor with a fresh run budget."""

        return AppAgentPort(
            self._gateway,
            self._identity,
            self._task_id,
            self._selection,
            preset_id="sequential-deliberation",
            is_cancelled=self._is_cancelled,
            lifecycle_projection=self._lifecycle_projection,
            host_multi_agent=False,
            task_service=self._task_service,
            concurrency_gate=self._runtime.concurrency_gate,
            execution_ids={
                **self._execution_ids,
                "step_id_namespace": f"{self._execution_ids.get('step_id_namespace', 'step-fallback')}:fallback",
            },
            settlement_registry=self._runtime.settlement_registry,
        )

    def close(self) -> None:
        self._runtime.close()

    def run_step(self, role: str, payload: Mapping[str, Any]) -> AgentStepResult:
        safe_payload = _safe_model_payload(payload)
        run = self._runtime.run_step_result(str(role), safe_payload)
        result = dict(run.result or {})
        if _contains_hidden_model_field(result):
            raise ValidationError("Recommender步骤不得返回推理或Secret字段")
        return AgentStepResult(
            receipt=AgentRunReceipt(
                agent_run_id=run.agent_run_id,
                child_session_id=run.child_session_id,
                role=str(role),
                input_hash=canonical_hash(safe_payload),
                output_hash=canonical_hash(result),
            ),
            result=result,
        )

    def run_steps(self, role: str, payloads: Sequence[Mapping[str, Any]]) -> list[AgentStepResult]:
        safe_payloads = [_safe_model_payload(payload) for payload in payloads]
        runs = self._runtime.run_steps_results(str(role), safe_payloads)
        results = [dict(run.result or {}) for run in runs]
        if any(_contains_hidden_model_field(result) for result in results):
            raise ValidationError("Recommender步骤不得返回推理或Secret字段")
        return [
            AgentStepResult(
                receipt=AgentRunReceipt(
                    agent_run_id=run.agent_run_id,
                    child_session_id=run.child_session_id,
                    role=str(role),
                    input_hash=canonical_hash(payload),
                    output_hash=canonical_hash(result),
                ),
                result=result,
            )
            for run, payload, result in zip(runs, safe_payloads, results, strict=True)
        ]

    def run_named_steps(self, requests: Mapping[str, Mapping[str, Any]]) -> Mapping[str, AgentStepResult]:
        """Publish one independent child run for every named Recommender role.

        ``OneShotAgentRuntime.run_steps`` is intentionally homogeneous: it
        batches siblings that share one role.  A council has different role
        prompts and role-model slots, so retaining an explicit call per role
        is the safe portable contract.  Every call below is still a fresh
        ChildSession/AgentRun; no role is collapsed into the parent model.
        """

        return {
            str(role): self.run_step(str(role), payload)
            for role, payload in requests.items()
        }


class AppKnowledgePort(KnowledgePort):
    """Read-only Knowledger projection with bounded OptionList/OptionLib evidence."""

    def __init__(self, capability_root: Path, catalog_version: str) -> None:
        self._root = capability_root
        self._catalog_version = catalog_version

    def search(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        if str(payload.get("catalog_version", "")) != self._catalog_version:
            raise ValidationError("Knowledger查询版本与当前任务不一致")
        queries = payload.get("queries", ())
        if isinstance(queries, str):
            queries = (queries,)
        if not isinstance(queries, Sequence):
            raise ValidationError("Knowledger查询必须是字符串数组")
        from runtime.knowledger.search import select_products
        registry = _load_capability_registry(self._root)
        rows, matches = select_products(registry["products"], queries)
        evidence: list[dict[str, Any]] = []
        for product_id, product in rows:
            identity = dict(product.get("identity", {}))
            name = str(identity.get("name_zh", product_id))
            list_excerpt = _optionlist_excerpt(self._root / "references" / "optionlist.md", product_id, name)
            lib_excerpt = _optionlib_excerpt(self._root / "references" / "optionlib.md", product_id, name)
            status_excerpt = f"{product_id} {name} entry_status={bool(identity.get('entry_status'))}"
            evidence.extend((
                _evidence(product_id, "optionlist", list_excerpt or f"OptionList未找到{product_id}身份记录", identity,
                          bool(identity.get("entry_status")), self._catalog_version, "ready" if list_excerpt else "unavailable"),
                _evidence(product_id, "optionlib", lib_excerpt or f"OptionLib未找到{product_id}章节", identity,
                          bool(identity.get("entry_status")), self._catalog_version, "ready" if lib_excerpt else "unavailable"),
                _evidence(product_id, "optionreg_status", status_excerpt, identity, bool(identity.get("entry_status")), self._catalog_version),
            ))
        return {"ok": True, "catalog_version": self._catalog_version, "evidence": evidence,
                "coverage": {"matched_products": [{"product_id": pid, "name": product["identity"]["name_zh"]} for pid, product in matches],
                             "included_products": [pid for pid, _ in rows],
                             "complete_product_sections": True,
                             "note": "本次检索只提供所列产品正文；没有出现在本次结果中不等于产品库中不存在。可按产品编号继续查询。"}}



def candidate_validation_status(result):
    """Classify execution evidence, not whether a candidate is attractive."""
    raw = result.get("module_statuses") if isinstance(result, Mapping) else None
    states = {str(value).strip().lower() for value in raw.values()} if isinstance(raw, Mapping) else set()
    if states.intersection({"failed", "error", "timed_out", "timeout", "unavailable"}):
        return "failed", "候选验证发生执行异常，请查看未完成的模块。"
    if states.intersection({"cancelled", "canceled", "stopped"}):
        return "cancelled", "候选验证已停止，已完成结果保留。"
    if states.intersection({"needs_input", "pending_question"}):
        return "needs_input", "候选验证等待补充条件。"
    if states.intersection({"unsupported", "not_applicable"}):
        return "unsupported", "部分计算不适用于该结构，需调整验证方式。"
    if not states or not states.issubset({"completed", "succeeded"}):
        return "partial", "候选验证结果尚不完整，需继续核实。"
    return "completed", "候选验证结果已返回。"


class AppToolPort(ToolPort):
    """Recommender executor port bound to one App identity and task."""

    def __init__(
        self,
        executor: "AppConversationToolExecutor",
        identity: SessionIdentity,
        task_id: str,
        *,
        visible_event_sink: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self._executor = executor
        self._identity = identity
        self._task_id = task_id
        self._visible_event_sink = visible_event_sink
        self._unavailable_data = set()
        self._failure_lock = RLock()

    @property
    def market_data_unavailable(self) -> bool:
        with self._failure_lock:
            return bool(self._unavailable_data)

    def call(self, module: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._executor.call(self._identity, self._task_id, f"{module}.run", payload)

    def validate_product_terms(self, product_id, overrides, *, confirmed_constraints=None, check_limits=True):
        """Reject another product's parameters before spending calculation budget."""
        if not hasattr(self, "_research_products"):
            registry = _load_capability_registry(self._executor._registry.capability_root)
            self._research_registry = registry
            self._research_products = registry["products"]
        product = self._research_products.get(product_id)
        if not isinstance(product, Mapping):
            raise ValueError(f"未登记产品：{product_id}")
        allowed = set(product.get("terms", {})) - {"constraints", "pricing_methods"}
        unknown = set(overrides) - allowed
        if unknown:
            raise ValueError(f"产品{product_id}不支持条款{sorted(unknown)}；本产品登记字段为{sorted(allowed)}。只移除误用的字段，保留已确认的有效条款。")
        from modules.recommender.constraint_ranking import confirmed_risk_constraints
        from modules.recommender.interaction import confirmed_term_overrides
        from runtime.contracts.contract_api import resolve_structural_payoff_contract
        from ..stores.result_store import _contract_risk_facts, _contract_premium_facts
        import math
        locked = confirmed_term_overrides(
            confirmed_constraints or {}, product_id=product_id, registry=self._research_registry)
        terms = {**dict(overrides), **locked}
        try:
            contract = resolve_structural_payoff_contract(product_id, term_overrides=terms,
                                                         registry=self._research_registry)
        except (ValueError, TypeError, KeyError) as error:
            raise ValueError(f"产品{product_id}条款无法编译：{error}") from error
        # An agent can restate a registered default while reviewing an unchanged
        # contract. Give both forms the same snapshot so its runs stay attached.
        defaults = product.get("terms", {})
        normalized = {key: value for key, value in terms.items()
                      if key in locked or key not in defaults or defaults[key] != value}
        if not confirmed_constraints or not check_limits:
            return normalized
        rules = confirmed_risk_constraints(confirmed_constraints)
        if not rules:
            return normalized
        # These are proposal checks only. No FactRef is returned or stored;
        # delivery still requires actual candidate-bound module evidence.
        values = {fact["metric"]: fact["value"] for fact in (
            *_contract_risk_facts(contract, "proposal-validation"),
            *_contract_premium_facts(contract, "proposal-validation"))}
        conflicts = []
        for metric, rule in rules.items():
            if metric not in values:
                conflicts.append(f"{metric}缺少可核验的合同依据，不能认定满足该限制")
                continue
            actual, limit = values[metric], rule["value"]
            equal = math.isclose(actual, limit, rel_tol=1e-12, abs_tol=1e-12)
            if (rule["operator"] == "eq" and not equal) or (rule["operator"] == "lte" and actual > limit and not equal):
                conflicts.append(f"{metric}={actual:g}，要求{rule['operator']} {limit:g}")
        if conflicts:
            preview = self.proposal_term_context([product_id], confirmed_constraints=confirmed_constraints)
            bound = preview["products"][0].get("quantity_bound") if preview["products"] else None
            hint = f"已登记默认合同的数量上界：{json.dumps(bound, ensure_ascii=False)}。" if bound else ""
            raise ValueError(f"产品{product_id}的拟定条款已违反确认约束：{'；'.join(conflicts)}。{hint}在计算前修正方案，不能放宽约束。")
        return normalized

    def proposal_term_context(self, product_ids, *, confirmed_constraints):
        """Expose contract-only design limits before proposals, without market calls."""
        from decimal import Decimal
        from modules.recommender.constraint_ranking import confirmed_risk_constraints
        from modules.recommender.interaction import confirmed_term_overrides
        from modules.recommender.product_trader_loop import DEFAULT_TERM_KEYS
        from runtime.contracts.contract_api import resolve_structural_payoff_contract
        from ..stores.result_store import _contract_risk_facts, _contract_premium_facts
        if not hasattr(self, "_research_registry"):
            self._research_registry = _load_capability_registry(self._executor._registry.capability_root)
            self._research_products = self._research_registry["products"]
        rules = confirmed_risk_constraints(confirmed_constraints)
        products = []
        for product_id in sorted(set(product_ids)):
            product = self._research_products.get(product_id)
            if not isinstance(product, Mapping):
                continue
            locked = confirmed_term_overrides(confirmed_constraints, product_id=product_id, registry=self._research_registry)
            row = {"product_id": product_id, "confirmed_terms": locked, "registered_parameters": {
                key: value for key, value in product.get("terms", {}).items() if key in DEFAULT_TERM_KEYS}}
            try:
                contract = resolve_structural_payoff_contract(product_id, term_overrides=locked,
                                                             registry=self._research_registry)
                values = {fact["metric"]: fact["value"] for fact in (
                    *_contract_risk_facts(contract, "proposal-context"),
                    *_contract_premium_facts(contract, "proposal-context"))}
                row["contract_term_preview"] = values
                row["confirmed_limits"] = rules
                row["unverified_constraints"] = sorted(set(rules) - set(values))
                quantity_key = {"1.1": "n_C", "1.2": "n_P"}.get(product_id)
                if quantity_key and quantity_key not in locked and contract.terms[quantity_key] > 0:
                    bounds = []
                    for metric in ("initial_premium_cost", "contract_loss_bound"):
                        if metric in rules and rules[metric]["operator"] == "lte" and values.get(metric, 0) > 0:
                            bounds.append(Decimal(str(contract.terms[quantity_key]))
                                          * Decimal(str(rules[metric]["value"])) / Decimal(str(values[metric])))
                    if bounds:
                        row["quantity_bound"] = {"parameter": quantity_key,
                            "maximum": float(min(bounds)), "default": contract.terms[quantity_key],
                            "unit": "normalized_contract_multiplier",
                            "reading": "数量为名义敞口倍数，1是一倍，0.6是六成，6是六倍。上界仅说明给定合同权利金与亏损预算下可行数量；不是实际成交张数。用户未锁定数量且未要求全额覆盖时，可作为拟议数量并披露参与率及覆盖缺口；用户要求全额覆盖时不得自行缩小。"}
            except (ValueError, TypeError, KeyError) as error:
                row["unavailable_reason"] = str(error)
            products.append(row)
        return {"scope": "产品登记条款与已确认限制的设计前预检，不是市场报价或计算运行证据。所有比例使用小数；不得仅凭此宣称已完成定价或回测。",
                "products": products}

    def research_model_view(self, value):
        from runtime.research_presentation import financial_model_view
        if not hasattr(self, '_research_term_catalog'):
            registry = _load_capability_registry(self._executor._registry.capability_root)
            self._research_term_catalog = registry['term_catalog']
        return financial_model_view(value, self._research_term_catalog)

    tracks_research_starts = True

    def research_data_identity(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return {"date":datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
                "data":self._executor._dispatcher._data_assets.research_revision(self._identity),
                "catalog":self._executor._registry.manifest.get("catalog_version")}

    def read_research_result(self, reference):
        """Read the module's established public projection, never its private audit."""
        if reference.get('task_id') != self._task_id:
            raise ValidationError('研究结果不属于当前任务')
        store=self._executor._results
        if store is None:
            raise ValidationError('当前宿主没有结果读取能力')
        payload=json.loads(store.read_owned_module_run_file(self._identity,reference,'result.json'))
        key={'pricer':'pricing','backtester':'backtest','payoffer':'payoff'}[reference['module']]
        body=payload if reference['module']=='payoffer' else payload.get(key)
        if not isinstance(body,Mapping):
            raise ValidationError('冻结运行缺少公开模块结果')
        return dict(body)

    def evaluate_candidate(
        self,
        *,
        candidate: Mapping[str, Any],
        confirmed_constraints: Mapping[str, Any],
        modules: Sequence[str],
        term_overrides: Mapping[str, Any],
        candidate_id: str,
        round_no: int,
    ) -> Mapping[str, Any]:
        """Run a Host-owned pre-selection evaluation for Mode 2 or Mode 4.

        Child agents choose only the bounded module names and term proposals.
        Contract compilation, data acquisition, module execution and fact
        projection remain inside the authenticated App Host.
        """

        # Payoffer computes normalized contract shape. Desk may carry a display
        # underlying label, which is not a calculator input in OptChat.
        supplied_payoff = candidate.get("current_inputs", {}).get("module_inputs", {}).get("payoffer", {})
        if "payoffer" in modules and "underlyings" in supplied_payoff:
            if list(supplied_payoff["underlyings"]) != list(candidate.get("underlyings", ())):
                raise ValidationError("收益分析标的标签与登记候选不一致")
            from copy import deepcopy
            candidate = deepcopy(dict(candidate))
            candidate["current_inputs"]["module_inputs"]["payoffer"].pop("underlyings")

        if str(candidate.get("candidate_id", "")).strip() != str(candidate_id).strip():
            raise ValidationError("候选评估candidate_id不一致")
        if round_no > 1:
            self._emit_visible_event("candidate_cycle", "reselecting", "候选未满足约束，正在重新筛选。")
        self._emit_visible_event("host_module", "started", "正在运行候选验证。")
        try:
            result = self._executor.evaluate_current_recommendation_candidate(
                self._identity,
                self._task_id,
                candidate=candidate,
                confirmed_constraints=confirmed_constraints,
                modules=modules,
                term_overrides=term_overrides,
                round_no=round_no,
            )
            if str(result.get("status", "")).strip().lower() == "needs_input":
                raise RecommendationInputRequired(
                    "path_count",
                    str(result.get("message") or "该候选需要明确Monte Carlo路径数后才能估值。"),
                )
        except RecommendationInputRequired:
            self._emit_visible_event("host_module", "needs_input", "请补充Monte Carlo路径数后继续候选验证。")
            raise
        except Exception:
            self._emit_visible_event("host_module", "failed", "候选验证模块未完成。")
            raise
        with self._failure_lock:
            for module in modules:
                key = (candidate_id, module)
                failure = (result.get("module_failures") or {}).get(module) or {}
                if failure.get("failure_code") == "provider_unavailable":
                    self._unavailable_data.add(key)
                elif (result.get("module_statuses") or {}).get(module) == "succeeded":
                    self._unavailable_data.discard(key)
        completed_status, summary = candidate_validation_status(result)
        self._emit_visible_event("host_module", completed_status, summary)
        return result

    def _emit_visible_event(self, event_type: str, status: str, summary: str) -> None:
        if self._visible_event_sink is not None:
            self._visible_event_sink(event_type, status, summary)


class RecommenderAdapter:
    """Run exactly one fixed Recommendation Workflow for an OptChat task."""

    def __init__(
        self,
        *,
        gateway: ModelGateway,
        registry: PageRegistry,
        task_service: TaskService,
        tool_executor: "AppConversationToolExecutor",
        concurrency_gate: AgentRunConcurrencyGate | None = None,
        settlement_registry: AgentRunSettlementRegistry | None = None,
        agent_runtime_mode: str = "disabled",
        agent_runtime_session_root: Path | None = None,
    ) -> None:
        self._gateway = gateway
        self._registry = registry
        self._tasks = task_service
        self._tools = tool_executor
        self._concurrency_gate = concurrency_gate
        self._settlement_registry = settlement_registry
        runtime_mode = str(agent_runtime_mode or "disabled").strip().lower()
        if runtime_mode not in {"disabled", "shadow", "active"}:
            raise ValidationError("Agent Runtime模式必须是disabled、shadow或active")
        self._agent_runtime_mode = runtime_mode
        self._agent_runtime_session_root = agent_runtime_session_root
        self._runtime_lock = RLock()
        self._task_runtimes: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._runtime_idle_seconds = 15 * 60.0

    @staticmethod
    def _runtime_task_key(identity: SessionIdentity, task_id: str) -> tuple[str, str, str]:
        return (str(identity.tenant_id), str(identity.principal_id), str(task_id).strip())

    def _get_or_create_task_runtime(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        preset_id: str,
        research_depth: str = "standard",
        selection: ModelSelection | None,
        execution_ids: Mapping[str, str] | None,
    ) -> dict[str, Any]:
        """Reuse one runtime scope for the authenticated Task.

        The conversation may call Recommender more than once while it is
        awaiting confirmation. The Child runtime must remain the same scope;
        a new legacy AppAgentPort is still created per authoritative request.
        """

        key = self._runtime_task_key(identity, task_id)
        with self._runtime_lock:
            existing = self._task_runtimes.get(key)
            if existing is not None and getattr(existing.get("runtime"), "closed", False):
                self._close_runtime_entry(existing, reason="runtime_closed")
                self._task_runtimes.pop(key, None)
                existing = None
            if existing is not None and existing.get("preset_id") == preset_id and existing.get("research_depth", "standard") == research_depth:
                if int(existing.get("active_count", 0)) != 0:
                    raise ValidationError("同一Task已有Recommender运行，不能并发复用Child Session")
                timer = existing.get("idle_timer")
                if timer is not None:
                    timer.cancel()
                    existing["idle_timer"] = None
                begin_request = getattr(existing.get("runtime"), "begin_parent_request", None)
                if callable(begin_request):
                    begin_request()
                existing["active_count"] = int(existing.get("active_count", 0)) + 1
                return existing
            if existing is not None:
                self._close_runtime_entry(existing, reason="preset_changed")
                self._task_runtimes.pop(key, None)

            runtime_parent_session = self._tasks.conversation_session_id(identity, task_id)
            runtime_event_log = self._tasks.session_event_log
            runtime_event_log.ensure_session(runtime_parent_session, kind="conversation")
            runtime_mode = self._agent_runtime_mode

            def persist_runtime_event(event):
                projected = replace(
                    event,
                    payload={**dict(event.payload), "runtime_mode": runtime_mode},
                )
                runtime_event_log.append(
                    runtime_parent_session,
                    "runtime.event",
                    {"runtime_event": projected.to_dict()},
                    event_id=f"runtime:{projected.event_id}",
                    ignorable=True,
                )

            persistence_sink = RuntimeEventPersistenceSink(persist_runtime_event)
            runtime_workflow_id = str(
                (execution_ids or {}).get("workflow_run_id") or f"runtime-{uuid4().hex}"
            )
            try:
                bridge_factory = getattr(self._tools, "runtime_tool_bridge", None)
                runtime_tool_bridge = bridge_factory() if callable(bridge_factory) else None
                runtime_agent_port = RuntimeBackedAgentPort(
                    self._gateway,
                    identity,
                    task_id,
                    preset_id=preset_id,
                    research_depth=research_depth,
                    selection=selection,
                    role_model_defaults=(
                        self._gateway.multi_agent_role_model_selections_for(identity, preset_id)
                        if hasattr(self._gateway, "multi_agent_role_model_selections_for") else {}
                    ),
                    role_instructions=(
                        self._gateway.multi_agent_role_instructions_for(identity, preset_id)
                        if hasattr(self._gateway, "multi_agent_role_instructions_for") else {}
                    ),
                    is_cancelled=self._tasks.is_cancelled,
                    event_sink=persistence_sink,
                    session_root=self._agent_runtime_session_root,
                    root_session_id=str(runtime_parent_session),
                    workflow_id=runtime_workflow_id,
                    tool_bridge=runtime_tool_bridge,
                    allowed_tools_by_role=_RUNTIME_ROLE_TOOLS.get(preset_id, {}),
                )
            except Exception:
                persistence_sink.close()
                raise
            entry = {
                "runtime": runtime_agent_port,
                "persistence_sink": persistence_sink,
                "preset_id": preset_id,
                "research_depth": research_depth,
                "workflow_id": runtime_workflow_id,
                "active_count": 1,
                "idle_timer": None,
            }
            self._task_runtimes[key] = entry
            return entry

    @staticmethod
    def _close_runtime_entry(entry: Mapping[str, Any], *, reason: str) -> None:
        timer = entry.get("idle_timer")
        if timer is not None:
            timer.cancel()
        runtime = entry.get("runtime")
        sink = entry.get("persistence_sink")
        try:
            close = getattr(runtime, "close", None)
            if callable(close):
                close()
        finally:
            close_sink = getattr(sink, "close", None)
            if callable(close_sink):
                close_sink()

    def _release_task_runtime(self, identity: SessionIdentity, task_id: str, entry: Mapping[str, Any]) -> None:
        key = self._runtime_task_key(identity, task_id)
        with self._runtime_lock:
            current = self._task_runtimes.get(key)
            if current is not entry:
                return
            if getattr(current.get("runtime"), "closed", False):
                self._task_runtimes.pop(key, None)
                self._close_runtime_entry(current, reason="runtime_closed")
                return
            current["active_count"] = max(0, int(current.get("active_count", 1)) - 1)
            if current["active_count"]:
                return
            workflow_id = str(current.get("workflow_id", ""))
            timer = Timer(
                self._runtime_idle_seconds,
                self._expire_task_runtime,
                args=(key, workflow_id),
            )
            timer.daemon = True
            current["idle_timer"] = timer
            timer.start()

    def _expire_task_runtime(self, key: tuple[str, str, str], workflow_id: str) -> None:
        with self._runtime_lock:
            entry = self._task_runtimes.get(key)
            if (
                entry is None
                or str(entry.get("workflow_id", "")) != workflow_id
                or int(entry.get("active_count", 0)) != 0
            ):
                return
            self._task_runtimes.pop(key, None)
        self._close_runtime_entry(entry, reason="idle_timeout")

    def close_task_runtime(
        self,
        identity: SessionIdentity,
        task_id: str,
        reason: str = "task_closed",
    ) -> Mapping[str, Any]:
        key = self._runtime_task_key(identity, task_id)
        with self._runtime_lock:
            entry = self._task_runtimes.pop(key, None)
        if entry is None:
            return {"status": "not_found", "task_id": str(task_id)}
        self._close_runtime_entry(entry, reason=str(reason)[:120])
        return {"status": "closed", "task_id": str(task_id), "workflow_id": entry.get("workflow_id")}

    def cancel_task_runtime(
        self,
        identity: SessionIdentity,
        task_id: str,
        reason: str = "task_cancelled",
    ) -> Mapping[str, Any]:
        key = self._runtime_task_key(identity, task_id)
        with self._runtime_lock:
            entry = self._task_runtimes.get(key)
        if entry is None:
            return {"status": "not_found", "task_id": str(task_id)}
        runtime = entry.get("runtime")
        controller = getattr(runtime, "controller", None)
        cancel = getattr(controller, "cancel", None)
        if not callable(cancel):
            cancel = getattr(runtime, "cancel", None)
        if not callable(cancel):
            raise ValidationError("Agent Runtime缺少Task取消入口")
        result = cancel(str(reason)[:120])
        return dict(result) if isinstance(result, Mapping) else {"status": "cancelled"}

    def close_all_runtimes(self) -> Mapping[str, Any]:
        with self._runtime_lock:
            entries = tuple(self._task_runtimes.values())
            self._task_runtimes.clear()
        failures: list[str] = []
        for entry in entries:
            try:
                self._close_runtime_entry(entry, reason="all_runtimes_closed")
            except Exception as error:
                failures.append(f"{type(error).__name__}:{error}")
        return {"status": "closed" if not failures else "partial", "closed_count": len(entries), "failures": failures}

    def close(self) -> Mapping[str, Any]:
        """Close every Task-scoped runtime when the adapter itself is torn down."""

        return self.close_all_runtimes()

    def run_fixed(
        self, identity: SessionIdentity, task_id: str, prompt: str, arguments: Mapping[str, Any], *,
        selection: ModelSelection | None = None, execution_ids: Mapping[str, str] | None = None,
        research_context: str = "",
        execution_settings: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]:
        # The Host captures this at turn start. Never reread another task's
        # composer choice after the model has spent time researching.
        frozen = dict(execution_settings or {})
        gateway = getattr(self, "_gateway", None)
        result = dict(self._run_fixed_internal(
            identity, task_id, prompt, arguments, selection=selection, execution_ids=execution_ids,
            research_context=research_context,
            research_depth=frozen.get("research_depth") or (gateway.research_depth_for(identity) if hasattr(gateway, "research_depth_for") else "standard"),
            execution_settings=frozen,
        ))
        recommendation = result.get("recommendation_set")
        candidates = recommendation.get("candidates") if isinstance(recommendation, Mapping) else None
        status = str(recommendation.get("status", "")) if isinstance(recommendation, Mapping) else ""
        result["control"] = {
            "resume_main_agent": bool(candidates) and status in {"pending_approval", "candidate_ready", "completed"},
            "candidate_owner": "recommender",
            "delivery_owner": "main_agent",
        }
        return result

    def _run_fixed_internal(
        self, identity: SessionIdentity, task_id: str, prompt: str, arguments: Mapping[str, Any], *,
        selection: ModelSelection | None = None, execution_ids: Mapping[str, str] | None = None,
        research_context: str = "",
        research_depth: str = "standard",
        execution_settings: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]:
        frozen = dict(execution_settings or {})
        task = self._tasks.get(identity, task_id)
        catalog_version = str(self._registry.manifest["catalog_version"])
        messages = task.get("messages", [])
        history = list(messages) if isinstance(messages, list) else []
        if not history or not _same_pending_user_turn(history[-1], prompt):
            history.append({"role": "user", "content": str(prompt), "status": "pending_model"})
        confirmed_constraints = merge_confirmed_constraints({}, history)
        mode, inherited_count = _recommendation_turn_preferences(
            history, frozen.get("mode") or getattr(self._gateway, "recommendation_execution_mode_for", lambda _: "single")(identity),
        )
        preset_id = (frozen.get("preset_id") or _saved_recommendation_preset(self._gateway, identity, arguments)) if mode == "multi" else "sequential-deliberation"

        try:
            pending = self._tasks.pending_recommendation(identity, task_id)
        except ValidationError:
            if not _starts_new_recommendation(prompt):
                return _confirmation_unavailable(task_id, catalog_version)
            pending = None
        previous_pending = pending
        if isinstance(pending, Mapping) and pending.get("preset_id") != preset_id:
            pending = None
        if _pending_request_changed(prompt, pending):
            pending = None
        approved_candidate_ids = _selected_candidate_ids(prompt, arguments, pending)
        if (
            isinstance(pending, Mapping)
            and pending.get("status") == "pending_approval"
            and not approved_candidate_ids
            and _has_candidate_selection_intent(prompt, pending)
        ):
            return {
                "status": "needs_input",
                "message": "未能识别要批准的候选。请按候选序号、candidate_id或产品名称重新选择。",
            }
        if isinstance(pending, Mapping) and approved_candidate_ids:
            approved = self._tasks.approve_pending_recommendation(
                identity, task_id, approved_candidate_ids=list(approved_candidate_ids),
            )
            if approved is None:
                return _confirmation_unavailable(task_id, catalog_version, pending)
            execution = self._tools.execute_confirmed_recommendation(identity, task_id, approved)
            return {
                "route": {"fixed_recommendation_workflow": True, "route": "recommendation"},
                "recommendation_set": _continuation_recommendation_set(
                    task_id, catalog_version, approved,
                    status="completed" if execution.get("status") == "completed" else "candidate_ready",
                    candidate_status="approved",
                    analysis_status=str(execution.get("analysis_status", "not_started")),
                    delivery_status=str(execution.get("delivery_status", "not_requested")),
                ),
                "execution": execution,
                "next_step": str(execution.get("next_step") or "已按最新产品规则编译并执行已确认候选。"),
            }
        # Selection of an existing candidate has already returned above.
        # Any actual new research invalidates only the old actionable selection.
        if previous_pending is not None:
            self._tasks.retire_pending_recommendation(identity, task_id)
        requested_outputs = _requested_outputs(arguments, confirmed_constraints)
        requested_candidate_count = _requested_candidate_count_argument(arguments)
        if requested_candidate_count is None:
            requested_candidate_count = inherited_count
        case_constraints = dict(confirmed_constraints)
        if requested_candidate_count is not None:
            case_constraints["_requested_candidate_count"] = requested_candidate_count
        case = RecommendationCase(
            analysis_case_id=f"chat-{task_id}",
            task_id=task_id,
            tenant_id=identity.tenant_id,
            prompt=_recommendation_research_prompt(history, prompt),
            catalog_version=catalog_version,
            run_id=f"recommend-{uuid4().hex}",
            requested_outputs=requested_outputs,
            audience=identity.audience,
            conversation_ref=f"task:{task_id}",
            confirmed_constraints=case_constraints,
            research_context=research_context,
            research_depth=research_depth,
        )
        if mode == "multi" and self._agent_runtime_mode == "disabled":
            raise UnavailableCapabilityError(
                "Recommender多智能体运行时",
                "当前App未启用Agent Runtime，不能以Legacy单Agent替代所选多智能体预设。",
            )
        preset = resolve_recommendation_preset(preset_id)
        lifecycle_projection = LifecycleProjection()
        request_id = str((execution_ids or {}).get("request_id") or "").strip() or None
        visible_event_sink = (
            lambda event_type, status, summary: self._tasks.append_visible_process_event(
                identity, task_id, request_id, event_type, status, summary,
            )
            if request_id is not None
            else None
        )
        legacy_agent_port = SingleAgentRecommendationPort(self._gateway, identity, task_id, selection, is_cancelled=self._tasks.is_cancelled, progress=visible_event_sink) if mode == "single" else AppAgentPort(
            self._gateway,
            identity,
            task_id,
            selection,
            preset_id=preset_id,
            is_cancelled=self._tasks.is_cancelled,
            lifecycle_projection=lifecycle_projection,
            task_service=self._tasks,
            concurrency_gate=self._concurrency_gate,
            execution_ids=execution_ids,
            settlement_registry=self._settlement_registry,
        )
        agent_port: AgentPort = legacy_agent_port
        runtime_entry: Mapping[str, Any] | None = None
        runtime_agent_port: RuntimeBackedAgentPort | None = None
        legacy_closed = False
        if mode == "multi" and self._agent_runtime_mode in {"shadow", "active"}:
            try:
                runtime_entry = self._get_or_create_task_runtime(
                    identity,
                    task_id,
                    preset_id=preset_id,
                    research_depth=case.research_depth,
                    selection=selection,
                    execution_ids=execution_ids,
                )
            except Exception as error:
                if self._agent_runtime_mode == "active":
                    legacy_agent_port.close()
                    raise
                parent_session = self._tasks.conversation_session_id(identity, task_id)
                self._tasks.session_event_log.ensure_session(parent_session, kind="conversation")
                self._tasks.session_event_log.append(
                    parent_session,
                    "runtime.shadow_failure",
                    {"error_type": type(error).__name__},
                    event_id=f"runtime-shadow-failure:{uuid4().hex}",
                    ignorable=True,
                )
                runtime_entry = None
            else:
                runtime_agent_port = runtime_entry["runtime"]
                if self._agent_runtime_mode == "active":
                    legacy_agent_port.close()
                    legacy_closed = True
                    agent_port = runtime_agent_port
                else:
                    agent_port = ShadowRuntimeAgentPort(legacy_agent_port, runtime_agent_port)
        review_policy_for = getattr(self._gateway, "multi_agent_review_policy_for", None)
        review_policy_id = (
            str(review_policy_for(identity)).strip().lower()
            if callable(review_policy_for) else "standard-review"
        )
        tool_port = AppToolPort(self._tools, identity, task_id, visible_event_sink=visible_event_sink)
        service = RecommenderService(
            agent_port=agent_port,
            knowledge_port=AppKnowledgePort(self._registry.capability_root, catalog_version),
            tool_port=tool_port,
            config=RecommenderConfig(
                agent_mode=mode,
                multi_agent_preset=preset_id,
            ),
            review_policy_id=review_policy_id,
        )
        workflow = str(arguments.get("workflow", "recommendation")).strip().lower()
        try:
            result = service.recommend_fixed(case, workflow=workflow)
        finally:
            # RuntimeBackedAgentPort is Task-scoped and is closed only by the
            # lifecycle methods below. The authoritative legacy port remains
            # request-scoped, including in shadow mode.
            if runtime_entry is None:
                agent_port.close()
            elif not legacy_closed:
                legacy_agent_port.close()
            if runtime_entry is not None:
                self._release_task_runtime(identity, task_id, runtime_entry)
        if getattr(agent_port, "cancelled_reason", None) or self._tasks.is_cancelled(identity, task_id):
            raise ModelRequestCancelled(getattr(agent_port, "cancelled_reason", None) or "用户取消推荐")
        route = result.get("route", {})
        if not isinstance(route, Mapping) or route.get("fixed_recommendation_workflow") is not True:
            raise ValidationError("App内Recommender只允许固定推荐Workflow，不允许freeform")
        if "freeform" in result:
            raise ValidationError("App内Recommender不得返回freeform")
        recommendation = result.get("recommendation_set")
        if isinstance(recommendation, Mapping) and recommendation.get("status") == "unavailable":
            if tool_port.market_data_unavailable:
                recommendation = {**recommendation, "market_data_unavailable": True}
                result = {**result, "recommendation_set": recommendation}
            # Keep the actual validation failure for diagnosis; public wording alone
            # cannot distinguish an empty product search from a provider error.
            session_id = self._tasks.conversation_session_id(identity, task_id)
            self._tasks.session_event_log.append(
                session_id, "recommendation.failed",
                {"mode": mode, "limitations": list(recommendation.get("limitations") or ()),
                 "rejected": list(recommendation.get("rejected") or ()),
                 "failures": [event for event in recommendation.get("audit_trail", ())
                              if isinstance(event, Mapping) and event.get("status") == "failed"]},
                event_id=f"recommendation-failed:{uuid4().hex}", ignorable=True,
            )
        continuation = _pending_recommendation_state(
            recommendation,
            identity=identity,
            analysis_case_id=case.analysis_case_id,
            confirmed_constraints=confirmed_constraints,
            preset_id=preset.preset_id,
        )
        if continuation is not None:
            continuation["workflow_mode"] = str(recommendation.get("workflow_mode", "single_agent"))
            continuation["confirmed_constraints"] = _persisted_constraints(continuation["confirmed_constraints"])
            self._tasks.save_pending_recommendation(identity, task_id, continuation)
            return {
                "route": dict(route),
                "recommendation_set": dict(recommendation),
                "next_step": "候选已完成复核。用户已要求文件时，继续调用recommendation_delivery.run完成本轮交付；只有实际执行缺少必要输入时才追问。",
            }
        if _requires_exact_pending_state(recommendation):
            return _confirmation_unavailable(task_id, catalog_version)
        return dict(result)


class AppConversationToolExecutor:
    """Authenticated Host executor for current inputs, ModuleRuns and reports."""

    def __init__(
        self,
        dispatcher: ToolDispatcher,
        registry: PageRegistry,
        results: ResultStore | None = None,
        tasks: TaskService | None = None,
    ) -> None:
        self._dispatcher = dispatcher
        self._registry = registry
        self._results = results
        self._tasks = tasks
        self._recommender: RecommenderAdapter | None = None

    def draft_product_identities(self, identity, task_id, product_ids):
        """Resolve document labels without compiling contracts or saving candidates."""
        from ..errors import UserActionError
        self._tasks.get(identity, task_id)
        self._registry.assert_execution_integrity()
        products = _load_capability_registry(self._registry.capability_root)['products']
        identities = []
        for product_id in product_ids:
            product = products.get(product_id)
            product_identity = product.get('identity') if isinstance(product, Mapping) else None
            if not isinstance(product_identity, Mapping):
                raise UserActionError('draft_product_selection_invalid', '报告包含不在当前目录中的产品编号。',
                                      next_step='用knowledger_search核对并更正product_ids；不要凭名称或正文猜编号，不要启动计算。')
            identities.append({'product_id': product_id,
                               'product_name': str(product_identity.get('name_zh') or product_id)})
        return identities

    def bind_recommender(self, recommender: RecommenderAdapter) -> None:
        self._recommender = recommender

    def runtime_tool_bridge(self) -> RuntimeToolBridge:
        """Build the task-bound read-only bridge used by runtime Child Sessions.

        Child sessions may search the current product directory. Contract
        compilation, candidate evaluation and fact verification remain in the
        authenticated Host after the role returns its structured proposal.
        """

        def search_handler(
            identity: SessionIdentity,
            task_id: str,
            payload: Mapping[str, Any],
            _connection: object,
        ) -> Mapping[str, Any]:
            del identity, task_id
            query = payload.get("query", "")
            queries = payload.get("queries", [query])
            if isinstance(queries, (str, bytes)) or not isinstance(queries, Sequence):
                queries = [query]
            return AppKnowledgePort(
                self._registry.capability_root,
                str(self._registry.manifest["catalog_version"]),
            ).search({
                "catalog_version": str(self._registry.manifest["catalog_version"]),
                "queries": [str(item) for item in queries],
            })

        return RuntimeToolBridge(
            task_service=self._tasks,
            search_handler=search_handler,
        )

    def recommend(self, identity, task_id, research_context, *, selection=None, execution_ids=None, execution_settings=None):
        if self._recommender is None:
            raise ValidationError("RecommenderAdapter未绑定")
        messages = self._tasks.get(identity, task_id).get("messages", [])
        # Keep turn boundaries: joining old user turns loses the question
        # answered by a bare "10" and can replay an obsolete path count.
        user_request = next((
            str(row.get("content", "")) for row in reversed(messages)
            if isinstance(row, Mapping) and row.get("role") == "user"
        ), "")
        if not user_request.strip():
            raise ValidationError("当前对话没有可用的用户推荐请求")
        return self._recommender.run_fixed(
            identity, task_id, user_request, {}, selection=selection,
            execution_ids=execution_ids, research_context=research_context,
            execution_settings=execution_settings,
        )

    def call(self, identity: SessionIdentity, task_id: str, name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        if name in {"reporter.run", "reporter.create_document", "recommendation_delivery.run"} and self._tasks is not None:
            from ..report_delivery import delivery_discussion_only
            messages = self._tasks.get(identity, task_id).get("messages", [])
            latest = next((str(row.get("content", "")) for row in reversed(messages) if row.get("role") == "user"), "")
            if delivery_discussion_only(latest):
                raise ValidationError("本轮是在询问报告或代码，没有要求生成文件。")
        if name == "task.position_size":
            from ..authorization.policy import AuthorizationPolicy
            AuthorizationPolicy().require(identity.role, "conversation.tool.run")
            if self._tasks is None or set(arguments).difference({"position_size"}):
                raise ValidationError("名义本金工具只接受当前任务的position_size设置")
            if "position_size" in arguments:
                AuthorizationPolicy().require(identity.role, "conversation.write")
                self._tasks.set_position_size(identity, task_id, arguments["position_size"])
            setting = self._tasks.position_size(identity, task_id)
            return {"status": "succeeded", "message": "当前任务已采用保存的名义规模。" if setting else "当前任务已清空名义规模，仅保留原口径。"}
        if name == "reporter.create_document":
            return self.report_delivery.create_document(identity, task_id, arguments)
        if name == "recommendation_delivery.run":
            return self._run_pending_recommendation_delivery(identity, task_id, arguments)
        module, action = _tool_name(name)
        if any(key in arguments for key in ("action", "task_id", "tenant_id", "principal_id", "session_id", "host_context", "capability_token")):
            raise ValidationError("OptChat工具参数不得覆盖App路由或身份字段")
        if any(key in arguments for key in ("candidate", "module_inputs", "compile_policy")):
            if module not in {"payoffer", "pricer", "backtester"} or action != "run":
                raise ValidationError("推荐确认输入只允许调用计算模块run")
            return self._execute_confirmed_module_request(identity, task_id, module, arguments)
        if module == "knowledger" and action == "search":
            return AppKnowledgePort(self._registry.capability_root, str(self._registry.manifest["catalog_version"])).search({
                "catalog_version": str(self._registry.manifest["catalog_version"]),
                "queries": arguments.get("queries", [arguments.get("query", "")]),
            })
        if module == "recommender" and action == "run":
            if self._recommender is None:
                raise ValidationError("RecommenderAdapter未绑定")
            return self.recommend(identity, task_id, str(arguments.get("prompt", "")))
        if module == "reporter" and action == "run":
            from ..report_delivery import existing_results_only
            messages = self._tasks.get(identity, task_id).get("messages", []) if self._tasks else []
            expected = self._turn_report_request(identity, task_id, messages)
            if expected and not expected['export_only'] and not expected['multiple']:
                requested_format = str(arguments.get("format") or "").lower()
                selected_format = requested_format if requested_format in expected.get("formats", [expected["format"]]) else expected["format"]
                if expected['template'].startswith('multi') and "candidate_ids" not in arguments:
                    from modules.recommender.interaction import named_comparison_product_ids
                    latest = messages[-1]["content"]
                    scope = _recommendation_research_prompt(messages, latest)
                    named = named_comparison_product_ids(scope)
                    if named:
                        arguments = {**arguments, "product_ids": list(named)}
                arguments = {**arguments, "kind":expected['template'].removeprefix('multi'), "format":selected_format, "delivery_mode":"comparison" if expected['template'].startswith('multi') else "single"}
            export_format = str(arguments.get("format") or "html").lower()
            if export_format not in {"html", "pdf", "docx"}:
                raise ValidationError("报告格式应为HTML、PDF或Word")
            arguments = {**arguments, "format": "html"}
            selection_options = {}
            if expected:
                prompt = expected.get("source_message") or messages[-1]["content"]
                if existing_results_only(prompt) and re.search(r"本轮|之前的合同不要|只用刚才", prompt):
                    selection_options["direct_turn"] = (messages, prompt)
            prepared = self._prepare_report(
                identity,
                task_id,
                arguments,
                **selection_options,
            )
            if prepared.get("status") == "needs_input":
                return prepared
            response = self._dispatch(identity, task_id, name, module, prepared)
            result = _with_report_delivery(response, prepared, excluded=self._excluded_research_modules(identity, task_id, for_report=True))
            if result.get("status") in {"succeeded", "completed", "partial"}:
                report_id = prepared["selection"]["report_run_id"]
                return self._export_report(identity, task_id, report_id, export_format, result)
            return result
        else:
            payload = {**dict(arguments), "action": action, "task_id": task_id}
        return self._dispatch(identity, task_id, name, module, payload)

    def _execute_confirmed_module_request(
        self,
        identity: SessionIdentity,
        task_id: str,
        module: str,
        arguments: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Expand the Recommender port envelope through the shared Host compiler path."""

        if set(arguments) != {"candidate", "module_inputs", "compile_policy"}:
            raise ValidationError("推荐确认输入必须包含candidate、module_inputs和compile_policy")
        if arguments["compile_policy"] != "latest_optionreg_at_confirmation":
            raise ValidationError("推荐确认必须按最新OptionReg编译当前输入")
        candidate = arguments["candidate"]
        supplied = arguments["module_inputs"]
        if not isinstance(candidate, Mapping) or not isinstance(supplied, Mapping):
            raise ValidationError("推荐确认candidate和module_inputs必须为对象")
        if set(candidate) != {"candidate_id", "product_id", "rule_revision", "underlyings", "current_inputs"}:
            raise ValidationError("推荐确认candidate字段无效")
        current_inputs = candidate["current_inputs"]
        if not isinstance(current_inputs, Mapping) or "module_inputs" in current_inputs:
            raise ValidationError("推荐确认current_inputs无效或重复提供module_inputs")
        constraints = current_inputs.get("confirmed_constraints", {})
        if not isinstance(constraints, Mapping):
            raise ValidationError("推荐确认confirmed_constraints必须为对象")
        pending = {
            "approved_candidate_ids": [_identifier(candidate["candidate_id"], "candidate_id")],
            "candidates": [{
                **dict(candidate),
                "current_inputs": {**dict(current_inputs), "module_inputs": {module: dict(supplied)}},
            }],
            "requested_outputs": [module],
            "confirmed_constraints": dict(constraints),
        }
        execution = self.execute_confirmed_recommendation(identity, task_id, pending)
        if execution.get("status") == "needs_input":
            raise RecommendationInputRequired("path_count", str(execution.get("next_step", "请明确Monte Carlo路径数。")))
        rows = execution.get("executions", ())
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], Mapping):
            raise ValidationError("推荐确认执行未返回当前候选结果")
        modules = rows[0].get("modules", {})
        response = modules.get(module) if isinstance(modules, Mapping) else None
        if not isinstance(response, Mapping):
            raise ValidationError("推荐确认执行未返回请求模块结果")
        return dict(response)

    def execute_confirmed_recommendation(
        self,
        identity: SessionIdentity,
        task_id: str,
        pending: Mapping[str, Any],
        *,
        completed_modules: Mapping[str, Sequence[str]] | None = None,
        analysis_case_ids: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Preflight all candidates, then run only their missing modules."""

        approved_ids = _approved_candidate_ids(pending)
        candidates = pending.get("candidates")
        if not approved_ids or isinstance(candidates, (str, bytes)) or not isinstance(candidates, Sequence):
            raise ValidationError("已确认推荐缺少当前候选输入")
        candidate_index = {
            str(item.get("candidate_id", "")).strip(): item
            for item in candidates
            if isinstance(item, Mapping)
        }
        registry = _load_capability_registry(self._registry.capability_root)
        products = registry.get("products")
        if not isinstance(products, Mapping):
            raise ValidationError("最新OptionReg不可用")
        requested = {str(item).strip().lower() for item in pending.get("requested_outputs", ())}
        excluded = self._excluded_research_modules(identity, task_id)
        modules = tuple(module for module in _confirmed_execution_modules(requested) if module not in excluded)
        executions: list[dict[str, Any]] = []
        prepared_candidates: list[dict[str, Any]] = []
        overall = "completed"
        analysis_case_id = str(pending.get("analysis_case_id") or f"recommendation-{uuid4().hex[:24]}")
        for candidate_id in approved_ids:
            candidate = candidate_index.get(candidate_id)
            if not isinstance(candidate, Mapping):
                raise ValidationError("已确认candidate_id不属于当前候选")
            product_id = _identifier(candidate.get("product_id"), "product_id")
            product = products.get(product_id)
            identity_row = product.get("identity") if isinstance(product, Mapping) else None
            current_revision = identity_row.get("rule_revision") if isinstance(identity_row, Mapping) else None
            revision = candidate.get("rule_revision")
            if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
                raise ValidationError("候选缺少rule_revision")
            if current_revision != revision:
                raise ValidationError("候选产品规则已更新，请重新推荐后确认")
            raw_underlyings = candidate.get("underlyings", ())
            if isinstance(raw_underlyings, (str, bytes)) or not isinstance(raw_underlyings, Sequence):
                raise ValidationError("候选underlyings必须为数组")
            if any(not isinstance(item, str) or not item.strip() for item in raw_underlyings):
                raise ValidationError("候选underlyings必须为非空标的代码")
            underlyings = [item.strip() for item in raw_underlyings]
            if len(underlyings) != len(set(underlyings)):
                raise ValidationError("候选underlyings不得重复")
            current_inputs = candidate.get("current_inputs")
            if not underlyings or not isinstance(current_inputs, Mapping):
                raise ValidationError("已确认候选缺少当前输入")
            term_overrides = current_inputs.get("term_overrides", {})
            module_inputs = current_inputs.get("module_inputs", {})
            if not isinstance(term_overrides, Mapping) or not isinstance(module_inputs, Mapping):
                raise ValidationError("已确认候选当前输入无效")
            confirmed_terms = {
                **confirmed_term_overrides(current_inputs.get("confirmed_constraints", {}), product_id=product_id, registry=registry),
                **confirmed_term_overrides(pending.get("confirmed_constraints", {}), product_id=product_id, registry=registry),
            }
            term_overrides = _product_term_overrides(product, term_overrides, confirmed_terms)
            finished = set((completed_modules or {}).get(candidate_id, ()))
            if finished.difference({"payoffer", "pricer", "backtester"}):
                raise ValidationError("已完成模块标识无效")
            candidate_modules = [module for module in modules if module not in finished]
            pricing = None
            if "pricer" in candidate_modules:
                pricer_inputs = module_inputs.get("pricer", {})
                if not isinstance(pricer_inputs, Mapping):
                    raise ValidationError("pricer当前输入必须为对象")
                confirmed = merge_confirmed_constraints(current_inputs.get("confirmed_constraints", {}), ())
                pending_terms = merge_confirmed_constraints(pending.get("confirmed_constraints", {}), ())
                if "hv_window" in pending_terms:
                    confirmed.pop("volatility_override", None)
                elif "volatility_override" in pending_terms:
                    confirmed.pop("hv_window", None)
                confirmed.update(pending_terms)
                pricing = pricer_inputs.get("pricing_config")
                if not isinstance(pricing, Mapping):
                    pricing = _pricing_config_for_resolved_contract(product, confirmed)
                if isinstance(pricing, Mapping):
                    # User-confirmed assumptions override role suggestions and
                    # engine defaults on every candidate and delivery path.
                    pricing = apply_pricing_assumptions(pricing, confirmed)
                    methods = product.get("terms", {}).get("pricing_methods", ())
                    if pricing.get("model_method") not in methods:
                        raise ValidationError("候选定价方法不适用于当前产品，不能静默替换")
                if isinstance(pricing, Mapping) and pricing.get("model_method") == "monte_carlo":
                    if confirmed.get("path_count") is not None:
                        pricing = {**pricing, "path_count": confirmed["path_count"]}
                path_count = pricing.get("path_count") if isinstance(pricing, Mapping) else None
                missing_mc_paths = isinstance(pricing, Mapping) and pricing.get("model_method") == "monte_carlo" and (
                    isinstance(path_count, bool) or not isinstance(path_count, int) or path_count <= 0
                )
                if pricing is None or missing_mc_paths:
                    return {
                        "status": "needs_input", "analysis_status": "not_started",
                        "delivery_status": "pending", "executions": executions,
                        "next_step": "该候选需要Monte Carlo估值，请先明确路径数。",
                    }
            module_payloads: dict[str, dict[str, Any]] = {}
            for module in candidate_modules:
                supplied = module_inputs.get(module, {})
                if not isinstance(supplied, Mapping):
                    raise ValidationError(f"{module}当前输入必须为对象")
                reserved = {
                    "action", "task_id", "tenant_id", "principal_id", "session_id", "host_context",
                    "capability_token", "analysis_case_id", "candidate_id", "product_id", "rule_revision",
                    "catalog_version", "resolved_contract", "term_overrides",
                }
                if reserved.intersection(supplied):
                    raise ValidationError(f"{module}当前输入不得覆盖App路由或已确认候选条款")
                payload: dict[str, Any] = {
                    **dict(supplied),
                    "action": "run",
                    "task_id": task_id,
                    "product_id": product_id,
                    "term_overrides": dict(term_overrides),
                }
                if module == "payoffer":
                    if "identity" in supplied:
                        raise ValidationError("Payoffer只接受产品和收益结构条款，不接受identity")
                else:
                    supplied_identity = supplied.get("identity", {})
                    if not isinstance(supplied_identity, Mapping):
                        raise ValidationError(f"{module}当前identity必须为对象")
                    if supplied_identity.get("underlyings", underlyings) != underlyings:
                        raise ValidationError(f"{module}当前输入不得覆盖已确认underlyings")
                    payload["identity"] = {**dict(supplied_identity), "underlyings": underlyings}
                if module == "pricer":
                    payload["pricing_config"] = dict(pricing)
                    if confirmed.get("market_data_asset_id"):
                        payload["market_data_asset_id"] = confirmed["market_data_asset_id"]
                        payload.pop("market_data_refs", None)
                elif module == "backtester":
                    constraints = {**current_inputs.get("confirmed_constraints", {}),
                                   **pending.get("confirmed_constraints", {})}
                    window = constraints.get("backtest_range", {})
                    config = payload.get("backtest_config", {})
                    if not isinstance(config, Mapping):
                        raise ValidationError("backtest_config必须为对象")
                    payload["backtest_config"] = {**dict(config), **dict(window), **constraints.get("backtest_config", {})}
                module_payloads[module] = payload
            prepared_candidates.append({
                "candidate_id": candidate_id, "product_id": product_id,
                "rule_revision": current_revision, "module_payloads": module_payloads,
            })

        # Validate the entire selected batch before any calculation can commit a Run.
        for prepared in prepared_candidates:
            candidate_id = prepared["candidate_id"]
            product_id = prepared["product_id"]
            current_revision = prepared["rule_revision"]
            module_results: dict[str, Any] = {}
            for module, payload in prepared["module_payloads"].items():
                try:
                    response = self._dispatch(
                        identity, task_id, f"{module}.run", module, payload,
                        binding={
                            "analysis_case_id": (analysis_case_ids or {}).get(candidate_id, analysis_case_id),
                            "candidate_id": candidate_id,
                            "product_id": product_id,
                            "rule_revision": current_revision,
                        },
                    )
                except (AuthorizationError, UnavailableCapabilityError, UserActionError, ValidationError) as error:
                    overall = "partial"
                    module_results[module] = {"status": "failed", "message": str(error)}
                    if isinstance(error, (UserActionError, UnavailableCapabilityError)):
                        module_results[module].update({
                            "failure_code": error.code if isinstance(error, UserActionError) else error.failure_code,
                            "message": error.message or str(error),
                            "stage": error.stage, "next_step": error.next_step,
                        })
                else:
                    module_results[module] = response
                    if _normalized_module_status(response) != "succeeded":
                        overall = "partial"
            executions.append({
                "candidate_id": candidate_id,
                "product_id": product_id,
                "rule_revision": current_revision,
                "modules": module_results,
            })
        return {
            "status": overall,
            "analysis_status": "completed" if overall == "completed" else "partial",
            "delivery_status": "not_requested",
            "executions": executions,
            "next_step": "已按最新OptionReg完成候选计算。" if overall == "completed" else "部分候选计算未完成，请查看模块结果。",
        }

    def evaluate_current_recommendation_candidate(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        candidate: Mapping[str, Any],
        confirmed_constraints: Mapping[str, Any],
        modules: Sequence[str],
        term_overrides: Mapping[str, Any],
        round_no: int,
    ) -> dict[str, Any]:
        """Evaluate one current candidate; every call compiles latest OptionReg."""

        candidate_id = _identifier(candidate.get("candidate_id"), "candidate_id")
        product_id = _identifier(candidate.get("product_id"), "product_id")
        rule_revision = candidate.get("rule_revision")
        if isinstance(rule_revision, bool) or not isinstance(rule_revision, int) or rule_revision < 1:
            raise ValidationError("候选缺少rule_revision")
        if not isinstance(modules, (list, tuple)) or any(not isinstance(item, str) for item in modules):
            raise ValidationError("候选评估modules必须为模块名称数组")
        requested_modules = tuple(modules)
        if not requested_modules or len(requested_modules) != len(set(requested_modules)) or any(
            item not in EVALUATION_MODULES for item in requested_modules
        ):
            raise ValidationError("候选评估模块无效")
        if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
            raise ValidationError("候选评估轮次无效")
        current_inputs = candidate.get("current_inputs")
        if not isinstance(current_inputs, Mapping):
            current_inputs = {}
        merged_inputs = dict(current_inputs)
        merged_inputs["term_overrides"] = dict(term_overrides)
        snapshot = {
            "candidate_id": candidate_id,
            "product_id": product_id,
            "rule_revision": rule_revision,
            "product_name": str(candidate.get("product_name", "")),
            "underlyings": list(candidate.get("underlyings", ())),
            "library_status": "ready",
            "current_inputs": merged_inputs,
            "module_run_refs": [],
            "public_projection": {
                "reason": "当前候选计算",
                "suitable_for": [],
                "not_suitable_for": [],
                "main_risks": [],
                "key_terms": [],
            },
        }
        output_alias = {"payoffer": "payoff", "pricer": "pricing", "backtester": "backtest"}
        pending = {
            "approved_candidate_ids": [candidate_id],
            "candidates": [snapshot],
            "requested_outputs": [output_alias[item] for item in requested_modules],
            "confirmed_constraints": dict(confirmed_constraints),
        }
        # Compile the same effective terms as execution, including explicit
        # user assignments. Do not let a stable candidate ID prove a stale Run.
        from runtime.contracts.contract_api import ContractResolutionError, resolve_structural_payoff_contract
        registry = _load_capability_registry(self._registry.capability_root)
        product = registry["products"].get(product_id)
        if not isinstance(product, Mapping):
            raise ValidationError("当前候选产品不属于最新OptionReg")
        confirmed_terms = {
            **confirmed_term_overrides(current_inputs.get("confirmed_constraints", {}), product_id=product_id, registry=registry),
            **confirmed_term_overrides(confirmed_constraints, product_id=product_id, registry=registry),
        }
        effective_terms = _product_term_overrides(product, term_overrides, confirmed_terms)
        try:
            expected_contract = resolve_structural_payoff_contract(
                product_id, term_overrides=effective_terms, registry=registry,
            )
        except ContractResolutionError as error:
            raise ValidationError(f"产品{product_id}的当前候选合同条款无法验证：{error}") from error
        expected_terms = expected_contract.to_dict()["terms"]
        execution = self.execute_confirmed_recommendation(identity, task_id, pending)
        rows = execution.get("executions", ())
        row = rows[0] if isinstance(rows, list) and rows else {}
        module_results = row.get("modules", {}) if isinstance(row, Mapping) else {}
        statuses: dict[str, str] = {}
        run_refs: list[dict[str, Any]] = []
        facts: dict[str, Mapping[str, Any]] = {}
        summaries: dict[str, Mapping[str, Any]] = {}
        failures = {}
        verified_research_facts = {}
        for module in requested_modules:
            response = module_results.get(module, {}) if isinstance(module_results, Mapping) else {}
            statuses[module] = _normalized_module_status(response) if isinstance(response, Mapping) else "failed"
            if statuses[module] not in {"succeeded", "partial"}:
                failures[module] = {field: response[field] for field in ("message", "failure_code", "stage", "next_step") if field in response}
            raw_ref = response.get("module_run_ref") if isinstance(response, Mapping) else None
            if isinstance(raw_ref, Mapping):
                reference = {field: raw_ref.get(field) for field in _MODULE_RUN_REF_FIELDS}
                try:
                    validated_ref = ModuleRunRef(**reference)
                except (TypeError, ValueError) as error:
                    raise ValidationError("候选评估返回无效ModuleRunRef") from error
                if (
                    validated_ref.module != module or validated_ref.tenant_id != identity.tenant_id
                    or validated_ref.task_id != task_id
                ):
                    raise ValidationError("候选评估ModuleRunRef不属于本次任务和模块")
                run_refs.append(reference)
                if self._results is not None:
                    summary = self._results.verified_fact_summary(
                        identity, reference, research_context=confirmed_constraints,
                        expected_binding={
                            "candidate_id": candidate_id, "product_id": product_id, "rule_revision": rule_revision,
                        },
                        expected_contract_terms=expected_terms,
                        # Payoffer uses normalized S1/S2 coordinates; numerical
                        # modules must prove the actual assets in their order.
                        expected_underlyings=snapshot["underlyings"] if module != "payoffer" else None,
                    )
                    if isinstance(summary.get("research_facts"), Mapping):
                        verified_research_facts = dict(summary["research_facts"])
                    if isinstance(summary.get("payoff_summary"), Mapping):
                        summaries[module] = dict(summary["payoff_summary"])
                    for collection, source in (("facts", module), ("contract_term_facts", "contract_terms")):
                        for fact in summary.get(collection, ()):
                            if not isinstance(fact, Mapping) or not str(fact.get("metric", "")).strip():
                                continue
                            if collection == "contract_term_facts" and fact.get("source") != "contract_terms":
                                raise ValidationError("合同条款事实缺少contract_terms来源")
                            facts[str(fact["metric"])] = {
                                "value": fact.get("value"), "unit": fact.get("unit"),
                                "fact_ref": fact.get("fact_ref"), "source": source,
                                **{key: fact[key] for key in ("value_encoding", "evidence", "source_unit") if key in fact},
                            }
        return {
            "status": execution.get("status", "partial"),
            "candidate_id": candidate_id,
            "product_id": product_id,
            "rule_revision": rule_revision,
            "module_run_refs": run_refs,
            "module_statuses": statuses,
            "verified_metrics": facts,
            "verified_research_facts": verified_research_facts,
            "verified_module_summaries": summaries,
            "module_failures": failures,
            "message": execution.get("next_step") or "; ".join(str(row.get("message", "模块未完成")) for row in failures.values()),
            "round_no": round_no,
        }

    def _turn_report_request(self, identity, task_id, messages):
        from ..report_delivery import delivery_request
        if not messages or messages[-1].get("role") != "user":
            return None
        latest = messages[-1].get("content")
        request = delivery_request(latest)
        if request:
            return request
        delivery = getattr(self, "report_delivery", None)
        context = delivery.request_context(identity, task_id, latest) if delivery is not None else None
        return {**context["request"], "source_message": context.get("source_message", latest)} if context else None

    def _export_report(self, identity, task_id, report_id, fmt, result):
        exported = self.report_delivery.export(identity, task_id, report_id, fmt)
        if result.get("status") == "partial" and exported.get("status") == "completed":
            notice = "报告已保存，部分分析未完成，请查看报告中的缺项说明。"
            exported.update(status="partial", text=notice)
            exported["_assistant_blocks"] = [{"type": "text", "text": notice}, *exported["_assistant_blocks"]]
        return {**exported, "delivery": {**result["delivery"], "format": exported["document"]["format"]}}

    def _run_pending_recommendation_delivery(
        self,
        identity: SessionIdentity,
        task_id: str,
        arguments: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Deliver the current recommendation without forcing unrelated calculations."""
        if set(arguments).difference({"kind", "format"}):
            raise ValidationError("推荐交付参数只允许kind或format")
        pending = self._tasks.pending_recommendation(identity, task_id) if self._tasks else None
        candidates = list((pending or {}).get("candidates") or [])
        approved_ids = _approved_candidate_ids(pending or {})
        if approved_ids:
            # Approval is an ordered subset. Keep it authoritative for every
            # report kind instead of reverting to the research/storage order.
            by_id = {candidate["candidate_id"]: candidate for candidate in candidates}
            if any(candidate_id not in by_id for candidate_id in approved_ids):
                return {"status": "needs_input", "message": "已批准候选与当前研究结果不一致，请重新确认候选。"}
            candidates = [by_id[candidate_id] for candidate_id in approved_ids]
        kind = str(arguments.get("kind") or "report")
        fmt = str(arguments.get("format") or "html")
        if kind not in {"card", "report", "quote", "multicard", "multireport"} or fmt not in {"html", "pdf", "docx"}:
            raise ValidationError("报告模板或文件格式无效")
        from ..report_delivery import required_delivery_modules, existing_results_only
        messages = self._tasks.get(identity, task_id).get("messages", [])
        latest = next((str(row.get("content", "")) for row in reversed(messages) if row.get("role") == "user"), "")
        expected = self._turn_report_request(identity, task_id, messages)
        source = (expected or {}).get("source_message", latest)
        reuse_only = existing_results_only(latest, prior=source)
        if not candidates:
            # Desk calculations are valid report sources without a recommendation.
            # Reporter retains task ownership, contract and run verification.
            if reuse_only:
                if re.search(r"这次推荐|本(?:次|轮)(?:的)?推荐", source):
                    return {"status": "needs_input", "message": "本轮没有可用的推荐结果，未使用旧合同或启动新计算。"}
                if expected and not expected["multiple"]:
                    kind = expected["template"]
                    fmt = fmt if fmt in expected.get("formats", [expected["format"]]) else expected["format"]
                from modules.recommender.interaction import named_comparison_product_ids
                comparison = named_comparison_product_ids(_recommendation_research_prompt(messages, latest))
                return self.call(identity, task_id, "reporter.run", {
                    "kind": kind.removeprefix("multi"), "format": fmt,
                    "delivery_mode": "comparison" if kind.startswith("multi") else "single",
                    **({"product_ids": list(comparison)} if kind.startswith("multi") and comparison else {}),
                })
            return {"status": "needs_input", "message": "当前没有已确认的推荐结构；请先确定结构，或明确使用本任务已有计算结果。"}
        # A reply to the MC question supplies calculation configuration, not
        # a different product. Preserve the frozen candidate and pass that reply
        # through the same parser used when a recommendation is first created.
        confirmed = dict(pending.get("confirmed_constraints") or {})
        current = merge_confirmed_constraints(confirmed, messages)
        path_count = current.get("path_count")
        paths_changed = path_count is not None and path_count != confirmed.get("path_count")
        pending = {**pending, "confirmed_constraints": current}
        backtest_requested = {**current.get("backtest_range", {}), **current.get("backtest_config", {})}
        if expected and not expected["multiple"]:
            kind = expected["template"]
            fmt = fmt if fmt in expected.get("formats", [expected["format"]]) else expected["format"]
        scope = _recommendation_research_prompt(messages, latest)
        if source != latest and source not in scope:
            scope = f"{source}\n{scope}"
        modules = required_delivery_modules(scope, kind, has_recommendation=True)
        if kind.startswith("multi"):
            named = set(current.get("comparison_product_ids", ()))
            if len(candidates) < 2 or named and {item["product_id"] for item in candidates} != named:
                if reuse_only:
                    return {"status": "needs_input", "message": "本轮推荐未包含全部指定结构，未使用旧合同、重新计算或生成对比报告。"}
                return {"status": "partial", "message": "尚未取得全部指定结构的可核验结果，不能交付完整对比报告。"}
        if modules or reuse_only:
            ordered = sorted(candidates, key=lambda item: (not bool(item.get("is_primary")), item.get("rank", 1000000)))
            selected = ordered if kind.startswith("multi") or kind == "quote" else ordered[:1]
            selected_ids = [item["candidate_id"] for item in selected]
            args = {"kind": kind.removeprefix("multi"), "format": "html", "candidate_ids": selected_ids,
                    "delivery_mode": "comparison" if kind.startswith("multi") else "single"}
            prepared = self._prepare_report(identity, task_id, args)
            aliases = {"payoffer": "payoff", "pricer": "pricing", "backtester": "backtest"}
            required = {aliases[module] for module in modules}
            selection = prepared.get("selection", {})
            bindings = _recommendation_delivery_bindings(selection, selected_ids)
            refs = {candidate_id: item["module_run_refs"] for candidate_id, item in bindings.items()}
            if reuse_only:
                if not bindings or any(not all(isinstance(item.get(module), Mapping) for module in required)
                                       for item in refs.values()):
                    return {"status": "needs_input", "message": "已保存结果缺少本次报告要求的计算，未启动新计算。"}
                result = _with_report_delivery(self._dispatch(identity, task_id, "reporter.run", "reporter", prepared),
                                               prepared, excluded=self._excluded_research_modules(identity, task_id, for_report=True))
                reference = result.get("report_run_ref", {})
                report_id = reference.get("report_run_id")
                return self._export_report(identity, task_id, report_id, fmt, result) if report_id else result
            # An old valuation cannot satisfy a newly requested MC size.
            # Other completed modules retain their original evidence bindings.
            pricing_assumptions = confirmed_pricing_assumptions(current)
            pinned_asset = current.get("market_data_asset_id")
            if paths_changed or pricing_assumptions or pinned_asset:
                refs = {candidate_id: dict(modules_by_id) for candidate_id, modules_by_id in refs.items()}
                for modules_by_id in refs.values():
                    reference = modules_by_id.get("pricing")
                    store = getattr(self, "_results", None)
                    if reference is None:
                        continue
                    matching = False
                    if store is not None:
                        frozen = json.loads(store.read_owned_module_run_file(identity, reference, "result.json"))
                        config = frozen.get("input_snapshot", {}).get("pricing_config", {})
                        snapshot = frozen.get("pricing", {}).get("market_snapshot", {})
                        matching = not _pricing_mismatches(config, snapshot, pricing_assumptions)
                        if paths_changed and config.get("model_method") != "analytical":
                            matching = matching and config.get("path_count") == path_count
                        if pinned_asset:
                            matching = matching and snapshot.get("data_ref", {}).get("data_asset_id") == pinned_asset
                    if not matching:
                        modules_by_id.pop("pricing", None)

            if backtest_requested:
                refs = {candidate_id: dict(by_module) for candidate_id, by_module in refs.items()}
                for by_module in refs.values():
                    reference = by_module.get("backtest")
                    store = getattr(self, "_results", None)
                    matching = False
                    if reference is not None and store is not None:
                        frozen = json.loads(store.read_owned_module_run_file(identity, reference, "result.json"))
                        config = frozen.get("backtest", {}).get("backtest_config", {})
                        matching = all(config.get(key) == value for key, value in backtest_requested.items())
                    if not matching:
                        by_module.pop("backtest", None)

            ready = required.issubset(selection.get("selected_modules", [])) and all(
                all(isinstance(refs.get(candidate_id, {}).get(module), Mapping) for module in required)
                for candidate_id in selected_ids)
            if not ready:
                completed = {
                    candidate_id: [module for module in modules if isinstance(refs.get(candidate_id, {}).get(aliases[module]), Mapping)]
                    for candidate_id in selected_ids
                }
                execution_pending = {**pending, "candidates": selected, "approved_candidate_ids": selected_ids,
                                     "requested_outputs": list(modules)}
                source_cases = {}
                if self._results is not None:
                    for candidate_id, item in bindings.items():
                        source = self._results.get_owned_report_source(identity, item["source_id"])
                        source_cases[candidate_id] = source["analysis_case_id"]
                execution = self.execute_confirmed_recommendation(
                    identity, task_id, execution_pending, completed_modules=completed,
                    analysis_case_ids=source_cases,
                )
                if execution.get("status") != "completed":
                    return {**execution, "text": execution.get("next_step") or "所需计算尚未完成。"}
            result = self.call(identity, task_id, "reporter.run", {**args, "format": fmt})
            if result.get("document"):
                return result
            reference = result.get("report_run_ref", {})
            report_id = reference.get("report_run_id") if isinstance(reference, Mapping) else None
            if not report_id:
                return {**result, "text": result.get("message") or "计算结果尚未形成可验证报告。"}
            return self._export_report(identity, task_id, report_id, fmt, result)
        sections = []
        for index, candidate in enumerate(candidates, 1):
            public = candidate.get("public_projection") or {}
            name = candidate.get("product_name") or candidate.get("product_id") or f"方案{index}"
            paragraphs = [f"## {index}. {name}"]
            underlyings = candidate.get("underlyings") or []
            if underlyings:
                paragraphs.append("挂钩标的：" + "、".join(underlyings))
            reason = public.get("reason") or candidate.get("reason") or candidate.get("rationale")
            if reason:
                paragraphs.append(str(reason))
            for label, key in (("适用条件", "suitable_for"), ("不适用情形", "not_suitable_for"), ("主要风险", "main_risks")):
                values = public.get(key) or []
                if values:
                    paragraphs.append(f"### {label}\n" + "\n".join(f"- {value}" for value in values))
            terms = public.get("key_terms") or []
            if terms:
                paragraphs.append("### 已明确条款\n" + "\n".join(f"- {item['label']}：{item['value']}" for item in terms))
            missing = (candidate.get("current_inputs") or {}).get("missing_inputs") or []
            if missing:
                paragraphs.append("待确定条款：" + "、".join(missing) + "。")
            sections.append("\n\n".join(paragraphs))
        sections.append("## 研究范围\n本次完成结构筛选与风险复核，未执行的定价和回测不构成计算结论。")
        return self.report_delivery.complete(identity, task_id, f"生成{kind} {fmt}",
                                             {"status":"completed","text":"\n\n".join(sections)})

    def run_recommendation_delivery(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        candidate: Mapping[str, Any],
        delivery: Mapping[str, Any],
        confirmed_constraints: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run and render one current candidate without a contract-version binding."""

        candidate_id = _identifier(candidate.get("candidate_id"), "candidate_id")
        result = self.run_recommendation_candidate_set_delivery(
            identity,
            task_id,
            candidates=(candidate,),
            approved_candidate_ids=(candidate_id,),
            delivery=delivery,
            confirmed_constraints=confirmed_constraints or {},
        )
        deliveries = result.get("deliveries")
        if (
            result.get("status") == "completed"
            and isinstance(deliveries, list)
            and len(deliveries) == 1
            and isinstance(deliveries[0], Mapping)
        ):
            return {
                "status": "completed",
                "analysis_status": str(result.get("analysis_status", "completed")),
                "delivery_status": str(result.get("delivery_status", "completed")),
                **dict(deliveries[0]),
            }
        return result

    def run_recommendation_candidate_set_delivery(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        candidates: Sequence[Mapping[str, Any]],
        approved_candidate_ids: Sequence[str],
        delivery: Mapping[str, Any],
        confirmed_constraints: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Compile current candidates, run required modules, then render one delivery."""

        if isinstance(candidates, (str, bytes)) or not isinstance(candidates, Sequence):
            raise ValidationError("推荐交付缺少当前候选输入")
        candidate_index = {
            str(candidate.get("candidate_id", "")).strip(): dict(candidate)
            for candidate in candidates
            if isinstance(candidate, Mapping)
        }
        selected_ids = [_identifier(candidate_id, "candidate_id") for candidate_id in approved_candidate_ids]
        if (
            not selected_ids
            or len(set(selected_ids)) != len(selected_ids)
            or any(candidate_id not in candidate_index for candidate_id in selected_ids)
        ):
            raise ValidationError("推荐交付候选无效")
        kind = str(delivery.get("kind", "")).strip().lower()
        output_format = str(delivery.get("format", "")).strip().lower()
        if kind not in {"card", "quote", "report"} or output_format not in {"html", "pdf"}:
            raise ValidationError("推荐交付类型无效")
        requested_outputs = ["pricing"] if kind == "quote" else list(_REPORT_MODULES)
        selected_candidates = [candidate_index[candidate_id] for candidate_id in selected_ids]
        execution = self.execute_confirmed_recommendation(
            identity,
            task_id,
            {
                "approved_candidate_ids": selected_ids,
                "candidates": selected_candidates,
                "requested_outputs": requested_outputs,
                "confirmed_constraints": dict(confirmed_constraints),
            },
        )
        execution_status = str(execution.get("status", "partial")).strip().lower()
        if execution_status == "needs_input":
            return dict(execution)
        if execution_status != "completed":
            return {
                "status": "partial",
                "analysis_status": str(execution.get("analysis_status", "partial")),
                "delivery_status": "not_requested",
                "deliveries": [],
                "executions": execution.get("executions", []),
                "next_step": str(execution.get("next_step") or "部分候选计算未完成，请查看模块结果。"),
            }
        prepared = self._prepare_report(
            identity,
            task_id,
            {
                "kind": kind,
                "format": output_format,
                "title": delivery.get("title"),
                "delivery_mode": "comparison" if len(selected_ids) > 1 else "single",
                "candidate_ids": selected_ids,
            },
            report_run_id=f"chat-{kind}-{uuid4().hex[:16]}",
        )
        if prepared.get("status") == "needs_input":
            return {
                "status": "partial",
                "analysis_status": "completed",
                "delivery_status": "not_requested",
                "deliveries": [],
                "next_step": str(prepared.get("message") or "计算已完成，但尚未形成可验证的报告来源。"),
            }
        report = _with_report_delivery(
            self._dispatch(identity, task_id, "reporter.run", "reporter", prepared),
            prepared, excluded=self._excluded_research_modules(identity, task_id, for_report=True),
        )
        report_status = str(report.get("status", "")).strip().lower()
        receipt = dict(report.get("delivery", {}))
        complete = (
            report.get("ok") is True
            and report_status in {"succeeded", "completed"}
            and str(receipt.get("coverage_status", "complete")).lower() == "complete"
        )
        return {
            "status": "completed" if complete else "partial",
            "analysis_status": "completed",
            "delivery_status": "completed" if complete else "partial",
            "deliveries": [receipt] if receipt else [],
        }

    def _dispatch(
        self,
        identity: SessionIdentity,
        task_id: str,
        name: str,
        module: str,
        payload: Mapping[str, Any],
        *,
        binding: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if module in {"payoffer", "pricer", "backtester"} and payload.get("action") == "run":
            if module in self._excluded_research_modules(identity, task_id):
                raise ValidationError("用户已排除该计算，请按本轮研究范围继续。")
        # Check frozen report evidence against the current request before rendering.
        # A successful new calculation must not hide a stale selected report run.
        if module == "reporter" and payload.get("action") == "run" and self._tasks and self._results:
            messages = self._tasks.get(identity, task_id).get("messages", [])
            latest = next((row.get("content", "") for row in reversed(messages) if row.get("role") == "user"), "")
            scope = _recommendation_research_prompt(messages, latest)
            constraints = merge_confirmed_constraints({}, (scope,))
            expected = {**constraints.get("backtest_range", {}), **constraints.get("backtest_config", {})}
            pricing_expected = confirmed_pricing_assumptions(constraints)
            selection = payload.get("selection", {})
            groups = list(selection.get("module_run_refs", {}).values())
            groups.extend(item.get("module_run_refs", {}) for item in selection.get("comparison_items", []))
            groups.extend({"pricing": item.get("module_run_ref")} for item in selection.get("quote_items", []))
            for refs in groups:
                pricing_ref = refs.get("pricing")
                if pricing_expected and isinstance(pricing_ref, Mapping):
                    frozen = json.loads(self._results.read_owned_module_run_file(identity, pricing_ref, "result.json"))
                    config = frozen.get("input_snapshot", {}).get("pricing_config", {})
                    snapshot = frozen.get("pricing", {}).get("market_snapshot", {})
                    mismatches = _pricing_mismatches(config, snapshot, pricing_expected)
                    if mismatches:
                        labels = {"valuation_date": "估值日期", "hv_window": "历史波动率口径", "risk_free_rate": "无风险利率",
                                  "volatility_override": "指定年化波动率", "initial_spot": "期初点位", "spot": "估值点位",
                                  "dividend_yield": "股息率", "model_method": "估值方法"}
                        raise ValidationError("已保存估值与请求的" + "、".join(labels.get(key, key) for key in mismatches)
                                              + "不一致，不能用它生成报告。")
                reference = refs.get("backtest")
                if not expected or not isinstance(reference, Mapping):
                    continue
                frozen = json.loads(self._results.read_owned_module_run_file(identity, reference, "result.json"))
                actual = frozen.get("backtest", {}).get("backtest_config", {})
                labels = {"entry_rule": "入场规则", "start_date": "开始日期", "end_date": "结束日期", "complete_tenor": "完整合同要求"}
                differences = [f"{labels.get(key, key)}应为{value}，报告引用为{actual.get(key, '未提供')}"
                               for key, value in expected.items() if actual.get(key) != value]
                if differences:
                    raise ValidationError("报告引用的回测与本轮要求不一致：" + "；".join(differences)
                                          + "。请通过recommendation_delivery_run更新当前推荐的回测与报告引用后重新生成。")
        # OptChat is server-side orchestration. It uses the same signed module
        # scope as Desk, but never grants the model direct module authority.
        binding = dict(binding or {})
        if module in {"payoffer", "pricer", "backtester"} and payload.get("action") == "run" and not binding:
            product_id = str(payload.get("product_id") or "").strip()
            if product_id:
                # The Host owns this identity. Direct calls for the same product
                # share a candidate across modules; verified contract snapshots
                # still keep different terms and historical runs separate.
                digest = hashlib.sha256(f"{identity.tenant_id}:{task_id}:{product_id}".encode()).hexdigest()[:24]
                binding = {"analysis_case_id": f"chat-{task_id}", "candidate_id": f"direct-{digest}", "product_id": product_id}
        context = self._registry.service_context(
            identity,
            module,
            task_id=task_id,
            analysis_case_id=binding.get("analysis_case_id"),
            candidate_id=binding.get("candidate_id"),
            product_id=str(binding.get("product_id") or payload.get("product_id") or "").strip() or None,
            rule_revision=(
                binding.get("rule_revision")
                if isinstance(binding.get("rule_revision"), int) and not isinstance(binding.get("rule_revision"), bool)
                else None
            ),
        )
        if module in {"payoffer", "pricer", "backtester"} and payload.get("action") == "run":
            from runtime.research_policy import notify_research_calculation_started
            notify_research_calculation_started(module)
        return dict(self._dispatcher.dispatch_for_conversation(
            module,
            dict(payload),
            identity,
            module_context=context,
            request_id=f"conversation-{uuid4().hex}",
        ))

    def _excluded_research_modules(self, identity, task_id, *, for_report=False):
        from runtime.research_policy import blocked_research_modules
        from ..report_delivery import excluded_report_modules
        get_task = getattr(getattr(self, "_tasks", None), "get", None)
        if not callable(get_task):
            return set()
        messages = get_task(identity, task_id).get("messages", [])
        latest = next((row.get("content", "") for row in reversed(messages) if row.get("role") == "user"), "")
        scope = _recommendation_research_prompt(messages, latest)
        return excluded_report_modules(scope) if for_report else blocked_research_modules(scope)

    def _prepare_report(
        self,
        identity: SessionIdentity,
        task_id: str,
        arguments: Mapping[str, Any],
        *,
        report_run_id: str | None = None,
        direct_turn: tuple[Sequence[Mapping[str, Any]], str] | None = None,
    ) -> dict[str, Any]:
        """Turn a semantic chat request into one server-owned Reporter selection."""

        if self._results is None:
            return _report_needs_input()
        excluded = self._excluded_research_modules(identity, task_id, for_report=True)
        report_modules = tuple(label for label, module in _REPORT_TO_COMPUTE_MODULE.items() if module not in excluded)
        default_kind = "report"
        requested_kind = str(arguments.get("kind") or arguments.get("output_type") or default_kind).strip().lower()
        if requested_kind not in {"card", "quote", "report"}:
            raise ValidationError("交付类型只能是card、quote或report")
        requested_format = str(arguments.get("format") or "html").strip().lower()
        if requested_format not in {"html", "pdf"}:
            raise ValidationError("交付格式只能是html或pdf")
        allowed = {"kind", "output_type", "format", "title", "delivery_mode", "candidate_ids", "product_ids"}
        if set(arguments).difference(allowed):
            raise ValidationError("OptChat报告请求只接受交付类型、格式、标题和对比模式")
        delivery_mode = str(arguments.get("delivery_mode") or "single").strip().lower()
        if delivery_mode not in {"single", "comparison"}:
            raise ValidationError("交付模式只能是single或comparison")
        requested_candidate_ids = arguments.get("candidate_ids")
        if requested_candidate_ids is not None:
            if isinstance(requested_candidate_ids, (str, bytes)) or not isinstance(requested_candidate_ids, Sequence):
                raise ValidationError("Reporter候选必须使用有序candidate_ids")
            requested_candidate_ids = [str(item).strip() for item in requested_candidate_ids]
            if (
                not requested_candidate_ids
                or any(not item for item in requested_candidate_ids)
                or len(set(requested_candidate_ids)) != len(requested_candidate_ids)
            ):
                raise ValidationError("Reporter候选candidate_ids不能为空或重复")
        requested_product_ids = arguments.get("product_ids")
        if requested_product_ids is not None:
            if (not isinstance(requested_product_ids, list) or not requested_product_ids
                    or any(not isinstance(item, str) or not item.strip() for item in requested_product_ids)
                    or len(set(requested_product_ids)) != len(requested_product_ids)):
                raise ValidationError("product_ids必须是非空且不重复的产品编号数组")
            if requested_candidate_ids is not None:
                raise ValidationError("product_ids与candidate_ids只能指定一种选择方式")
        pending = (self._tasks.pending_recommendation(identity, task_id) or {}) if self._tasks is not None else {}
        current = pending.get("candidates", [])
        if requested_product_ids is not None and current:
            matches = [[candidate for candidate in current
                        if candidate.get("product_id") == product_id]
                       for product_id in requested_product_ids]
            # Never fill gaps in the current recommendation with older runs.
            # A disjoint direct request or explicit saved IDs remain selectable.
            if any(matches):
                if not all(len(group) == 1 and group[0].get("candidate_id") for group in matches):
                    return {"ok": True, "status": "needs_input",
                            "message": "当前推荐中有产品缺少结果或对应多份合同，请选择要比较的具体合同。"}
                requested_candidate_ids = [group[0]["candidate_id"] for group in matches]
                requested_product_ids = None
        if requested_candidate_ids is None and requested_product_ids is None and current:
            current_candidates = sorted(current,
                key=lambda item: (not bool(item.get("is_primary")), item.get("rank", 1000000)))
            selected = current_candidates if delivery_mode == "comparison" or requested_kind == "quote" else current_candidates[:1]
            requested_candidate_ids = [item["candidate_id"] for item in selected]
        chosen = []
        if requested_candidate_ids is not None and current:
            current_by_id = {candidate["candidate_id"]: candidate for candidate in current}
            if all(candidate_id in current_by_id for candidate_id in requested_candidate_ids):
                chosen = [current_by_id[candidate_id] for candidate_id in requested_candidate_ids]
                self._results.select_research_results(identity, task_id, chosen)
        from ..reporter_adapter import ReporterAdapter
        catalog = ReporterAdapter(self._results, self._tasks).dispatch(
            {"action": "list_report_sources", "task_id": task_id}, identity,
        )
        sources = catalog.get("sources") if isinstance(catalog, Mapping) else None
        if not isinstance(sources, list) or not sources:
            return _report_needs_input()
        if direct_turn and not current:
            from ..report_delivery import required_delivery_modules
            from runtime.knowledger.search import mentioned_product_ids
            messages, prompt = direct_turn
            sources = _direct_turn_sources(sources, task_id, messages, required_delivery_modules(prompt, requested_kind))
            named = mentioned_product_ids(prompt)
            if named and requested_candidate_ids is None:
                requested_product_ids = list(named)
            if len(sources) != 1 or (delivery_mode == "single" and requested_kind != "quote"
                                    and len(requested_candidate_ids or requested_product_ids or sources[0]["candidates"]) != 1):
                return {"status": "needs_input", "message": "请确认本轮已算好的合同及所需结果。未引用旧合同或重新计算。"}
        sources = [_current_report_source(source, preserve_variants=direct_turn is not None or requested_candidate_ids is not None)
                   for source in sources if isinstance(source, Mapping)]
        if chosen:
            # Legacy tasks may reuse a candidate id across different contracts.
            # Resolve it against this recommendation's verified evidence, never
            # against the first historical row with the same identifier.
            bound_ids = []
            bound_sources = set()
            for current_candidate in chosen:
                matches = [(source, item) for source in sources for item in source["candidates"]
                           if _report_matches_recommendation(item, current_candidate, pending.get("confirmed_constraints", {}))]
                if len(matches) != 1:
                    return _report_needs_input()
                source, item = matches[0]
                bound_sources.add((source["source_id"], item["candidate_id"]))
                for reference in current_candidate.get("module_run_refs", []):
                    module = next((name for name, compute in _REPORT_TO_COMPUTE_MODULE.items()
                                   if compute == reference.get("module")), None)
                    if module is not None:
                        item["module_run_refs"][module] = dict(reference)
                bound_ids.append(item["candidate_id"])
            sources = [{**source, "candidates": [item for item in source["candidates"]
                        if (source["source_id"], item["candidate_id"]) in bound_sources]}
                       for source in sources]
            sources = [source for source in sources if source["candidates"]]
            requested_candidate_ids = bound_ids
        field = "product_id" if requested_product_ids is not None else "candidate_id"
        requested = requested_product_ids if requested_product_ids is not None else requested_candidate_ids or []
        covered_by_one_source = any(all(sum(str(item.get(field)) == value for item in entry["candidates"]) == 1
                                               for value in requested) for entry in sources)
        if requested_kind != "quote" and len(requested) > 1 and not covered_by_one_source:
            cross_matches = []
            for value in requested:
                matches = [(entry, item) for entry in sources for item in entry["candidates"]
                           if str(item.get(field)) == value and entry.get("task_id") == task_id]
                if len(matches) != 1:
                    return {"status": "needs_input", "message": "所选产品存在多个合同或缺少结果，请明确选择已保存合同的candidate_ids。"}
                cross_matches.append(matches[0])
            if len({entry["source_id"] for entry, _ in cross_matches}) > 1:
                modules = [name for name in report_modules if any(
                    isinstance(item.get("module_run_refs", {}).get(name), Mapping) for _, item in cross_matches)]
                items = []
                for entry, item in cross_matches:
                    refs = _current_verified_report_refs(item.get("module_run_refs", {}), modules,
                                                         identity=identity, task_id=task_id)
                    if refs is None or not any(isinstance(ref, Mapping) for ref in refs.values()):
                        return _report_needs_input()
                    items.append({"source_id": entry["source_id"], "candidate_id": item["candidate_id"], "module_run_refs": refs})
                title = str(arguments.get("title") or ("多结构研究简报" if requested_kind == "card" else "多结构完整报告"))
                if all(item.get("recommendation_bound") for _, item in cross_matches):
                    modules = ["recommender", *modules]
                return {"action": "run", "task_id": task_id, "kind": requested_kind, "selection": {
                    "source_id": items[0]["source_id"], "comparison_items": items, "selected_modules": modules,
                    "delivery_mode": "comparison", "output_type": requested_kind, "format": requested_format,
                    "audience": identity.audience, "report_run_id": report_run_id or f"chat-report-{uuid4().hex[:16]}",
                    "metadata": {"title": title}}}
        if requested_product_ids is not None:
            matching_sources = []
            for source in sources:
                by_product: dict[str, list[dict[str, Any]]] = {}
                for item in source["candidates"]:
                    by_product.setdefault(str(item.get("product_id")), []).append(item)
                # A product can have multiple recommended contracts. Require an
                # explicit candidate selection instead of silently choosing one.
                if all(len(by_product.get(product_id, [])) == 1 for product_id in requested_product_ids):
                    matching_sources.append({**source, "candidates": [by_product[product_id][0] for product_id in requested_product_ids]})
            sources = matching_sources
            if not sources:
                return _report_needs_input()
        selected_candidates: list[dict[str, Any]] = []
        if requested_candidate_ids is not None:
            source = None
            for raw_source in sources:
                if not isinstance(raw_source, Mapping):
                    continue
                index = {
                    str(item.get("candidate_id", "")): dict(item)
                    for item in raw_source.get("candidates", ())
                    if isinstance(item, Mapping)
                }
                if all(candidate_id in index for candidate_id in requested_candidate_ids):
                    source = raw_source
                    selected_candidates = [index[candidate_id] for candidate_id in requested_candidate_ids]
                    break
            if source is None or not selected_candidates:
                return _report_needs_input()
            candidate = selected_candidates[0]
            delivery_mode = "comparison" if len(selected_candidates) > 1 else "single"
        else:
            try:
                source, candidate = _best_report_candidate(sources)
            except ValidationError:
                return _report_needs_input()
            selected_candidates = [dict(candidate)]
        available = candidate.get("module_run_refs")
        available_modules = [
            name for name in report_modules
            if isinstance(available, Mapping) and isinstance(available.get(name), Mapping)
        ]
        if not available_modules:
            return _report_needs_input()
        if requested_kind == "quote":
            if requested_product_ids is not None:
                selected_candidates = list(source["candidates"])
            quote_items: list[dict[str, Any]] = []
            for selected_candidate in selected_candidates:
                selected_available = selected_candidate.get("module_run_refs")
                quote_module = "pricing"
                if not isinstance(selected_available, Mapping) or not isinstance(
                    selected_available.get(quote_module), Mapping,
                ):
                    return _report_needs_input()
                quote_refs = _current_verified_report_refs(
                    selected_available, [quote_module], identity=identity, task_id=task_id,
                )
                if quote_refs is None:
                    return _report_needs_input()
                quote_items.append({
                    "source_id": source["source_id"],
                    "candidate_id": selected_candidate["candidate_id"],
                    "module": quote_module,
                    "module_run_ref": quote_refs[quote_module],
                })
            default_title = "多结构参考报价" if len(quote_items) > 1 else candidate.get("product_name") or "参考报价"
            title = str(arguments.get("title") or default_title).strip()
            return {
                "action": "run",
                "task_id": task_id,
                "kind": "quote",
                "selection": {
                    "source_id": source["source_id"],
                    "quote_items": quote_items,
                    "output_type": "quote",
                    "format": requested_format,
                    "audience": identity.audience,
                    "report_run_id": report_run_id or f"chat-quote-{uuid4().hex[:16]}",
                    "metadata": {"title": title},
                },
            }
        modules = available_modules
        if delivery_mode == "comparison" and requested_candidate_ids is None:
            if requested_kind not in {"card", "report"}:
                raise ValidationError("横向对比只适用于研究简报或完整研究报告")
            selected_candidates = [
                dict(item)
                for item in source.get("candidates", [])
                if isinstance(item, Mapping)
            ]
            if requested_product_ids is None:
                selected_candidates.sort(key=lambda item: (int(item.get("rank", 10_000)), str(item.get("candidate_id", ""))))
            if len(selected_candidates) < 2:
                return {
                    "status": "needs_input",
                    "message": "当前任务只有一个可验证合同版本，至少需要两个候选才能生成多结构对比交付。",
                }
        modules = [name for name in report_modules if any(
            isinstance(item.get("module_run_refs", {}).get(name), Mapping) for item in selected_candidates)]
        refs_by_candidate: dict[str, dict[str, dict[str, str] | None]] = {}
        for selected_candidate in selected_candidates:
            selected_id = str(selected_candidate.get("candidate_id", ""))
            selected_available = selected_candidate.get("module_run_refs")
            if not selected_id or not isinstance(selected_available, Mapping):
                return _report_needs_input()
            selected_refs = _current_verified_report_refs(
                selected_available,
                modules,
                identity=identity,
                task_id=task_id,
            )
            if selected_refs is None:
                return _report_needs_input()
            refs_by_candidate[selected_id] = selected_refs
        title = str(arguments.get("title") or "").strip()
        if not title:
            if delivery_mode == "comparison":
                title = "多结构研究简报" if requested_kind == "card" else "多结构完整报告"
            else:
                product = str(candidate.get("product_name") or "").strip() or "期权结构"
                title = product + ("研究简报" if requested_kind == "card" else "研究报告")
        if selected_candidates and all(item.get("recommendation_bound") for item in selected_candidates):
            modules = ["recommender", *modules]
        selection = {
            "source_id": source["source_id"],
            "candidate_ids": [str(item["candidate_id"]) for item in selected_candidates],
            "selected_modules": modules,
            "module_run_refs": refs_by_candidate,
            "delivery_mode": delivery_mode,
            "output_type": requested_kind,
            "format": requested_format,
            "audience": identity.audience,
            "report_run_id": report_run_id or f"chat-report-{uuid4().hex[:16]}",
            "metadata": {"title": title},
        }
        return {"action": "run", "task_id": task_id, "kind": requested_kind, "selection": selection}


def _with_report_delivery(response: Mapping[str, Any], prepared: Mapping[str, Any], *, excluded=()) -> dict[str, Any]:
    """Attach a public delivery receipt without exposing Reporter internals."""

    result = dict(response)
    selection = prepared.get("selection") if isinstance(prepared.get("selection"), Mapping) else {}
    kind = str(selection.get("output_type") or prepared.get("kind") or "").strip().lower()
    output_format = str(selection.get("format") or "").strip().lower()
    selected = selection.get("selected_modules")
    selected_modules = [
        name for name in _REPORT_MODULES
        if isinstance(selected, Sequence) and not isinstance(selected, (str, bytes)) and name in selected
    ]
    selection_refs = selection.get("module_run_refs")
    candidate_refs: dict[str, Mapping[str, Any]] = {}
    if isinstance(selection_refs, Mapping):
        candidate_ids = selection.get("candidate_ids")
        if isinstance(candidate_ids, Sequence) and not isinstance(candidate_ids, (str, bytes)):
            candidate_refs = {
                str(candidate_id): raw
                for candidate_id in candidate_ids
                if isinstance((raw := selection_refs.get(str(candidate_id))), Mapping)
            }
    if isinstance(selection.get("comparison_items"), list):
        candidate_refs = {str(item["candidate_id"]): item["module_run_refs"]
                          for item in selection["comparison_items"] if isinstance(item.get("module_run_refs"), Mapping)}
    missing_modules = [
        name for name, module in _REPORT_TO_COMPUTE_MODULE.items() if module not in excluded
        if name not in selected_modules or any(
            not isinstance(refs.get(name), Mapping)
            for refs in candidate_refs.values()
        )
    ] if kind == "report" and selection else []
    receipt: dict[str, Any] = {
        "kind": kind,
        "format": output_format,
    }
    if selection:
        receipt.update({
            "delivery_mode": str(selection.get("delivery_mode") or "single"),
            "coverage_status": "partial" if missing_modules else "complete",
            "included_modules": selected_modules,
            "missing_modules": missing_modules,
        })
    for field in ("preview_url", "download_url"):
        if isinstance(result.get(field), str) and result[field]:
            receipt[field] = result[field]
    output = result.get("output")
    if isinstance(output, Mapping) and isinstance(output.get("report"), str):
        receipt["artifact_name"] = output["report"]
    result["delivery"] = receipt
    if missing_modules and str(result.get("status", "")).lower() in {"succeeded", "completed"}:
        result["status"] = "partial"
    return result


def _recommendation_delivery_bindings(selection: Mapping[str, Any], candidate_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Preserve ordered Host source bindings for either Reporter selection shape.

    Reporter candidate ids may represent contract variants. The Host already
    resolved them against the current recommendation; do not guess by product.
    """
    items = selection.get("comparison_items")
    if items is None and isinstance(selection.get("quote_items"), list):
        items = [{**item, "module_run_refs": {"pricing": item.get("module_run_ref")}}
                 for item in selection["quote_items"]]
    if items is None:
        refs = selection.get("module_run_refs", {})
        items = [{"source_id": selection.get("source_id"), "candidate_id": candidate_id,
                  "module_run_refs": refs.get(candidate_id, {})}
                 for candidate_id in selection.get("candidate_ids", ())]
    if not items:
        return {}
    if not isinstance(items, list) or len(items) != len(candidate_ids):
        raise ValidationError("报告来源与当前候选数量不一致")
    if any(not isinstance(item, Mapping) or not item.get("source_id")
           or not item.get("candidate_id") or not isinstance(item.get("module_run_refs"), Mapping)
           for item in items):
        raise ValidationError("报告来源绑定无效")
    keys = [(item["source_id"], item["candidate_id"]) for item in items]
    if len(set(keys)) != len(keys):
        raise ValidationError("报告来源候选重复")
    return {candidate_id: {"source_id": item["source_id"], "module_run_refs": dict(item["module_run_refs"])}
            for candidate_id, item in zip(candidate_ids, items)}


def _report_matches_recommendation(report: Mapping[str, Any], current: Mapping[str, Any],
                                   confirmed_constraints: Mapping[str, Any] | None = None) -> bool:
    from ..reporter_adapter import report_source_matches_recommendation
    return report_source_matches_recommendation(report, current, confirmed_constraints)


def _direct_turn_sources(sources, task_id, messages, required):
    """Restrict direct calculations to the preceding answer, including report retries."""
    from ..report_delivery import delivery_request, existing_results_only

    def stamp(value):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else None

    # A request for another format does not begin a new calculation. Any
    # unrelated turn, even a failed one, prevents fallback to older results.
    end = None
    for message in reversed(messages[:-1]):
        if message.get("role") == "assistant":
            end = stamp(message.get("created_at")) if message.get("status") in {"completed", "partial"} else None
        elif message.get("role") == "user":
            text = message.get("content", "")
            if existing_results_only(text) and delivery_request(text):
                end = None
                continue
            start = stamp(message.get("created_at"))
            if start is None or end is None or start >= end:
                return []
            break
    else:
        return []

    scoped = []
    for source in sources:
        if source.get("task_id") != task_id or source.get("analysis_case_id") != f"chat-{task_id}":
            continue
        candidates = []
        for item in source["candidates"]:
            display = {key: row for key, row in item.get("run_display", {}).items()
                       if (at := stamp(row.get("run_time"))) and start <= at <= end}
            refs = {}
            for module, options in item.get("module_run_options", {}).items():
                matches = [ref for ref in options if ref.get("run_id") in display]
                if len(matches) > 1:
                    return []
                if matches:
                    refs[module] = matches[0]
            if refs and set(required).issubset(_REPORT_TO_COMPUTE_MODULE.get(k) for k in refs):
                candidates.append({**item, "module_run_refs": refs, "module_run_options": {}, "run_display": display})
        if candidates:
            scoped.append({**source, "candidates": candidates})
    return scoped


def _current_report_source(source: Mapping[str, Any], *, preserve_variants: bool = False) -> dict[str, Any]:
    """Bind the latest dated verified run explicitly, never by storage order."""
    candidates = []
    for raw in source.get("candidates", []):
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        refs = dict(item.get("module_run_refs", {}))
        display = item.get("run_display", {})
        for module, options in item.get("module_run_options", {}).items():
            if module in refs or not isinstance(options, list) or not options:
                continue
            dated = [(str(display.get(ref.get("run_id"), {}).get("run_time", "")), ref) for ref in options]
            dated.sort(key=lambda row: row[0], reverse=True)
            if dated[0][0] and (len(dated) == 1 or dated[0][0] != dated[1][0]):
                refs[module] = dict(dated[0][1])
        item["module_run_refs"] = refs
        candidates.append(item)
    if not preserve_variants:
        latest = {}
        for item in candidates:
            key = str(item.get("source_candidate_id") or item.get("candidate_id"))
            stamp = max((str(row.get("run_time", "")) for row in item.get("run_display", {}).values()), default="")
            previous = latest.get(key)
            if previous is None or stamp > previous[0]:
                latest[key] = (stamp, item)
        candidates = [row[1] for row in latest.values()]
    return {**source, "candidates": candidates}


def _best_report_candidate(sources: list[object]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Select the latest verified run group without inventing a task contract."""

    for raw_source in reversed(sources):
        if not isinstance(raw_source, Mapping):
            continue
        source = dict(raw_source)
        candidates: list[dict[str, Any]] = []
        for raw_candidate in source.get("candidates", []):
            if isinstance(raw_candidate, Mapping):
                candidates.append(dict(raw_candidate))
        candidates.sort(key=lambda candidate: (
            int(candidate.get("rank", 10_000)),
            str(candidate.get("product_id", "")),
            str(candidate.get("candidate_id", "")),
        ))
        if candidates:
            return source, candidates[0]
    raise ValidationError("当前任务没有可用的报告候选")


def _current_verified_report_refs(
    available: Mapping[str, Any],
    modules: Sequence[str],
    *,
    identity: SessionIdentity,
    task_id: str,
) -> dict[str, dict[str, str] | None] | None:
    """仅把当前任务Store已验证的完整Core ModuleRunRef交给Reporter。"""

    selected: dict[str, dict[str, str] | None] = {}
    for display_module in modules:
        raw = available.get(display_module)
        if not isinstance(raw, Mapping):
            selected[display_module] = None
            continue
        try:
            reference = ModuleRunRef(**{field: raw.get(field) for field in _MODULE_RUN_REF_FIELDS})
        except (TypeError, ValueError):
            return None
        if (
            reference.module != _REPORT_TO_COMPUTE_MODULE[display_module]
            or reference.tenant_id != identity.tenant_id
            or reference.task_id != task_id
            or str(raw.get("status", "succeeded")).lower() != "succeeded"
        ):
            return None
        selected[display_module] = {field: str(raw[field]) for field in _MODULE_RUN_REF_FIELDS}
    return selected


def _report_needs_input() -> dict[str, Any]:
    return {
        "ok": True,
        "status": "needs_input",
        "message": "当前任务尚无已完成分析。您可以直接发起结构推荐并生成交付，也可以先单独运行收益结构、估值或回测后再整理。",
    }


def _tool_name(name: str) -> tuple[str, str]:
    module, separator, action = str(name).strip().lower().partition(".")
    if not separator or not module or not action:
        raise ValidationError("Agent工具名称必须使用module.action")
    if module not in {"knowledger", "recommender", "datafetcher", "payoffer", "pricer", "backtester", "reporter"}:
        raise AuthorizationError("conversation.tool.run", "工具不在受限Agent目录中")
    permitted = {
        ("knowledger", "search"), ("recommender", "run"), ("datafetcher", "status"),
        ("datafetcher", "fetch"), ("datafetcher", "fetch_calendar"),
        ("payoffer", "run"), ("pricer", "run"), ("backtester", "run"), ("reporter", "run"),
    }
    if (module, action) not in permitted:
        raise AuthorizationError("conversation.tool.run", "工具动作不在受限Agent目录中")
    return module, action


def _matches(query: str, product_id: str, product: Mapping[str, Any]) -> bool:
    if not query:
        return False
    identity = product.get("identity", {})
    name = str(identity.get("name_zh", "")).lower() if isinstance(identity, Mapping) else ""
    if product_id.lower() in query or name in query:
        return True
    directional_hints = (
        (("上涨", "看涨", "上行", "走高"), "看涨"),
        (("下跌", "看跌", "下行", "走低"), "看跌"),
    )
    if any(any(term in query for term in terms) and target in name for terms, target in directional_hints):
        return True
    return any(token and token in name for token in re.findall(r"[A-Za-z0-9.]+|[\u4e00-\u9fff]{2,}", query))


def _optionlist_excerpt(path: Path, product_id: str, fallback: str) -> str:
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if f"| {product_id} |" in line or f"|{product_id}|" in line.replace(" ", ""):
                return line[:180]
    return f"{product_id} {fallback}"


def _optionlib_excerpt(path: Path, product_id: str, fallback: str) -> str | None:
    from runtime.knowledger.search import product_section
    return product_section(path, product_id)


def _evidence(
    product_id: str,
    source: str,
    excerpt: str,
    identity: Mapping[str, Any],
    entry_status: bool,
    catalog_version: str,
    library_status: str = "ready",
) -> dict[str, Any]:
    from runtime.knowledger.interpretation import source_reading_contract

    normalized = str(excerpt).strip() or product_id
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return {
        "evidence_id": hashlib.sha256(f"{source}:{product_id}:{digest}".encode("utf-8")).hexdigest()[:24],
        "product_id": product_id,
        "catalog_version": catalog_version,
        "source": source,
        "section": product_id,
        "library_status": library_status,
        "excerpt_hash": digest,
        "excerpt": normalized,
        "identity": dict(identity),
        "entry_status": entry_status,
        **({"reading_contract": source_reading_contract(source, library_status)} if source == "optionlib" else {}),
    }


def _load_capability_registry(capability_root: Path) -> Mapping[str, Any]:
    """Load OptionReg from the same verified Capability as OptionList/Lib.

    ``runtime.knowledger.load_registry`` intentionally resolves a bootstrap
    root.  Using it here would mix development OptionReg with a temporary or
    embedded Capability during App tests.  This bounded loader only accepts
    the Capability's declared read-only reference file.
    """

    path = capability_root / "scripts" / "knowledger" / "optionreg.py"
    try:
        registry = run_path(str(path)).get("REGISTRY")
    except (OSError, SyntaxError) as error:
        raise ValidationError("已验证Capability中缺少可读取的OptionReg") from error
    if not isinstance(registry, Mapping) or set(registry) != {"term_catalog", "products"}:
        raise ValidationError("Capability OptionReg结构无效")
    if not isinstance(registry.get("products"), Mapping):
        raise ValidationError("Capability OptionReg.products无效")
    return registry


def _text_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise ValidationError("requested_outputs必须为字符串数组")
    return tuple(str(item).strip() for item in value if str(item).strip())


def _recommendation_research_prompt(messages: Sequence[object], latest: object) -> str:
    """Keep the research request through answers to material clarifications.

    A clarification can mention choosing terms or the multi-agent preset.
    Those words route it to Recommender, but do not make it a new mandate.
    """
    from ..report_delivery import existing_results_only
    text = str(latest or "").strip()
    rows = [dict(row) for row in messages if isinstance(row, Mapping)]
    if not rows or rows[-1].get("role") != "user" or str(rows[-1].get("content", "")).strip() != text:
        rows.append({"role": "user", "content": text})
    user_turns = []
    start = None
    needs_input = False
    for row in rows:
        role = row.get("role")
        if role == "assistant":
            needs_input = row.get("status") == "needs_input"
            continue
        if role != "user":
            continue
        content = str(row.get("content", "")).strip()
        if not content:
            continue
        explicit_restart = bool(re.search(r"重新(?:研究|推荐|筛选|开始)|新(?:建)?任务|换(?:个|一个)(?:标的|研究|问题)", content))
        continuation = bool(re.search(r"继续|按(?:前述|原先|已确认|原有)", content))
        clarification = (needs_input or continuation) and not explicit_restart
        if (explicit_restart or _starts_new_recommendation(content)) and not clarification:
            start = len(user_turns)
        user_turns.append(content)
        needs_input = False
    if start is None:
        if not existing_results_only(text):
            return text
        # A direct calculation may have no recommendation state. Locate its
        # substantive user request so a later format-only turn can verify the
        # frozen valuation instead of implicitly taking the latest run.
        from ..report_delivery import requested_analysis_modules
        start = next((index for index in range(len(user_turns)-2, -1, -1)
                      if not existing_results_only(user_turns[index])
                      and requested_analysis_modules(user_turns[index])), len(user_turns)-1)
    return "\n\n补充条件：\n".join(user_turns[start:])


def _recommendation_turn_preferences(messages: Sequence[object], default_mode: str) -> tuple[str, int | None]:
    """Keep request-local choices across answers, resetting on a fresh selection request."""
    mode, count = default_mode, None
    for row in messages:
        if not isinstance(row, Mapping) or row.get("role") != "user":
            continue
        text = str(row.get("content", ""))
        if is_consultation_request(text.casefold()):
            continue
        if decide_workflow(text).analysis_path == "recommendation":
            mode, count = default_mode, None
        mode = recommendation_execution_mode(text, mode)
        requested = requested_candidate_count_from_text(text)
        if requested is not None:
            count = requested
    return mode, count


def _requested_outputs(arguments: Mapping[str, Any], constraints: Mapping[str, Any]) -> tuple[str, ...]:
    """只保留用户显式要求的交付类型，避免把Card误当成管理员默认Report。"""

    output_type = str(constraints.get("output_type", "")).strip().lower()
    if output_type == "both":
        return ("card", "report")
    if output_type in {"card", "quote", "report"}:
        return (output_type,)
    return _text_tuple(arguments.get("requested_outputs", ()))


def _confirmed_execution_modules(requested_outputs: set[str]) -> tuple[str, ...]:
    modules: set[str] = set()
    aliases = {
        "payoff": "payoffer", "payoffer": "payoffer",
        "pricing": "pricer", "pricer": "pricer",
        "backtest": "backtester", "backtester": "backtester",
    }
    modules.update(aliases[item] for item in requested_outputs if item in aliases)
    if requested_outputs.intersection({"card", "report"}):
        modules.update({"payoffer", "pricer", "backtester"})
    if "quote" in requested_outputs:
        modules.add("pricer")
    if not modules:
        modules.add("payoffer")
    return tuple(module for module in ("payoffer", "pricer", "backtester") if module in modules)


def _requested_candidate_count_argument(arguments: Mapping[str, Any]) -> int | None:
    values: list[object] = []
    for key in ("requested_candidate_count", "candidate_count", "selection_spec", "candidate_selection"):
        if key in arguments:
            values.append(arguments[key])
    scalars: list[int] = []
    for raw in values:
        value = raw
        if isinstance(raw, Mapping):
            nested = [raw[key] for key in ("requested_candidate_count", "candidate_count") if key in raw]
            if not nested:
                continue
            if len(nested) > 1 and nested[0] != nested[1]:
                raise ValidationError("候选数量字段冲突")
            value = nested[0]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError("requested_candidate_count必须为1至10的整数")
        scalars.append(value)
    if scalars and any(item != scalars[0] for item in scalars[1:]):
        raise ValidationError("候选数量字段冲突")
    if not scalars:
        return None
    if not 1 <= scalars[0] <= 10:
        raise ValidationError("requested_candidate_count必须位于1至10")
    return scalars[0]


def _same_pending_user_turn(value: object, prompt: object) -> bool:
    return (
        isinstance(value, Mapping)
        and str(value.get("role", "")).lower() == "user"
        and str(value.get("content", "")).strip() == str(prompt or "").strip()
    )


def _pending_recommendation_state(
    recommendation: object,
    *,
    identity: SessionIdentity,
    analysis_case_id: str,
    confirmed_constraints: Mapping[str, Any],
    preset_id: str,
) -> dict[str, Any] | None:
    """Project only current candidate inputs onto the TaskService schema."""

    if not isinstance(recommendation, Mapping) or str(recommendation.get("status", "")).lower() != "pending_approval":
        return None
    raw_candidates = recommendation.get("candidates")
    if not isinstance(raw_candidates, list):
        return None
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_candidate in raw_candidates:
        if not isinstance(raw_candidate, Mapping) or str(raw_candidate.get("library_status", "")) != "ready":
            continue
        missing_inputs = raw_candidate.get("missing_inputs", ())
        underlyings = raw_candidate.get("underlyings")
        if isinstance(underlyings, str) or not isinstance(underlyings, Sequence):
            continue
        ordered_underlyings = [str(item).strip() for item in underlyings if str(item).strip()]
        candidate_id = str(raw_candidate.get("candidate_id", "")).strip()
        product_id = str(raw_candidate.get("product_id", "")).strip()
        rule_revision = raw_candidate.get("rule_revision")
        module_run_refs = _pending_module_run_refs(raw_candidate.get("module_run_refs", ()))
        current_inputs = raw_candidate.get("current_inputs", {})
        if (
            not candidate_id
            or candidate_id in seen
            or not product_id
            or not ordered_underlyings
            or isinstance(rule_revision, bool)
            or not isinstance(rule_revision, int)
            or rule_revision < 1
            or module_run_refs is None
            or not isinstance(current_inputs, Mapping)
        ):
            continue
        # A ready product can still need market data or calculation inputs.
        # Keep it available for module preflight instead of erasing the recommendation.
        current_inputs = dict(current_inputs)
        if isinstance(missing_inputs, Sequence) and not isinstance(missing_inputs, (str, bytes)):
            current_inputs["missing_inputs"] = list(dict.fromkeys(
                str(item).strip() for item in missing_inputs if str(item).strip()
            ))
        seen.add(candidate_id)
        candidates.append({
            "candidate_id": candidate_id,
            "product_id": product_id,
            "rule_revision": rule_revision,
            "product_name": str(raw_candidate.get("product_name", "")).strip(),
            "underlyings": ordered_underlyings,
            "library_status": "ready",
            "current_inputs": dict(current_inputs),
            "module_run_refs": module_run_refs,
            "public_projection": _public_candidate_projection(raw_candidate, identity),
        })
    if not candidates:
        return None
    ranking_spec = recommendation.get("ranking_spec")
    return {
        "status": "pending_approval",
        "state_schema": PENDING_RECOMMENDATION_SCHEMA_ID,
        "analysis_case_id": analysis_case_id,
        "workflow_mode": str(recommendation.get("workflow_mode", "single_agent")),
        "preset_id": preset_id,
        "confirmed_constraints": dict(confirmed_constraints),
        "ranking_spec": dict(ranking_spec) if isinstance(ranking_spec, Mapping) else None,
        "delivery": None,
        "candidates": candidates,
        "approved_candidate_ids": [],
        "requested_outputs": [
            str(item).strip().lower()
            for item in recommendation.get("requested_outputs", ())
            if str(item).strip()
        ],
    }


def _public_candidate_projection(
    candidate: Mapping[str, Any], identity: SessionIdentity,
) -> dict[str, Any]:
    """Keep only the reviewed customer-facing candidate explanation."""

    def text(value: object, fallback: str = "") -> str:
        cleaned = redact_text(value, identity, limit=800).strip()
        return cleaned if cleaned and "[REDACTED]" not in cleaned else fallback

    def items(value: object) -> list[str]:
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            return []
        return [cleaned for item in value[:16] if (cleaned := text(item))]

    return {
        "reason": text(candidate.get("reason"), "与已确认的市场观点和风险约束匹配。"),
        "suitable_for": items(candidate.get("suitable_for")),
        "not_suitable_for": items(candidate.get("not_suitable_for")),
        "main_risks": items(candidate.get("main_risks")),
        "key_terms": _public_display_terms(candidate.get("key_terms"), identity),
    }


def _public_display_terms(value: object, identity: SessionIdentity) -> list[dict[str, str]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return []
    result: list[dict[str, str]] = []
    for row in value[:64]:
        if not isinstance(row, Mapping):
            continue
        label = redact_text(row.get("label"), identity, limit=120).strip()
        display = redact_text(row.get("value"), identity, limit=240).strip()
        if label and display and "[REDACTED]" not in label and "[REDACTED]" not in display:
            result.append({"label": label, "value": display})
    return result


def _pending_module_run_refs(value: object) -> list[dict[str, str]] | None:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return None
    rows: list[dict[str, str]] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        try:
            reference = ModuleRunRef(**{field: raw.get(field) for field in _MODULE_RUN_REF_FIELDS})
        except (TypeError, ValueError):
            return None
        rows.append({field: getattr(reference, field) for field in _MODULE_RUN_REF_FIELDS})
    return sorted(rows, key=lambda item: (item["module"], item["run_id"]))


def _requires_exact_pending_state(recommendation: object) -> bool:
    if not isinstance(recommendation, Mapping) or str(recommendation.get("status", "")).lower() != "pending_approval":
        return False
    candidates = recommendation.get("candidates")
    if not isinstance(candidates, list):
        return False
    return bool(candidates)


def _persisted_constraints(constraints: Mapping[str, Any]) -> dict[str, Any]:
    """Project user constraints onto the TaskService continuation schema.

    Product-owned term overrides are deliberately not duplicated into the
    shared constraint object; each CandidateContract owns its frozen copy.
    """

    return {key: value for key, value in constraints.items() if key not in {"term_overrides", "product_term_overrides"}}




def _pricing_mismatches(
    config: Mapping[str, Any], snapshot: Mapping[str, Any], expected: Mapping[str, Any],
) -> list[str]:
    """Check the requested inputs and the values actually used for pricing."""
    mismatches = [key for key, value in expected.items() if config.get(key) != value]
    level = expected.get("spot", expected.get("initial_spot"))
    if level is not None:
        spots = snapshot.get("spot")
        if not isinstance(spots, Mapping) or list(spots.values()) != [level]:
            if "spot" not in mismatches:
                mismatches.append("spot")
        if "initial_spot" in expected and "initial_spot" not in mismatches:
            refs = snapshot.get("scenario_reference_prices")
            if not isinstance(spots, Mapping) or refs != dict.fromkeys(spots, expected["initial_spot"]):
                mismatches.append("initial_spot")
    if "hv_window" in expected and "hv_window" not in mismatches:
        if snapshot.get("volatility_source") != "historical_volatility":
            mismatches.append("hv_window")
    if "volatility_override" in expected and "volatility_override" not in mismatches:
        applied = snapshot.get("volatility")
        rates = list(applied.values()) if isinstance(applied, Mapping) else [applied]
        if (snapshot.get("volatility_source") != "volatility_override" or not rates
                or any(rate != expected["volatility_override"] for rate in rates)):
            mismatches.append("volatility_override")
    return mismatches


def _pricing_config_for_resolved_contract(
    contract: Mapping[str, Any],
    confirmed_constraints: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Build the one formal Pricer configuration from a frozen contract.

    Analytical is selected when the frozen product supports it. A Monte Carlo-only contract cannot be dispatched
    until the user has provided a positive path count. This function is used
    by both candidate evaluation and report detail valuation.
    """

    terms = contract.get("terms")
    if not isinstance(terms, Mapping):
        raise ValidationError("冻结候选缺少正式合同条款")
    methods = tuple(str(value).strip() for value in terms.get("pricing_methods", ()) if str(value).strip())
    requested_method = confirmed_constraints.get("model_method")
    if requested_method and requested_method not in methods:
        raise ValidationError("用户指定定价方法不适用于当前产品，不能静默替换")
    if requested_method == "analytical" or not requested_method and "analytical" in methods:
        return {"model_method": "analytical"}
    if "monte_carlo" not in methods:
        raise ValidationError("冻结候选未声明可用定价方法")
    value = confirmed_constraints.get("path_count")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return {"model_method": "monte_carlo", "path_count": value}


def _candidate_approval_clauses(prompt: object, pending: Mapping[str, Any] | None = None) -> list[str]:
    """Keep explicit selection clauses separate from questions about other options."""
    clauses = []
    for clause in re.split(r"[，。；;\n]", str(prompt or "").strip().casefold()):
        if re.search(r"[？?]|(?:吗|么|是否|能否|可否)", clause):
            continue
        short = re.sub(r"\s+", "", clause).strip("。！! ")
        if re.fullmatch(r"(?:第[0-9一二两三四五六七八九十]+(?:个|号|项)|前[0-9一二两三四五六七八九十]+个|都选|全选|全部)", short):
            clauses.append(clause)
            continue
        command = re.match(r"^\s*(?:(?:请|我们|我)\s*)?(?:确认|批准|就用|就选|选择|选用|选)\s*(?:推荐结果|推荐候选)?\s*(.*)$", clause)
        if command is None:
            continue
        target = command[1].strip("。！! ")
        if re.match(r"第[0-9一二两三四五六七八九十]+|候选\s*[0-9a-z一二两三四五六七八九十_-]+|[0-9]+\.[0-9]+|[0-9]+(?:个|号|名|项|$)|当前候选|已有候选|上述候选|这个|这些|全部|所有候选", target):
            clauses.append(clause)
            continue
        candidates = pending.get("candidates", ()) if isinstance(pending, Mapping) else ()
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                continue
            for field in ("candidate_id", "product_name"):
                value = str(candidate.get(field) or "").strip().casefold()
                if value and (target == value or target.startswith(value + "和") or target.startswith(value + "与") or target.startswith(value + "、")):
                    clauses.append(clause)
                    break
    return list(dict.fromkeys(clauses))


def _affirmative_candidate_approval(prompt: object, pending: Mapping[str, Any] | None = None) -> bool:
    """Only an affirmative selection command can approve existing contracts."""
    return bool(_candidate_approval_clauses(prompt, pending))


def _pending_request_changed(prompt: object, pending: Mapping[str, Any] | None) -> bool:
    """A new explicit input cannot silently approve a frozen old contract."""
    if not isinstance(pending, Mapping):
        return False
    text = str(prompt or "")
    current = merge_confirmed_constraints({}, [{"role": "user", "content": text}])
    stored = pending.get("confirmed_constraints", {})
    candidates = [row for row in pending.get("candidates", ()) if isinstance(row, Mapping)]
    for key, value in current.items():
        if key == "underlying":
            if any(row.get("underlyings") != [value] for row in candidates):
                return True
        elif key in {"term_overrides", "product_term_overrides"}:
            if any(any(row.get("current_inputs", {}).get("term_overrides", {}).get(term) != amount
                       for term, amount in confirmed_term_overrides({key: value}, product_id=row.get("product_id")).items())
                   for row in candidates):
                return True
        elif stored.get(key) != value:
            return True
    from runtime.workflow_policy import requests_named_recommendation
    if requests_named_recommendation(text):
        for label, preset in (("独立评议", "independent-council"), ("产品交易循环", "product-trader-loop"), ("约束排序", "constraint-ranking")):
            if label in text and pending.get("preset_id") != preset:
                return True
    return False


def _selected_candidate_ids(
    prompt: object,
    arguments: Mapping[str, Any],
    pending: Mapping[str, Any] | None,
) -> list[str]:
    """Resolve an ordered user selection to authoritative candidate IDs."""

    if _starts_new_recommendation(prompt, pending) or _pending_request_changed(prompt, pending):
        return []
    if not _affirmative_candidate_approval(prompt, pending):
        return []
    if not isinstance(pending, Mapping):
        return []
    raw_candidates = pending.get("candidates")
    if isinstance(raw_candidates, (str, bytes)) or not isinstance(raw_candidates, Sequence):
        return []
    candidates = [dict(item) for item in raw_candidates if isinstance(item, Mapping)]
    candidate_ids = [str(item.get("candidate_id", "")).strip() for item in candidates]
    if not candidate_ids or len(set(candidate_ids)) != len(candidate_ids):
        return []
    supplied = arguments.get("approved_candidate_ids")
    if supplied is not None:
        if isinstance(supplied, (str, bytes)) or not isinstance(supplied, Sequence):
            raise ValidationError("approved_candidate_ids必须是有序数组")
        selected = [str(item).strip() for item in supplied]
        if not selected or any(not item for item in selected) or len(set(selected)) != len(selected):
            raise ValidationError("approved_candidate_ids不能为空或重复")
        if any(item not in candidate_ids for item in selected):
            raise ValidationError("approved_candidate_ids包含未知candidate_id")
        # The model may resolve IDs, but cannot replace the user's named or
        # ordered choice. The same deterministic parser remains authoritative.
        return selected if selected == _selected_candidate_ids(prompt, {}, pending) else []
    text = re.sub(r"\s+", "", "，".join(_candidate_approval_clauses(prompt, pending))).strip().lower()
    short = text.strip("，。；;！？!?")
    if short in {"都选", "全选", "全部"}:
        return candidate_ids
    first = re.fullmatch(r"前([0-9一二两三四五六七八九十]+)个", short)
    if first:
        count = int(first[1]) if first[1].isdigit() else {"一":1,"二":2,"两":2,"三":3,"四":4,"五":5,"六":6,"七":7,"八":8,"九":9,"十":10}.get(first[1], 0)
        return candidate_ids[:count] if 0 < count <= len(candidate_ids) else []
    direct = sorted(
        (
            (text.find(candidate_id.lower()), candidate_id)
            for candidate_id in candidate_ids
            if candidate_id.lower() in text
        ),
        key=lambda item: item[0],
    )
    if direct:
        return [candidate_id for _, candidate_id in direct]
    ranked: list[tuple[int, str]] = []
    chinese_numbers = {
        "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
        "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    }
    # One pass preserves mixed Chinese/numeric order; an unknown rank invalidates
    # the whole selection instead of silently approving its valid subset.
    for matched in re.finditer(r"(?:第|选择|选|候选)\s*(\d{1,2}|[一二两三四五六七八九十])(?![\d.])(?:个|号|名|项)?", text):
        value = matched.group(1)
        rank = int(value) if value.isdigit() else chinese_numbers[value]
        if not 1 <= rank <= len(candidate_ids):
            return []
        ranked.append((matched.start(), candidate_ids[rank - 1]))
    if ranked:
        ordered = [candidate_id for _, candidate_id in ranked]
        return list(dict.fromkeys(ordered))
    named: list[tuple[int, str]] = []
    for candidate in candidates:
        candidate_id = str(candidate.get("candidate_id", "")).strip()
        for field in ("product_id", "product_name"):
            value = str(candidate.get(field, "")).strip().lower()
            position = text.find(value) if value else -1
            if position >= 0:
                named.append((position, candidate_id))
                break
    if named:
        if len({position for position, _ in named}) != len(named):
            return []
        return list(dict.fromkeys(candidate_id for _, candidate_id in sorted(named)))
    if len(candidate_ids) == 1 and _approval_text(prompt):
        return list(candidate_ids)
    return []


def _starts_new_recommendation(prompt: object, pending: Mapping[str, Any] | None = None) -> bool:
    text = str(prompt or "").strip().casefold()
    if decide_workflow(text).reason_code != "structure_selection_required":
        return False
    return not _affirmative_candidate_approval(text, pending)


def _has_candidate_selection_intent(prompt: object, pending: Mapping[str, Any] | None = None) -> bool:
    if _starts_new_recommendation(prompt, pending):
        return False
    text = str(prompt or "").strip().casefold()
    return _affirmative_candidate_approval(text, pending)


def _approved_candidate_ids(pending: Mapping[str, Any]) -> list[str]:
    value = pending.get("approved_candidate_ids")
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return []
    result = [str(item).strip() for item in value if str(item).strip()]
    return result if len(result) == len(set(result)) else []


def _display_terms(
    contract: Mapping[str, Any], registry: Mapping[str, Any], constraints: Mapping[str, Any],
) -> list[dict[str, str]]:
    """将Core合同的受控字段投影为确认前可见的专业条款摘要。"""

    identity = contract.get("identity") if isinstance(contract.get("identity"), Mapping) else {}
    terms = contract.get("terms") if isinstance(contract.get("terms"), Mapping) else {}
    sources = contract.get("term_sources") if isinstance(contract.get("term_sources"), Mapping) else {}
    catalog = registry.get("term_catalog") if isinstance(registry.get("term_catalog"), Mapping) else {}
    result = [{
        "label": "标的",
        "value": "、".join(str(item) for item in identity.get("underlyings", ())),
        "source": "用户输入",
    }]
    if constraints.get("horizon"):
        result.append({"label": "研究期限", "value": str(constraints["horizon"]), "source": "用户输入"})
    labels = {
        "T": "合同期限",
        "K": "执行水平",
        "K1": "低执行水平",
        "K2": "高执行水平",
        "K3": "第三执行水平",
        "K4": "第四执行水平",
        "Pi_0": "权利金",
        "P_net": "净权利金",
        "c": "票息",
        "c_max": "最高票息",
        "alpha": "参与率",
        "H_KO": "敲出障碍",
        "H_KI": "敲入障碍",
        "B": "气囊障碍",
        "observation_price": "观察价格",
        "O_KO": "敲出观察日程",
        "O_KI": "敲入观察日程",
        "Oc": "票息观察日程",
        "exercise_style": "到期行权方式",
        "settlement": "结算方式",
    }
    preferred = (
        "T", "K", "K1", "K2", "K3", "K4", "Pi_0", "P_net", "c", "c_max", "alpha",
        "H_KO", "H_KI", "B", "observation_price", "O_KO", "O_KI", "Oc", "exercise_style", "settlement",
    )
    ignored = {"S0", "S0Vec", "N", "Nvar", "Nvega", "G", "pricing_methods", "constraints"}
    ordered_keys = (*preferred, *(key for key in terms if key not in preferred and key not in ignored))
    for key in ordered_keys:
        value = terms.get(key)
        if key not in terms or isinstance(value, (Mapping, list, tuple)):
            continue
        definition = catalog.get(key)
        label = str(definition.get("name_zh", labels.get(key, key))) if isinstance(definition, Mapping) else labels.get(key, key)
        source = "用户输入" if sources.get(key) == "override" else "拟采用参数"
        result.append({"label": label, "value": str(value), "source": source})
    return result


def _normalized_module_status(value: Mapping[str, Any]) -> str:
    raw = str(value.get("status", "")).strip().lower()
    raw = raw or ("succeeded" if value.get("ok") is True else "failed")
    status = {
        "completed": "succeeded", "complete": "succeeded", "unavailable": "unsupported", "timeout": "timed_out",
    }.get(raw, raw)
    if status not in {"succeeded", "partial", "failed", "unsupported", "cancelled", "timed_out"}:
        raise ValidationError("候选预选计算返回未知状态")
    return status


def _continuation_recommendation_set(
    task_id: str,
    catalog_version: str,
    pending: Mapping[str, Any] | None,
    *,
    status: str,
    candidate_status: str = "candidate",
    analysis_status: str = "not_started",
    delivery_status: str = "not_requested",
) -> dict[str, Any]:
    """Restore a public RecommendationSet from current candidate snapshots."""

    state = dict(pending or {})
    constraints = state.get("confirmed_constraints")
    candidate_rows = state.get("candidates")
    approved_candidate_ids = _approved_candidate_ids(state)
    candidates: list[RecommendationCandidate] = []
    if (
        isinstance(constraints, Mapping)
        and isinstance(candidate_rows, Sequence)
        and not isinstance(candidate_rows, (str, bytes))
    ):
        for rank, candidate_data in enumerate(candidate_rows, start=1):
            public_projection = candidate_data.get("public_projection") if isinstance(candidate_data, Mapping) else None
            if not isinstance(candidate_data, Mapping) or not isinstance(public_projection, Mapping):
                continue
            try:
                candidate_id = _identifier(candidate_data.get("candidate_id"), "candidate_id")
                candidates.append(RecommendationCandidate(
                    candidate_id=candidate_id,
                    product_id=_identifier(candidate_data.get("product_id"), "product_id"),
                    rule_revision=int(candidate_data.get("rule_revision")),
                    underlyings=tuple(str(item).strip() for item in candidate_data.get("underlyings", ()) if str(item).strip()),
                    rank=rank,
                    reason=str(public_projection.get("reason", "")),
                    suitable_for=tuple(map(str, public_projection.get("suitable_for", ()))),
                    not_suitable_for=tuple(map(str, public_projection.get("not_suitable_for", ()))),
                    main_risks=tuple(map(str, public_projection.get("main_risks", ()))),
                    library_status="ready",
                    product_name=str(candidate_data.get("product_name", "")).strip() or None,
                    current_inputs=dict(candidate_data.get("current_inputs", {})),
                    key_terms=tuple(
                        dict(item) for item in public_projection.get("key_terms", ())
                        if isinstance(item, Mapping)
                    ),
                    candidate_status=(candidate_status if candidate_id in approved_candidate_ids else "candidate"),
                ))
            except (TypeError, ValueError, ValidationError):
                continue
    requested_outputs = tuple(str(item) for item in state.get("requested_outputs", ()))
    workflow_mode = str(state.get("workflow_mode", "single_agent"))
    if workflow_mode not in {"single_agent", "multi_agent", "degraded_single_agent"}:
        workflow_mode = "single_agent"
    result = RecommendationSet(
        schema=RECOMMENDATION_SET_SCHEMA,
        task_id=task_id,
        run_id=f"recommend-{task_id}",
        analysis_case_id=str(state.get("analysis_case_id") or f"chat-{task_id}"),
        catalog_version=catalog_version,
        route="recommendation",
        workflow_mode=workflow_mode,
        status=status,
        primary_candidate_id=(candidates[0].candidate_id if candidates else None),
        candidates=tuple(candidates),
        analysis_status=analysis_status,
        delivery_status=delivery_status,
        requested_outputs=requested_outputs,
    )
    public = result.to_dict()
    public["approved_candidate_ids"] = list(approved_candidate_ids)
    return public


def _confirmation_unavailable(
    task_id: str,
    catalog_version: str,
    pending: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "route": {"fixed_recommendation_workflow": True, "route": "recommendation"},
        "recommendation_set": _continuation_recommendation_set(
            task_id, catalog_version, pending, status="unavailable", analysis_status="not_started", delivery_status="unavailable",
        ),
        "next_step": "当前候选条款暂无法受控校验。请稍后重试推荐。",
    }


def _approval_text(value: object) -> bool:
    text = str(value or "").strip().lower()
    if not text or re.search(
        r"(?:不|别|无需|不用|不要|禁止)[^，。！？,.!?]*(?:确认|同意|执行|批准)", text,
    ) or any(word in text for word in ("不同意", "取消", "先不要")):
        return False
    return any(word in text for word in ("确认", "同意", "按此", "按这个", "继续执行", "继续生成", "继续分析", "可以执行", "好的", "好，"))


def _saved_recommendation_preset(
    gateway: object,
    identity: SessionIdentity,
    arguments: Mapping[str, Any],
) -> str:
    """Use App settings as the production authority for recommendation topology."""

    resolver = getattr(gateway, "multi_agent_recommendation_preset_for", None)
    if callable(resolver):
        return str(resolver(identity)).strip().lower()
    # Narrow compatibility path for isolated adapters that do not own App
    # settings. Production ModelGateway always implements the resolver.
    return str(arguments.get("recommendation_preset", "sequential-deliberation")).strip().lower()


def _identifier(value: object, field: str) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", text):
        raise ValidationError(f"{field}无效")
    return text


def _safe_model_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    """Bound long evidence while preserving the typed Recommender contract."""
    text = str(value)
    if len(text) > 80_000:
        raise ValidationError("Recommender步骤上下文超过安全上限")
    return dict(value)


def _hidden_model_field(value: object, prefix: str = "") -> str | None:
    """Separate private model output from legitimate analysis requirement fields."""
    private = {"analysis", "reasoning", "reasoning_content", "chain_of_thought", "thinking",
               "secret", "token", "password", "api_key", "access_token", "refresh_token"}
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", str(key)).lower().replace("-", "_")
            path = f"{prefix}.{key}" if prefix else str(key)
            if normalized in private or normalized.endswith(("_password", "_api_key", "_secret", "_access_token", "_refresh_token")):
                return path[:160]
            nested = _hidden_model_field(item, path)
            if nested:
                return nested
    elif isinstance(value, list):
        for index, item in enumerate(value):
            nested = _hidden_model_field(item, f"{prefix}[{index}]")
            if nested:
                return nested
    return None


def _contains_hidden_model_field(value: object) -> bool:
    return _hidden_model_field(value) is not None


__all__ = ("AppAgentPort", "AppConversationToolExecutor", "AppKnowledgePort", "AppToolPort", "RecommenderAdapter")


def _product_term_overrides(product, proposed, confirmed):
    """Apply shared user assignments only where the registered product defines them.

    Retain unknown role-supplied fields so contract validation still rejects typos.
    User assignments take precedence over role proposals for applicable terms.
    """
    vocabulary = product.get("terms", {})
    scoped = {key: value for key, value in proposed.items()
              if key in vocabulary or key not in confirmed}
    scoped.update({key: value for key, value in confirmed.items() if key in vocabulary})
    return scoped
