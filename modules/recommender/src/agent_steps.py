"""单Agent与多Agent共用的固定步骤和审计记录。"""

from __future__ import annotations

from dataclasses import dataclass, field
from copy import deepcopy
import hashlib
import json
from typing import Any, Callable, Mapping

from .models import AuditEvent
from .ports import AgentPort, AgentStepResult
from .research_session import FinancialFactReferenceError
from .interaction import requested_comparison_products
from .product_trader_loop import DEFAULT_TERM_KEYS, TEXT_TERM_KEYS, _controlled_term_overrides, trader_decisions_for_candidates


# One source for the model-facing array schema and the Host allowlist.
EVALUATION_MODULES = ("payoffer", "pricer", "backtester")
PROPOSAL_FIELDS = frozenset({
    "product_id", "product_name", "underlyings", "reason", "suitable_for", "not_suitable_for",
    "main_risks", "library_status", "evidence_ref_ids", "missing_inputs", "term_overrides",
})
STRUCTURER_PLAN_SCHEMA = {
    "type": "array",
    "description": "每款产品只列一项，收益分析和估值等多个计算放在同一个modules数组里。",
    "items": {
        "type": "object",
        "required": ["product_id", "modules", "term_overrides"],
        "additionalProperties": False,
        "properties": {
            "product_id": {"type": "string", "minLength": 1},
            "modules": {"type": "array", "minItems": 1, "uniqueItems": True,
                        "items": {"type": "string", "enum": list(EVALUATION_MODULES)}},
            "term_overrides": {"type": "object", "additionalProperties": False,
                "properties": {key: {"type": "string" if key in TEXT_TERM_KEYS else "number"} for key in sorted(DEFAULT_TERM_KEYS)}},
        },
    },
}

ROLE_RULES = {
    "Interpreter": "只提取用户已确认事实、缺失信息和产品资料检索查询；查询应使用结构类型、收益特征或风险方向，不查询行情、期权链或波动率数据；不得推荐产品。",
    "Selector": "只能从输入evidence选择产品；每个候选必须引用evidence_id。",
    "Framer": "只框定用户已确认事实、目标、约束和产品资料检索查询；查询应使用结构类型、收益特征或风险方向，不查询行情或波动率数据；不得推荐产品、不得编造金融指标；获授权时可调用研究工具，并准确引用其证据。",
    "Matcher": "只能从输入evidence或本轮本角色实际检索的产品资料提出匹配目标与约束的产品候选；每个候选必须引用evidence_id；不得编造金融指标；获授权时可调用研究工具，并准确引用其证据。",
    "Hedger": "只能依据输入evidence或本轮本角色实际检索的产品资料独立审视候选的适配边界和风险，并以产品候选形式提出意见；每个候选必须引用evidence_id；不得编造金融指标；获授权时可调用研究工具，并准确引用其证据。",
    "Moderator": "只能合并Framer、Matcher、Hedger和输入evidence已有内容，输出可审计候选及复核；不得新增无证据产品、不得编造金融指标；获授权时可调用研究工具，并准确引用其证据。",
    "Structurer": "只能基于输入证据或本轮本角色实际检索的产品资料提出产品候选、受控条款调整和需要验证的模块；不得编造收益、估值、Greeks或回测数值；已登记候选可按权限调用研究工具。",
    "Trader": "按当前候选计划调用获授权的业务工具，只依据工具返回的FactRef接受候选或要求受控条款调整；不得新增产品、改写模块结果或生成金融数值。",
    "Specifier": "只把用户原文中的硬约束和排序要求转换为受控RankingSpec；不得生成候选、计算指标或补写用户未表达的阈值。",
    "Generator": "只能从输入evidence或本轮本角色实际检索的产品资料提出候选产品；每个候选必须引用evidence_id，不得编造金融指标或改变RankingSpec；可读取和引用获授权研究工具的结果。",
    "Reviewer": "Mode1只复核Selector已有候选；其他Mode只对当前候选或确定性排序作最终批准或整体拒绝；不得新增候选、重排、改写当前输入或模块事实。",
    "Evaluator": "自主取得当前候选所需的真实指标和证据，说明缺口；不得自创评分、填零或改变排序规则。",
    "Executor": "只能为已批准候选规划允许的Tool调用；不得生成计算数值。",
    "Freeform": "按当前路由选择最少必要工具；不得把未执行工具写成成功。",
}


MODE_ONE_ROLE_NAMES = {
    "Interpreter": "Interpreter", "Selector": "Selector", "Reviewer": "Reviewer",
}


def canonical_hash(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


@dataclass
class AuditRecorder:
    mode: str
    events: list[AuditEvent] = field(default_factory=list)

    def append(
        self,
        stage: str,
        status: str,
        *,
        agent_role: str | None,
        input_value: Any,
        output_value: Any | None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        self.events.append(AuditEvent(
            sequence=len(self.events) + 1,
            stage=stage,
            status=status,
            agent_role=agent_role,
            mode=self.mode,
            input_hash=canonical_hash(input_value),
            output_hash=canonical_hash(output_value) if output_value is not None else None,
            detail=dict(detail or {}),
        ))


@dataclass
class AgentReceiptLedger:
    workflow_mode: str
    _agent_run_roles: dict[str, str] = field(default_factory=dict, init=False)
    _child_session_roles: dict[str, str] = field(default_factory=dict, init=False)

    def validate_receipt(
        self,
        role: str,
        port_role: str,
        request: Mapping[str, Any],
        step: AgentStepResult,
    ) -> None:
        if not isinstance(step, AgentStepResult):
            raise ValueError(f"{role}必须返回AgentStepResult")
        receipt = step.receipt
        if receipt.role != port_role:
            raise ValueError(f"{role}运行凭证角色不匹配")
        if receipt.input_hash != canonical_hash(request):
            raise ValueError(f"{role}运行凭证输入哈希不匹配")
        if receipt.output_hash != canonical_hash(step.result):
            raise ValueError(f"{role}运行凭证输出哈希不匹配")
        if self.workflow_mode == "multi_agent":
            run_owner = self._agent_run_roles.get(receipt.agent_run_id)
            session_owner = self._child_session_roles.get(receipt.child_session_id)
            if run_owner is not None and run_owner != role:
                raise ValueError("多Agent工作流跨角色重复使用agent_run_id")
            if session_owner is not None and session_owner != role:
                raise ValueError("多Agent工作流跨角色重复使用child_session_id")
        self._agent_run_roles[receipt.agent_run_id] = role
        self._child_session_roles[receipt.child_session_id] = role
    def validate(
        self, role: str, port_role: str, request: Mapping[str, Any], step: AgentStepResult,
    ) -> Mapping[str, Any]:
        self.validate_receipt(role, port_role, request, step)
        if role == "Structurer" and request.get("input", {}).get("phase") == "finalize":
            _validate_finalized_narratives(step.result, request["input"].get("current_candidates", ()))
        else:
            _validate_role_result(role, step.result)
        return dict(step.result)


@dataclass
class AgentStepRunner:
    port: AgentPort
    workflow_mode: str
    audit: AuditRecorder
    receipt_ledger: AgentReceiptLedger = field(init=False)
    result_validator: Callable[[str, Mapping[str, Any]], None] | None = None
    input_validator: Callable[[], None] | None = None
    catalog_provider: Callable[[str, Mapping[str, Any]], Any] | None = None
    term_validator: Callable[[str, Mapping[str, Any]], None] | None = None
    proposal_context_provider: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None

    def __post_init__(self) -> None:
        self.receipt_ledger = AgentReceiptLedger(self.workflow_mode)

    def build_request(self, role: str, payload: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
        if role not in ROLE_RULES:
            raise ValueError(f"未知Agent角色：{role}")
        if self.input_validator is not None:
            self.input_validator()
        port_role = role if self.workflow_mode == "multi_agent" else f"SingleAgent.{role}"
        request = {
            "workflow": "optionhelper.recommender",
            "role_rule": ROLE_RULES[role],
            "required_output": _required_output(role, payload),
            "input": dict(payload),
        }
        request["candidate_identity_rule"] = (
            "每个proposals列表的product_id必须唯一；同一产品只保留一个当前方案，不能为条款变体虚构产品编号。"
            "term_overrides只能使用proposal_term_context中该product_id的registered_parameters；不同产品的字段不能互用。n_C/n_P只适用于明确登记该字段的产品，不能给价差结构添加单腿数量参数；数值用JSON数字。"
            "用户未锁定数量且未要求全额覆盖时，可提出较小的买入腿数量并解释参与率与保护缺口，不能谎称全额覆盖或实际市场成交。"
            "research阶段和Moderator合并时必须完整保留所选已登记候选的term_overrides，不可只在文字中改变行权价或覆盖比例。"
        )
        from .constraint_ranking import confirmed_risk_constraints
        case_constraints = payload.get("case", {}).get("confirmed_constraints", {}) if isinstance(payload.get("case"), Mapping) else {}
        constraints = payload.get("confirmed_constraints", case_constraints)
        request["confirmed_risk_limits"] = confirmed_risk_constraints(constraints if isinstance(constraints, Mapping) else {})
        request["hard_constraint_rule"] = (
            "硬约束仅取confirmed_risk_limits中当前用户已确认的条件；缺少的条件不得自行添加。"
            "不追加保证金不等于仅买入期权腿。只有allow_short_legs=false时才要求long_only_legs=1；"
            "没有这一限制时，不能因候选含卖出腿而称其违反用户硬约束。"
            "已确认的限制不可降级为待确认风险。"
            "计算前可列明待核实项，计算后不合格者必须排除。合同风险取contract_loss_bound，"
            "追加保证金取margin_call，只有long_only_legs=1才证明仅买入期权腿。"
            "这些指标缺失表示尚未证明，不能用历史样本最差收益替代合同亏损上界。"
        )
        request["capital_scope_rule"] = (
            "本金或名义本金是金额与风险比例的基准，不自动等于全部支付权利金、资金必须全部占用或要求全额覆盖。"
            "只有用户明确要求时才加入全额投入、最低参与率或全额覆盖限制；不得为了判定无可行方案自行增加这些限制。"
            "可在产品登记的数量参数内提出资金使用方案，但必须披露数量倍数、权利金、剩余资金与覆盖缺口，不能暗改名义本金。"
            "某个默认条款不合格不等于整个产品库均不可行；先检查有依据的可调条款和其他结构，不为凑方案放宽已确认约束。"
            "可以接受收益封顶是允许封顶，不是要求必须封顶；许可条件不能擅自升级为排他性硬约束。"
        )
        request["evidence_usage_rule"] = (
            "evidence是产品资料，research_evidence是计算证据，两者不能混用。"
            "候选引用产品资料的evidence_id；计算结论引用有效FactRef。"
            "本轮本角色实际检索到的新产品资料可以使用，不必为了贴合初始检索列表更换候选。"
            "只能使用已收到或实际读取的资料；独立评议未共享前不能引用另一角色的研究。"
            "条款变化后只使用仍适用于当前条款的计算结果。"
        )
        request["client_report_writing_rule"] = (
            "候选proposals中的reason、suitable_for、not_suitable_for、main_risks会进入正式对客报告，"
            "必须使用专业投资研究语言；本规则也适用于Moderator合并后的候选及单智能体输出。"
            "reason按市场观点与交易约束、结构适配逻辑、收益与亏损边界、关键风险组织，"
            "只保留与该候选有关的实质结论，避免与适用场景重复。"
            "不要写用户说、用户明确、您希望等对话转述，改为基于某市场判断或在某交易约束下。"
            "不得写Agent或角色名称、两角色达成一致、投票、交接、证据补足、工具调用、"
            "资料校验过程、内部证据编号或rank_adjustment；这些信息仅留在既有研究、复核和审计字段，"
            "不删除真实风险、限制或反对意见，也不要在输出schema之外新增字段。"
            "Moderator须把分歧转成投资权衡和适用边界，不得把讨论纪要复制到reason。"
            "具体价格、Greeks、历史表现及成本判断必须有本次对应合同的有效计算事实，"
            "缺少报价不得称权利金小额、便宜或成本低，缺少可比证据不得称唯一最优。"
            "不得把买入看涨描述为获得标的上涨的全部收益，也不得把标的下跌笼统称为无限风险。"
            "盈亏平衡公式须与计价单位、名义规模和参与率一致；未计入费用、流动性或执行约束时明确披露。"
            "例如将用户看涨、Matcher与Hedger一致推荐改为：基于未来一个月显著上涨的判断，"
            "买入看涨期权可保留不封顶的上行收益，最大损失为已付权利金；"
            "涨幅不足以覆盖权利金时仍可能亏损。示例不构成本轮市场事实或推荐。"
        )
        request["term_coordinate_rule"] = (
            "设置条款前读取当前产品的默认数值和单位。价格条款采用normalized_100时，"
            "参考价格为100，103表示参考价格的103%，不是1.03；票息等百分数条款中8表示8%，不是0.08。"
            "这些只是在相应单位下的编码示例，不是本轮推荐值。不要把比例小数直接填成价格条款。"
            "未提出具体调整目的的条款沿用产品默认值，不需在term_overrides重复填写。"
        )
        if "reviews" in request["required_output"]:
            request["ranking_contract"] = {
                "field": "rank_adjustment",
                "minimum": -5,
                "maximum": 5,
                "direction": "ascending",
                "priority": ["library_status", "rank_adjustment", "proposal_order"],
                "meaning": "同一资料状态下，负数靠前、正数靠后、0不调整；相同值保持提案顺序。这不是收益、评分或排名名次。结论与调整方向必须一致。",
                "example": "两候选资料均ready，若2.1比1.1更适合用户，可给2.1=-1、1.1=0；不要用+1表示更推荐。",
            }
        if role == "Trader":
            request["term_adjustment_rule"] = (
                "term_adjustments只填写你明确建议的参数值，数值用JSON数字，简短条款用字符串。"
                "发现问题但没有确定新值时，term_adjustments留空对象，把疑点和复核要求写在reason。"
                "不要把action、basis或整段评语塞进参数值；Structurer负责据此修改方案。"
            )
        if role == "Trader" and payload.get("comparison_only") is True:
            request["role_rule"] = (
                "仅依据当前候选及产品资料证据比较结构适配性和风险，按required_output返回reviews。"
                "不要求未运行计算的FactRef，不启动收益分析、定价或回测；理论判断不得称为已验证报价。"
                "不得新增产品、修改条款或编造金融数值；rank_adjustment按ranking_contract表达排序意见。"
            )
        if role in {"Reviewer", "Trader", "Critic", "Selector"}:
            request["review_basis"] = (
                "只按本轮仍有效的需求评估。已撤销的观点不构成约束。"
                "核对买入欧式看涨期权时，先统一计价基准。若参与率为1、行权价和权利金均以期初为基数，"
                "到期保本点为行权价加权利金。相对期初的保本涨幅以期初价为分母，不得用相对行权价的涨幅替代。"
                "合约以实际条款为准，信息不足时不得臆测数值或声称已验证。"
            )
        if role == "Specifier":
            from .constraint_ranking import METRIC_SOURCES, SUPPORTED_OPERATORS
            request["ranking_metrics"] = dict(METRIC_SOURCES)
            request["ranking_spec_rule"] = (
                "硬约束与排序只能使用ranking_metrics中的指标名；不得用别名或自创指标。"
                "合同到期最大损失使用contract_loss_bound，不使用历史样本最差收益。"
                "sort_keys逐项包含metric、direction（asc或desc）、missing_policy（exclude、first或last）；"
                "hard_constraints按指标名映射operator与value，operator仅可为"
                + ",".join(sorted(SUPPORTED_OPERATORS)) + "。只保留用户要求的排序指标。"
            )
        if role == "Structurer":
            request["output_schema"] = {
                "type": "object", "required": ["research_queries", "proposals", "evaluation_plan"],
                "additionalProperties": False,
                "properties": {
                    "research_queries": {"type": "array", "items": {"type": "string"}},
                    "proposals": {"type": "array", "items": {"type": "object"}},
                    "evaluation_plan": STRUCTURER_PLAN_SCHEMA,
                },
            }
        if role == "Structurer" and payload.get("phase") == "rework":
            request["rework_scope"] = {
                "product_ids": [item["product_id"] for item in payload.get("current_candidates", ())],
                "rule": "本轮只修订current_candidates中的产品。evaluation_plan逐项覆盖且每个product_id恰好一次；不能加入新产品、已接受或已淘汰产品。新增结构需要另起推荐，不属于当前修订。",
            }
        if role == "Structurer" and payload.get("comparison_only") is True:
            # No financial plan is needed to compare product-library evidence.
            request["required_output"]["evaluation_plan"] = []
            request["output_schema"]["properties"]["evaluation_plan"] = {"type": "array", "maxItems": 0}
        if role == "Structurer" and payload.get("phase") == "finalize":
            candidate_ids = [item["candidate_id"] for item in payload.get("current_candidates", ())]
            narrative_fields = {"reason": {"type": "string", "minLength": 1}, **{
                key: {"type": "array", "items": {"type": "string"}}
                for key in ("suitable_for", "not_suitable_for", "main_risks", "missing_inputs")}}
            request["required_output"] = {"candidate_narratives": [{
                "candidate_id": candidate_id, "reason": "string", "suitable_for": "string[]",
                "not_suitable_for": "string[]", "main_risks": "string[]", "missing_inputs": "string[]",
            } for candidate_id in candidate_ids]}
            request["output_schema"] = {"type": "object", "additionalProperties": False,
                "required": ["candidate_narratives"], "properties": {"candidate_narratives": {
                    "type": "array", "minItems": len(candidate_ids), "maxItems": len(candidate_ids),
                    "items": {"type": "object", "additionalProperties": False,
                        "required": ["candidate_id", *narrative_fields],
                        "properties": {"candidate_id": {"type": "string", "enum": candidate_ids}, **narrative_fields}}}}}
        if (self.proposal_context_provider is not None
            and role in {"Structurer", "Generator", "Matcher", "Hedger", "Moderator", "Selector"}
            and payload.get("phase") != "finalize"):
            request["proposal_term_context"] = self.proposal_context_provider(role, request)
        phase = payload.get('phase')
        if ((role in {'Generator', 'Structurer', 'Selector', 'Moderator'} and not phase)
            or (role in {'Matcher', 'Hedger'} and phase in {'proposal', 'candidate_repair'} and payload.get('comparison_scope'))):
            prompt = payload.get('case', {}).get('prompt', '')
            catalog = self.catalog_provider(role, request) if self.catalog_provider else payload.get('evidence', ())
            scope = payload.get('comparison_scope') or requested_comparison_products(prompt, catalog or ())
            if scope:
                request['comparison_subjects'] = scope
                request['comparison_rule'] = ('逐项且仅提出用户点名的比较产品，不能自行新增、替换或漏掉结构。'
                    '可行条款未确定时明确说明缺口；已授权研究假设或部分投入时先检查登记参数与quantity_bound。'
                    '不把市场报价缺失误写为产品库缺失，不虚构满足预算。')
        return port_role, request

    def validate_output(self, role, request, result):
        if self.input_validator is not None:
            self.input_validator()
        catalog = self.catalog_provider(role, request) if self.catalog_provider else None
        if self.catalog_provider is not None:
            result = _project_catalog_proposals(result, catalog)
        _validate_request_result(role, request, result, catalog_evidence=catalog)
        if callable(self.term_validator) and isinstance(result, Mapping):
            errors = []
            for collection in ("proposals", "evaluation_plan"):
                rows = result.get(collection, ())
                if not isinstance(rows, (list, tuple)):
                    continue
                for row in rows:
                    if not isinstance(row, Mapping) or not isinstance(row.get("product_id"), str) or not isinstance(row.get("term_overrides", {}), Mapping):
                        continue
                    try:
                        self.term_validator(row["product_id"], row.get("term_overrides", {}))
                    except ValueError as error:
                        errors.append(str(error))
            if errors:
                raise _InvalidProductTerms("；".join(dict.fromkeys(errors)))
        expected = set(request.get('comparison_subjects', {}))
        if expected and isinstance(result.get('proposals'), list):
            actual = {row['product_id'] for row in result['proposals']}
            if expected != actual:
                raise _MissingComparisonCandidate(
                    '候选需与指定范围一致。缺少：'+','.join(sorted(expected-actual))
                    +'。超出范围：'+','.join(sorted(actual-expected)))
        return result

    def accept(
        self,
        role: str,
        port_role: str,
        request: Mapping[str, Any],
        step: AgentStepResult,
        *,
        audit_detail: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        try:
            self.receipt_ledger.validate_receipt(role, port_role, request, step)
            result = self.validate_output(role, request, step.result)
            if self.result_validator is not None:
                self.result_validator(role, result)
        except Exception as error:
            self.audit.append(role.lower(), "failed", agent_role=port_role, input_value=request, output_value=None,
                              detail={"error_type": type(error).__name__, "message": str(error)})
            raise
        if result != step.result:
            audit_detail = {**(audit_detail or {}), "received_output_hash": step.receipt.output_hash}
        self.audit.append(role.lower(), "complete", agent_role=port_role, input_value=request, output_value=result,
                          detail=audit_detail)
        return dict(result)

    def _validate_repairable_result(self, role, request, result):
        result = self.validate_output(role, request, result)
        if self.result_validator is not None:
            self.result_validator(role, result)

    def _repair_output(self, role, port_role, request, step):
        """Allow a newly exposed validation category one correction, at most twice.

        Reference validation precedes product-term validation. Correcting a bad
        reference must not exhaust the only opportunity to fix an independent
        term-schema error that was hidden behind it. Repeated errors stop here.
        """
        original_request = request
        repaired_categories = set()
        for _ in range(2):
            self._validate_step_receipt(role, port_role, request, step)
            try:
                self._validate_repairable_result(role, request, step.result)
            except ValueError as error:
                category = type(error)
                if category is _UnknownEvidenceReference and self.catalog_provider is not None:
                    # There is no same-product source to bind. A model cannot
                    # repair the absent authority by rewriting the proposal.
                    break
                if category in repaired_categories:
                    break
                if repaired_categories and category not in {_UnknownEvidenceReference, _InvalidProductTerms, FinancialFactReferenceError, _MissingComparisonCandidate}:
                    break
                repaired_categories.add(category)
                attempt = len(repaired_categories)
                self.audit.append(role.lower(), "invalid_output", agent_role=port_role,
                                  input_value=request, output_value=None,
                                  detail={"message": str(error), "repair_attempt": attempt})
                request, step = self._repair_output_once(port_role, original_request, step, error, attempt)
            else:
                break
        return request, step

    def _validate_step_receipt(self, role, port_role, request, step):
        """Reject and record invalid receipts before any model-output repair."""
        try:
            self.receipt_ledger.validate_receipt(role, port_role, request, step)
        except Exception as error:
            self.audit.append(role.lower(), "failed", agent_role=port_role,
                              input_value=request, output_value=None,
                              detail={"error_type": type(error).__name__, "message": str(error)})
            raise

    def _repair_output_once(
        self, port_role: str, original_request: Mapping[str, Any], step: AgentStepResult,
        error: ValueError, attempt: int,
    ) -> tuple[Mapping[str, Any], AgentStepResult]:
        original = deepcopy(step.result)
        # A reference-only schema freezes the terms for that correction
        # alone. A subsequent correction needs the original role schema.
        request = {**original_request, "validation_feedback": {
            "error": str(error), "attempt": attempt,
            "missing_required_fields": _missing_output_fields(original, original_request.get("required_output", {})),
            "invalid_result": original,
            "instruction": "按required_output及output_schema重新返回完整result，补齐必填字段；数组必须为JSON数组。仅修复输出格式，不调用业务工具，不新增候选或修改条款，不编造金融事实。",
        }}
        if isinstance(error, _InvalidProductTerms):
            request["validation_feedback"]["instruction"] = (
                "按具体校验错误修正当前候选的条款参数，再返回完整result。只能使用当前产品的登记字段，"
                "不能新增或替换产品，不改用户已确认条件，不调用计算工具。若用户允许部分覆盖，可调整未锁定数量以满足预算；"
                "不能把改写合同权利金说成取得实际市场报价。无法满足时明确说明，不编造可行性。"
            )
        if isinstance(error, _UnknownEvidenceReference):
            # Include the whole role-visible catalogue: feedback for only the
            # first invalid proposal leaves later products without repair context.
            catalog = self.catalog_provider(role, request) if self.catalog_provider else request.get("input", {}).get("evidence", ())
            request["validation_feedback"]["allowed_product_evidence"] = [
                {key: item[key] for key in ('evidence_id', 'product_id', 'source', 'section', 'library_status')
                 if key in item} for item in (catalog or ())
                if isinstance(item, Mapping) and item.get("evidence_id")
            ]
            request["validation_feedback"]["instruction"] = (
                "逐项检查全部候选，只纠正evidence_ref_ids中的错误编号。只从allowed_product_evidence中该product_id的资料选择，完整复制evidence_id；不能使用计算结果编号。"
                "其他字段、候选顺序、条款、数值和正文必须完全保留，不调用业务工具。"
            )
        if isinstance(error, _MissingComparisonCandidate):
            request['validation_feedback']['instruction'] = (
                '仅为comparison_subjects中的产品返回完整提案。补齐遗漏项，删除范围之外的候选，保留范围内已有条款。'
                '依据proposal_term_context中的登记字段、数量上界与用户授权形成拟议条款，明确其为研究假设。'
                '不得放宽预算、编造价格或计算数值；确实缺少条件时在missing_inputs列明，不能伪称已满足预算。')
        if isinstance(error, FinancialFactReferenceError):
            if not error.available_facts:
                raise error
            request['validation_feedback'].update(
                candidate_id=error.candidate_id, invalid_fact_refs=error.invalid_refs,
                allowed_financial_facts=error.available_facts,
                instruction='仅纠正当前候选的used_fact_refs与对应reason。逐字使用allowed_financial_facts中的有效fact_ref及其事实；'
                            '不得将payload_ref、产品资料或其他候选引用作为FactRef，不得凭空增加数值。'
                            '不改变候选、顺序、decision、条款、排名或其他字段，不调用计算工具。')
        if isinstance(error, _UnknownEvidenceReference):
            # Freeze every non-reference field in the correction schema.
            # The original proposal is the correction template, rather
            # than a generic role sample that invites narrative rewriting.
            template = deepcopy(original)
            allowed = request['validation_feedback']['allowed_product_evidence']
            rows = []
            for row in template.get('proposals', ()):
                references = [item['evidence_id'] for item in allowed
                              if item.get('product_id') == row['product_id']]
                rows.append({'type': 'object', 'additionalProperties': False,
                    'required': list(row), 'properties': {
                        key: {'type': 'array', 'minItems': 1, 'uniqueItems': True,
                              'items': {'type': 'string', 'enum': references}}
                        if key == 'evidence_ref_ids' else {'const': value}
                        for key, value in row.items()}})
            request['required_output'] = template
            request['output_schema'] = {'type': 'object', 'additionalProperties': False,
                'required': list(template), 'properties': {
                    key: {'type': 'array', 'prefixItems': rows,
                          'minItems': len(rows), 'maxItems': len(rows), 'items': False}
                    if key == 'proposals' else {'const': value}
                    for key, value in template.items()}}
        step = self.port.run_step(port_role, request)
        if isinstance(error, _InvalidProductTerms):
            for name in ("proposals", "evaluation_plan"):
                before = [row["product_id"] for row in original.get(name, ())]
                rows = step.result.get(name, ()) if isinstance(step.result, Mapping) else None
                if not isinstance(rows, (list, tuple)) or before != [
                    row.get("product_id") if isinstance(row, Mapping) else None for row in rows
                ]:
                    raise ValueError("条款修复不能更换候选产品或改变顺序")
        if isinstance(error, FinancialFactReferenceError):
            if _without_financial_reference_text(original, error.candidate_id) != _without_financial_reference_text(step.result, error.candidate_id):
                raise ValueError('金融事实引用修复改变了候选或决策，拒绝采用')
            for field in ('evaluations', 'branch_results'):
                for row in step.result.get(field, ()):
                    if row.get('candidate_id') == error.candidate_id and not row.get('used_fact_refs'):
                        raise ValueError('金融事实引用修复不得清空证据')
        if isinstance(error, _UnknownEvidenceReference):
            if _without_proposal_reference_ids(original) != _without_proposal_reference_ids(step.result):
                raise ValueError("证据编号修复改变了候选内容，拒绝采用")
        return request, step

    def run(self, role: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        port_role, request = self.build_request(role, payload)
        step = self.port.run_step(port_role, request)
        request, step = self._repair_output(role, port_role, request, step)
        return self.accept(role, port_role, request, step)

    def run_named(self, payloads: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Mapping[str, Any]]:
        """Run distinct named roles as separate AgentRuns.

        An App port may schedule these concurrently; the common Recommender
        contract deliberately requires only independent runs.  This keeps the
        domain workflow portable to hosts without a safe heterogeneous batch
        primitive, while never collapsing separate roles into one model call.
        """

        if not payloads:
            return {}
        unknown = sorted(set(payloads).difference(ROLE_RULES))
        if unknown:
            raise ValueError(f"未知Agent角色：{','.join(unknown)}")
        batch = getattr(self.port, "run_named_steps", None)
        if not callable(batch):
            return {role: self.run(role, payload) for role, payload in payloads.items()}
        requests: dict[str, Mapping[str, Any]] = {}
        port_roles: dict[str, str] = {}
        for role, payload in payloads.items():
            port_role, request = self.build_request(role, payload)
            port_roles[role] = port_role
            requests[role] = request
        try:
            results = batch({port_roles[role]: request for role, request in requests.items()})
            if not isinstance(results, Mapping) or set(results) != set(port_roles.values()):
                raise ValueError("具名Agent步骤返回角色集合无效")
            normalized: dict[str, Mapping[str, Any]] = {}
            for role, request in requests.items():
                step = results[port_roles[role]]
                request, step = self._repair_output(role, port_roles[role], request, step)
                result = self.accept(role, port_roles[role], request, step,
                                     audit_detail={"independent_agent_run": True})
                normalized[role] = dict(result)
            return normalized
        except Exception as error:
            self.audit.append(
                "named_roles", "failed", agent_role=None, input_value=requests, output_value=None,
                detail={"error_type": type(error).__name__, "message": str(error)},
            )
            raise


def _required_output(role: str, payload: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    if role in {"Interpreter", "Framer"}:
        return {
            "confirmed_constraints": "object",
            "missing_information": "string[]",
            "next_question": "string|null",
            "research_queries": "string[]",
        }
    if role in {"Matcher", "Hedger"} and isinstance(payload, Mapping) and "candidates" in payload:
        return {
            "branch_results": [{
                "candidate_id": "string", "recommendation": "string",
                "risk_conclusion": "string", "used_fact_refs": "string[]",
            }]
        }
    if role in {"Selector", "Matcher", "Hedger"}:
        return {
            "proposals": [{
                "product_id": "string", "product_name": "string|null", "underlyings": "string[]",
                "reason": "string", "suitable_for": "string[]", "not_suitable_for": "string[]",
                "main_risks": "string[]", "library_status": "ready|partial|conflict|unavailable",
                "evidence_ref_ids": "string[]", "missing_inputs": "string[]", "term_overrides": "object",
            }]
        }
    if role == "Structurer":
        return {
            "research_queries": "string[]",
            "proposals": [{
                "product_id": "string", "product_name": "string|null", "underlyings": "string[]",
                "reason": "string", "suitable_for": "string[]", "not_suitable_for": "string[]",
                "main_risks": "string[]", "library_status": "ready|partial|conflict|unavailable",
                "evidence_ref_ids": "string[]", "missing_inputs": "string[]", "term_overrides": "object",
            }],
            "evaluation_plan": [{
                "product_id": "string", "modules": ["payoffer"], "term_overrides": "object",
            }],
        }
    if role == "Trader" and isinstance(payload, Mapping) and payload.get("comparison_only") is True:
        return _required_output("Reviewer", {"proposals": []})
    if role == "Evaluator":
        return {"assessment": "string"}
    if role == "Trader":
        return {
            "evaluations": [{
                "product_id": "string", "candidate_id": "string",
                "decision": "accept|rework", "reason": "string",
                "used_fact_refs": "string[]", "term_adjustments": "object",
            }]
        }
    if role == "Specifier":
        return {
            "research_queries": "string[]",
            "missing_information": "string[]，无需澄清时为空",
            "next_question": "string|null，确实无法确定排序规则时只提出一个合并问题",
            "ranking_spec": {
                "ranking_spec_id": "string", "hard_constraints": "object", "sort_keys": "object[]",
                "tie_break_policy": "candidate_id",
            },
        }
    if role == "Generator":
        return _required_output("Selector")
    if role == "Reviewer" and isinstance(payload, Mapping) and "proposals" in payload:
        return {
            "reviews": [{
                "product_id": "string", "hard_reject": "boolean", "rejection_reason": "string|null",
                "additional_not_suitable_for": "string[]", "additional_risks": "string[]", "rank_adjustment": "integer",
            }]
        }
    if role == "Reviewer":
        return {"decision": "approve|reject", "reason": "string"}
    if role == "Moderator" and isinstance(payload, Mapping) and "branch_candidates" in payload:
        return {"selected_candidate_ids": "string[]", "conflicts": "string[]"}
    if role == "Moderator":
        return {
            "refinement_requests": [{"role":"Matcher|Hedger", "question":"string"}],
            "proposals": [{
                "product_id": "string", "product_name": "string|null", "underlyings": "string[]",
                "reason": "string", "suitable_for": "string[]", "not_suitable_for": "string[]",
                "main_risks": "string[]", "library_status": "ready|partial|conflict|unavailable",
                "evidence_ref_ids": "string[]", "missing_inputs": "string[]", "term_overrides": "object",
            }],
            "reviews": [{
                "product_id": "string", "hard_reject": "boolean", "rejection_reason": "string|null",
                "additional_not_suitable_for": "string[]", "additional_risks": "string[]", "rank_adjustment": "integer",
            }],
        }
    if role == "Executor":
        return {"tool_requests": [{"candidate_id": "string", "module": "string"}]}
    return {"response": "string", "tool_requests": [{"module": "string", "request": "object"}]}


class _UnknownEvidenceReference(ValueError):
    """A proposal references an ID absent from the supplied knowledge evidence."""


def _without_proposal_reference_ids(result):
    projected = deepcopy(result)
    if isinstance(projected, Mapping):
        for row in projected.get("proposals", ()):
            if isinstance(row, dict):
                row.pop("evidence_ref_ids", None)
    return projected


def _project_catalog_proposals(result, catalog):
    """Keep registered proposal fields and resolve their catalogue citations.

    The receipt covers the original model response. Only declared proposal
    fields enter the Host, and calculation/decision fields retain strict validation.
    """
    if not isinstance(result, Mapping) or not isinstance(result.get("proposals"), list):
        return result
    sources = {}
    for item in catalog or ():
        if isinstance(item, Mapping) and isinstance(item.get("evidence_id"), str) and item.get("product_id"):
            sources.setdefault(item["product_id"], []).append(item["evidence_id"])
    rows = []
    for proposal in result["proposals"]:
        if isinstance(proposal, Mapping) and isinstance(proposal.get("product_id"), str):
            proposal = {key: value for key, value in proposal.items() if key in PROPOSAL_FIELDS}
            ids = sources.get(proposal["product_id"])
            refs = proposal.get("evidence_ref_ids")
            if ids and isinstance(refs, list) and all(isinstance(ref, str) for ref in refs):
                if not refs or any(ref not in ids for ref in refs):
                    proposal = {**proposal, "evidence_ref_ids": list(dict.fromkeys(ids))}
        rows.append(proposal)
    return {**result, "proposals": rows}


def _validate_request_result(role: str, request: Mapping[str, Any], value: object, *, catalog_evidence=None) -> None:
    domain_input = request.get("input", {})
    if role == "Structurer" and domain_input.get("phase") == "finalize":
        _validate_finalized_narratives(value, domain_input.get("current_candidates", ()))
        return
    _validate_role_result(role, value)
    if role == "Trader" and "round" in domain_input and not domain_input.get("comparison_only"):
        expected = {plan["candidate"]["candidate"]["candidate_id"]:
                    plan["candidate"]["candidate"]["product_id"]
                    for plan in domain_input["round"].get("plans", ())}
        trader_decisions_for_candidates(value, expected)
    evidence = catalog_evidence if catalog_evidence is not None else domain_input.get("evidence")
    if isinstance(evidence, (list, tuple)) and (evidence or catalog_evidence is not None) and isinstance(value.get("proposals"), list):
        known = {item["evidence_id"] for item in evidence
                 if isinstance(item, Mapping) and isinstance(item.get("evidence_id"), str)}
        # Research-result evidence uses a different protocol and is validated
        # separately; it must not be treated as a knowledge-reference catalogue.
        for row in (value["proposals"] if known or catalog_evidence is not None else []):
            unknown = [ref for ref in row.get("evidence_ref_ids", ()) if ref not in known or not any(
                item.get("evidence_id") == ref and item.get("product_id") == row.get("product_id")
                for item in evidence if isinstance(item, Mapping))]
            if unknown or (catalog_evidence is not None and not row.get("evidence_ref_ids")):
                available = [item.get("evidence_id") for item in evidence
                             if isinstance(item, Mapping) and item.get("product_id") == row.get("product_id")]
                raise _UnknownEvidenceReference(
                    f"产品{row.get('product_id')}引用了本次输入中不存在的证据编号：{unknown}。"
                    f"本产品可用编号：{available}。这不是产品资料缺失。"
                )
    if role == "Generator" and domain_input.get("phase") == "preflight_repair":
        allowed = set(domain_input.get("allowed_product_ids", ()))
        if any(row["product_id"] not in allowed for row in value.get("proposals", ())):
            raise ValueError("计算前修订只能修改当前被拒绝的产品，不能新增产品或改写已保留候选")
    if role == "Structurer" and domain_input.get("phase") == "rework":
        allowed = {item["product_id"] for item in domain_input.get("current_candidates", ())}
        actual = [item["product_id"] for item in value.get("evaluation_plan", ())]
        if len(actual) != len(set(actual)) or set(actual) != allowed:
            raise ValueError(
                f"当前修订的evaluation_plan必须且只能逐项覆盖{sorted(allowed)}，每个产品一次。"
                f"收到{actual}。移除不属于当前修订的计划，保留当前产品已有条款，不得新增或替换产品。"
            )
    if role == "Structurer" and domain_input.get("comparison_only") is True and value.get("evaluation_plan"):
        raise ValueError("只比较模式的evaluation_plan必须为[]，不得安排定价、回测或收益计算")


def _validate_role_result(role: str, value: object) -> None:
    """在角色边界拒绝格式漂移，不把不完整模型输出交给下一步。"""

    if not isinstance(value, Mapping):
        raise ValueError(f"{role}必须返回对象")
    if role in {"Interpreter", "Framer"}:
        _closed_fields(value, {"confirmed_constraints", "missing_information", "next_question", "research_queries"}, role)
        _mapping_field(value, "confirmed_constraints")
        _strings_field(value, "missing_information")
        _strings_field(value, "research_queries")
        question = value.get("next_question")
        if question is not None and not isinstance(question, str):
            raise ValueError("Interpreter.next_question必须为字符串或null")
        return
    if role in {"Matcher", "Hedger"} and "branch_results" in value:
        _closed_fields(value, {"branch_results"}, role)
        rows = _array_field(value, "branch_results")
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"{role}.branch_results必须为对象数组")
            _closed_fields(
                row,
                {"candidate_id", "recommendation", "risk_conclusion", "used_fact_refs"},
                f"{role}.branch_result",
            )
            _nonempty_text(row.get("candidate_id"), f"{role}.candidate_id")
            _nonempty_text(row.get("recommendation"), f"{role}.recommendation")
            _nonempty_text(row.get("risk_conclusion"), f"{role}.risk_conclusion")
            _strings_value(row.get("used_fact_refs"), f"{role}.used_fact_refs")
        return
    if role in {"Selector", "Matcher", "Hedger"}:
        _closed_fields(value, {"proposals"}, role)
        proposals = _array_field(value, "proposals")
        products = [row.get("product_id") for row in proposals if isinstance(row, Mapping)]
        if len(products) != len(set(products)):
            raise ValueError("proposals中的product_id不得重复。同一产品只保留一个当前方案，合并比较理由；不能虚构新产品编号。")
        for proposal in proposals:
            if not isinstance(proposal, Mapping):
                raise ValueError("Selector.proposals必须为对象数组")
            _closed_fields(proposal, PROPOSAL_FIELDS, "Selector.proposal")
            _nonempty_text(proposal.get("product_id"), "Selector.proposal.product_id")
            if "term_overrides" in proposal:
                terms = proposal["term_overrides"]
                _controlled_term_overrides(proposal["term_overrides"], allowed_term_keys=DEFAULT_TERM_KEYS,
                                          field_name="proposal.term_overrides")
            product_name = proposal.get("product_name")
            if product_name is not None and not isinstance(product_name, str):
                raise ValueError("Selector.proposal.product_name必须为字符串或null")
            _nonempty_strings(proposal.get("underlyings"), "Selector.proposal.underlyings")
            if any(any("\u4e00" <= char <= "\u9fff" for char in asset) for asset in proposal["underlyings"]):
                raise ValueError("候选underlyings必须填写标的代码，不能直接填写中文名称。例如沪深300使用000300.SH。仅修正同一标的的名称与代码，不得更换标的；无法确认代码时应说明缺项。")
            _nonempty_text(proposal.get("reason"), "Selector.proposal.reason")
            for key in ("suitable_for", "not_suitable_for", "main_risks", "evidence_ref_ids"):
                _strings_value(proposal.get(key), f"Selector.proposal.{key}")
            if "missing_inputs" in proposal:
                _strings_value(proposal.get("missing_inputs"), "Selector.proposal.missing_inputs")
            if "library_status" in proposal and proposal["library_status"] not in {"ready", "partial", "conflict", "unavailable"}:
                raise ValueError("Selector.proposal.library_status无效")
        return
    if role == "Structurer":
        _closed_fields(value, {"research_queries", "proposals", "evaluation_plan"}, role)
        _strings_field(value, "research_queries")
        _validate_role_result("Selector", {"proposals": value.get("proposals")})
        plans = _array_field(value, "evaluation_plan")
        for index, plan in enumerate(plans):
            if not isinstance(plan, Mapping):
                raise ValueError("Structurer.evaluation_plan必须为对象数组")
            _closed_fields(plan, {"product_id", "modules", "term_overrides"}, "Structurer.evaluation_plan")
            _nonempty_text(plan.get("product_id"), "Structurer.evaluation_plan.product_id")
            modules = plan.get("modules")
            if not isinstance(modules, list):
                raise ValueError(f'Structurer.evaluation_plan[{index}].modules必须为数组，例如["payoffer"]，不能为字符串或null')
            if not modules or any(not isinstance(module, str) or module not in EVALUATION_MODULES for module in modules):
                raise ValueError("Structurer.evaluation_plan.modules包含未授权模块")
            if len(modules) != len(set(modules)):
                raise ValueError("Structurer.evaluation_plan.modules不得重复")
            if not isinstance(plan.get("term_overrides", {}), Mapping):
                raise ValueError("Structurer.evaluation_plan.term_overrides必须为对象")
            _controlled_term_overrides(plan.get("term_overrides", {}),
                allowed_term_keys=DEFAULT_TERM_KEYS,
                field_name=f"Structurer.evaluation_plan[{index}].term_overrides")
        return
    if role == "Trader" and "reviews" in value:
        _validate_role_result("Reviewer", value)
        return
    if role == "Evaluator":
        _closed_fields(value, {"assessment"}, role)
        _nonempty_text(value.get("assessment"), "Evaluator.assessment")
        return
    if role == "Trader":
        _closed_fields(value, {"evaluations"}, role)
        rows = _array_field(value, "evaluations")
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("Trader.evaluations必须为对象数组")
            _closed_fields(
                row,
                {"product_id", "candidate_id", "decision", "reason", "used_fact_refs", "term_adjustments"},
                "Trader.evaluation",
            )
            _nonempty_text(row.get("product_id"), "Trader.evaluation.product_id")
            _nonempty_text(row.get("candidate_id"), "Trader.evaluation.candidate_id")
            if row.get("decision") not in {"accept", "rework"}:
                raise ValueError("Trader.evaluation.decision无效")
            _nonempty_text(row.get("reason"), "Trader.evaluation.reason")
            _strings_value(row.get("used_fact_refs"), "Trader.evaluation.used_fact_refs")
            if not isinstance(row.get("term_adjustments", {}), Mapping):
                raise ValueError("Trader.evaluation.term_adjustments必须为对象")
            _controlled_term_overrides(row.get("term_adjustments", {}),
                allowed_term_keys=DEFAULT_TERM_KEYS,
                field_name="Trader.evaluation.term_adjustments")
            if row["decision"] == "accept" and row.get("term_adjustments"):
                raise ValueError("Trader接受候选时不能同时修改条款")
        return
    if role == "Specifier":
        _closed_fields(value, {"research_queries", "ranking_spec", "missing_information", "next_question"}, role)
        _strings_field(value, "research_queries")
        if "missing_information" in value:
            _strings_field(value, "missing_information")
        if value.get("next_question") is not None:
            _nonempty_text(value["next_question"], "Specifier.next_question")
            if not value.get("missing_information"):
                raise ValueError("Specifier澄清必须说明缺少的排序条件")
            if value.get("ranking_spec") is None:
                return
        if not isinstance(value.get("ranking_spec"), Mapping):
            raise ValueError("Specifier.ranking_spec必须为对象")
        from .constraint_ranking import parse_specifier_ranking_spec
        # Validate while the role can still repair its response, not after
        # control has left the role and the entire workflow has to restart.
        parse_specifier_ranking_spec(value["ranking_spec"])
        return
    if role == "Generator":
        _validate_role_result("Selector", {"proposals": value.get("proposals")})
        _closed_fields(value, {"proposals"}, role)
        return
    if role == "Reviewer" and "reviews" in value:
        _closed_fields(value, {"reviews"}, role)
        reviews = _array_field(value, "reviews")
        for review in reviews:
            if not isinstance(review, Mapping) or "product_id" not in review or "hard_reject" not in review:
                raise ValueError("Reviewer.reviews必须包含product_id和hard_reject")
            _closed_fields(
                review,
                {"product_id", "hard_reject", "rejection_reason", "additional_not_suitable_for", "additional_risks", "rank_adjustment"},
                "Reviewer.review",
            )
            _nonempty_text(review.get("product_id"), "Reviewer.review.product_id")
            if not isinstance(review["hard_reject"], bool):
                raise ValueError("Reviewer.hard_reject必须为布尔值")
            if review.get("rejection_reason") is not None and not isinstance(review.get("rejection_reason"), str):
                raise ValueError("Reviewer.rejection_reason必须为字符串或null")
            for key in ("additional_not_suitable_for", "additional_risks"):
                if key in review:
                    _strings_value(review[key], f"Reviewer.review.{key}")
            if "rank_adjustment" in review and (isinstance(review["rank_adjustment"], bool) or not isinstance(review["rank_adjustment"], int)):
                raise ValueError("Reviewer.rank_adjustment必须为整数")
        return
    if role == "Reviewer":
        _closed_fields(value, {"decision", "reason"}, role)
        if value.get("decision") not in {"approve", "reject"}:
            raise ValueError("Reviewer.decision无效")
        if not isinstance(value.get("reason", ""), str):
            raise ValueError("Reviewer.reason必须为字符串")
        if value.get("decision") == "reject" and not str(value.get("reason", "")).strip():
            raise ValueError("Reviewer拒绝时必须说明reason")
        return
    if role == "Moderator" and "selected_candidate_ids" in value:
        _closed_fields(value, {"selected_candidate_ids", "conflicts"}, role)
        _nonempty_strings(value.get("selected_candidate_ids"), "Moderator.selected_candidate_ids")
        _strings_value(value.get("conflicts"), "Moderator.conflicts")
        return
    if role == "Moderator":
        _closed_fields(value, {"proposals", "reviews", "refinement_requests"}, role)
        for request in value.get("refinement_requests", []):
            if not isinstance(request,Mapping) or set(request)!={"role","question"} or request["role"] not in {"Matcher","Hedger"}:
                raise ValueError("Moderator.refinement_requests无效")
            _nonempty_text(request.get("question"), "Moderator.question")
        _validate_role_result("Selector", {"proposals": value.get("proposals")})
        _validate_role_result("Reviewer", {"reviews": value.get("reviews")})
        return
    if role == "Executor":
        _closed_fields(value, {"tool_requests"}, role)
        requests = _array_field(value, "tool_requests")
        for request in requests:
            if not isinstance(request, Mapping):
                raise ValueError("Executor.tool_requests必须包含candidate_id和module")
            _closed_fields(request, {"candidate_id", "module"}, "Executor.tool_request")
            _nonempty_text(request.get("candidate_id"), "Executor.tool_request.candidate_id")
            _nonempty_text(request.get("module"), "Executor.tool_request.module")
        return
    _closed_fields(value, {"response", "tool_requests"}, role)
    requests = _array_field(value, "tool_requests", default=())
    if "response" in value and not isinstance(value["response"], str):
        raise ValueError("Freeform.response必须为字符串")
    for request in requests:
        if not isinstance(request, Mapping):
            raise ValueError("Freeform.tool_requests必须包含module和request")
        _closed_fields(request, {"module", "request"}, "Freeform.tool_request")
        _nonempty_text(request.get("module"), "Freeform.tool_request.module")
        if not isinstance(request.get("request", {}), Mapping):
            raise ValueError("Freeform.tool_requests必须包含module和request")


def _closed_fields(value: Mapping[str, Any], allowed: set[str], name: str) -> None:
    unknown = sorted(set(value).difference(allowed))
    if unknown:
        raise ValueError(f"{name}包含未知字段：{','.join(unknown)}")


def _nonempty_text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}必须为非空字符串")


def _strings_value(value: object, name: str) -> None:
    if isinstance(value, (str, bytes)) or not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{name}必须为字符串数组")


def _nonempty_strings(value: object, name: str) -> None:
    _strings_value(value, name)
    if not value or any(not item.strip() for item in value):
        raise ValueError(f"{name}必须为非空字符串数组")


def _array_field(value: Mapping[str, Any], key: str, *, default: object = None) -> list[Any]:
    raw = value.get(key, default)
    if isinstance(raw, (str, bytes)) or not isinstance(raw, list):
        raise ValueError(f"{key}必须为数组")
    return raw


def _mapping_field(value: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = value.get(key)
    if not isinstance(raw, Mapping):
        raise ValueError(f"{key}必须为对象")
    return raw


def _strings_field(value: Mapping[str, Any], key: str) -> list[str]:
    rows = _array_field(value, key)
    if any(not isinstance(item, str) for item in rows):
        raise ValueError(f"{key}必须为字符串数组")
    return rows


def _missing_output_fields(value, schema, path="result"):
    """List all omitted wire fields so a single repair can fix them together."""
    missing = []
    if isinstance(value, Mapping) and isinstance(schema, Mapping):
        for key, child in schema.items():
            field = f"{path}.{key}"
            if key not in value:
                missing.append(field)
            else:
                missing.extend(_missing_output_fields(value[key], child, field))
    elif isinstance(value, list) and isinstance(schema, list) and schema:
        for index, item in enumerate(value):
            missing.extend(_missing_output_fields(item, schema[0], f"{path}[{index}]"))
    return missing


def _validate_finalized_narratives(value, candidates):
    """Allow text refresh only; the verified contract and evidence stay immutable."""
    if not isinstance(value, Mapping):
        raise ValueError("Structurer.finalize必须返回对象")
    _closed_fields(value, {"candidate_narratives"}, "Structurer.finalize")
    rows = _array_field(value, "candidate_narratives")
    actual = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("candidate_narratives必须为对象数组")
        _closed_fields(row, {"candidate_id", "reason", "suitable_for", "not_suitable_for", "main_risks", "missing_inputs"}, "candidate_narrative")
        _nonempty_text(row.get("candidate_id"), "candidate_id")
        _nonempty_text(row.get("reason"), "reason")
        for key in ("suitable_for", "not_suitable_for", "main_risks", "missing_inputs"):
            _strings_value(row.get(key), key)
        actual.append(row["candidate_id"])
    expected = {row["candidate_id"] for row in candidates}
    if len(actual) != len(set(actual)) or set(actual) != expected:
        raise ValueError(f"文字定稿只能覆盖当前候选{sorted(expected)}，每个恰好一次；收到{actual}。删除其他候选，仅保留当前候选说明。")


class _InvalidProductTerms(ValueError):
    """A proposal violates registered parameters or an explicit user limit."""


def _without_financial_reference_text(value, candidate_id):
    result = deepcopy(value)
    for field in ('evaluations', 'branch_results'):
        for row in result.get(field, ()):
            if row.get('candidate_id') == candidate_id:
                row.pop('used_fact_refs', None)
                row.pop('reason', None)
    return result


class _MissingComparisonCandidate(ValueError):
    """A named comparison cannot silently discard a product before evaluation."""
