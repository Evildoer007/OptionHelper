"""Recommender唯一领域入口与当前候选工作流。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import re
from typing import Any, Mapping, Sequence
from uuid import uuid4

from .agent_steps import AuditRecorder, AgentStepRunner, MODE_ONE_ROLE_NAMES, canonical_hash
from .candidate_builder import build_candidates
from .config import RecommenderConfig
from .constraint_ranking import (
    METRIC_SOURCES,
    bind_confirmed_risk_constraints,
    confirmed_risk_constraints,
    apply_reviewer_verdict,
    parse_reviewer_ranking_verdict,
    parse_specifier_ranking_spec,
    rank_candidates,
    required_metric_sources,
    required_modules,
)
from .evidence_retriever import retrieve_evidence
from .evaluation_evidence import read_evaluation_records
from .executor import ALLOWED_MODULES, execute
from .interaction import (
    delivery_preferences_from_text,
    question_covered_by_confirmed_terms,
    merge_confirmed_constraints,
    requested_product_ids,
    requested_candidate_count_from_text,
    requested_comparison_products,
)
from .intent_router import route_intent
from .models import (
    EvaluationRecord,
    ModelCapability,
    RECOMMENDATION_SET_SCHEMA,
    RecommendationCase,
    RankingSpec,
    RecommendationCandidate,
    RecommendationSet,
    RecommendationValidationError,
    RouteDecision,
    public_text,
)
from .ports import (
    AgentPort,
    HttpAgentPort,
    HttpEndpoint,
    HttpKnowledgePort,
    HttpToolPort,
    KnowledgePort,
    ToolPort,
)
from .product_trader_loop import LoopCandidate, ProductTraderLoop, ProductTraderRound, attach_host_evaluations, trader_decisions_for_candidates
from .research_session import ResearchSession
from runtime.research_policy import depth_policy, preset_definitions, blocked_research_modules


def _resolve_role_clarification(value, confirmed_constraints, audit, role):
    """Keep the role receipt, record the Host decision, and continue research."""
    question = value.get("next_question")
    if not question or not question_covered_by_confirmed_terms(question, confirmed_constraints):
        return value
    audit.append("clarification", "already_confirmed", agent_role=role,
                 input_value={"question": question}, output_value={"next_question": None},
                 detail={"basis": "explicit_user_term_permissions"})
    return {**value, "next_question": None}


def _mode_one_interpreter_input(case):
    return {
        "prompt": case.prompt,
        "research_context": case.research_context,
        "confirmed_constraints": dict(case.confirmed_constraints),
        "rule": "仅把用户原文或confirmed_constraints中的事实标为已确认；research_context是待核实研究资料，不能作为用户确认。用户允许默认时，明确列出研究假设并继续推荐，不把缺少完整定价条款变成固定问卷；只有确实阻塞本次操作的缺口才追问，一次最多一个next_question。",
    }


def _mode_one_reviewer_input(case, proposals, evidence):
    return {
        "case": case.to_dict(), "proposals": proposals,
        "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
        "rule": "只审阅已有product_id；新增product_id将导致整步失败。",
    }


def _configure_research_runner(runner, session, tool_port):
    """Use the same request-owned validation gates for direct and staged hosts."""
    runner.result_validator = session.validate_citations
    runner.input_validator = session.require_complete_inputs
    runner.catalog_provider = session.catalog_for_validation
    validate_terms = getattr(tool_port, "validate_product_terms", None)
    if callable(validate_terms):
        runner.term_validator = lambda product_id, terms: validate_terms(
            product_id, terms, confirmed_constraints=session.case.confirmed_constraints, check_limits=False)
    proposal_context = getattr(tool_port, "proposal_term_context", None)
    if callable(proposal_context):
        runner.proposal_context_provider = lambda role, request: proposal_context(
            {row["product_id"] for row in session.catalog_for_validation(role, request)},
            confirmed_constraints=session.case.confirmed_constraints)


DEFAULT_REQUESTED_CANDIDATE_COUNT = 3
MAX_REQUESTED_CANDIDATE_COUNT = 10


class RecommenderUnavailable(RuntimeError):
    """必要正式端口未注入或不可达。"""


class RecommendationInputRequired(RuntimeError):
    """正式运行前仍缺少一个当前输入。"""

    def __init__(self, field: str, question: str) -> None:
        super().__init__(question)
        self.field = str(field)
        self.question = str(question)


_ROUTE_TOOLS = {
    "chat": frozenset(),
    "knowledge": frozenset({"knowledger"}),
    "data": frozenset({"knowledger", "datafetcher"}),
    "direct_execution": frozenset({"datafetcher", "payoffer", "pricer", "backtester"}),
    "existing_report": frozenset({"reporter"}),
    "maintenance": frozenset(),
    "freeform": frozenset({"knowledger", *ALLOWED_MODULES}),
}


def capability(config: RecommenderConfig | None = None) -> dict[str, Any]:
    config = config or RecommenderConfig.from_environment()
    preset_roles = {key: value['roles'] for key,value in preset_definitions().items()}
    configured = {
        "model_gateway": bool(config.model_gateway_url),
        "knowledger": bool(config.knowledger_url),
        "tool_gateway": bool(config.tool_gateway_url),
    }
    return {
        "ok": all(configured.values()),
        "module": "recommender",
        "status": "ready" if all(configured.values()) else "unconfigured",
        "schema": RECOMMENDATION_SET_SCHEMA,
        "actions": ["recommend", "recommend_fixed", "confirmation_inputs", "execute_confirmed"],
        "routes": [
            "chat", "knowledge", "data", "direct_execution", "recommendation",
            "professional_report", "existing_report", "maintenance", "freeform",
        ],
        "agent_roles": list(preset_roles[config.multi_agent_preset]),
        "agent_role_display_names": dict(MODE_ONE_ROLE_NAMES),
        "external_ports": configured,
        "fully_configured": all(configured.values()),
    }


def confirmation_inputs(
    candidates: Sequence[RecommendationCandidate],
    candidate_ids: Sequence[str] | None = None,
) -> tuple[Mapping[str, Any], ...]:
    """投影用户确认的当前候选输入，不生成或保存已编译产品对象。"""

    rows = tuple(candidates)
    if any(not isinstance(item, RecommendationCandidate) for item in rows):
        raise RecommendationValidationError("candidates必须为RecommendationCandidate数组")
    index = {item.candidate_id: item for item in rows}
    if len(index) != len(rows):
        raise RecommendationValidationError("candidate_id必须唯一")
    selected = tuple(index) if candidate_ids is None else tuple(str(item).strip() for item in candidate_ids)
    if len(selected) != len(set(selected)):
        raise RecommendationValidationError("candidate_ids不得重复")
    unknown = sorted(set(selected) - set(index))
    if unknown:
        raise RecommendationValidationError(f"确认了不存在的候选：{','.join(unknown)}")
    return tuple(index[item].to_confirmation_dict() for item in selected)


class RecommenderService:
    def __init__(
        self,
        *,
        agent_port: AgentPort,
        knowledge_port: KnowledgePort | None = None,
        tool_port: ToolPort | None = None,
        config: RecommenderConfig | None = None,
        review_policy_id: str = "standard-review",
    ) -> None:
        self.agent_port = agent_port
        self.knowledge_port = knowledge_port
        self.tool_port = tool_port
        self.config = config or RecommenderConfig()
        self.review_policy_id = str(review_policy_id).strip().lower()

    def recommend(self, request: RecommendationCase | Mapping[str, Any]) -> Mapping[str, Any]:
        result, _ = self._recommend_with_domain(request)
        return result

    def recommend_fixed(
        self,
        request: RecommendationCase | Mapping[str, Any],
        *,
        workflow: str = "recommendation",
    ) -> Mapping[str, Any]:
        result, _ = self._recommend_with_domain(request, workflow=workflow)
        return result

    def confirmation_inputs(
        self,
        candidates: Sequence[RecommendationCandidate],
        candidate_ids: Sequence[str] | None = None,
    ) -> tuple[Mapping[str, Any], ...]:
        return confirmation_inputs(candidates, candidate_ids)

    def execute_confirmed(
        self,
        candidates: Sequence[RecommendationCandidate],
        *,
        candidate_ids: Sequence[str],
        requested_outputs: Sequence[str],
        task_id: str,
        run_id: str,
        tenant_id: str = "local",
    ) -> tuple[RecommendationCandidate, ...]:
        """让Hosted层按最新OptionReg编译已确认当前输入并运行明确请求的模块。"""

        confirmation_inputs(candidates, candidate_ids)
        audit = AuditRecorder("single_agent")
        runner = AgentStepRunner(self.agent_port, "single_agent", audit)
        return execute(
            candidates,
            approved_candidate_ids=candidate_ids,
            requested_outputs=requested_outputs,
            tenant_id=tenant_id,
            task_id=task_id,
            run_id=run_id,
            step_runner=runner,
            tool_port=self.tool_port,
        )

    def _recommend_with_domain(
        self,
        request: RecommendationCase | Mapping[str, Any],
        *,
        workflow: str | None = None,
    ) -> tuple[Mapping[str, Any], RecommendationSet | None]:
        count = _requested_candidate_count_from_request(request)
        case = _case_from_request(request)
        case = _bind_requested_candidate_count(case, count)
        if workflow is None:
            route = route_intent(case.prompt)
        else:
            route_name = str(workflow).strip().lower()
            if route_name not in {"recommendation", "professional_report"}:
                raise ValueError("固定Recommender workflow仅支持recommendation或professional_report")
            requested, declined = delivery_preferences_from_text(case.prompt.lower())
            if route_name == "professional_report" and declined and not requested:
                route_name = "recommendation"
            route = RouteDecision(
                route=route_name,
                confidence=1.0,
                reason="App Agent显式请求固定结构推荐Workflow",
                fixed_recommendation_workflow=True,
                agent_policy="capability_based",
            )
        if route.fixed_recommendation_workflow:
            recommendation = self._run_recommendation(case, route=route)
            return {"route": route.to_dict(), "recommendation_set": recommendation.to_dict()}, recommendation
        return {"route": route.to_dict(), "freeform": self._run_freeform(case, route)}, None

    def _run_recommendation(self, case: RecommendationCase, *, route: RouteDecision) -> RecommendationSet:
        run_id = case.run_id or f"recommend_{uuid4().hex[:12]}"
        case = _prepare_recommendation_case(case)
        # Let the selected agent assess genuine information gaps. A research
        # recommendation does not require every executable contract parameter.
        try:
            model_capability = self.agent_port.capability()
            mode = self._workflow_mode(model_capability)
        except Exception as error:
            audit = AuditRecorder("single_agent")
            return self._unavailable_set(case, route, run_id, "single_agent", audit, error)
        audit = AuditRecorder(mode)
        audit.append(
            "agent_mode", "selected", agent_role=None,
            input_value={
                "configured": self.config.agent_mode,
                "model_id": model_capability.model_id,
                "structured_output": model_capability.structured_output,
                "tool_calling": model_capability.tool_calling,
                "multi_agent": model_capability.multi_agent,
                "max_parallel_agents": model_capability.max_parallel_agents,
            },
            output_value={"selected": mode},
            detail={"configured": self.config.agent_mode, "selected": mode},
        )
        audit.append("route", "complete", agent_role=None, input_value={"prompt": case.prompt}, output_value=route.to_dict())
        if self.review_policy_id != "standard-review":
            return self._unavailable_set(
                case, route, run_id, mode, audit,
                RecommenderUnavailable(f"ReviewPolicy未启用：{self.review_policy_id or '<empty>'}"),
            )
        audit.append(
            "review_policy", "selected", agent_role=None,
            input_value={"policy_id": self.review_policy_id},
            output_value={"policy_id": "standard-review", "execution": "mode_builtin_terminal_role"},
            detail={
                "additional_agent_run": False,
                "mode1_terminal_role": "Reviewer",
                "mode2_terminal_role": "Reviewer",
                "mode3_terminal_role": "Moderator",
                "mode4_terminal_role": "Reviewer",
            },
        )
        audit.append(
            "mode1_role_mapping", "complete", agent_role=None,
            input_value={"wire_roles": list(MODE_ONE_ROLE_NAMES)},
            output_value={"display_names": dict(MODE_ONE_ROLE_NAMES)},
            detail={"model_slots_use_wire_roles": True},
        )
        runner = AgentStepRunner(self.agent_port, mode, audit)
        preset = self.config.multi_agent_preset
        blocked_modules = blocked_research_modules(case.prompt)
        self._research = ResearchSession(case, self.tool_port, preset_id=preset,
                                         calculation_allowed=len(blocked_modules) < 3)
        _configure_research_runner(runner, self._research, self.tool_port)
        binder = getattr(self.agent_port,"bind_research_session",None)
        try:
            if callable(binder):binder(self._research)
            if preset == "independent-council":
                return self._run_independent_council(case, route, run_id, mode, audit, runner)
            if preset == "product-trader-loop":
                return self._run_product_trader_loop(case, route, run_id, mode, audit, runner)
            if preset == "constraint-ranking":
                return self._run_constraint_ranking(case, route, run_id, mode, audit, runner)
            return self._run_fixed(case, route, run_id, mode, audit, runner)
        except RecommendationInputRequired as error:
            return self._input_required_set(case, route, run_id, mode, audit, error)
        except Exception as error:
            return self._unavailable_set(case, route, run_id, mode, audit, error)
        finally:
            self._research.close()
            if callable(binder):binder(None)

    @staticmethod
    def _input_required_set(case, route, run_id, mode, audit, error):
        audit.append("workflow", "pending", agent_role=None,
            input_value={"case": case.analysis_case_id},
            output_value={"missing_information": [error.field], "next_question": error.question})
        return RecommendationSet(
            schema=RECOMMENDATION_SET_SCHEMA, task_id=case.task_id, run_id=run_id,
            analysis_case_id=case.analysis_case_id, catalog_version=case.catalog_version,
            route=route.route, workflow_mode=mode, status="pending_question",
            primary_candidate_id=None, candidates=(), requested_outputs=case.requested_outputs,
            missing_information=(error.field,), next_question=error.question,
            requested_candidate_count=_requested_candidate_count(case), returned_candidate_count=0,
            audit_trail=tuple(audit.events))

    def _workflow_mode(self, capability: ModelCapability) -> str:
        if not capability.structured_output:
            raise RecommenderUnavailable("当前模型不支持结构化输出，不能生成严格RecommendationSet")
        if self.config.agent_mode == "single":
            return "single_agent"
        if self.config.agent_mode == "multi":
            if not capability.supports_multi_agent_workflow:
                raise RecommenderUnavailable("当前宿主不能提供独立子Agent，无法执行必须多Agent的推荐")
            return "multi_agent"
        return "multi_agent" if capability.supports_multi_agent_workflow else "single_agent"

    def _run_fixed(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        run_id: str,
        mode: str,
        audit: AuditRecorder,
        runner: AgentStepRunner,
    ) -> RecommendationSet:
        intent = runner.run("Interpreter", _mode_one_interpreter_input(case))
        intent = _resolve_role_clarification(intent, case.confirmed_constraints, audit, "Interpreter")
        if intent.get("next_question"):
            raise RecommendationInputRequired("research_scope", intent["next_question"])
        evidence = self._retrieve(case, intent.get("research_queries", ()), audit)
        selector_input = {
            "case": case.to_dict(), "intent": dict(intent),
            "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
            "max_candidates": min(_requested_candidate_count(case), self.config.max_candidates),
        }
        # A single conversation can revise its proposal without spawning roles.
        # Keep the legacy multi-session preset's existing budget unchanged.
        attempts = self.config.max_loop_rounds if mode == "single_agent" else 1
        for attempt in range(attempts):
            research = runner.run("Selector", selector_input)
            critic = runner.run("Reviewer", _mode_one_reviewer_input(case, research.get("proposals", ()), evidence))
            evidence = self._research.merge_catalog_evidence(evidence)
            candidates, rejected = self._build_candidates(research, critic, evidence=evidence,
                run_id=run_id, max_candidates=min(_requested_candidate_count(case), self.config.max_candidates),
                confirmed_constraints=case.confirmed_constraints)
            if len(candidates) >= _requested_candidate_count(case) or not rejected or attempt + 1 == attempts:
                return self._candidate_set(case, route, run_id, mode, audit, candidates, rejected)
            audit.append("proposal_revision", "revision_required", agent_role="SingleAgent.Selector",
                input_value={"attempt": attempt + 1}, output_value={"rejected_candidates": list(rejected)})
            selector_input = {**selector_input, "phase": "rework", "previous_proposals": research,
                "reviewer_feedback": critic, "rejected_candidates": list(rejected),
                "retained_candidates": [item.to_dict() for item in candidates],
                "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
                "rule": "保留仍适用的候选，处理具体拒绝原因后重新提交方案。不得放宽用户硬约束；没有合适产品时返回空proposals，不为完成流程强行推荐。"}

    def _complete_mode_one(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        run_id: str,
        mode: str,
        audit: AuditRecorder,
        step_runner: AgentStepRunner,
        *,
        evidence: Sequence[Any],
        research: Mapping[str, Any],
        critic: Mapping[str, Any],
        catalog_session: ResearchSession | None = None,
        preserve_research_evidence: bool = False,
    ) -> RecommendationSet:
        del step_runner
        session = catalog_session if catalog_session is not None else getattr(self, "_research", None)
        if catalog_session is not None:
            evidence = catalog_session.merge_catalog_evidence(evidence)
        candidates, rejected = self._build_candidates(
            research,
            critic,
            evidence=evidence,
            run_id=run_id,
            max_candidates=min(_requested_candidate_count(case), self.config.max_candidates),
            confirmed_constraints=case.confirmed_constraints,
            research_session=session,
        )
        if preserve_research_evidence:
            # A moderator may select or explain existing contracts, but cannot
            # introduce unreviewed terms while reusing another branch's facts.
            unregistered = tuple(item for item in candidates if not session.contains_contract(item))
            rejected = (*rejected, *({"candidate_id": item.candidate_id, "product_id": item.product_id,
                "reason": "汇总条款不属于已登记研究候选，需先交设计角色修订并重新验证", "source": "council_contract_gate"}
                for item in unregistered))
            candidates = tuple(item for item in candidates if item not in unregistered)
            candidates = tuple(session.attach_candidate_evidence(item) for item in candidates)
        return self._candidate_set(
            case, route, run_id, mode, audit, candidates, rejected,
            research_session=session,
            research_evidence=((council_research_evidence(candidates, catalog_session)
                                if self.config.multi_agent_preset == "independent-council"
                                else candidate_research_evidence(candidates, catalog_session))
                               if catalog_session is not None else ()),
        )

    def _run_independent_council(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        run_id: str,
        mode: str,
        audit: AuditRecorder,
        runner: AgentStepRunner,
    ) -> RecommendationSet:
        framing = runner.run("Framer", {
            "prompt": case.prompt,
            "research_context": case.research_context,
            "confirmed_constraints": dict(case.confirmed_constraints),
        })
        framing = _resolve_role_clarification(framing, case.confirmed_constraints, audit, "Framer")
        if framing.get("next_question"):
            raise RecommendationInputRequired("research_scope", framing["next_question"])
        evidence = self._retrieve(case, framing.get("research_queries", ()), audit)
        dependencies = _requested_research_modules(case, self._research)
        comparison_scope = requested_comparison_products(case.prompt, evidence)
        budget = depth_policy(case.research_depth)["calculations"]
        # For named products, schedule one complete set of calculations across
        # the independent branches before spending on duplicate evaluations.
        split_comparison = bool(comparison_scope and len(comparison_scope) <= self.config.max_candidates
                                and len(comparison_scope) * len(dependencies) <= budget)
        branch_limit = len(comparison_scope) if split_comparison else min(_requested_candidate_count(case), self.config.max_candidates)
        if dependencies and not split_comparison:
            branch_limit = min(branch_limit, max(1, budget // (2 * len(dependencies))))
        shared = {
            "case": case.to_dict(),
            "framing": dict(framing),
            "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
            "max_candidates": branch_limit,
            **({"comparison_scope": comparison_scope} if split_comparison else {}),
        }
        allocation = dict(zip(sorted(comparison_scope), ("Matcher", "Hedger") * len(comparison_scope)))
        for role in ("Matcher", "Hedger"):
            self._research.restrict_role(role, ())
        proposal_input = {
            **shared, "phase": "proposal",
            "rule": "先独立提出候选及依据，交给Host登记；收到registered_candidates后再按其中的candidate_id计算，不用product_id代替。",
        }
        branches = runner.run_named({"Matcher": proposal_input, "Hedger": proposal_input})
        research_requests = {}
        for role in ("Matcher", "Hedger"):
            for attempt in range(2):
                proposed = branches[role].get("proposals", ())
                evidence = self._research.merge_catalog_evidence(evidence)
                branch_candidates, rejected = self._build_candidates(
                    {"proposals": proposed}, {"reviews": _accepting_reviews(proposed)},
                    evidence=evidence, run_id=run_id + "-" + role,
                    max_candidates=branch_limit,
                    confirmed_constraints=case.confirmed_constraints,
                )
                if branch_candidates:
                    break
                reasons = list(rejected) or [{"reason": "没有提交候选"}]
                if attempt == 1:
                    detail = "；".join(str(item["reason"]) for item in reasons)
                    raise RecommendationValidationError(f"{role}候选无法登记：{detail}")
                branches[role] = runner.run(role, {
                    **proposal_input, "phase": "candidate_repair",
                    "own_proposals": branches[role], "rejected_candidates": reasons,
                    "rule": "候选尚未登记。根据具体原因修正proposals并保留用户硬约束；此阶段不计算。",
                })
            self._research.register(branch_candidates)
            self._research.restrict_role(role, branch_candidates)
            for candidate in branch_candidates:
                if (candidate.library_status == "ready" and dependencies
                    and (not split_comparison or allocation.get(candidate.product_id) == role)):
                    self._research.evaluate({"candidate_id": candidate.candidate_id, "modules": list(dependencies),
                        "round_no": 1, "question": "取得用户明确要求的研究结果，供独立角色复核"}, role=role)
            permitted = {item["evidence_id"] for item in self._research.catalog_for_validation(
                role, {"input": {"evidence": shared["evidence"]}})}
            own_evidence = [item for item in evidence if item.evidence_id in permitted]
            research_requests[role] = {
                **shared, **self._research.catalog_for_research(own_evidence, branch_candidates),
                "phase":"research", "own_proposals":branches[role],
                "registered_candidates":[item.to_dict() for item in branch_candidates],
                "research":{**self._research.context(),"candidates":[item.to_confirmation_dict() for item in branch_candidates]},
                "evidence_results": self._research.read(role=role),
                "rule":"先核对已完成的本分支计算，不重复计算。更新proposals说明和缺项，保留已登记term_overrides及真实未知项，不读取另一角色意见。"
                       + ("本分支只预计算分配到的产品，其余已登记产品做条款复核；待汇总后由Moderator核对两边计算。" if split_comparison else ""),
            }
        branches.update(runner.run_named(research_requests))
        self._research.share_evidence()
        evidence = self._research.merge_catalog_evidence(evidence)
        shared = {**shared, "evidence": [item.to_dict(include_excerpt=True) for item in evidence]}
        review_limit = depth_policy(case.research_depth)["council_reviews"]
        moderated = runner.run("Moderator", {
            **shared, "review_rounds_remaining": review_limit,
            "research_evidence": self._research.read(),
            "matcher": dict(branches["Matcher"]),
            "hedger": dict(branches["Hedger"]),
        })
        for review_index in range(review_limit):
            requests = moderated.get("refinement_requests", ())
            if not requests: break
            if not isinstance(requests, (list,tuple)):
                raise RecommendationValidationError("refinement_requests必须为数组")
            targeted = {}
            for request in requests:
                if not isinstance(request,Mapping) or request.get("role") not in {"Matcher","Hedger"} or not str(request.get("question","")).strip():
                    raise RecommendationValidationError("复核必须指定有效角色和具体问题")
                role=request["role"]
                if role in targeted:raise RecommendationValidationError("同一轮复核角色不得重复")
                targeted[role]={**shared,"phase":"review","question":request["question"],
                    "previous_opinion":branches[role],"discussion":moderated,
                    "rule":"只处理指定问题，先读取本分支已有结果。区分可由现有证据回答的问题与确实缺少的数据，不为补文字重新计算。",
                    "research":self._research.context(),"research_evidence":self._research.read()}
            branches.update(runner.run_named(targeted))
            moderated=runner.run("Moderator",{**shared,"matcher":branches["Matcher"],"hedger":branches["Hedger"],
                "review_index":review_index+1,"review_rounds_remaining":review_limit-review_index-1,
                "research_evidence":self._research.read(),
                "rule":"仅依据已验证证据汇总，保留未解决分歧；无需再复核时refinement_requests为空。"})
        unresolved = tuple(moderated.get("refinement_requests", ()))
        audit.append(
            "council", "partial" if unresolved else "complete", agent_role=None,
            input_value={"roles": ["Framer", "Matcher", "Hedger", "Moderator"]},
            output_value={"proposal_count": len(moderated.get("proposals", ())),
                          "unresolved_reviews": [dict(item) for item in unresolved]},
            detail={"stop_reason": "review_limit" if unresolved else "resolved"},
        )
        result = self._complete_mode_one(
            case, route, run_id, mode, audit, runner,
            evidence=evidence,
            research={"proposals": moderated.get("proposals", ())},
            critic={"reviews": moderated.get("reviews", ())},
            catalog_session=self._research, preserve_research_evidence=True,
        )
        candidates = result.candidates
        limitations = tuple(f"{item['role']}尚需复核：{item['question']}" for item in unresolved)
        return replace(result, candidates=candidates,
                       primary_candidate_id=candidates[0].candidate_id if candidates else None,
                       status="partial" if unresolved and candidates else result.status,
                       limitations=(*result.limitations, *limitations))

    def _run_product_trader_loop(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        run_id: str,
        mode: str,
        audit: AuditRecorder,
        runner: AgentStepRunner,
    ) -> RecommendationSet:
        evidence = self._retrieve(case, _research_queries(case), audit)
        comparison_only = not self._research.calculation_allowed
        structurer = runner.run("Structurer", {
            "comparison_only": comparison_only,
            "case": case.to_dict(),
            "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
            "max_candidates": min(max(_requested_candidate_count(case), len(requested_comparison_products(case.prompt, evidence))), self.config.max_candidates),
        })
        evidence = self._research.merge_catalog_evidence(evidence)
        candidates, rejected = self._build_candidates(
            {"proposals": structurer.get("proposals", ())},
            {"reviews": _accepting_reviews(structurer.get("proposals", ()))},
            evidence=evidence,
            run_id=run_id,
            max_candidates=min(max(_requested_candidate_count(case), len(requested_comparison_products(case.prompt, evidence))), self.config.max_candidates),
            confirmed_constraints=case.confirmed_constraints,
        )
        preflight_failures = [row for row in rejected if row.get("source") == "proposal_constraint_gate"]
        if not candidates and preflight_failures and not comparison_only:
            # Repair design before spending the quick mode's single financial
            # evaluation round. Unknown risk bounds are not feasible designs.
            structurer = runner.run("Structurer", {
                "phase": "preflight_repair", "case": case.to_dict(),
                "preflight_rejections": preflight_failures,
                "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
                "max_candidates": min(max(_requested_candidate_count(case), len(requested_comparison_products(case.prompt, evidence))), self.config.max_candidates),
                "rule": "当前拟议方案均未通过合同预检。只使用已登记且有资料证据的产品，保持用户硬约束。"
                        "缺少风险边界证据的方案不能作为满足限制的候选；可修订未锁定条款，"
                        "或从已有资料选择有可核验风险边界的其他产品，不调用计算工具。"
                        "返回完整proposals和evaluation_plan。确实无可行方案则返回空数组。仅有这一次设计修订机会。",
            })
            evidence = self._research.merge_catalog_evidence(evidence)
            candidates, rejected = self._build_candidates(
                {"proposals": structurer.get("proposals", ())},
                {"reviews": _accepting_reviews(structurer.get("proposals", ()))},
                evidence=evidence, run_id=run_id,
                max_candidates=min(max(_requested_candidate_count(case), len(requested_comparison_products(case.prompt, evidence))), self.config.max_candidates),
                confirmed_constraints=case.confirmed_constraints,
            )
        if not candidates:
            return self._candidate_set(case, route, run_id, mode, audit, (), rejected)
        if comparison_only:
            # The Host, not the model's evaluation_plan, decides whether any
            # financial execution is allowed for a comparison-only request.
            comparison = runner.run("Trader", {
                "comparison_only": True,
                "case": case.to_dict(),
                "proposals": [dict(item) for item in structurer.get("proposals", ())
                              if item.get("product_id") in {candidate.product_id for candidate in candidates}],
                "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
                "rule": "只依据产品资料比较适用性和风险；无计算结果，不得声称已定价、回测或验证金融指标。",
            })
            products = {item.product_id for item in candidates}
            reviews = comparison.get("reviews", ())
            reviewed = [item.get("product_id") for item in reviews]
            if len(reviewed) != len(set(reviewed)) or set(reviewed) != products:
                raise RecommendationValidationError("Trader比较必须逐一覆盖当前候选，不得新增产品")
            evidence = self._research.merge_catalog_evidence(evidence)
            compared, comparison_rejected = self._build_candidates(
                {"proposals": [item for item in structurer.get("proposals", ()) if item.get("product_id") in products]},
                comparison, evidence=evidence, run_id=run_id,
                max_candidates=min(max(_requested_candidate_count(case), len(requested_comparison_products(case.prompt, evidence))), self.config.max_candidates),
                confirmed_constraints=case.confirmed_constraints,
            )
            reviewer = runner.run("Reviewer", {
                "comparison_only": True, "candidates": [item.to_dict() for item in compared],
                "rule": "仅复核资料比较，不存在定价或回测结果；只能整体批准或拒绝。",
            })
            verdict = parse_reviewer_ranking_verdict(reviewer)
            audit.append("comparison", "complete", agent_role=None,
                         input_value={"comparison_only": True},
                         output_value={"executed_modules": [], "approved": verdict.approved})
            if not verdict.approved:
                return self._candidate_set(case, route, run_id, mode, audit, (),
                                           (*rejected, *comparison_rejected, {"reason": verdict.reason or "Reviewer拒绝", "source": "Reviewer"}))
            return self._candidate_set(case, route, run_id, mode, audit, compared, (*rejected, *comparison_rejected))
        ready = tuple(item for item in candidates if item.library_status == "ready")
        pending = {item.candidate_id: item for item in candidates if item.library_status != "ready"}
        if not ready:
            return self._candidate_set(case, route, run_id, mode, audit, candidates, rejected)
        self._research.register(ready)
        loop = ProductTraderLoop.start(ready, max_rounds=depth_policy(case.research_depth)["product_iterations"])
        ready_products = {item.product_id for item in ready}
        dependencies = _requested_research_modules(case, self._research)
        current_plan = loop.plan_round(_structurer_loop_plan(loop, {
            **dict(structurer), "evaluation_plan": [
                item for item in structurer.get("evaluation_plan", ()) if item.get("product_id") in ready_products
            ],
        }, required_modules=dependencies, blocked_modules=self._research.blocked_modules))
        accepted: dict[str, RecommendationCandidate] = {}
        reviewer_feedback = None
        while True:
            current_candidates = [plan.candidate.candidate for plan in current_plan.plans]
            self._research.register(current_candidates)
            # The design plan is already registered and validated. Fulfil its
            # declared evidence dependencies before asking for a verdict;
            # optional follow-up research remains the Trader's responsibility.
            for plan in current_plan.plans:
                candidate = plan.candidate.candidate
                prior = self._research.result_for(candidate, plan.modules, current_plan.round_no)
                missing = [module for module in plan.modules
                           if prior["module_statuses"].get(module) not in {"succeeded", "partial"}]
                if missing:
                    self._research.evaluate({"candidate_id": candidate.candidate_id,
                        "modules": missing, "round_no": current_plan.round_no,
                        "question": "执行设计者已登记的本轮计算计划，供Trader核验"})
            trader = runner.run("Trader", {
                "case": case.to_dict(), "round": current_plan.to_dict(),
                "reviewer_feedback": reviewer_feedback,
                "research": self._research.context(),
                "evidence": self._research.read(),
                "rule": "先按需调用研究工具验证候选，读取真实结果后再作决定；没有证据不能接受。需要修改时把具体问题交给Structurer。",
            })
            host_results = {plan.candidate.candidate.candidate_id:
                self._research.result_for(plan.candidate.candidate, plan.modules, current_plan.round_no)
                for plan in current_plan.plans}
            attached = attach_host_evaluations(current_plan,
                {key:{field:value for field,value in row.items() if field not in {"candidate_id","product_id","rule_revision","message","verified_module_summaries"}}
                 for key,row in host_results.items()},tenant_id=case.tenant_id,task_id=case.task_id)
            # Missing or failed evidence can never be promoted by model prose.
            decisions = trader.get("evaluations", ())
            for decision in decisions:
                if isinstance(decision, dict) and decision.get("decision")=="accept":
                    decision_candidate_id=decision.get("candidate_id")
                    row=host_results.get(decision_candidate_id)
                    if row and any(status not in {"succeeded","partial"} for status in row["module_statuses"].values()):
                        decision.update(decision="rework",term_adjustments={})
            transition = loop.apply_trader_output(attached, _trader_loop_decisions(attached, trader))
            accepted.update({item.candidate_id: item for item in transition.accepted_candidates})
            audit.append(
                "product_trader_round", "complete", agent_role=None,
                input_value={"round_no": attached.round_no},
                output_value={
                    "accepted_candidate_ids": sorted(accepted),
                    "reworked_candidate_ids": list(transition.reworked_candidate_ids),
                },
            )
            if transition.next_loop is None:
                selected = tuple(
                    accepted.get(item.candidate_id, pending.get(item.candidate_id))
                    for item in candidates if item.candidate_id in accepted or item.candidate_id in pending
                )
                returned = tuple({"candidate_id": row.get("candidate_id"), "product_id": row.get("product_id"),
                                  "reason": row.get("reason") or "本轮仍需修订，快速档已结束。", "source": "Trader"}
                                 for row in decisions if row.get("decision") == "rework")
                rejected = (*rejected, *returned)
                if not selected:
                    return self._candidate_set(case, route, run_id, mode, audit, (), rejected)
                selected_ids = {item.candidate_id for item in selected}
                final_research = self._research.context()
                final_research["candidates"] = [item for item in final_research["candidates"]
                                                 if item["candidate_id"] in selected_ids]
                final_evidence = [item for item in self._research.read()
                                  if item["candidate_id"] in selected_ids]
                selected, verdict, reviewer = self._finalize_reviewed_candidates(
                    case, selected, runner, final_research, final_evidence,
                    current_plan.round_no, allow_narrative_repair=bool(accepted),
                )
                if verdict.approved:
                    return self._candidate_set(case, route, run_id, mode, audit, selected, rejected)
                if current_plan.round_no >= loop.max_rounds or not accepted:
                    return self._candidate_set(case, route, run_id, mode, audit, (),
                        (*rejected, {"reason": verdict.reason or "Reviewer拒绝", "source": "Reviewer"}))
                reviewer_feedback = dict(reviewer)
                # Reopen only the reviewed candidates with their current terms.
                # The shared round limit still bounds both kinds of return.
                loop = ProductTraderLoop(
                    tuple(LoopCandidate(item, dict(item.current_inputs.get("term_overrides", {})))
                          for item in accepted.values()),
                    current_plan.round_no + 1, loop.allowed_term_keys, loop.max_rounds,
                )
                accepted.clear()
            else:
                loop = transition.next_loop
            redesign = runner.run("Structurer", {
                "case": case.to_dict(), "phase": "rework",
                "round_no": loop.round_no,
                "current_candidates": [item.candidate.to_dict() for item in loop.candidates if item.status == "open"],
                "trader_feedback": dict(trader), "reviewer_feedback": reviewer_feedback,
                "host_results": host_results, "research": self._research.context(),
                "rule": "处理Trader或Reviewer的具体问题；返回evaluation_plan，每项含product_id、modules、term_overrides。保持用户硬约束。",
            })
            current_plan = loop.plan_round(_structurer_loop_plan(loop, redesign, required_modules=dependencies,
                                                               blocked_modules=self._research.blocked_modules))

    def _finalize_reviewed_candidates(self, case, selected, runner, research, evidence,
                                      round_no, *, allow_narrative_repair):
        """Resolve review wording without reopening verified contracts or calculations."""
        feedback = None
        for attempt in range(2 if allow_narrative_repair else 1):
            finalized = runner.run("Structurer", {
                "phase": "finalize", "case": case.to_dict(),
                "current_candidates": [item.to_dict() for item in selected],
                "research": research, "evidence": evidence, "reviewer_feedback": feedback,
                "rule": "计算已结束。不改条款、不发起新计算。candidate_narratives按本次需求的推荐顺序排列，首项为首选。"
                        "根据已验证结果解释取舍，不沿用计算前的提案顺序。若有reviewer_feedback，逐项修订其指出的叙述与排序问题。"
                        "区分合同研究假设、理论价值和实际成交条件。用户已确认默认条款假设时，可在同一单位和期限下比较假设成本，必须明确不是市场报价。"
                        "合同保证金事实只适用于完整登记合同，拆腿、市场保证金与成交成本未核验时保留执行前限制，不声称交易可执行。"
                        "删除已由本轮计算解决的缺项，保留真实未知项；不把历史最差收益写成合同最大亏损。",
            })
            narratives = {row["candidate_id"]: row for row in finalized["candidate_narratives"]}
            by_id = {item.candidate_id: item for item in selected}
            selected = tuple(replace(by_id[candidate_id], rank=index, **{
                key: row[key] if key == "reason" else tuple(row[key])
                for key in ("reason", "suitable_for", "not_suitable_for", "main_risks", "missing_inputs")
            }) for index, (candidate_id, row) in enumerate(narratives.items(), start=1))
            reviewer = runner.run("Reviewer", {
                "case": case.to_dict(), "candidates": [item.to_dict() for item in selected],
                "round_no": round_no, "research": research, "evidence": evidence,
                "rule": "只能批准或拒绝，不改条款。首项和rank=1均为拟交付首选，核对其是否符合用户已确认的市场判断与目标。"
                        "按已确认的合同研究假设审查；未取得市场报价、拆腿保证金和流动性须披露，不可声称已核验，但不能仅因这些交易条件未核验拒绝合同假设下的研究。"
                        "按同一研究假设口径比较权利金是允许的，不能把它表述为实际成交成本。四舍五入或约数在单位一致且与事实相符时，不构成财务错误。"
                        "不从用户未提及的行情或限制增加硬约束。若首选与已确认偏好矛盾，或计算缺失、事实不符，明确拒绝并指出具体问题。",
            })
            verdict = parse_reviewer_ranking_verdict(reviewer)
            if verdict.approved:
                return selected, verdict, reviewer
            feedback = dict(reviewer)
        return selected, verdict, reviewer

    def _evaluate_round(
        self,
        case: RecommendationCase,
        round_plan: ProductTraderRound,
        audit: AuditRecorder,
    ) -> tuple[ProductTraderRound, Mapping[str, Mapping[str, Any]]]:
        evaluator = getattr(self.tool_port, "evaluate_candidate", None)
        if not callable(evaluator):
            raise RecommenderUnavailable("product-trader-loop需要Hosted候选评估端口")
        host_results: dict[str, Mapping[str, Any]] = {}
        attachable: dict[str, Mapping[str, Any]] = {}
        for plan in round_plan.plans:
            current = plan.candidate.candidate
            response = evaluator(
                candidate=current.to_confirmation_dict(),
                confirmed_constraints=dict(case.confirmed_constraints),
                modules=plan.modules,
                term_overrides=dict(plan.candidate.term_overrides),
                candidate_id=current.candidate_id,
                round_no=round_plan.round_no,
            )
            if not isinstance(response, Mapping):
                raise RecommendationValidationError("Hosted候选评估结果必须为对象")
            row = dict(response)
            _validate_generated_identity(row, current)
            host_results[current.candidate_id] = row
            attachable[current.candidate_id] = {
                key: value for key, value in row.items()
                if key not in {"candidate_id", "product_id", "rule_revision"}
            }
            audit.append(
                "candidate_evaluation", "complete", agent_role=None,
                input_value=current.to_confirmation_dict(),
                output_value={
                    "candidate_id": current.candidate_id,
                    "product_id": current.product_id,
                    "rule_revision": current.rule_revision,
                    "modules": list(plan.modules),
                },
            )
        return attach_host_evaluations(
            round_plan, attachable, tenant_id=case.tenant_id, task_id=case.task_id,
        ), host_results

    def _build_candidates(self, research, critic, *, research_session=None, **kwargs):
        """Reject an infeasible proposal individually; retain other valid designs."""
        validate = getattr(self.tool_port, "validate_product_terms", None)
        session = research_session if research_session is not None else getattr(self, "_research", None)
        if callable(validate) and (session is None or session.calculation_allowed):
            kwargs["candidate_validator"] = lambda product_id, terms: validate(
                product_id, terms, confirmed_constraints=kwargs.get("confirmed_constraints", {}))
        return build_candidates(research, critic, **kwargs)

    def _repair_ranking_proposals(self, case, spec, generated, candidates, rejected, evidence, runner, run_id):
        """Return known infeasible designs once before spending calculation budget.

        A default contract failing a limit does not prove that the product has
        no feasible registered terms. Keep valid proposals untouched and ask
        their designer to revise only rejected proposals, with the same limits.
        """
        failures = [row for row in rejected if row.get("source") == "proposal_constraint_gate"]
        if not failures:
            return candidates, rejected, evidence
        preview = getattr(self.tool_port, "proposal_term_context", None)
        if callable(preview) and candidates:
            context = preview([item.product_id for item in candidates],
                              confirmed_constraints=case.confirmed_constraints)
            required = {metric for metric, source in required_metric_sources(spec).items()
                        if source == "contract_terms"}
            ready = {item.product_id for item in candidates if item.library_status == "ready"}
            if any(row.get("product_id") in ready
                   and required.issubset(row.get("contract_term_preview", {}))
                   for row in context.get("products", ())):
                return candidates, rejected, evidence
        elif candidates:
            return candidates, rejected, evidence
        rejected_products = {row["product_id"] for row in failures}
        revised = runner.run("Generator", {
            "phase": "preflight_repair", "case": case.to_dict(), "ranking_spec": spec.to_dict(),
            "current_proposals": [row for row in generated.get("proposals", ())
                                  if row["product_id"] in rejected_products],
            "preflight_rejections": failures, "allowed_product_ids": sorted(rejected_products),
            "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
            "rule": "这些提案的默认或拟议条款已被合同预检拒绝，不代表产品不可调整。"
                    "根据proposal_term_context和具体拒绝原因，修订未锁定且已登记的参数；"
                    "如登记了可行数量上界，可提出相应数量并说明参与率与权利金。"
                    "只返回当前被拒绝产品的修订提案，不能修改其他候选、放宽确认约束、"
                    "新增产品或调用计算工具。确实无可行修订时返回空proposals。仅有这一次修订机会。",
        })
        revisions = {row["product_id"]: row for row in revised.get("proposals", ())}
        merged = {"proposals": [revisions.get(row["product_id"], row)
                                for row in generated.get("proposals", ())]}
        evidence = self._research.merge_catalog_evidence(evidence)
        candidates, rejected = self._build_candidates(
            merged, {"reviews": _accepting_reviews(merged["proposals"])}, evidence=evidence,
            run_id=run_id, max_candidates=min(_requested_candidate_count(case), self.config.max_candidates),
            confirmed_constraints=case.confirmed_constraints,
        )
        return candidates, rejected, evidence

    def _run_constraint_ranking(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        run_id: str,
        mode: str,
        audit: AuditRecorder,
        runner: AgentStepRunner,
    ) -> RecommendationSet:
        specified = runner.run("Specifier", {
            "prompt": case.prompt,
            "research_context": case.research_context,
            "confirmed_constraints": dict(case.confirmed_constraints),
        })
        specified = _resolve_role_clarification(specified, case.confirmed_constraints, audit, "Specifier")
        if specified.get("next_question"):
            raise RecommendationInputRequired("ranking_preferences", specified["next_question"])
        from .interaction import requests_ascending_expiry_loss
        spec = bind_confirmed_risk_constraints(
            parse_specifier_ranking_spec(specified.get("ranking_spec", {})), case.confirmed_constraints)
        # A requested contractual loss order cannot be silently replaced by
        # the minimum of a finite historical sample.
        if requests_ascending_expiry_loss(case.prompt):
            spec = replace(spec, sort_keys=({"metric": "contract_loss_bound", "direction": "asc", "missing_policy": "exclude"},))
        elif re.search(r"(?:到期|合同)(?:结算)?最大(?:亏损|损失)", case.prompt):
            spec = replace(spec, sort_keys=tuple({**dict(key), "metric": "contract_loss_bound"}
                if key["metric"] == "max_loss_contract_settlement_return" else key for key in spec.sort_keys))
        evidence = self._retrieve(case, specified.get("research_queries", ()), audit)
        generated = runner.run("Generator", {
            "case": case.to_dict(),
            "ranking_spec": spec.to_dict(),
            "evidence": [item.to_dict(include_excerpt=True) for item in evidence],
            "max_candidates": min(max(_requested_candidate_count(case), len(requested_comparison_products(case.prompt, evidence))), self.config.max_candidates),
        })
        evidence = self._research.merge_catalog_evidence(evidence)
        candidates, rejected = self._build_candidates(
            generated,
            {"reviews": _accepting_reviews(generated.get("proposals", ()))},
            evidence=evidence,
            run_id=run_id,
            max_candidates=min(max(_requested_candidate_count(case), len(requested_comparison_products(case.prompt, evidence))), self.config.max_candidates),
            confirmed_constraints=case.confirmed_constraints,
        )
        candidates, rejected, evidence = self._repair_ranking_proposals(
            case, spec, generated, candidates, rejected, evidence, runner, run_id)
        if not candidates:
            return self._candidate_set(case, route, run_id, mode, audit, (), rejected)
        pending = tuple(item for item in candidates if item.library_status != "ready")
        candidates = tuple(item for item in candidates if item.library_status == "ready")
        if not candidates:
            return self._candidate_set(case, route, run_id, mode, audit, pending, rejected)
        rejected = (*rejected, *({
            "candidate_id": item.candidate_id, "product_id": item.product_id,
            "reason": "资料尚未就绪，未参与金融排序", "source": "evidence_gate",
        } for item in pending))
        evaluator = getattr(self.tool_port, "evaluate_candidate", None)
        if not callable(evaluator):
            raise RecommenderUnavailable("constraint-ranking需要Hosted候选评估端口")
        modules = tuple(dict.fromkeys((*required_modules(spec),
                                      *_requested_research_modules(case, self._research))))
        if not self._research.calculation_allowed or self._research.blocked_modules.intersection(modules):
            raise RecommendationInputRequired(
                "ranking_preferences",
                "当前排序指标需要你已禁止的计算，本轮不会启动这些模块。是否改为仅依据产品条款比较结构？",
            )
        metric_sources = required_metric_sources(spec)
        metrics_by_candidate: dict[str, Mapping[str, Any]] = {}
        evaluated = {}
        next_batch = list(candidates)
        reviewer_feedback = None
        known = {item.candidate_id:item for item in candidates}
        fingerprints = {canonical_hash({"product_id":item.product_id,"underlyings":item.underlyings,
                         "terms":item.current_inputs.get("term_overrides",{})}) for item in candidates}
        for batch_no in range(1, 2+depth_policy(case.research_depth)["ranking_supplements"]):
            for candidate in next_batch:
                self._research.register([candidate])
                prior = self._research.result_for(candidate, modules, batch_no)
                missing = [module for module in modules
                           if prior["module_statuses"].get(module) not in {"succeeded", "partial"}]
                if missing:
                    self._research.evaluate({"candidate_id": candidate.candidate_id,
                        "modules": missing, "round_no": batch_no,
                        "question": "取得已冻结排序规则所需指标，供Evaluator核验"})
                runner.run("Evaluator", {
                    "case":case.to_dict(),"candidate":candidate.to_dict(),"ranking_spec":spec.to_dict(),
                    "required_modules":list(modules),"batch_no":batch_no,
                    "reviewer_feedback":reviewer_feedback,
                    "research":self._research.context(),"evidence":self._research.read(candidate.candidate_id),
                    "rule":"自主调用研究工具取得所需指标，先读已有证据，只补缺失部分。总结assessment，不自创指标和评分。",
                })
                row = self._research.result_for(candidate, modules, batch_no)
                records = read_evaluation_records(row,candidate_id=candidate.candidate_id,modules=modules,
                    round_no=batch_no,tenant_id=case.tenant_id,task_id=case.task_id)
                evaluated[candidate.candidate_id] = replace(candidate,evaluation_records=records,
                    module_run_refs=tuple(item.module_run_ref for item in records if item.module_run_ref is not None),
                    module_statuses={item.module:item.status for item in records})
                metrics_by_candidate[candidate.candidate_id] = _ranking_metrics(row,metric_sources,records)
                audit.append("candidate_evaluation","complete",agent_role="Evaluator",
                    input_value=candidate.to_confirmation_dict(),output_value={"batch_no":batch_no,"module_statuses":row["module_statuses"]})
            ranking = rank_candidates(spec,tuple(evaluated.values()),metrics_by_candidate)
            reviewer = runner.run("Reviewer",{
                "case": case.to_dict(),
                "ranking_spec":spec.to_dict(),"ranking_decisions":[item.to_dict() for item in ranking.decisions],
                "candidates":[item.to_dict() for item in ranking.ranked_candidates],
                "exclusions":[{"candidate_id":item.candidate_id,"reasons":list(item.reasons)} for item in ranking.exclusions],
                "verified_evidence": {candidate_id: self._research.read(candidate_id)
                                      for candidate_id in evaluated},
                "rule": "按当前合同的Host计算证据审核指标及FactRef；候选生成时的missing_inputs是计算前状态，须与本次证据核对。无有效证据仍应拒绝。",
                "batch_no":batch_no})
            reviewed = apply_reviewer_verdict(ranking,parse_reviewer_ranking_verdict(reviewer))
            if reviewed.approved and len(ranking.ranked_candidates)>=_requested_candidate_count(case):break
            if batch_no > depth_policy(case.research_depth)["ranking_supplements"] or self._research.context()["remaining_calculations"]==0:break
            reviewer_feedback = dict(reviewer)
            # Revisit rejected evidence even when all module runs succeeded.
            next_batch=[known[key] for key,item in evaluated.items()
                        if not reviewed.approved or any(status not in {"succeeded","partial"} for status in item.module_statuses.values())]
            if len(ranking.ranked_candidates)<_requested_candidate_count(case):
                supplements=runner.run("Generator",{
                    "case":case.to_dict(),"ranking_spec":spec.to_dict(),"phase":"supplement",
                    "evidence":[item.to_dict(include_excerpt=True) for item in evidence],
                    "existing_candidates":[item.to_dict() for item in evaluated.values()],
                    "exclusions":[{"candidate_id":item.candidate_id,"reasons":list(item.reasons)} for item in ranking.exclusions],
                    "reviewer_feedback":reviewer,"max_candidates":_requested_candidate_count(case)-len(ranking.ranked_candidates),
                    "rule":"仅补充不足部分，保持排序规则；没有新方案可返回空proposals，不重复已有相同条款。"})
                evidence = self._research.merge_catalog_evidence(evidence)
                added, omitted=self._build_candidates(supplements,{"reviews":_accepting_reviews(supplements.get("proposals",()))},
                    evidence=evidence,run_id=run_id+"-supplement-"+str(batch_no),
                    max_candidates=self.config.max_candidates,confirmed_constraints=case.confirmed_constraints)
                rejected=(*rejected,*omitted)
                for item in added:
                    fingerprint=canonical_hash({"product_id":item.product_id,"underlyings":item.underlyings,
                                               "terms":item.current_inputs.get("term_overrides",{})})
                    if fingerprint in fingerprints or item.library_status!="ready":continue
                    fingerprints.add(fingerprint);known[item.candidate_id]=item;next_batch.append(item)
            if not next_batch:break
        ranking_rejected=tuple({"candidate_id":item.candidate_id,"reason":";".join(item.reasons),"source":"constraint_ranking"} for item in ranking.exclusions)
        if not reviewed.approved:
            return self._candidate_set(case,route,run_id,mode,audit,(),
                (*rejected,*ranking_rejected,{"reason":reviewed.rejection_reason or "Reviewer拒绝，仍有待解决问题","source":"Reviewer"}),ranking_spec=spec.to_dict())
        return self._candidate_set(case,route,run_id,mode,audit,reviewed.ranking.ranked_candidates,
            (*rejected,*ranking_rejected),ranking_spec=spec.to_dict())

    def _retrieve(
        self,
        case: RecommendationCase,
        raw_queries: object,
        audit: AuditRecorder,
    ) -> tuple[Any, ...]:
        if self.knowledge_port is None:
            raise RecommenderUnavailable("结构推荐需要Knowledger正式端口")
        named_products = requested_product_ids(case.prompt)
        queries = tuple(dict.fromkeys((*named_products, *(_strings(raw_queries) or _research_queries(case)))))
        evidence = retrieve_evidence(
            self.knowledge_port,
            catalog_version=case.catalog_version,
            queries=queries[: self.config.max_research_queries],
        )
        if not evidence:
            fallback = _research_queries(case)[: self.config.max_research_queries]
            if tuple(queries) != fallback:
                evidence = retrieve_evidence(self.knowledge_port, catalog_version=case.catalog_version, queries=fallback)
                queries = tuple(dict.fromkeys((*queries, *fallback)))
        if named_products:
            verified = {item.product_id for item in evidence}
            if not set(named_products).issubset(verified):
                raise RecommendationInputRequired("research_scope", "指定产品的资料未能核验，请检查产品名称后重试。" if len(named_products) == 1 else "本次指定的结构中有产品资料未能核验，暂时无法完成两者的对比。")
            evidence = tuple(item for item in evidence if item.product_id in named_products)
        audit.append(
            "evidence", "complete" if evidence else "empty", agent_role=None,
            input_value={"queries": queries},
            output_value={
                "evidence_ids": [item.evidence_id for item in evidence],
                "catalog_version": case.catalog_version,
            },
        )
        return evidence

    def _enforce_user_risk_constraints(self, case, candidates, *, research_session=None):
        """All presets pass the same immutable-contract gate before delivery."""
        from .interaction import requests_ascending_expiry_loss
        rules = confirmed_risk_constraints(case.confirmed_constraints)
        ordered = requests_ascending_expiry_loss(case.prompt)
        if not candidates or not (rules or ordered):
            return tuple(candidates), ()
        metric = "contract_loss_bound" if ordered else next(iter(rules))
        spec = RankingSpec(ranking_spec_id="confirmed-user-risk-limits", hard_constraints=rules,
                           sort_keys=({"metric": metric, "direction": "asc", "missing_policy": "exclude"},),
                           tie_break_policy="candidate_id")
        metric_sources = {key: "contract_terms" for key in (*rules, metric)}
        accepted, rejected = [], []
        observed_loss = {}
        for candidate in candidates:
            if candidate.library_status != "ready":
                # Retain research-only proposals without claiming risk validation.
                # Their pending_terms state cannot authorize financial execution.
                accepted.append(candidate)
                continue
            session = research_session if research_session is not None else getattr(self, "_research", None)
            if session is None:
                raise RecommenderUnavailable("当前推荐缺少独立研究会话，不能验证风险约束")
            session.register([candidate])
            row = session.result_for(candidate, ("payoffer", "pricer", "backtester"), 1)
            if not any(fact.get("source") == "contract_terms" for fact in row["verified_metrics"].values()):
                if session.calculation_allowed and "payoffer" not in session.blocked_modules:
                    session.evaluate({"candidate_id": candidate.candidate_id, "modules": ["payoffer"],
                        "round_no": 1, "question": "核验用户硬约束对应的当前合同现金流及保证金条件"})
                    row = session.result_for(candidate, ("payoffer", "pricer", "backtester"), 1)
            modules = tuple(module for module, status in row["module_statuses"].items() if status in {"succeeded", "partial"})
            row = session.result_for(candidate, modules, 1)
            records = read_evaluation_records(row, candidate_id=candidate.candidate_id, modules=modules,
                round_no=1, tenant_id=case.tenant_id, task_id=case.task_id)
            metrics = _ranking_metrics(row, metric_sources, records)
            ranked = rank_candidates(spec, (candidate,), {candidate.candidate_id: metrics})
            if ranked.ranked_candidates:
                if ordered:
                    observed_loss[candidate.candidate_id] = metrics["contract_terms"][metric]
                accepted.append(replace(candidate, evaluation_records=records,
                    module_run_refs=tuple(record.module_run_ref for record in records if record.module_run_ref),
                    module_statuses={record.module: record.status for record in records}))
            else:
                reasons = [reason for exclusion in ranked.exclusions for reason in exclusion.reasons]
                rejected.append({"candidate_id": candidate.candidate_id, "product_id": candidate.product_id,
                                 "source": "confirmed_user_constraints", "reason": ";".join(reasons)})
        if ordered:
            accepted.sort(key=lambda item: observed_loss.get(item.candidate_id, float("inf")))
        return tuple(accepted), tuple(rejected)

    def _candidate_set(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        run_id: str,
        mode: str,
        audit: AuditRecorder,
        candidates: Sequence[RecommendationCandidate],
        rejected: Sequence[Mapping[str, Any]],
        *,
        ranking_spec: Mapping[str, Any] | None = None,
        research_evidence: tuple[Mapping[str, Any], ...] | None = None,
        research_session: ResearchSession | None = None,
    ) -> RecommendationSet:
        candidates, constraint_rejections = self._enforce_user_risk_constraints(case, candidates, research_session=research_session)
        rejected = (*rejected, *constraint_rejections)
        current = tuple(
            replace(item, rank=index, candidate_status=(
                "pending_confirmation" if item.library_status == "ready" else "pending_terms"
            ))
            for index, item in enumerate(candidates, start=1)
        )
        audit.append(
            "aggregation", "complete" if current else "failed", agent_role=None,
            input_value={"requested_candidate_count": _requested_candidate_count(case)},
            output_value={
                "candidate_ids": [item.candidate_id for item in current],
                "current_inputs": [item.to_confirmation_dict() for item in current],
            },
        )
        limitations: tuple[str, ...] = ()
        if not current:
            limitations = ("当前证据和约束未形成可确认候选。",)
        elif len(current) < _requested_candidate_count(case):
            limitations = (f"仅有{len(current)}个候选通过当前证据与约束校验。",)
        if any(item.library_status != "ready" for item in current):
            limitations += ("部分候选资料尚未就绪，仅保留研究说明，未执行金融计算。",)
        confirmable = any(item.library_status == "ready" for item in current)
        if current and not confirmable and set(case.requested_outputs).intersection({'report', 'reporter', 'quote'}):
            gaps = [str(gap).strip() for item in current
                    for gap in item.missing_inputs if str(gap).strip()]
            if gaps:
                raise RecommendationInputRequired('candidate_terms',
                    '当前方案尚不能进入计算，需明确：'+gaps[0]+'。请补充该条件，回答后继续本任务研究。')
        spec_id = str(ranking_spec.get("ranking_spec_id")) if ranking_spec is not None else None
        return RecommendationSet(
            schema=RECOMMENDATION_SET_SCHEMA,
            task_id=case.task_id,
            run_id=run_id,
            analysis_case_id=case.analysis_case_id,
            catalog_version=case.catalog_version,
            route=route.route,
            workflow_mode=mode,
            status="pending_approval" if confirmable else "partial" if current else "unavailable",
            primary_candidate_id=current[0].candidate_id if current else None,
            candidates=current,
            requested_outputs=case.requested_outputs,
            rejected=tuple(dict(item) for item in rejected),
            limitations=limitations,
            audit_trail=tuple(audit.events),
            requested_candidate_count=_requested_candidate_count(case),
            returned_candidate_count=len(current),
            ranking_spec_id=spec_id,
            ranking_spec=ranking_spec,
            research_evidence=(research_evidence if research_evidence is not None else
                               council_research_evidence(current, self._research)
                               if self.config.multi_agent_preset == "independent-council"
                               else candidate_research_evidence(current, self._research)),
            delivery_status=(
                "pending" if confirmable else "unavailable"
            ) if case.requested_outputs else "not_requested",
        )

    def _unavailable_set(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        run_id: str,
        mode: str,
        audit: AuditRecorder,
        error: Exception,
    ) -> RecommendationSet:
        audit.append(
            "workflow", "failed", agent_role=None,
            input_value={"case": case.analysis_case_id},
            output_value=None,
            detail={"error_type": type(error).__name__, "message": str(error)},
        )
        return RecommendationSet(
            schema=RECOMMENDATION_SET_SCHEMA,
            task_id=case.task_id,
            run_id=run_id,
            analysis_case_id=case.analysis_case_id,
            catalog_version=case.catalog_version,
            route=route.route,
            workflow_mode=mode,
            status="unavailable",
            primary_candidate_id=None,
            candidates=(),
            requested_outputs=case.requested_outputs,
            limitations=(str(error),),
            audit_trail=tuple(audit.events),
            requested_candidate_count=_requested_candidate_count(case),
            returned_candidate_count=0,
        )

    def _run_freeform(self, case: RecommendationCase, route: RouteDecision) -> Mapping[str, Any]:
        audit = AuditRecorder("single_agent")
        audit.append("route", "complete", agent_role=None, input_value={"prompt": case.prompt}, output_value=route.to_dict())
        try:
            return self._run_freeform_loop(case, route, audit)
        except Exception as error:
            audit.append(
                "workflow", "failed", agent_role=None,
                input_value={"case": case.analysis_case_id}, output_value=None,
                detail={"error_type": type(error).__name__, "message": str(error)},
            )
            return {
                "response": "", "status": "unavailable", "tool_results": [],
                "limitations": [str(error)],
                "audit_trail": [item.to_dict() for item in audit.events],
            }

    def _run_freeform_loop(
        self,
        case: RecommendationCase,
        route: RouteDecision,
        audit: AuditRecorder,
    ) -> Mapping[str, Any]:
        runner = AgentStepRunner(self.agent_port, "single_agent", audit)
        tool_results: list[Mapping[str, Any]] = []
        seen_results: dict[str, Mapping[str, Any]] = {}
        allowed_modules = _ROUTE_TOOLS.get(route.route, frozenset())
        for _ in range(self.config.max_agent_rounds):
            result = runner.run("Freeform", {
                "prompt": case.prompt,
                "research_context": case.research_context,
                "route": route.to_dict(),
                "tool_results": tool_results,
                "allowed_modules": sorted(allowed_modules),
            })
            requests = result.get("tool_requests", ())
            if not requests:
                response_text = str(result.get("response", "")).strip()
                if not response_text:
                    raise ValueError("Freeform未调用工具且未返回答复")
                status = "partial" if any(item.get("status") in {"failed", "partial"} for item in tool_results) else "completed"
                return {
                    "response": response_text,
                    "status": status,
                    "tool_results": tool_results,
                    "audit_trail": [item.to_dict() for item in audit.events],
                }
            if isinstance(requests, (str, bytes)) or not isinstance(requests, Sequence):
                raise ValueError("Freeform.tool_requests必须为数组")
            for raw in requests:
                if not isinstance(raw, Mapping):
                    raise ValueError("Freeform.tool_request必须为对象")
                module = str(raw.get("module", "")).strip().lower()
                tool_request = raw.get("request", {})
                if not isinstance(tool_request, Mapping):
                    raise ValueError("Freeform工具请求必须为对象")
                call_id = canonical_hash({"module": module, "request": dict(tool_request)})
                if call_id in seen_results:
                    reused = {**dict(seen_results[call_id]), "reused": True}
                    tool_results.append(reused)
                    audit.append(f"tool.{module or 'unknown'}", "reused", agent_role="SingleAgent.Freeform", input_value=tool_request, output_value=reused)
                    continue
                try:
                    if module not in allowed_modules:
                        raise ValueError(f"路由{route.route}无权调用工具：{module or '<empty>'}")
                    if module == "knowledger":
                        if self.knowledge_port is None:
                            raise RecommenderUnavailable("未配置Knowledger正式端口")
                        payload = dict(tool_request)
                        payload["catalog_version"] = case.catalog_version
                        response = self.knowledge_port.search(payload)
                    else:
                        if self.tool_port is None:
                            raise RecommenderUnavailable("未配置Tool Gateway正式端口")
                        response = self.tool_port.call(module, tool_request)
                    module_status = str(response.get("status", "")).strip().lower()
                    failed = response.get("ok") is False or module_status in {
                        "partial", "failed", "unsupported", "cancelled", "timed_out", "unavailable",
                    }
                    outcome = "partial" if module_status == "partial" else "failed" if failed else "returned"
                    tool_result = {
                        "module": module,
                        "status": outcome,
                        "module_status": module_status or None,
                        "result": dict(response),
                    }
                    tool_results.append(tool_result)
                    seen_results[call_id] = tool_result
                    audit.append(f"tool.{module}", outcome, agent_role="SingleAgent.Freeform", input_value=tool_request, output_value=response)
                except Exception as error:
                    tool_result = {"module": module, "status": "failed", "error": str(error)}
                    tool_results.append(tool_result)
                    seen_results[call_id] = tool_result
                    audit.append(
                        f"tool.{module or 'unknown'}", "failed", agent_role="SingleAgent.Freeform",
                        input_value=tool_request, output_value=None,
                        detail={"error_type": type(error).__name__, "message": str(error)},
                    )
        return {
            "response": "单Agent达到最大工具轮次，未生成最终答复。",
            "tool_results": tool_results,
            "audit_trail": [item.to_dict() for item in audit.events],
            "status": "partial",
        }


def _case_from_request(request: RecommendationCase | Mapping[str, Any]) -> RecommendationCase:
    if isinstance(request, RecommendationCase):
        return request
    data = dict(request)
    for key in ("requested_candidate_count", "candidate_count", "selection_spec", "candidate_selection"):
        data.pop(key, None)
    return RecommendationCase.from_mapping(data)


def _accepting_reviews(proposals: object) -> list[dict[str, Any]]:
    if isinstance(proposals, (str, bytes)) or not isinstance(proposals, Sequence):
        raise RecommendationValidationError("候选生成结果必须为数组")
    reviews: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in proposals:
        if not isinstance(raw, Mapping):
            raise RecommendationValidationError("候选生成结果必须为对象数组")
        product_id = str(raw.get("product_id", "")).strip()
        if not product_id or product_id in seen:
            raise RecommendationValidationError("候选生成product_id不能为空或重复")
        seen.add(product_id)
        reviews.append({
            "product_id": product_id,
            "hard_reject": False,
            "rejection_reason": None,
            "additional_not_suitable_for": [],
            "additional_risks": [],
            "rank_adjustment": 0,
        })
    return reviews


def _structurer_loop_plan(loop: ProductTraderLoop, output: Mapping[str, Any], *, required_modules=(), blocked_modules=()) -> Mapping[str, Any]:
    raw_plans = output.get("evaluation_plan", ())
    if isinstance(raw_plans, (str, bytes)) or not isinstance(raw_plans, Sequence):
        raise RecommendationValidationError("Structurer.evaluation_plan必须为数组")
    states = {item.candidate.product_id: item for item in loop.candidates if item.status == "open"}
    plans: dict[str, Mapping[str, Any]] = {}
    for raw in raw_plans:
        if not isinstance(raw, Mapping):
            raise RecommendationValidationError("Structurer.evaluation_plan必须为对象数组")
        product_id = str(raw.get("product_id", "")).strip()
        if product_id not in states:
            raise RecommendationValidationError("计算计划包含当前候选以外的产品")
        previous = plans.get(product_id)
        if previous is not None:
            # A model can split one contract's work across several rows.
            # Combine only disjoint modules, keeping the signed response intact.
            if previous.get("term_overrides", {}) != raw.get("term_overrides", {}):
                raise RecommendationValidationError("同一产品的计算计划使用了不同的合同条款")
            modules = previous["modules"]
            if not set(modules).isdisjoint(raw["modules"]):
                raise RecommendationValidationError("同一产品的计算计划重复指定了相同模块")
            raw = {**previous, "modules": [*modules, *raw["modules"]]}
        plans[product_id] = raw
    if set(plans) != set(states):
        raise RecommendationValidationError("Structurer.evaluation_plan必须覆盖全部当前候选")
    return {
        "proposals": [
            {
                "candidate_id": state.candidate.candidate_id,
                "evaluation_plan": [module for module in dict.fromkeys((*plans[product_id].get("modules", ()), *required_modules))
                                    if module not in blocked_modules],
                "term_overrides": dict(plans[product_id].get("term_overrides", {})),
            }
            for product_id, state in states.items()
        ]
    }


def _trader_loop_decisions(
    round_plan: ProductTraderRound,
    output: Mapping[str, Any],
) -> Mapping[str, Any]:
    expected = {
        item.candidate.candidate.candidate_id: item.candidate.candidate.product_id
        for item in round_plan.plans
    }
    return trader_decisions_for_candidates(output, expected)


def _validate_generated_identity(value: Mapping[str, Any], candidate: RecommendationCandidate) -> None:
    if type(value.get("rule_revision")) is not int:
        raise RecommendationValidationError("Hosted结果的rule_revision必须为正整数")
    expected = {
        "candidate_id": candidate.candidate_id,
        "product_id": candidate.product_id,
        "rule_revision": candidate.rule_revision,
    }
    for field_name, expected_value in expected.items():
        if value.get(field_name) != expected_value:
            raise RecommendationValidationError(f"Hosted结果未绑定当前{field_name}")


def _ranking_metrics(
    value: Mapping[str, Any],
    metric_sources: Mapping[str, str],
    records: Sequence[EvaluationRecord],
) -> Mapping[str, Mapping[str, Any]]:
    raw = value.get("verified_metrics")
    if not isinstance(raw, Mapping):
        raise RecommendationValidationError("Hosted候选评估缺少verified_metrics")
    source_records = {item.module: item for item in records}
    nested_shape = set(raw) <= set(METRIC_SOURCES.values())
    result: dict[str, dict[str, Any]] = {}
    for metric, source in metric_sources.items():
        if nested_shape:
            for supplied_source, metrics in raw.items():
                if not isinstance(metrics, Mapping):
                    raise RecommendationValidationError("Hosted候选评估指标来源必须为对象")
                if metric in metrics and supplied_source != source:
                    raise RecommendationValidationError(f"Hosted候选评估含来源不一致指标：{metric}")
            entry = raw.get(source, {}).get(metric)
        else:
            fact_path = f"greeks.{metric}" if metric in {"delta", "gamma", "vega", "theta", "rho"} else metric
            if fact_path != metric and metric in raw and fact_path in raw:
                raise RecommendationValidationError(f"Hosted指标{metric}包含重复事实路径")
            entry = raw.get(metric, raw.get(fact_path))
            if isinstance(entry, Mapping):
                if entry.get("source") != source or not isinstance(entry.get("fact_ref"), str) or not entry["fact_ref"].strip():
                    raise RecommendationValidationError(f"Hosted指标{metric}缺少匹配来源和FactRef")
                entry = entry.get("value")
        if entry is None:
            continue
        if source == "contract_terms" and not any(record.module_run_ref is not None and record.status in {"succeeded", "partial"} for record in records):
            raise RecommendationValidationError(f"合同指标{metric}缺少绑定当前合同的ModuleRunRef")
        if source != "contract_terms":
            record = source_records.get(source)
            if record is None or record.module_run_ref is None or record.status not in {"succeeded", "partial"}:
                raise RecommendationValidationError(f"Hosted指标{metric}缺少可消费的{source} ModuleRunRef")
        result.setdefault(source, {})[metric] = entry
    return result


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return ()
    return tuple(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


def _research_queries(case: RecommendationCase) -> tuple[str, ...]:
    constraints = case.confirmed_constraints
    view = str(constraints.get("market_view", ""))
    terms = [str(constraints.get("underlying", "")).strip()]
    if any(word in view for word in ("上涨", "看涨", "上行")):
        terms.append("看涨期权")
    elif any(word in view for word in ("看跌", "下跌", "回调", "下行")):
        terms.append("看跌期权")
    terms.append(case.prompt)
    return tuple(dict.fromkeys(item for item in terms if item))


def _requested_candidate_count(case: RecommendationCase) -> int:
    named_products = requested_product_ids(case.prompt)
    if named_products:
        return len(named_products)
    value = case.confirmed_constraints.get("_requested_candidate_count")
    if value is None:
        value = requested_candidate_count_from_text(case.prompt) or DEFAULT_REQUESTED_CANDIDATE_COUNT
    return _normalize_requested_candidate_count((value,))


def _requested_candidate_count_from_request(request: RecommendationCase | Mapping[str, Any]) -> int:
    values: list[object] = []
    if isinstance(request, Mapping):
        for key in ("requested_candidate_count", "candidate_count", "selection_spec", "candidate_selection"):
            if key in request:
                values.append(request[key])
        constraints = request.get("confirmed_constraints")
        if isinstance(constraints, Mapping):
            for key in ("requested_candidate_count", "candidate_count", "selection_spec", "candidate_selection"):
                if key in constraints:
                    values.append(constraints[key])
        prompt = str(request.get("prompt", ""))
    else:
        prompt = request.prompt
        if "_requested_candidate_count" in request.confirmed_constraints:
            values.append(request.confirmed_constraints["_requested_candidate_count"])
    if not values:
        natural = requested_candidate_count_from_text(prompt)
        if natural is not None:
            values.append(natural)
    return _normalize_requested_candidate_count(values)


def _normalize_requested_candidate_count(values: Sequence[object]) -> int:
    scalars: list[int] = []
    for raw in values:
        value = raw
        if isinstance(raw, Mapping):
            nested = [raw[key] for key in ("requested_candidate_count", "candidate_count") if key in raw]
            if not nested:
                continue
            if len(nested) > 1 and nested[0] != nested[1]:
                raise RecommendationValidationError("候选数量字段冲突")
            value = nested[0]
        else:
            nested_value = getattr(raw, "requested_candidate_count", None)
            if nested_value is not None:
                value = nested_value
            elif hasattr(raw, "candidate_count") and not isinstance(raw, (int, float, str, bytes)):
                value = getattr(raw, "candidate_count")
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise RecommendationValidationError("requested_candidate_count必须为1至10的整数")
        scalars.append(value)
    if scalars and any(item != scalars[0] for item in scalars[1:]):
        raise RecommendationValidationError("候选数量字段冲突")
    result = scalars[0] if scalars else DEFAULT_REQUESTED_CANDIDATE_COUNT
    if not 1 <= result <= MAX_REQUESTED_CANDIDATE_COUNT:
        raise RecommendationValidationError("requested_candidate_count必须位于1至10")
    return result


def _bind_requested_candidate_count(case: RecommendationCase, count: int) -> RecommendationCase:
    constraints = dict(case.confirmed_constraints)
    constraints["_requested_candidate_count"] = count
    return replace(case, confirmed_constraints=constraints)


def _prepare_recommendation_case(case: RecommendationCase) -> RecommendationCase:
    count = _requested_candidate_count(case)
    constraints = merge_confirmed_constraints(case.confirmed_constraints, (case.prompt,))
    named_products = requested_product_ids(case.prompt)
    if len(named_products) == 1:
        constraints["_requested_product_id"] = named_products[0]
    if len(named_products) > 1:
        constraints["comparison_product_ids"] = list(named_products)
    else:
        constraints.pop("comparison_product_ids", None)
    constraints["_requested_candidate_count"] = count
    prepared = replace(case, confirmed_constraints=constraints)
    return replace(prepared, requested_outputs=_requested_outputs(prepared))


def _requested_outputs(case: RecommendationCase) -> tuple[str, ...]:
    requested = [str(item).strip().lower() for item in case.requested_outputs if str(item).strip()]
    _, declined = delivery_preferences_from_text(case.prompt.lower())
    aliases = {
        "card": {"card"},
        "quote": {"quote"},
        "report": {"report", "reporting", "reporter"},
    }
    declined_aliases = set().union(*(aliases[item] for item in declined)) if declined else set()
    requested = [item for item in requested if item not in declined_aliases]
    output_type = str(case.confirmed_constraints.get("output_type", "")).strip().lower()
    deliveries = {
        "card": ("card",),
        "quote": ("quote",),
        "report": ("report",),
        "both": ("card", "report"),
    }
    if output_type in deliveries:
        requested = [item for item in requested if item not in {"card", "report", "reporting", "reporter"}]
        requested.extend(deliveries[output_type])
    return tuple(dict.fromkeys(requested))


def _service_from_environment(config: RecommenderConfig | None = None) -> RecommenderService:
    config = config or RecommenderConfig.from_environment()
    if not config.model_gateway_url:
        raise RecommenderUnavailable("缺少正式端口配置：OPTIONHELPER_MODEL_GATEWAY_URL")
    return RecommenderService(
        agent_port=HttpAgentPort(HttpEndpoint(config.model_gateway_url, config.port_timeout_seconds)),
        knowledge_port=HttpKnowledgePort(HttpEndpoint(config.knowledger_url, config.port_timeout_seconds)) if config.knowledger_url else None,
        tool_port=HttpToolPort(HttpEndpoint(config.tool_gateway_url, config.port_timeout_seconds)) if config.tool_gateway_url else None,
        config=config,
    )


def recommend(request: Mapping[str, Any], *, service: RecommenderService | None = None) -> Mapping[str, Any]:
    return (service or _service_from_environment()).recommend(request)


def recommend_fixed(
    request: Mapping[str, Any],
    *,
    workflow: str = "recommendation",
    service: RecommenderService | None = None,
) -> Mapping[str, Any]:
    return (service or _service_from_environment()).recommend_fixed(request, workflow=workflow)


def call_tool(request: Mapping[str, Any]) -> Mapping[str, Any]:
    body = dict(request)
    action = str(body.pop("action", "status")).strip().lower()
    if action == "status":
        return capability()
    try:
        service = _service_from_environment()
        if action in {"recommend", "recommend_fixed"}:
            workflow = str(body.pop("workflow", "recommendation"))
            if isinstance(service, RecommenderService):
                result, recommendation = service._recommend_with_domain(
                    body,
                    workflow=workflow if action == "recommend_fixed" else None,
                )
            else:
                recommendation = None
                result = (
                    service.recommend(body)
                    if action == "recommend"
                    else service.recommend_fixed(body, workflow=workflow)
                )
            recommendation_value = result.get("recommendation_set")
            if isinstance(recommendation_value, Mapping):
                status = str(recommendation_value.get("status", "failed"))
            else:
                freeform = result.get("freeform")
                status = str(freeform.get("status", "completed")) if isinstance(freeform, Mapping) else "failed"
            return {
                "ok": status not in {"partial", "failed", "unavailable"},
                "module": "recommender",
                "status": status,
                "result": _public_result(result, recommendation=recommendation),
            }
    except Exception as error:
        return {
            "ok": False,
            "module": "recommender",
            "status": "failed",
            "error": {"type": type(error).__name__, "message": "推荐服务当前不可用，请稍后重试。"},
        }
    return {
        "ok": False,
        "module": "recommender",
        "status": "unsupported",
        "message": f"Recommender不支持action={action}；支持status、recommend、recommend_fixed。",
    }


def _public_result(
    result: Mapping[str, Any],
    *,
    recommendation: RecommendationSet | None = None,
) -> Mapping[str, Any]:
    if isinstance(recommendation, RecommendationSet):
        return recommendation.to_public_dict()
    freeform = result.get("freeform")
    if isinstance(freeform, Mapping):
        response = public_text(str(freeform.get("response", "")))
        return {"说明": response or "当前未形成可展示结果。", "状态": str(freeform.get("status", "unavailable"))}
    return {"说明": "当前未形成可展示结果。"}


def candidate_research_evidence(candidates, research):
    evidence = []
    for candidate in candidates:
        current = candidate.to_confirmation_dict()
        references = candidate.to_dict().get('module_run_refs', [])
        facts = {}
        used_runs = []
        for row in research.read(candidate.candidate_id):
            if row.get('candidate_snapshot') != current:
                continue
            valid_runs = [ref for ref in row.get('module_run_refs', [])
                          if ref in references and row.get('module_statuses', {}).get(ref['module']) in {'succeeded', 'partial'}]
            if not valid_runs:
                continue
            modules = {ref['module'] for ref in valid_runs}
            for metric, fact in row.get('verified_metrics', {}).items():
                if (isinstance(fact, dict) and fact.get('fact_ref')
                        and fact.get('source') in modules | {'contract_terms'}):
                    facts[metric] = deepcopy(fact)
            for reference in valid_runs:
                if reference not in used_runs:
                    used_runs.append(deepcopy(reference))
        if facts:
            evidence.append({'candidate_id': candidate.candidate_id,
                             'product_id': candidate.product_id,
                             'verified_metrics': facts, 'module_run_refs': used_runs})
    return tuple(evidence)


def council_research_evidence(candidates, research):
    """Keep independent branch facts separate while linking identical final terms."""
    evidence = []
    for candidate in candidates:
        current = candidate.to_confirmation_dict()
        inputs = {key: value for key, value in current.items() if key != "candidate_id"}
        for row in research.read():
            snapshot = row.get("candidate_snapshot", {})
            observed = {key: value for key, value in snapshot.items() if key != "candidate_id"}
            if observed != inputs:
                continue
            references = [ref for ref in row.get("module_run_refs", [])
                          if row.get("module_statuses", {}).get(ref["module"]) in {"succeeded", "partial"}]
            modules = {ref["module"] for ref in references}
            facts = {metric: deepcopy(fact) for metric, fact in row.get("verified_metrics", {}).items()
                     if isinstance(fact, dict) and fact.get("fact_ref")
                     and fact.get("source") in modules | {"contract_terms"}}
            if not references or not facts:
                continue
            evidence.append({
                "candidate_id": candidate.candidate_id,
                "product_id": candidate.product_id,
                "research_candidate_id": snapshot["candidate_id"],
                "research_evidence_id": row.get("research_evidence_id"),
                "requested_by": row.get("requested_by"),
                "candidate_snapshot": deepcopy(snapshot),
                "verified_metrics": facts,
                "module_run_refs": deepcopy(references),
            })
    return tuple(evidence)


def _requested_research_modules(case, research):
    """Plan evidence prerequisites before asking roles for a research verdict."""
    if not research.calculation_allowed:
        return ()
    modules = set()
    if set(case.requested_outputs).intersection({"card", "report", "multicard", "multireport"}):
        modules.update({"payoffer", "pricer", "backtester"})
    for pattern, module in ((r"收益|保护效果", "payoffer"), (r"定价|估值|成本|Greeks|希腊", "pricer"),
                            (r"回测|历史回放", "backtester")):
        if re.search(pattern, case.prompt, re.IGNORECASE):
            modules.add(module)
    return tuple(module for module in ("payoffer", "pricer", "backtester")
                 if module in modules and module not in research.blocked_modules)
