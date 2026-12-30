"""结构推荐的确定性已确认条件提取。

只归一用户已经表达的条件；产品选择、条款和数值计算仍由既有
Interpreter、Selector、Reviewer及后续受控执行流程负责。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from datetime import date, datetime
from collections.abc import Mapping, Sequence
from typing import Any
from zoneinfo import ZoneInfo

from runtime.knowledger.search import mentioned_product_ids, named_comparison_product_ids, product_names


_UNDERLYING = re.compile(r"(?<![A-Za-z0-9])(?P<code>\d{6})\s*\.?\s*(?P<exchange>SH|SZ)(?![A-Za-z0-9])", re.IGNORECASE)
_HORIZON = re.compile(r"(?P<number>(?<![\d.\-])\d+(?:\.\d+)?|[一二三四五六七八九十两]+)\s*(?P<unit>个?月|年|个?季度|季)")
_DATE_MENTION = re.compile(
    r"(?<!\d)(?:(?P<year>\d{4})[-/](?P<month>\d{1,2})[-/](?P<day>\d{1,2})(?!\d)"
    r"|(?:(?P<ch_year>\d{4})年\s*)?(?P<ch_month>\d{1,2})月\s*(?P<ch_day>\d{1,2})\s*(?:日|号))"
)
_VALUATION_DATE_BEFORE = re.compile(r"(?:估值|定价|基准)(?:基准|日(?:期)?|时点)?\s*(?:用|采用|取|改为|为|是|[=:：])?\s*$")
_VALUATION_DATE_AFTER = re.compile(r"\s*(?:\d{6}\s*\.?\s*(?:SH|SZ)\s*)?(?:的)?\s*(?:(?:iFinD|Tinyshare)\s*)?(?:收盘(?:后)?|估值|定价)", re.I)
_YEAR_AND_HALF = re.compile(r"(?P<number>\d+|[一二三四五六七八九十两]+)\s*年半")
_LOSS = re.compile(r"(?:最大(?:可承受|可接受)?(?:亏损|损失|回撤)?|最大亏损?|亏损(?:不超过|上限为|控制在|改为)?|回撤(?:不超过|上限为|控制在|改为)?|最大(?:可承受|可接受)?(?:亏损|损失|回撤)?改为)\s*(?P<value>\d+(?:\.\d+)?)\s*[%％]")
_PATH_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:万|千|[kKwW])?"
_MONTE_CARLO = r"(?:蒙特卡洛|(?<![a-z0-9_])(?:monte[\s_-]*carlo|mc)(?![a-z_]))"
_PATH_COUNT = re.compile(
    r"(?:"
    rf"{_MONTE_CARLO}(?:模拟)?(?:路径(?:数)?|样本数)?\s*(?:为|是|=|：|:)?\s*(?P<mc>{_PATH_NUMBER})(?![\d.,%％])"
    r"|"
    rf"(?P<plain>{_PATH_NUMBER})\s*(?:条|个)?(?:模拟)?路径(?:数)?"
    r"|"
    rf"(?:路径数|path_count)\s*(?:改为|设为|设置为|为|是|=|：|:)?\s*(?P<labelled>{_PATH_NUMBER})(?![\d.,%％])"
    r")",
    re.IGNORECASE,
)
_CANDIDATE_COUNT = re.compile(
    r"(?:"
    r"(?:推荐|筛选|选出|选|列出|提供|给出|给我|返回|想要|需要|要|比较|对比)\s*(?:一下)?\s*"
    r"(?P<number>\d+|[一二三四五六七八九十两]+)\s*"
    r"(?:个(?!月)|种|项|款|只)"
    r"(?!\s*(?:交易日|期权腿|腿|行权价|执行价|观察日|观察点|期限|个月|月|年|季度|周|天))"
    r"[^，,。；;！？!?]{0,8}?(?:候选|结构|产品|结果)"
    r"|(?:候选|结构|产品)(?:数量|个数)\s*(?:改为|改成|调整为|设为|为|是|=|：|:)?\s*"
    r"(?P<explicit>\d+|[一二三四五六七八九十两]+)"
    r"(?!(?:\d|[.%％]|\s*(?:个?月|年|季度|季|周|天)))"
    r")"
)
_CHINESE_NUMBER = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_REQUIRED = ("underlying", "horizon", "market_view", "max_loss", "principal_fluctuation")
_NEGATION = r"(?:不再|不会|没有|并非|并不|难以|未(?!来)|没|别|否|无|不)"
_SEMANTIC_BOUNDARY = re.compile(
    r"[，,。；;！？!?]|(?:改为|改成|调整为|转为|变为|"
    r"改|反而|而是|而会|但是|但|而)"
)
_QUESTIONS = {
    "underlying": "请补充标的代码，例如000905.SH。",
    "horizon": "请确认投资期限，例如3个月。",
    "market_view": "请确认市场观点，例如看涨、看跌或震荡。",
    "max_loss": "请确认最大可承受亏损，例如30%。",
    "principal_fluctuation": "请确认是否接受本金波动。",
}
_TERM_FIELD = (
    r"(?:执行价|执行水平|行权价|票息|票面收益|参与率|权利金|期权费|"
    r"敲出|敲入|气囊障碍|结算|行权方式|(?<![a-z0-9])k(?=\d|[^a-z0-9]|$))"
)
_TERM_ACTION = r"(?:改|调(?!用|取|研)|设|变|替换)"
_TERM_REJECTION = rf"(?:不要|不用|无需|不需要|(?<!分)别|拒绝|不接受|不{_TERM_ACTION})"
_PRODUCT_ID = re.compile(r"\d{1,2}\.\d{1,2}")
_MARKET_ASSET_ID = re.compile(r"data-[a-zA-Z0-9_-]{1,180}")
_PRICING_ASSUMPTIONS = ("risk_free_rate", "dividend_yield", "volatility_override", "hv_window",
                        "model_method", "valuation_date", "initial_spot", "spot")


def normalize_confirmed_constraints(value: Mapping[str, Any] | None) -> dict[str, Any]:
    """返回唯一的用户确认条件表示，忽略未知及无效字段。"""

    source = dict(value or {})
    result: dict[str, Any] = {}
    underlying = source.get("underlying")
    if not underlying:
        rows = source.get("underlyings")
        if isinstance(rows, Sequence) and not isinstance(rows, str) and rows:
            underlying = rows[0]
    if isinstance(underlying, str):
        match = _UNDERLYING.search(underlying.upper())
        if match:
            result["underlying"] = f"{match.group('code')}.{match.group('exchange').upper()}"
    horizon = _normalize_horizon(source.get("horizon") or source.get("tenor"))
    if horizon:
        result["horizon"] = horizon
    view = _normalize_market_view(source.get("market_view") or source.get("view"))
    if view:
        result["market_view"] = view
    loss = _normalize_loss(source.get("max_loss") or source.get("max_drawdown"))
    if loss:
        result["max_loss"] = loss
    principal = _normalize_principal(source.get("principal_fluctuation"))
    if principal is not None:
        result["principal_fluctuation"] = principal
    for key in ("allow_margin_call", "allow_short_legs", "allow_capped_return", "use_library_defaults"):
        if isinstance(source.get(key), bool):
            result[key] = source[key]
    for key in ("reference_notional", "holding_notional", "premium_budget_amount", "max_loss_amount"):
        amount = source.get(key)
        if type(amount) in (int, float) and Decimal(str(amount)).is_finite() and amount > 0:
            result[key] = float(amount)
    base_amount = result.get("reference_notional")
    if base_amount:
        if "max_loss_amount" in result:
            result["max_loss"] = f"{result['max_loss_amount'] / base_amount * 100:g}%"
        if "premium_budget_amount" in result:
            source["premium_budget_ratio"] = result["premium_budget_amount"] / base_amount
    cost = source.get("premium_budget_ratio")
    if type(cost) in (int, float) and 0 < cost <= 1:
        result["premium_budget_ratio"] = cost
    output = _normalize_output(source.get("output_type") or source.get("kind"))
    if output:
        result["output_type"] = output
    output_format = _normalize_format(source.get("format"))
    if output_format:
        result["format"] = output_format
    term_overrides = _normalize_term_overrides(source.get("term_overrides"))
    if term_overrides:
        result["term_overrides"] = term_overrides
    scoped_terms = source.get("product_term_overrides")
    if isinstance(scoped_terms, Mapping):
        scoped_terms = {key: terms for key, value in scoped_terms.items()
                        if isinstance(key, str) and _PRODUCT_ID.fullmatch(key)
                        and (terms := _normalize_term_overrides(value))}
        if scoped_terms:
            result["product_term_overrides"] = scoped_terms
    comparison = source.get("comparison_product_ids")
    if isinstance(comparison, (list, tuple)):
        ids = tuple(dict.fromkeys(item for item in comparison
                                  if isinstance(item, str) and _PRODUCT_ID.fullmatch(item)))
        if len(ids) > 1:
            result["comparison_product_ids"] = list(ids)
    market_asset_id = source.get("market_data_asset_id")
    if isinstance(market_asset_id, str) and _MARKET_ASSET_ID.fullmatch(market_asset_id):
        result["market_data_asset_id"] = market_asset_id
    valuation_date = source.get("valuation_date")
    if isinstance(valuation_date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", valuation_date):
        try:
            result["valuation_date"] = date.fromisoformat(valuation_date).isoformat()
        except ValueError:
            pass
    path_count = _normalize_path_count(source.get("path_count"))
    if path_count is not None:
        result["path_count"] = path_count
    for key in ("risk_free_rate", "dividend_yield"):
        value = source.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = Decimal(str(value))
            if number.is_finite() and Decimal('-1') < number <= Decimal('1'):
                result[key] = float(number)
    for key in ("initial_spot", "spot"):
        number = source.get(key)
        if type(number) in (int, float) and 0 < number < float("inf"):
            result[key] = float(number)
    volatility = source.get("volatility_override")
    window_days = source.get("hv_window")
    if type(volatility) in (int, float) and 0 < volatility < float("inf"):
        result["volatility_override"] = float(volatility)
    elif type(window_days) is int and 2 <= window_days <= 2520:
        result["hv_window"] = window_days
    if isinstance(source.get("model_method"), str) and source["model_method"] in {"analytical", "monte_carlo"}:
        result["model_method"] = source["model_method"]
    window = source.get("backtest_range")
    if isinstance(window, Mapping):
        dates = {key: str(window.get(key, "")).strip() for key in ("start_date", "end_date")}
        if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) for value in dates.values()):
            result["backtest_range"] = dates
    config = source.get("backtest_config")
    if isinstance(config, Mapping):
        controlled = {}
        if config.get("entry_rule") in {"daily", "monthly", "explicit"}:
            controlled["entry_rule"] = config["entry_rule"]
        if isinstance(config.get("complete_tenor"), bool):
            controlled["complete_tenor"] = config["complete_tenor"]
        if controlled:
            result["backtest_config"] = controlled
    return result


def question_covered_by_confirmed_terms(question: str, constraints: Mapping[str, Any]) -> bool:
    """Suppress only questions wholly covered by explicit user permissions.

    Product data still has to be retrieved and verified. Default research
    terms do not authorize new risk limits, fees or other user preferences.
    Unknown or mixed questions remain questions instead of guessing answers.
    """
    confirmed = normalize_confirmed_constraints(constraints)
    clauses = re.split(r"[。；;？?]|(?:以及|并且)", question)
    covered = 0
    for clause in clauses:
        clause = re.sub(r"[（(][^（）()]*[）)]", "", clause).strip(" ，,：:")
        if not clause:
            continue
        if re.fullmatch(r"如无(?:特别)?偏好[，,]?(?:将|可以)?(?:以|按|采用|使用)?(?:产品库|产品)?默认条款(?:继续)?研究", clause):
            continue
        clause = re.sub(r"^(?:请|麻烦)?(?:确认|说明|明确)?", "", clause)
        if re.fullmatch(r"(?:收益)?封顶(?:的)?(?:具体)?(?:形式|形态|水平|上限水平)(?:是否有(?:特别)?偏好|有何偏好|有什么要求|是否有特别要求|是多少)?", clause):
            if confirmed.get("use_library_defaults") is not True:
                return False
        elif re.fullmatch(r"(?:是否|能否)(?:需要|要求)?(?:限定)?(?:仅|只)(?:使用)?买入(?:期权)?腿|(?:是否|能否)(?:接受|允许|包含|使用)(?:组合)?卖出(?:期权)?腿", clause):
            if "allow_short_legs" not in confirmed:
                return False
        elif re.fullmatch(r"(?:是否|能否)(?:接受|允许)(?:收益)?封顶", clause):
            if "allow_capped_return" not in confirmed:
                return False
        else:
            return False
        covered += 1
    return covered > 0


def confirmed_term_overrides(constraints: Mapping[str, Any], *, product_id=None, registry=None) -> dict[str, Any]:
    """Resolve confirmed terms against the vocabulary of the receiving contract."""
    normalized = normalize_confirmed_constraints(constraints)
    result: dict[str, Any] = {}
    horizon = re.fullmatch(r"(\d+(?:\.\d+)?)(年|个月)", normalized.get("horizon", ""))
    if horizon:
        result["T"] = float(horizon[1]) / (12 if horizon[2] == "个月" else 1)
    result.update(normalized.get("term_overrides", {}))
    if product_id is None:
        return result
    from runtime.contracts.contract_api import ContractResolutionError, overridable_term_keys
    try:
        allowed = overridable_term_keys(product_id, registry)
    except ContractResolutionError:
        if registry is not None:
            raise
        # Standalone Recommender ports can supply their own catalogue.
        allowed = result.keys() | normalized.get("product_term_overrides", {}).get(product_id, {}).keys()
    specific = normalized.get("product_term_overrides", {}).get(product_id, {})
    return {key: value for key, value in {**result, **specific}.items() if key in allowed}


def confirmed_pricing_assumptions(constraints: Mapping[str, Any]) -> dict[str, Any]:
    normalized = normalize_confirmed_constraints(constraints)
    return {key: normalized[key] for key in _PRICING_ASSUMPTIONS if key in normalized}


def apply_pricing_assumptions(config: Mapping[str, Any], constraints: Mapping[str, Any]) -> dict[str, Any]:
    """Use the same confirmed inputs for a direct call and every candidate."""
    assumptions = confirmed_pricing_assumptions(constraints)
    pricing = dict(config)
    pricing.pop("include_risk_grid", None)
    pricing.pop("initial_spot", None)
    if "initial_spot" in assumptions:
        # At inception a generated market close must not override the user's level.
        pricing.pop("spot", None)
    if "hv_window" in assumptions:
        pricing.pop("volatility_override", None)
    return {**pricing, **assumptions}


def requests_ascending_expiry_loss(text: str) -> bool:
    loss = r"(?:(?:到期|合同)(?:结算)?(?:最大(?:亏损|损失)|最多亏(?:多少|损)?)|最大(?:亏损|损失))"
    order = r"从小到大|由小到大|升序|最(?:低|小|少)|更(?:低|小|少)|排(?:个)?序|排一下|为先|优先"
    return bool(re.search(rf"{loss}[^。；;，,]{{0,20}}(?:{order})", text)
                or re.search(rf"(?:按|按照|依据|根据){loss}[^。；;，,]{{0,12}}(?:来推荐|排序)", text))


def extract_confirmed_constraints(messages: Sequence[object]) -> dict[str, Any]:
    """从一组用户文本提取最后一次明确给出的条件。"""

    return merge_confirmed_constraints({}, messages)


def merge_confirmed_constraints(existing: Mapping[str, Any] | None, messages: Sequence[object]) -> dict[str, Any]:
    """合并持久化对话中的用户确认，后续明确表达覆盖前值。"""

    result = normalize_confirmed_constraints(existing)
    pending_field: str | None = None
    for item in messages:
        role, text, status = _message(item)
        if role == "assistant":
            pending_field = _pending_field(text) if status == "needs_input" else None
            continue
        if role != "user" or not text:
            continue
        extracted = _extract_text(text)
        _merge_user_constraints(result, extracted, text)
        confirmation = _confirmation(text)
        if pending_field == "principal_fluctuation" and confirmation is not None:
            result["principal_fluctuation"] = confirmation
        if pending_field == "path_count":
            # A short reply such as "10条就行" is a count only when answering
            # the immediately preceding MC question, never a general quantity.
            answer = re.fullmatch(rf"\s*({_PATH_NUMBER})\s*条(?:路径)?(?:就行|即可|吧)?[。！!]?\s*", text)
            path_count = _normalize_path_count(answer.group(1) if answer else text)
            if path_count is not None:
                result["path_count"] = path_count
        pending_field = None
    return normalize_confirmed_constraints(result)


def _is_asserted_choice(text: str, match: re.Match[str]) -> bool:
    """Do not turn a question or hypothetical into a confirmed preference."""
    prefix = text[max(0, match.start()-8):match.start()]
    if re.search(r"(?:是否|能否|可否|如果|假如|若|考虑|建议).{0,2}$", prefix):
        return False
    suffix = re.split(r"[，,。；;！？!?]", text[match.end():], maxsplit=1)[0]
    return re.search(r"(?:吗|么)\s*$", suffix) is None


def _merge_user_constraints(existing: dict[str, Any], extracted: Mapping[str, Any], text: str) -> None:
    """后续表达只覆盖它真正说明的维度，不能抹掉已确认的波动观点。"""

    if extracted.get("underlying") and extracted.get("underlying") != existing.get("underlying"):
        existing.pop("holding_notional", None)
        existing.pop("reference_notional", None)
        existing.pop("market_data_asset_id", None)
        existing.pop("initial_spot", None)
        existing.pop("spot", None)
    if extracted.get("_use_market_close"):
        existing.pop("initial_spot", None)
        existing.pop("spot", None)
    elif "initial_spot" in extracted:
        existing.pop("spot", None)
    if "reference_notional" in extracted and "holding_notional" not in extracted:
        existing.pop("holding_notional", None)
    # A new volatility instruction replaces the previous source, not just its value.
    if "hv_window" in extracted:
        existing.pop("volatility_override", None)
    elif "volatility_override" in extracted:
        existing.pop("hv_window", None)
    value = dict(extracted)
    value.pop("_use_market_close", None)
    if "max_loss" in value and "max_loss_amount" not in value:
        existing.pop("max_loss_amount", None)
    negated_outputs = set(value.pop("_negated_outputs", ()))
    term_operations = value.pop("_term_override_operations", ())
    scoped_operations = value.pop("_scoped_term_operations", {})
    previous_view = str(existing.get("market_view", ""))
    current_view = str(value.get("market_view", ""))
    if previous_view:
        previous_direction, previous_volatility = _view_parts(previous_view)
        current_direction, current_volatility = _view_parts(current_view)
        if not current_direction and _negates_market_dimension(text, ("上涨", "看涨", "上行", "走高", "下跌", "看跌", "下行", "走低", "震荡", "横盘")):
            previous_direction = ""
        if not current_volatility and _negates_market_dimension(
            text, ("波动率上升", "波动率下行", "波动率下降", "波动率上行", "隐含波动率上升", "隐含波动率下降", "隐波上升", "隐波下降", "iv上升", "iv下降"),
        ):
            previous_volatility = ""
        direction = current_direction or previous_direction
        volatility = current_volatility or previous_volatility
        merged = "+".join(item for item in (direction, volatility) if item)
        if merged:
            value["market_view"] = merged
        else:
            existing.pop("market_view", None)
    if negated_outputs and "output_type" not in value:
        current_output = str(existing.get("output_type", ""))
        remaining = ({"card", "report"} if current_output == "both" else {current_output}) - negated_outputs
        if remaining == {"card", "report"}:
            existing["output_type"] = "both"
        elif len(remaining) == 1 and next(iter(remaining)) in {"card", "quote", "report"}:
            existing["output_type"] = next(iter(remaining))
        else:
            existing.pop("output_type", None)
    if "term_overrides" in value:
        value["term_overrides"] = {**existing.get("term_overrides", {}), **value["term_overrides"]}
    existing.update(value)
    if term_operations:
        merged_overrides = _apply_term_operations(existing.get("term_overrides", {}), term_operations)
        if merged_overrides:
            existing["term_overrides"] = merged_overrides
        else:
            existing.pop("term_overrides", None)
    if scoped_operations:
        scopes = dict(existing.get("product_term_overrides", {}))
        for product_id, operations in scoped_operations.items():
            scopes[product_id] = _apply_term_operations(scopes.get(product_id, {}), operations)
        existing["product_term_overrides"] = scopes


def _apply_term_operations(existing, operations):
    result = dict(existing)
    for action, key, *value in operations:
        if action == "remove":
            result.pop(key, None)
        else:
            result[key] = value[0]
    return result


def _view_parts(value: str) -> tuple[str, str]:
    direction = re.sub(r"(?:\+)?波动率(?:上升|下降)", "", value).strip("+")
    volatility = next((item for item in ("波动率上升", "波动率下降") if item in value), "")
    return direction, volatility


def _negates_market_dimension(text: str, terms: Sequence[str]) -> bool:
    lowered = _market_view_text(text)
    if any(_market_expression_cancelled(lowered, match)
           for term in terms for match in re.finditer(re.escape(term), lowered)):
        return True
    return any("波动" in term or "隐波" in term or "iv" in term for term in terms) and bool(
        re.search(rf"{_NEGATION}.{{0,4}}(?:上升|上行|下降|下行)", lowered)
    )


def missing_required_constraints(constraints: Mapping[str, Any]) -> tuple[str, ...]:
    normalized = normalize_confirmed_constraints(constraints)
    return tuple(field for field in _REQUIRED if field not in normalized)


def question_for_missing_constraint(field: str) -> str:
    return _QUESTIONS.get(str(field), "请补充一项会影响产品筛选的条件。")


def question_for_missing_constraints(fields: Sequence[str]) -> str:
    """Combine every material gap into one research question.

    The caller must never turn five missing fields into five conversational
    rounds.  A single-field request keeps its concise wording; multiple fields
    are presented once in a stable research order.
    """

    ordered = tuple(field for field in _REQUIRED if field in {str(item) for item in fields})
    if len(ordered) == 1:
        return question_for_missing_constraint(ordered[0])
    labels = {
        "underlying": "标的代码",
        "horizon": "研究期限",
        "market_view": "市场方向及波动判断",
        "max_loss": "最大可承受亏损",
        "principal_fluctuation": "是否接受本金波动",
    }
    items = "、".join(labels[field] for field in ordered)
    return f"为完成结构筛选，请一次补充：{items}。已在对话中确认的内容无需重复。"


def _message(value: object) -> tuple[str, str, str]:
    if isinstance(value, Mapping):
        return (
            str(value.get("role", "user")).strip().lower(),
            str(value.get("content", "")).strip(),
            str(value.get("status", "")).strip().lower(),
        )
    return "user", str(value or "").strip(), ""


def _volatility_assumption(text: str) -> dict[str, int | float]:
    """Resolve an explicit annual rate or a history window, never infer one from the other."""
    windows = list(re.finditer(
        r"(?<!\d)(\d{1,4})\s*(?:(?:个?交易日|日)\s*(?:的)?(?:历史)?波动率"
        r"|(?:个?交易日的?|个日|日)\s*(?:日)?(?:对数)?收益率(?=[^。；;]{0,24}(?:波动|年化))"
        r"|(?:个?交易日|日)\s*算(?:历史)?波动率)", text))
    label = r"(?:年化)?(?:波动率|隐波|volatility_override)"
    rate = r"(\d+(?:\.\d+)?)\s*[%％]"
    rates = re.finditer(
        rf"{label}\s*(?:改为|调整为|设置为|设为|使用|采用|改用|用|按|取|为|是|=|：|:)?\s*{rate}"
        rf"|(?:使用|采用|改用|改按|按|用)\s*{rate}\s*的?{label}", text, re.I)
    choices = [(m, "hv_window", int(m[1])) for m in windows if 2 <= int(m[1]) <= 2520]
    for match in rates:
        ratio = float(Decimal(match[1] or match[2]) / 100)
        if 0 < ratio < float("inf"):
            choices.append((match, "volatility_override", ratio))
    choice = {}
    for match, key, value in sorted(choices, key=lambda item: item[0].start()):
        prefix = text[max(0, match.start()-16):match.start()]
        if not _is_asserted_choice(text, match) or re.search(
            r"(?:不要|不用|不采用|并非|不是|禁止|不按|不使用|不设|不)\s*(?:使用|采用|用|按|固定|指定)?\s*$", prefix
        ):
            continue
        if key == "volatility_override":
            if re.search(r"(?:\d\s*(?:日|天)|历史|日化|分组|回测)\s*(?:的)?\s*$", prefix):
                continue
            # Separate quotes for different assets are not a common scalar.
            if key in choice and choice[key] != value and not re.search(
                r"改为|调整为|改用|改按|改成", prefix + match[0]
            ):
                return {}
        choice = {key: value}
    return choice


def _spot_assumptions(text: str) -> dict[str, Any]:
    """Keep quoted index points separate from normalized contract terms."""
    result = {}
    initial = r"(?:期初(?:指数|点位|参考价|价格|价)?|初始(?:指数|点位|价格|价))"
    current = r"(?:现价|估值(?:日)?(?:点位|价格|价)?)"
    join = r"\s*(?:和|与|及|、)\s*"
    for match in re.finditer(
        rf"(?:(?P<both>{initial}{join}{current}|{current}{join}{initial})|"
        rf"现价{join}(?:行权价|执行价)|(?P<current>{current})|{initial})"
        r"\s*(?:都|均|同|统一)?\s*(?:指定为?|改回|改用|改为|设定为|设为|调整为|使用|用|按|取|为|是|=|：|:)?\s*"
        r"(?:(?P<points>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*点(?![差钟])|(?P<close>(?:最近|最新|当日)?收盘价))"
        r"|(?P<reset>改回|改用|恢复使用)(?:最近|最新|当日)?收盘价", text
    ):
        if not _is_asserted_choice(text, match) or re.search(
            r"(?:不要|不用|不必|不需要|并非|不是|(?<!分)别|不再|不)\s*(?:再|改为|采用|使用|按|用|设|取)?\s*$",
            text[max(0, match.start()-12):match.start()],
        ):
            continue
        if match["close"] or match["reset"]:
            result = {"_use_market_close": True}
            continue
        points = float(match["points"].replace(",", ""))
        if points > 0:
            if not match["current"]:
                result["initial_spot"] = points
            if match["both"] or match["current"]:
                result["spot"] = points
    return result


def _extract_text(text: str) -> dict[str, Any]:
    lowered = text.lower()
    result: dict[str, Any] = {}
    # Only explicit, labelled numerical assumptions become execution inputs.
    # Percentages are ratios; a bare nonzero rate is deliberately ambiguous.
    for key, label in (("risk_free_rate", r"(?:无风险)?利率|risk_free_rate"),
                       ("dividend_yield", r"股息(?:率)?|分红率|dividend_yield")):
        matches = list(re.finditer(
            rf"(?:{label})(?:(?:和|与|及)费用)?\s*(?:都)?(?:改为|设为|设置为|按|取|为|是|=|：|:)?\s*"
            r"(?P<number>-?\d+(?:\.\d+)?|零)\s*(?P<percent>[%％])?(?![\d.])", text, re.I))
        matches = [match for match in matches if not re.search(
            r"(?:不要|不用|不采用|并非|不是|禁止)\s*$", text[max(0, match.start()-6):match.start()])]
        if matches:
            match = matches[-1]
            number = Decimal('0' if match['number'] == '零' else match['number'])
            if match['percent'] or number == 0:
                result[key] = float(number / (100 if match['percent'] else 1))
    result.update(_volatility_assumption(text))
    result.update(_spot_assumptions(text))
    asset_ids = re.findall(r"(?<![\w])(?:market_data_asset_id|data_asset_id)\s*[=＝:：]\s*(data-[a-zA-Z0-9_-]+)", text)
    if asset_ids:
        result["market_data_asset_id"] = asset_ids[-1]
    # The method and the number of paths can be specified in separate clauses.
    for method in re.finditer(rf"解析(?:模型|法|定价|估值)|{_MONTE_CARLO}", text, re.I):
        if not _is_asserted_choice(text, method):
            continue
        if re.search(r"(?:不|无需|禁止|不要|别|不用|不是|不想|不需要|不再)\s*(?:使用|采用|用|做|改为)?\s*$",
                     text[max(0, method.start() - 16):method.start()]):
            continue
        result["model_method"] = "analytical" if method[0].startswith("解析") else "monte_carlo"
    match = _UNDERLYING.search(text.upper())
    if match:
        result["underlying"] = f"{match.group('code')}.{match.group('exchange').upper()}"
    comparison_ids = named_comparison_product_ids(text)
    if comparison_ids:
        result["comparison_product_ids"] = list(comparison_ids)
    horizon = _normalize_horizon(text)
    if horizon:
        result["horizon"] = horizon
    valuation_date = _valuation_date_from_text(text)
    if valuation_date is not None:
        result["valuation_date"] = valuation_date
    market_view = _normalize_market_view(text)
    if market_view:
        result["market_view"] = market_view
    loss = _normalize_loss(text)
    if loss:
        result["max_loss"] = loss
    for key, forbidden, permitted in (
        ("allow_margin_call", r"(?:不要|不允许|不接受|不能|无需|不需要|无)(?:任何|额外)?(?:追加保证金|追保)|不(?:再)?追加保证金", r"(?:可以|允许|接受)(?:追加保证金|追保)"),
        ("allow_short_legs", r"(?:不包含|不含|不要|不允许|不接受|禁止)(?:任何)?(?:本金波动(?:、|和|与|及))?(?:收益封顶(?:、|和|与|及))?(?:组合)?卖出腿|只(?:能|接受)?买入(?:保护)?(?:认沽|认购|看跌|看涨|期权)|只买入不卖出", r"(?:可以|允许|接受)(?:本金波动(?:、|和|与|及))?(?:收益封顶(?:、|和|与|及))?(?:包含)?(?:组合)?卖出腿"),
    ):
        choices = [(m.start(), False) for m in re.finditer(forbidden, text) if _is_asserted_choice(text, m)]
        choices += [(m.start(), True) for m in re.finditer(permitted, text) if _is_asserted_choice(text, m) and not text[max(0,m.start()-1):m.start()] == "不"]
        if choices:
            result[key] = max(choices)[1]
    for key, expression in (
        ("allow_capped_return", r"(?:接受|允许)(?:本金波动(?:、|和|与|及))?(?:收益)?封顶"),
        ("use_library_defaults", r"(?:采用|使用|按|用)(?:产品库|产品|登记)?(?:的)?默认条款"),
    ):
        choices = []
        for match in re.finditer(expression, text):
            if not _is_asserted_choice(text, match):
                continue
            prefix = text[max(0, match.start()-4):match.start()]
            choices.append((match.start(), not bool(re.search(r"(?:不要|不用|不能|不|未)\s*$", prefix))))
        if choices:
            result[key] = max(choices)[1]
    budget_label = r"(?:全部)?(?:保护(?:期权)?(?:权利金|成本)|权利金(?:成本|支出)?)"
    budget = re.search(
        rf"{budget_label}\s*(?:上限|预算|最多|不超过|不得超过|至多)?\s*(?:为|是|=|：|:)?\s*(\d+(?:\.\d+)?)\s*(万)?元", text)
    if not budget:
        budget = re.search(
            rf"(\d+(?:\.\d+)?)\s*(万)?元\s*(?:仅|只)?(?:是|为|指)\s*{budget_label}(?:上限|预算)?", text)
    if budget:
        result["premium_budget_amount"] = float(Decimal(budget[1]) * (10000 if budget[2] else 1))
    loss_amount = re.search(
        r"(?:最大(?:可承受|可接受)?(?:合同(?:到期|结算)?|到期)?(?:亏损|损失)|(?:合同(?:到期|结算)?|到期)?(?:亏损|损失)上限)\s*"
        r"(?:不得超过|不超过|不能超过|不高于|至多|最多|为|是|=|：|:)?\s*(\d+(?:\.\d+)?)\s*(万)?元", text)
    if loss_amount:
        result["max_loss_amount"] = float(Decimal(loss_amount[1]) * (10000 if loss_amount[2] else 1))
    base = re.search(r"(?:持有|持仓金额|评估|本金|名义(?:本金|规模)?|资金)\s*(?:为|是|=|的)?\s*(\d+(?:\.\d+)?)(万)?元", text)
    if not base:
        base = re.search(r"(\d+(?:\.\d+)?)(万)?元(?:本金|持仓)", text)
    # A reference amount and an existing holding have different economics.
    # Preserve explicit user amounts so downstream code never mines model prose.
    if base:
        notional = Decimal(base[1]) * (10000 if base[2] else 1)
        if notional > 0:
            result["reference_notional"] = float(notional)
            holding = re.search(r"(?:持有|持仓(?:金额)?)\s*(?:为|是|=|的)?\s*(\d+(?:\.\d+)?)(万)?元|"
                                r"(\d+(?:\.\d+)?)(万)?元持仓", text)
            if holding:
                amount = Decimal(holding[1] or holding[3]) * (10000 if holding[2] or holding[4] else 1)
                if amount > 0:
                    result["holding_notional"] = float(amount)
                    result["reference_notional"] = float(amount)
    if budget and base:
        amount = Decimal(budget[1]) * (10000 if budget[2] else 1)
        notional = Decimal(base[1]) * (10000 if base[2] else 1)
        if 0 < amount <= notional:
            result["premium_budget_ratio"] = float(amount/notional)
    principal = _principal_from_text(text)
    if principal is not None:
        result["principal_fluctuation"] = principal
    affirmed_outputs, negated_outputs = delivery_preferences_from_text(lowered)
    if {"card", "report"}.issubset(affirmed_outputs):
        result["output_type"] = "both"
    elif len(affirmed_outputs) == 1:
        result["output_type"] = next(iter(affirmed_outputs))
    if negated_outputs:
        result["_negated_outputs"] = tuple(sorted(negated_outputs))
    wants_html = any(word in lowered for word in ("html", "网页", "web"))
    wants_pdf = "pdf" in lowered
    replaces_html = bool(re.search(r"(?:不要|不需要).{0,8}html|(?:改为|改成).{0,8}pdf", lowered))
    if wants_pdf and (replaces_html or not wants_html):
        result["format"] = "pdf"
    elif wants_html:
        result["format"] = "html"
    if "docx" in lowered or "word" in lowered:
        result["format"] = "docx"
    window = re.search(
        r"回测[^。；;\n]{0,20}?(\d{4}-\d{2}-\d{2})\s*(?:至|到|~|～|—|–|to)\s*(\d{4}-\d{2}-\d{2})",
        text, re.IGNORECASE,
    )
    if window:
        result["backtest_range"] = {"start_date": window[1], "end_date": window[2]}
    # Entry windows are distinct from the wider historical data coverage.
    entry_window = re.search(
        r"(\d{4}-\d{2}-\d{2})\s*(?:至|到|~|～|—|–|to)\s*(\d{4}-\d{2}-\d{2})[^。；;，,\n]{0,24}入场", text, re.IGNORECASE,
    )
    if entry_window:
        result["backtest_range"] = {"start_date": entry_window[1], "end_date": entry_window[2]}
    backtest_config = {}
    if re.search(r"(?:每月|月度|按月)(?:首个交易日|第一个交易日)?入场", text):
        backtest_config["entry_rule"] = "monthly"
    elif re.search(r"(?:每日|每天|每个交易日)入场", text):
        backtest_config["entry_rule"] = "daily"
    if re.search(r"(?:仅|只)(?:使用|取|保留)?完整(?:期限|[^。；;，,\n]{0,6}合同)", text):
        backtest_config["complete_tenor"] = True
    if backtest_config:
        result["backtest_config"] = backtest_config
    common_text, product_texts = _product_term_sections(text)
    assignments = _explicit_term_assignments(common_text)
    if assignments:
        result["term_overrides"] = assignments
    term_operations = _term_override_operations(common_text)
    if term_operations:
        result["_term_override_operations"] = term_operations
    if product_texts:
        result["_scoped_term_operations"] = {
            product_id: (*_term_override_operations(section, product_id=product_id),
                         *(("set", key, value) for key, value in _explicit_term_assignments(section).items()))
            for product_id, section in product_texts.items()
        }
    path_count = _path_count_from_text(text)
    if path_count is not None:
        result["path_count"] = path_count
    return result


def _normalize_path_count(value: object) -> int | None:
    """Accept only an explicitly supplied positive integer path count."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and re.fullmatch(_PATH_NUMBER, value.strip()):
        token = value.strip().replace(",", "").replace(" ", "")
        multiplier = {"万": 10000, "w": 10000, "千": 1000, "k": 1000}.get(token[-1:].lower(), 1)
        if multiplier != 1:
            token = token[:-1]
        try:
            parsed = Decimal(token) * multiplier
            return int(parsed) if parsed > 0 and parsed == parsed.to_integral_value() else None
        except InvalidOperation:
            return None
    return None


def requested_product_ids(prompt: str) -> tuple[str, ...]:
    """Restrict a research round only for named comparisons or an exclusive product request."""
    for turn in reversed(prompt.split("补充条件：")):
        comparison = named_comparison_product_ids(turn)
        if comparison:
            return comparison
        if re.search(r"也可以|或(?:者)?换|其他(?:产品|品种|结构)也|备选(?:方案|产品|结构)", turn):
            return ()
        requested = set()
        for clause in re.split(r"[，,。；;！？!?\n]", turn):
            exclusive = re.search(r"(?:只|仅|就)(?:想|需|要|需要)?(?:重新)?(?:推荐|保留|研究|核对|做|看|选|要|分析|考虑|定价|计算)", clause)
            if exclusive and not _is_locally_negated(clause, exclusive.start()):
                requested.update(mentioned_product_ids(clause[exclusive.end():]))
        if not requested and re.search(r"不要换(?:品种|产品|结构)|只做这(?:一)?个产品|只要这一款", turn):
            requested.update(mentioned_product_ids(turn))
        if requested:
            return tuple(requested) if len(requested) == 1 else ()
    return ()


def requested_candidate_count_from_text(value: object) -> int | None:
    """Use the last affirmed candidate quantity, excluding periods and leg counts."""

    text = str(value or "")
    if len(requested_product_ids(text)) == 1:
        return 1
    matches = list(_CANDIDATE_COUNT.finditer(text))
    for match in reversed(matches):
        prefix = text[max(0, match.start() - 8):match.start()]
        suffix = text[match.end():match.end() + 8]
        if re.search(r"(?:不要|不用|不需要|不再|不能|不想|不打算|不希望|无需|并非|不是|取消|别|不)\s*(?:再|继续|只)?\s*$", prefix):
            continue
        if re.match(r"\s*(?:不要|不用|不需要|取消)", suffix):
            continue
        token = match.group("number") or match.group("explicit")
        if token.isdigit() and len(token) > 1 and token.startswith("0"):
            continue
        return _number(token)
    return None


def _path_count_from_text(text: str) -> int | None:
    matches = list(_PATH_COUNT.finditer(str(text or "")))
    if not matches:
        return None
    match = matches[-1]
    return _normalize_path_count(match.group("mc") or match.group("plain") or match.group("labelled"))


def _normalize_term_overrides(value: object) -> dict[str, str | float]:
    """Keep only a small, typed vocabulary that the App later intersects with OptionReg.

    Natural-language extraction never assumes that every product owns every
    term.  The App binding layer accepts an item only when that exact key is
    present in the selected product's published term set.
    """

    if not isinstance(value, Mapping):
        return {}
    allowed_numeric = {
        "S0", "K", "K1", "K2", "K3", "K4", "Pi_0", "P_net", "c", "c_max", "alpha",
        "H_KO", "H_KI", "B", "T", "n_C", "n_P",
    }
    allowed_text = {"O_KO", "O_KI", "Oc", "settlement", "exercise_style"}
    result: dict[str, str | float] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key)
        if key in allowed_numeric and isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
            if Decimal(str(raw_value)).is_finite():
                result[key] = float(raw_value)
        elif key in allowed_text and isinstance(raw_value, str) and raw_value.strip():
            result[key] = raw_value.strip()
    return result


def _explicit_term_assignments(text: str) -> dict[str, float]:
    aliases = {"s0": "S0", "k": "K", "k1": "K1", "k2": "K2", "k3": "K3", "k4": "K4",
               "k_l": "K1", "k_h": "K2", "pi_0": "Pi_0", "p_net": "P_net", "t": "T", "n_c": "n_C", "n_p": "n_P"}
    values: dict[str, set[float]] = {}
    pattern = r"(?<![A-Za-z0-9_])(S0|K_L|K_H|K[1-4]?|Pi_0|P_net|n_C|n_P|T)\s*[=＝]\s*(\d+(?:\.\d+)?)(?![\d.])"
    for match in re.finditer(pattern, text, re.IGNORECASE):
        # Negative instructions do not establish a new confirmed value.
        prefix = re.split(r"[，,。；;\n]", text[:match.start()])[-1]
        if re.search(r"不要|不用|不使用|取消|删除", prefix):
            continue
        key = aliases[match[1].lower()]
        values.setdefault(key, set()).add(float(match[2]))
    return {key: next(iter(options)) for key, options in values.items() if len(options) == 1}


def _valuation_date_from_text(text: str) -> str | None:
    selected = None
    for match in _DATE_MENTION.finditer(text):
        before, after = text[max(0, match.start()-45):match.start()], text[match.end():]
        if not (_VALUATION_DATE_BEFORE.search(before) or _VALUATION_DATE_AFTER.match(after)):
            continue
        clause_start = re.split(r"[，,。；;！？!?\n]", before)[-1]
        if re.search(r"(?:不要|不用|不采用|不按|不以|不是|并非)[^，。；;]{0,20}$", clause_start):
            continue
        year = match["year"] or match["ch_year"]
        try:
            selected = date(
                int(year) if year else datetime.now(ZoneInfo("Asia/Shanghai")).year,
                int(match["month"] or match["ch_month"]), int(match["day"] or match["ch_day"]),
            ).isoformat()
        except ValueError:
            continue
    return selected


def _product_term_sections(text: str) -> tuple[str, dict[str, str]]:
    """Bind a labelled clause and its continuations before normalizing terms."""
    products = mentioned_product_ids(text)
    paired_spreads = [product_id for product_id in products if product_id in {"2.1", "2.2", "2.3", "2.4"}]
    clauses = _clauses(text)
    scopes: dict[str | None, list[str]] = {None: []}
    product_id = None
    for clause in clauses:
        labels = mentioned_product_ids(clause)
        if not labels:
            bare_id = re.match(r"\s*(\d{1,2}\.\d{1,2})(?![\d.])(?=\s*[：:、]|\s*(?:用|买|卖|K[ =＝_]))", clause)
            if bare_id and bare_id[1] in product_names():
                labels = (bare_id[1],)
            elif len(paired_spreads) == 1 and re.match(r"\s*(?:价差|这笔价差)\s*(?:是|为|买|卖|K|行权|执行|净)", clause):
                labels = tuple(paired_spreads)
        if len(labels) == 1:
            product_id = labels[0]
        elif labels or re.match(r"\s*(?:两者|两种结构|两种产品|两笔|二者|共同|统一|均|所有候选)", clause):
            product_id = None
        # Shared exercise and settlement conventions follow the contract unless
        # the clause itself belongs to a named structure.
        scopes.setdefault(product_id if labels or not re.search(r"(?:现金结算|欧式行权)", clause) else None, []).append(clause)
    return "，".join(scopes.pop(None)), {key: "，".join(clauses) for key, clauses in scopes.items()}


def _extract_term_overrides_from_clause(text: str, *, product_id: str | None = None) -> dict[str, str | float]:
    compact = re.sub(r"\s+", "", text).lower()
    result: dict[str, str | float] = {}
    changed_number = (
        r"(?:(?:从|由)[0-9]+(?:\.[0-9]+)?[%％]?(?:改为|改成|调整到|调整为|变为)"
        r"|(?:调整|改)?[为是]?)([0-9]+(?:\.[0-9]+)?)"
    )

    numeric_patterns = (
        ("K4", rf"第四执行(?:价|水平){changed_number}"),
        ("K3", rf"第三执行(?:价|水平){changed_number}"),
        ("K2", rf"第二执行(?:价|水平){changed_number}"),
        ("K1", rf"第一执行(?:价|水平){changed_number}"),
        ("K", rf"(?<![一二三四五六七八九十])(?:执行(?:价|水平)|行权价){changed_number}"),
        ("P_net", rf"净(?:权利金|期权费){changed_number}"),
        ("Pi_0", rf"(?<!净)(?:权利金|期权费){changed_number}"),
    )
    for key, pattern in numeric_patterns:
        match = re.search(pattern, compact)
        if match:
            result[key] = float(match.group(1))
    spot = re.search(r"(?:现价(?:基准)?|初始(?:价格|价))(?:(?:统[一合])|(?:归一(?:化)?到?|标准化为)|按|取|设为|为|成|是|=|：)*(\d+(?:\.\d+)?)\s*点?(?![\d.])", compact)
    if spot and not spot[0].endswith("点") and not compact[spot.end():].startswith(("万", "元", "%", "％")):
        result["S0"] = float(spot[1])
    if product_id in {None, "1.1", "1.2"}:
        relative_strike = re.search(
            r"(?:按|取|设为|采用)(?:期初(?:价格|指数|价)?的?)?(\d+(?:\.\d+)?)[%％]的?(?:执行价|行权价)"
            r"|(?:行权价|执行价)(?:设为|为|按|取)期初(?:价格|指数|价)?的?(\d+(?:\.\d+)?)[%％]", compact)
        if relative_strike:
            result["K"] = float(relative_strike[1] or relative_strike[2])
    if product_id in {"1.1", "1.2", "2.1", "2.2", "2.3", "2.4"}:
        number = r"(\d+(?:\.\d+)?)"
        if product_id.startswith("1."):
            # A shared spot and strike denote an at-the-money contract. Quoted
            # index points are not strike levels on the normalized 100 scale.
            if re.search(r"现价(?:和|与|、)(?:行权价|执行价)(?:均|都|同)?(?:按|取|为|设为)(?:\d+(?:\.\d+)?点|(?:最近|最新|当日)?收盘价)", compact):
                result["K"] = 100.0
            strike = re.search(rf"(?:买入?|行权|行权价){number}(?![\d.%％])", compact)
            strike = strike or re.search(rf"(?<![\d.]){number}(?:点)?行权", compact)
            if strike:
                result.setdefault("K", float(strike[1]))
            premium_key = "Pi_0"
        else:
            leg = rf"(?:相当于(?:期初)?标的价格|期初)?{number}(?:[%％](?:的行权价|(?=的?看[涨跌]|[、，,]|$))|(?![\d.%％]))"
            long_leg = re.search(rf"买入?{leg}", compact)
            short_leg = re.search(rf"卖出?{leg}", compact)
            if long_leg and short_leg:
                buy, sell = float(long_leg[1]), float(short_leg[1])
                if (buy < sell) == (product_id in {"2.1", "2.2"}) and buy != sell:
                    result.update(K1=min(buy, sell), K2=max(buy, sell))
            premium_key = "P_net"
        premium = re.search(rf"(?:净|先)?(?:付|交|支付|收取?){number}[%％]", compact)
        if premium:
            result.setdefault(premium_key, float(premium[1]))

    rate_patterns = (
        ("c", rf"(?:票息|票面收益){changed_number}[%％]"),
        ("alpha", rf"参与率{changed_number}[%％]"),
    )
    for key, pattern in rate_patterns:
        match = re.search(pattern, compact)
        if match:
            result[key] = float(match.group(1)) / 100.0

    barrier_patterns = (
        ("H_KO", rf"敲出障碍(?:水平)?{changed_number}"),
        ("H_KI", rf"敲入障碍(?:水平)?{changed_number}"),
        ("B", rf"(?<!敲出)(?<!敲入)(?:气囊)?障碍(?:水平)?{changed_number}"),
    )
    for key, pattern in barrier_patterns:
        match = re.search(pattern, compact)
        if match:
            result[key] = float(match.group(1))

    schedule = (
        "monthly_last" if re.search(r"(?:每月末|月末).{0,4}观察", compact) else
        "daily" if "每日观察" in compact else None
    )
    if schedule:
        if "敲出" in compact:
            result["O_KO"] = schedule
        if "敲入" in compact:
            result["O_KI"] = schedule
        if re.search(r"票息.{0,6}观察|观察.{0,6}票息", compact):
            result["Oc"] = schedule
    if "现金结算" in compact:
        result["settlement"] = "cash"
    if "欧式行权" in compact or "欧式现金结算" in compact:
        result["exercise_style"] = "European"
    return result


def _term_override_operations(text: str, *, product_id: str | None = None) -> tuple[tuple[object, ...], ...]:
    operations: list[tuple[object, ...]] = []
    last_keys: tuple[str, ...] = ()
    for clause in _clauses(text):
        keys = _mentioned_term_keys(clause)
        if not keys and last_keys and _inherits_term_keys(clause):
            keys = last_keys
        # Omitted subjects refer only to an adjacent term edit. A new topic,
        # including a pricing instruction, ends the previous term's scope.
        last_keys = keys
        removals = keys if keys and re.search(r"(?:恢复|改回|还原|使用|用)?默认|取消|删除|移除|清除|不再使用", clause) else ()
        if removals:
            operations.extend(("remove", key) for key in removals)
            continue
        if keys and _rejects_term_change(clause):
            operations = [operation for operation in operations if str(operation[1]) not in keys]
            continue
        updates = _extract_term_overrides_from_clause(clause, product_id=product_id)
        if not updates and keys:
            updates = _implied_term_override(clause, keys)
        operations.extend(("set", key, value) for key, value in updates.items())
    if product_id in {"2.1", "2.2", "2.3", "2.4"}:
        strikes = _extract_term_overrides_from_clause(text, product_id=product_id)
        if {"K1", "K2"}.issubset(strikes) and not any(op[1] in {"K1", "K2"} for op in operations):
            operations.extend(("set", key, strikes[key]) for key in ("K1", "K2"))
    return tuple(operations)


_EDIT_PREFIX = r"(?:(?:后来|然后|现在|最后|最终|还是|重新|请|再|就|先|改口|把它|将其)\s*)*"
_EDIT_VALUE = re.compile(
    _EDIT_PREFIX + r"(?:改为|改成|调整到|调整为|设为|变为)\s*(\d+(?:\.\d+)?)\s*([%％]?)(?:点)?(?:即可|就行|吧|了)?"
)


def _inherits_term_keys(clause: str) -> bool:
    """Only a subject-free correction can carry the previous contract field."""
    return bool(_EDIT_VALUE.fullmatch(clause) or re.fullmatch(
        _EDIT_PREFIX + rf"(?:(?:恢复|改回|还原|使用|用)?默认(?:值)?|取消|删除|移除|清除|"
        rf"{_TERM_REJECTION}(?:再)?{_TERM_ACTION}(?:动|整|变)?)(?:吧|了)?", clause,
    ))


def _implied_term_override(clause: str, keys: Sequence[str]) -> dict[str, str | float]:
    if len(keys) != 1:
        return {}
    field = re.search(_TERM_FIELD, clause)
    match = _EDIT_VALUE.fullmatch(clause[field.end():].strip() if field else clause)
    if match is None:
        return {}
    key = str(keys[0])
    amount = float(match.group(1))
    if key in {"c", "alpha"}:
        return {key: amount / 100.0} if match.group(2) else {}
    if key in {"K", "K1", "K2", "K3", "K4", "Pi_0", "P_net", "H_KO", "H_KI", "B"}:
        return {key: amount}
    return {}


def classify_term_change(value: object) -> str:
    """返回条款修改语义，供Host区分应用、清除、拒绝和未解析修改。"""

    text = str(value or "").strip().lower()
    if not text:
        return "none"
    operations = _term_override_operations(text)
    if operations:
        return "cleared" if operations[-1][0] == "remove" else "applied"
    mentioned = any(_mentioned_term_keys(clause) for clause in _clauses(text))
    if mentioned and any(_rejects_term_change(clause) for clause in _clauses(text)):
        return "rejected"
    if mentioned and re.search(r"(?:改|调|调整|设|设置|变|替换|取消|删除|恢复|默认)", text):
        return "unresolved"
    if re.search(r"(?:恢复|改回|还原).{0,4}默认|(?:取消|删除|移除|清除).{0,4}(?:覆盖|条款|参数)", text):
        return "unresolved"
    if not re.search(r"(?:无需|不用|不要|别).{0,6}(?:调整|修改).{0,6}(?:条款|参数)", text) and re.search(
        r"(?:(?:调整|修改|改动|变更).{0,6}(?:条款|参数)|(?:条款|参数).{0,6}(?:调整|修改|改动|变更))",
        text,
    ):
        return "unresolved"
    return "none"


def _mentioned_term_keys(clause: str) -> tuple[str, ...]:
    lowered = clause.lower()
    keys: list[str] = []
    if re.search(r"(?:执行价|执行水平|行权价|(?<![a-z0-9])k(?=\d|[^a-z0-9]|$))", lowered):
        keys.append("K")
    if re.search(r"(?:票息|票面收益)", lowered):
        keys.append("c")
    if re.search(r"(?:参与率)", lowered):
        keys.append("alpha")
    if re.search(r"(?:净权利金|净期权费)", lowered):
        keys.append("P_net")
    elif re.search(r"(?:权利金|期权费)", lowered):
        keys.append("Pi_0")
    keys.extend(_barrier_feature_keys(lowered, "敲出", "H_KO", "O_KO"))
    keys.extend(_barrier_feature_keys(lowered, "敲入", "H_KI", "O_KI"))
    if "气囊障碍" in lowered:
        keys.append("B")
    if "结算" in lowered:
        keys.append("settlement")
    if "行权方式" in lowered or "行权风格" in lowered:
        keys.append("exercise_style")
    return tuple(dict.fromkeys(keys))


def _barrier_feature_keys(text: str, marker: str, barrier_key: str, observation_key: str) -> tuple[str, ...]:
    keys: list[str] = []
    for match in re.finditer(marker, text):
        following = re.search(r"(?:敲出|敲入)", text[match.end():])
        end = match.end() + following.start() if following else len(text)
        segment = text[match.start():end]
        barrier = bool(re.search(r"障碍|障碍水平", segment))
        observation = bool(re.search(r"观察|频率|日程|方式", segment))
        if not barrier and not observation:
            keys.extend((barrier_key, observation_key))
        else:
            if barrier:
                keys.append(barrier_key)
            if observation:
                keys.append(observation_key)
    return tuple(keys)


def _rejects_term_change(clause: str) -> bool:
    number = r"\d+(?:\.\d+)?[%％]?"
    return bool(
        re.search(rf"{_TERM_REJECTION}.{{0,16}}(?:{_TERM_ACTION}|{_TERM_FIELD})", clause)
        or re.search(rf"{_TERM_ACTION}.{{0,8}}{_TERM_REJECTION}", clause)
        or re.search(rf"{_TERM_FIELD}.{{0,8}}{_TERM_REJECTION}.{{0,8}}{number}", clause)
        or re.search(rf"{_TERM_FIELD}.{{0,6}}{number}.{{0,4}}(?:{_TERM_REJECTION}|取消)", clause)
    )


def _clauses(text: str) -> tuple[str, ...]:
    return tuple(item for item in (part.strip().lower() for part in re.split(r"[，,。；;！？!?]", text)) if item)


def delivery_preferences_from_text(text: str) -> tuple[set[str], set[str]]:
    """返回当前表达中明确要求和明确拒绝的交付类型。"""

    patterns = {
        "card": r"(?:研究简报|简报|卡片|card|简单报告)",
        "quote": r"(?:参考报价|报价表|报价单|quote)",
        "report": r"(?:完整研究报告|详细报告|深度报告|完整报告|report|(?<!简)报告)",
    }
    matches: list[tuple[int, int, str, bool]] = []
    for kind, pattern in patterns.items():
        for match in re.finditer(pattern, text):
            matches.append((match.start(), match.end(), kind, _delivery_is_negated(text, match.start(), match.end())))
    active: set[str] = set()
    negated: set[str] = set()
    previous_end = 0
    for start, end, kind, is_negated in sorted(matches):
        bridge = text[previous_end:start]
        if not is_negated and re.search(r"(?:改为|改成|换成|只要|仅要|只需)", bridge):
            active.clear()
        if is_negated:
            active.discard(kind)
            negated.add(kind)
        else:
            active.add(kind)
            negated.discard(kind)
        previous_end = end
    return active, negated


def _normalize_horizon(value: object) -> str | None:
    text = _expand_natural_horizon(str(value or "").strip())
    text = _DATE_MENTION.sub(lambda match: " " * len(match[0]), text)
    matches = tuple(_HORIZON.finditer(text))
    if not matches:
        return "3个月" if "一季" in text else None
    candidates: list[tuple[int, int, str]] = []
    for match in matches:
        raw_number = match.group("number")
        number = Decimal(raw_number) if re.fullmatch(r"\d+(?:\.\d+)?", raw_number) else _number(raw_number)
        if number is None or not 0 < number <= 120:
            continue
        unit = match.group("unit")
        amount = Decimal(number) * (3 if "季" in unit else 1)
        amount_text = format(amount.normalize(), "f")
        normalized = amount_text + ("年" if "年" in unit else "个月")
        before = text[max(0, match.start() - 10):match.start()]
        after = text[match.end():min(len(text), match.end() + 12)]
        if re.match(r"\s*第?\d+\s*(?:日|号)", after):
            continue
        context = before + match.group(0) + after
        score = 0
        if re.search(r"(?:未来|期限|持有|投资|合同|到期|存续)", context):
            score += 4
        if re.search(r"(?:近|过去|历史|回测|样本|统计)\s*$", before) or re.match(
            r"\s*(?:的)?(?:分位|历史|回测|样本|统计|表现|收益率|波动率)", after,
        ):
            score -= 4
        candidates.append((score, match.start(), normalized))
    eligible = tuple(item for item in candidates if item[0] >= 0)
    if not eligible:
        return None
    return max(eligible, key=lambda item: (item[0], item[1]))[2]


def _expand_natural_horizon(text: str) -> str:
    """把常用自然期限转换为统一月份表达，保留前后语境供窗口判别。"""

    def year_and_half(match: re.Match[str]) -> str:
        number = _number(match.group("number"))
        return f"{number * 12 + 6}个月" if number is not None else match.group(0)

    expanded = _YEAR_AND_HALF.sub(year_and_half, text)
    return expanded.replace("半年", "6个月")


def _market_view_text(value: object) -> str:
    """Product names describe structures, not the user's market outlook."""
    text = str(value or "").strip().lower()
    return re.sub(r"(?:看涨|看跌|震荡)(?=\s*(?:期权|价差|产品|结构|策略|合约))", "  ", text)


def _normalize_market_view(value: object) -> str | None:
    text = _market_view_text(value)
    if not text:
        return None
    direction_choices: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("上涨", ("上涨", "看涨", "上行", "走高")),
        ("看跌", ("下跌", "看跌", "下行", "走低")),
        ("震荡", ("震荡", "横盘")),
    )
    if not re.search(r"(?:隐含波动率|波动率|隐波|iv)", text):
        direction_choices = (
            ("上涨", ("上涨", "看涨", "上行", "走高", "上升")),
            ("看跌", ("下跌", "看跌", "下行", "走低", "下降")),
            direction_choices[2],
        )
    direction = _latest_market_expression(text, direction_choices) or ""
    # A range-bound path and a directional bias can coexist. Keep an explicit
    # conjunction or alternative instead of treating its final word as a revision.
    direction_matches = sorted((match.start(), match.end(), normalized,
                                _market_expression_cancelled(text, match))
                               for normalized, terms in direction_choices
                               for term in terms for match in re.finditer(re.escape(term), text))
    if len(direction_matches) >= 2:
        previous, latest = direction_matches[-2:]
        connector = text[previous[1]:latest[0]]
        if (not previous[3] and not latest[3] and previous[2] != latest[2]
            and "震荡" in {previous[2], latest[2]}
            and re.fullmatch(r"(?:\s|[，,]|\+|并|且|伴随|伴有|同时|或|及|但|但是|中间|中途|期间|可能|会|出现|小幅|温和|缓慢|偏|窄幅|宽幅|的)*", connector)):
            joiner = "或" if "或" in connector else "+"
            direction = previous[2] + joiner + latest[2]
    volatility_expression = _latest_market_expression(text, (
        ("波动率上升", ("波动率上升", "波动率上行", "隐含波动率上升", "隐波上升", "波动加大", "波动增大", "iv上升")),
        ("波动率下降", ("波动率下降", "波动率下行", "隐含波动率下降", "隐波下降", "iv下降")),
    ))
    volatility = volatility_expression or ""
    volatility_markers = tuple(re.finditer(r"(?:隐含波动率|波动率|隐波|iv)", text))
    if volatility_markers:
        tail = text[volatility_markers[-1].start():]
        stop = re.search(r"(?:但是|但|而)(?:价格|标的|指数)", tail)
        if stop:
            tail = tail[:stop.start()]
        inherited = _latest_market_expression(tail, (
            ("波动率上升", ("上升", "上行", "加大", "增大")),
            ("波动率下降", ("下降", "下行", "减小", "降低")),
        ))
        if inherited is not None:
            volatility = inherited
    return "+".join(part for part in (direction, volatility) if part) or None


def _latest_market_expression(text: str, choices: Sequence[tuple[str, Sequence[str]]]) -> str | None:
    """撤回一种观点时，不覆盖同一句中已明确表达的另一种观点。"""

    matches: list[tuple[int, str, bool]] = []
    for normalized, terms in choices:
        for term in terms:
            for match in re.finditer(re.escape(term), text):
                matches.append((match.end(), normalized, _market_expression_cancelled(text, match)))
    if not matches:
        return None
    active: dict[str, int] = {}
    for end, normalized, negated in sorted(matches):
        if negated:
            active.pop(normalized, None)
        else:
            active[normalized] = end
    return max(active, key=active.get) if active else ""


def _market_expression_cancelled(text: str, match: re.Match[str]) -> bool:
    prefix = _local_prefix(text, match.start())
    suffix = text[match.end():]
    return (_is_locally_negated(text, match.start())
            or bool(re.search(r"(?:取消|撤销|撤回|放弃|去掉|作废)(?:了|原来|此前|上[一轮次]+|之前|的|对|前面|先前|\s)*$", prefix))
            or bool(re.match(r"\s*(?:保护|观点|需求|判断|预期|方案|思路|仓位|对冲|方向|的|先|都|就|暂时)*"
                             r"(?:不用了|不要了|不需要了|不再考虑|先放下|放下|取消|作废|撤回)", suffix)))


def _is_locally_negated(text: str, position: int) -> bool:
    local = _local_prefix(text, position)
    return bool(re.search(rf"{_NEGATION}.{{0,8}}$", local))


def _delivery_is_negated(text: str, start: int, end: int) -> bool:
    if _is_locally_negated(text, start) or re.search(r"(?:取消|放弃).{0,6}$", _local_prefix(text, start)):
        return True
    suffix = re.split(r"[，,。；;！？!?]", text[end:], maxsplit=1)[0]
    return bool(re.match(
        r"\s*(?:(?:我|我们|本人)\s*)?(?:不要|不用|无需|不需要|不想要|没(?:有)?必要|取消|放弃|作罢)",
        suffix,
    ))


def _local_prefix(text: str, position: int) -> str:
    prefix = text[:position]
    boundaries = tuple(_SEMANTIC_BOUNDARY.finditer(prefix))
    return prefix[boundaries[-1].end():] if boundaries else prefix


def _normalize_loss(value: object) -> str | None:
    text = str(value or "").strip()
    amounts = re.search(r"(?:最大(?:可承受|可接受)?(?:亏损|损失)|亏损上限)(?:不超过|为|是|=|就是)?\s*(\d+(?:\.\d+)?)\s*(万)?元", text)
    notional = re.search(r"(?:(?:本金|名义(?:规模|本金)?|资金)(?:为|是|=)?\s*(\d+(?:\.\d+)?)\s*(万)?元|(\d+(?:\.\d+)?)\s*(万)?元(?:本金|名义本金|持仓|，最大|,最大))", text)
    if amounts and notional:
        loss_amount = Decimal(amounts[1]) * (10000 if amounts[2] else 1)
        base = Decimal(notional[1] or notional[3]) * (10000 if (notional[2] or notional[4]) else 1)
        if base > 0 and 0 < loss_amount <= base:
            return format((loss_amount/base*100).normalize(), "f") + "%"
    equivalent = re.search(r"最大(?:可承受|可接受)?(?:亏损|损失)[^，,。；;]{0,24}?(?:即|相当于|占(?:本金)?)(\d+(?:\.\d+)?)\s*[%％]", text)
    if equivalent and 0 < Decimal(equivalent[1]) <= 100:
        return format(Decimal(equivalent[1]).normalize(), "f") + "%"
    explicit = re.search(
        r"(?:最大(?:可承受|可接受)?(?:亏损|损失|回撤)|(?:亏损|损失|回撤)上限)\s*"
        r"(?:不得超过|不超过|不能超过|不高于|不大于|至多|为|是|=|：|:)?\s*"
        r"(?:名义本金(?:的)?|本金(?:的)?)?\s*(\d+(?:\.\d+)?)\s*[%％]", text)
    if explicit:
        amount = float(explicit[1])
        return f"{amount:g}%" if 0 < amount <= 100 else None
    direct = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[%％]", text)
    if direct:
        amount = float(direct.group(1))
        return f"{amount:g}%" if 0 < amount <= 100 else None
    match = _LOSS.search(text)
    if match:
        amount = float(match.group("value"))
        if 0 < amount <= 100:
            return f"{amount:g}%"
    revised = re.search(
        r"(?:最大(?:可承受|可接受)?(?:亏损|损失|回撤)?|最大亏损?|亏损|回撤).{0,12}?(?:改为|改成|调整为|设为)\s*(\d+(?:\.\d+)?)\s*[%％]",
        text,
    )
    if revised:
        amount = float(revised.group(1))
        if 0 < amount <= 100:
            return f"{amount:g}%"
    bare = re.search(r"(?:最多|至多|不超过)\s*(\d+(?:\.\d+)?)\s*[%％]", text)
    if bare:
        amount = float(bare.group(1))
        if 0 < amount <= 100:
            return f"{amount:g}%"
    if any(word in text for word in ("亏损", "回撤", "损失")):
        chinese = re.search(r"([一二三四五六七八九十两])成", text)
        if chinese:
            return f"{_CHINESE_NUMBER[chinese.group(1)] * 10}%"
    return None


def _normalize_principal(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    return _principal_from_text(str(value or ""))


def _principal_from_text(text: str) -> bool | None:
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return None
    if re.search(r"(?:不接受|不能接受|不愿接受|拒绝).{0,8}(?:本金|净值).{0,6}(?:波动|亏损|损失)", compact):
        return False
    if re.search(r"(?:接受|可接受|可以接受|能接受|承受)?.{0,4}(?:本金|净值).{0,6}(?:不|无|不能)(?:发生)?(?:波动|亏损|损失)", compact):
        return False
    if re.search(r"(?:接受|可接受|可以接受|能接受|承受).{0,8}(?:本金|净值).{0,6}(?:波动|亏损|损失)", compact):
        return True
    return None


def _normalize_output(value: object) -> str | None:
    text = str(value or "").strip().lower()
    if text in {"card", "研究简报", "简报", "卡片", "简单报告"}:
        return "card"
    if text in {"quote", "参考报价", "报价表", "报价单"}:
        return "quote"
    if text in {"both", "两份", "研究简报和完整研究报告"}:
        return "both"
    if text in {"report", "完整研究报告", "详细报告", "深度报告", "完整报告", "报告"}:
        return "report"
    return None


def _normalize_format(value: object) -> str | None:
    text = str(value or "").strip().lower()
    return text if text in {"html", "pdf", "docx"} else None


def _number(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    if value in _CHINESE_NUMBER:
        return _CHINESE_NUMBER[value]
    if value.startswith("十") and len(value) == 2 and value[1] in _CHINESE_NUMBER:
        return 10 + _CHINESE_NUMBER[value[1]]
    if value.endswith("十") and len(value) == 2 and value[0] in _CHINESE_NUMBER:
        return _CHINESE_NUMBER[value[0]] * 10
    return None


def _pending_field(text: str) -> str | None:
    if "路径数" in text or any(word in text for word in ("路径", "多少条")) and any(term in text.lower() for term in ("mc", "monte carlo", "蒙特卡洛")):
        return "path_count"
    if "本金" in text or "净值" in text:
        return "principal_fluctuation"
    if "最大" in text and any(word in text for word in ("亏损", "回撤", "损失")):
        return "max_loss"
    if "期限" in text:
        return "horizon"
    if "标的" in text:
        return "underlying"
    if "观点" in text:
        return "market_view"
    return None


def _confirmation(text: str) -> bool | None:
    compact = re.sub(r"[\s，。！？、,.!？]", "", text).lower()
    if compact in {"是", "对", "可以", "确认", "接受", "好的", "好"}:
        return True
    if compact in {"否", "不", "不接受", "不可以", "不能"}:
        return False
    return None


__all__ = (
    "classify_term_change", "extract_confirmed_constraints", "merge_confirmed_constraints", "missing_required_constraints",
    "normalize_confirmed_constraints", "question_for_missing_constraint", "question_for_missing_constraints",
    "requested_product_ids",
    "requested_candidate_count_from_text",
)


def requested_comparison_products(prompt, evidence):
    """Resolve user-named comparison subjects from verified catalogue identity."""
    explicit = set(named_comparison_product_ids(prompt))
    if not explicit:
        return {}
    products = {}
    for item in evidence:
        row = item if isinstance(item, Mapping) else item.to_dict(include_excerpt=True)
        identity = row.get('identity') or {}
        product_id = row.get('product_id')
        name = identity.get('name_zh')
        if product_id in explicit and name:
            products[product_id] = name
    return products if len(products)>1 else {}
