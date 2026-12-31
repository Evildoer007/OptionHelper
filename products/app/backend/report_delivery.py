"""Host-owned report delivery: a document, not a model's claim to have made one."""
from __future__ import annotations

from collections import Counter
from datetime import date
import re
from typing import Mapping
from urllib.parse import quote
from uuid import uuid5, NAMESPACE_URL

from modules.designer import render
from modules.designer.models import DesignerInput
from modules.designer.config import DesignerConfig
from modules.designer.template_definition import load_template_definition
from .errors import UserActionError, ValidationError

_TEMPLATE = re.compile(r'(?<![A-Za-z])(multireport|multicard|report|card|quote)(?![A-Za-z])', re.I)

_COMBINE_DOCUMENT = (
    r'(?:放[在进入到]|合在|汇总[到成]|合并[到成]|合成|整合成)'
    r'(?=\s*(?:同一|一|同)份[^，,。；;！？!?\n]{0,32}(?:报告|简报|报价))'
)
_CREATE_DOCUMENT = r'生成|出(?:一份|一版|个|份)?(?=\s*(?:一|完整|详细|研究|对比|专业|HTML|PDF|Word|DOCX|简报|报告|报价))|写(?:一份|个|成|一版)?|撰写|编写|做成|做一(?:份|版)|做个|制作|整理成|交付|' + _COMBINE_DOCUMENT
_DELIVERY_ACTION = _CREATE_DOCUMENT + r'|导出|下载|给我|给一|再给|给(?=\s*(?:完整|详细|研究|对比|专业|HTML|PDF|Word|DOCX|简报|报告|报价))|改成|转成|输出|提供'
_NEGATED_DELIVERY = re.compile(
    r'(?:不需要|不必|不要|不用|无需|暂不|先不|(?<!分)别|不)(?:再|重新)?'
    r'(?:(?:把|将)[^，,。；;！？!?\n]{0,60}?)?'
    r'(?:(?:计算|定价|估值|回测)(?:、|或|和|及|与|以及))*'
    rf'(?:{_DELIVERY_ACTION}|报告|简报|报价表|报价单|html|pdf|word|docx)', re.I)

_ACTION = re.compile(_DELIVERY_ACTION, re.I)
_NEW_DOCUMENT_ACTION = re.compile(rf'(?:{_CREATE_DOCUMENT}).{{0,60}}(?:报告|简报|报价)', re.I)
_FORMAT = re.compile(r'(?<![A-Za-z])(html|pdf|word|docx)(?![A-Za-z])', re.I)
_DOCUMENT_NAME = re.compile(r'报价表|报价单|参考报价|简报|报告')
_PUBLIC_TEMPLATE = {'报告': 'report', '简报': 'card', '报价表': 'quote', '报价单': 'quote', '参考报价': 'quote'}
_FORMAT_JOINER = re.compile(r'^\s*(?:和|与|及|以及|或|、|,|，|/|\+|&)\s*$', re.I)


def _document_mentions(text):
    named = [(match.start(), match.end(), match.group(1).lower()) for match in _TEMPLATE.finditer(text)]
    for match in _DOCUMENT_NAME.finditer(text):
        kind = _PUBLIC_TEMPLATE[match.group()]
        alias = next((index for index, (_start, end, template) in enumerate(named)
                      if end <= match.start() and template.removeprefix('multi') == kind
                      and text[end:match.start()].strip() in {'', '研究'}), None)
        if alias is None:
            named.append((match.start(), match.end(), kind))
        else:
            start, _end, template = named[alias]
            named[alias] = (start, match.end(), template)
    return sorted(named)


def _format_groups(text):
    groups = []
    for match in _FORMAT.finditer(text):
        fmt = 'docx' if match.group(1).lower() == 'word' else match.group(1).lower()
        if groups and _FORMAT_JOINER.fullmatch(text[groups[-1][1]:match.start()]):
            start, _end, formats = groups[-1]
            groups[-1] = (start, match.end(), list(dict.fromkeys([*formats, fmt])))
        else:
            groups.append((match.start(), match.end(), [fmt]))
    return groups


def _affirmative_delivery_text(text):
    """Keep output directives and their format lists, not explanatory clauses.

    A question before an action is different from an action whose report must
    explain a reason. Negation and code-example requests are evaluated per
    clause, so they cannot veto a separate affirmative document instruction.
    """
    base_clauses = re.split(r'[，,。；;！!\n]|但是|但|而是', text)
    clauses = []
    for clause in base_clauses:
        if re.match(r'\s*(?:为什么|为何|怎么|如何)', clause):
            clauses.append(clause)
        else:
            clauses.extend(re.split(rf'(?:并且|并|然后|同时|之后)(?=\s*(?:请|再|帮我)?(?:{_DELIVERY_ACTION}))', clause, flags=re.I))
    retained = []
    directed = False
    for raw in clauses:
        clause = raw.strip()
        if not clause or _NEGATED_DELIVERY.search(clause):
            continue
        if re.search(r'源码|源代码|代码示例', clause):
            continue
        action = _ACTION.search(clause)
        if action:
            prefix = clause[:action.start()]
            if re.search(r'为什么|为何|怎么|如何|区别|解释|说明', prefix):
                continue
            if re.match(_COMBINE_DOCUMENT, clause[action.start():]) and re.search(
                r'是否|(?:已经|之前已|曾经|原来就|上次已)\s*$', prefix):
                continue
            if action.group() in {'给我', '给一', '再给'} and re.match(r'\s*(?:解释|说明|介绍)', clause[action.end():]):
                continue
            if _DOCUMENT_NAME.search(clause) or _TEMPLATE.search(clause) or _FORMAT.search(clause):
                directed = True
                mentions = _document_mentions(clause)
                explanation = re.search(r'(?:并|同时|然后)?(?:解释|说明)', clause)
                if mentions and explanation and explanation.start() >= mentions[0][1]:
                    clause = clause[:explanation.start()]
                retained.append(clause)
                continue
        if clause.lower() in {'card', 'report', 'quote', 'multicard', 'multireport'}:
            directed = True
            retained.append(clause)
            continue
        # Formats and names may be enumerated in a following clause.
        remainder = _FORMAT.sub('', _TEMPLATE.sub('', _DOCUMENT_NAME.sub('', clause)))
        remainder = re.sub(r'研究|专业|格式|版本|分别|统一|全部|所有|每份|各份|均|都|用|为|和|与|以及|及|或|的|[\s、/+:：?？-]', '', remainder)
        if not remainder and (_FORMAT.search(clause) or _document_mentions(clause)):
            retained.append(clause)
    return '，'.join(retained) if directed else None


def _requested_document_targets(text, mentions):
    """Bind each format group to its document, or to an explicit shared list."""
    if not mentions:
        mentions = [(len(text), len(text), 'report')]
    groups = _format_groups(text)
    assigned = [[] for _ in mentions]
    if len(groups) == 1 and re.search(r'分别', text) and len(groups[0][2]) == len(mentions):
        for index, fmt in enumerate(groups[0][2]):
            assigned[index] = [fmt]
    elif len(groups) == 1 and (groups[0][1] <= mentions[0][0] or groups[0][0] >= mentions[-1][1]):
        assigned = [list(groups[0][2]) for _ in mentions]
    else:
        for start, end, formats in groups:
            previous = next((index for index in range(len(mentions)-1, -1, -1) if mentions[index][1] <= start), None)
            following = next((index for index, mention in enumerate(mentions) if mention[0] >= end), None)
            if previous is None:
                index = following
            elif following is None:
                index = previous
            else:
                # Prefix modifiers belong to the next document: Word研究报告.
                # A conjunction after the format indicates postfix: 简报PDF和报告.
                suffix = text[end:mentions[following][0]]
                direct_prefix = re.fullmatch(r'\s*(?:(?:格式|版本|的|研究|专业)\s*)*', suffix)
                index = following if direct_prefix else previous
            if index is not None:
                assigned[index].extend(formats)
        shared = groups[0][2] if groups and groups[0][1] <= mentions[0][0] else ['html']
        assigned = [formats or list(shared) for formats in assigned]
    targets = []
    for (_start, _end, template), formats in zip(mentions, assigned):
        for fmt in dict.fromkeys(formats or ['html']):
            target = {'template': template, 'format': fmt}
            if target not in targets:
                targets.append(target)
    return targets


def delivery_targets(request):
    """One ordered target model used by Host routing, conversion and receipts."""
    explicit = request.get('deliveries')
    if isinstance(explicit, list):
        return [dict(target) for target in explicit]
    # Old in-memory fixtures and recovery records predate the explicit model.
    return [{'template': template, 'format': fmt}
            for template in request.get('templates', [request['template']])
            for fmt in request.get('formats', [request['format']])]


def delivery_request(text):
    from modules.recommender.interaction import named_comparison_product_ids

    original = str(text or '').strip()
    text = _affirmative_delivery_text(original)
    if text is None:
        return None
    mentions = _document_mentions(text)
    templates = list(dict.fromkeys(template for _start, _end, template in mentions))
    comparison_document = re.search(r'(?:对比|比较|横向).{0,6}(?:报告|简报)', text)
    single_document = re.search(
        r'(?:(?:只|仅)(?:为|给|把|对)?[^，。；]{0,10}|(?:为|给|把))'
        r'(?:首选|第一名|推荐项|优胜|入选|排名第一)(?:的)?[^，。；]{0,16}(?:报告|简报)', original)
    comparison_requested = comparison_document or (not single_document and (
        named_comparison_product_ids(original)
        or re.search(r'(?:多|两|双|[2-9])(?:个|款|种|套|笔)?(?:产品|结构|合同|方案)|'
                     r'(?:产品|结构)(?:横向)?对比|(?:刚才|前面|之前)(?:那|的)?两(?:套|笔|种|个)', original)
    ))
    if comparison_requested:
        mentions = [(start, end, 'multi'+kind if kind in {'card', 'report'} and
                     (len(templates) <= 1 or not _TEMPLATE.fullmatch(text[start:end])) else kind)
                    for start, end, kind in mentions]
        if not mentions:
            mentions = [(len(text), len(text), 'multireport')]
    targets = _requested_document_targets(text, mentions)
    templates = list(dict.fromkeys(target['template'] for target in targets))
    formats = list(dict.fromkeys(target['format'] for target in targets))
    # “刚才生成的” describes a saved document. Keep imperative generation
    # verbs outside that modifier, including requests for a new analysis.
    action_text = re.sub(r'(?:刚才|刚刚|刚|上次|之前|已经|已)生成(?:好|过)?的', '', text)
    export_only = bool(re.search(r'再给|改成|转成|导出|下载', text)
                       and not _NEW_DOCUMENT_ACTION.search(action_text)
                       and not re.search(r'推荐|多智能体|(?:继续|完成|重新).{0,20}(?:研究|分析)', text))
    # A reference to an entire delivery batch can span a brief and a report.
    # Explicit template names still constrain the selected documents.
    batch = (export_only and templates == ['report'] and not _TEMPLATE.search(text)
             and re.search(r'(?:这些|那些|(?:两|[二三四五六七八九十]|[2-9]\d*|1\d+)份)报告', action_text))
    return {'template': templates[-1], 'templates': templates, 'multiple': len(templates) > 1,
            'explicit_templates': templates if mentions and not batch else [],
            'format': targets[-1]['format'], 'formats': formats, 'deliveries': targets,
            'export_only': export_only}


def delivery_discussion_only(text):
    """Reject explicit non-delivery turns without revoking prior continuations."""
    value = str(text or '')
    return delivery_request(value) is None and bool(_NEGATED_DELIVERY.search(value) or re.search(
        r'为什么|为何|怎么|如何|区别|源码|源代码|代码示例', value))


def _explicit_draft_request(text):
    return any('草稿' in clause and not re.search(
        r'(?:不要|不用|无需|无须|不必|不是|不需要|禁止|不)(?:再)?\s*(?:提供|生成|制作|写|交付)?\s*(?:研究|报告)?草稿', clause)
               for clause in re.split(r'[，,。；;\n]', str(text or '')))


_TEMPLATE_LABELS = {'card': '研究简报', 'report': '研究报告', 'quote': '报价表',
                    'multicard': '多结构简报', 'multireport': '多结构报告'}


def _report_template(report):
    return ('multi' if report.get('comparison') else '') + str(report.get('output_type') or 'report')


def _formal_report_response(result, model_response):
    """The formal receipt owns completion and coverage, including real files."""
    status = str(result.get('status') or 'needs_input')
    if status == 'succeeded':
        status = 'completed'
    coverage = result.get('delivery') or {}
    missing = [label for module, label in (('payoff', '收益结构'), ('pricing', '定价'), ('backtest', '回测'))
               if module in coverage.get('missing_modules', [])]
    if status == 'completed' and (missing or coverage.get('coverage_status') == 'partial'):
        status = 'partial'
    text = str(result.get('text') or result.get('message') or result.get('next_step') or '').strip()
    if missing:
        text = '\n\n'.join(value for value in (text, '报告尚未包含' + '、'.join(missing) + '的正式结果，已保留已完成内容。') if value)
    if not text:
        text = (str(model_response.get('text') or '').strip() if status == 'completed' else '')
    if not text:
        text = '正式报告尚未完整交付，请根据已确认的分析结果继续；已有文件保留。'
    return {**result, 'status': status, 'text': text,
            'state': {**(result.get('state') or {}), 'code': status, 'terminal': True,
                      'retryable': status not in {'completed', 'cancelled'}}}


def _continues_delivery(text, messages):
    """A continuation resumes an existing contract; an explanation grants none."""
    from runtime.workflow_policy import decide_workflow, is_consultation_request
    value = str(text or '').strip()
    if delivery_discussion_only(value) or is_consultation_request(value.casefold()):
        return False
    if re.search(r'(?:不要|不用|无需|别|不)\s*(?:再)?(?:继续|接着|重试|恢复)', value):
        return False
    decision = decide_workflow(value, messages=messages)
    if decision.reason_code in {'recommendation_question_continuation', 'recommendation_continuation'}:
        return True
    if decision.analysis_path != 'consultation':
        return False
    return bool(re.search(r'继续|接着|接续|重试|恢复|补齐|补完|完成剩余', value))


def requested_analysis_modules(text):
    """Recognize calculations after removing explicitly negated business items.

    A negation applies to its named item/list, not the whole sentence: removing
    “无需回测” must leave “但需要定价” available for the positive check.
    """
    patterns = {'payoffer': r'payoffer|收益分析|收益图|收益结构|收益区间|损益结构|盈亏平衡|最大亏损|最大损失',
                'pricer': r'pricer|定价|估值', 'backtester': r'backtest(?:er)?|回测'}
    topic = (r'(?:backtester|backtest|payoffer|pricer|收益分析|收益图|'
             r'推荐|定价|估值|回测|行情|计算|金融判断)'
             r'(?:相关)?(?:结果|报告|模块|计算)?')
    modifier = r'(?:任何|一切|新的|实际|额外|相关|全部|各类|再|先|进行|执行|运行|调用|做|获取|取)*'
    negation = r'(?<!不是)(?<!不能)(?:不(?:涉及|包含|需要|要求|执行|进行|调用|做|用|要)?|无需|无须|不用|暂不)'
    # A comma can continue an enumeration, but a new request such as “需要定价”
    # starts a different item. Explicit postposed actions also end the list.
    item = modifier + topic + r'(?!继续|照常|需要|执行|进行|调用)'
    separator = r'\s*(?:、|，|,|以及|和|与|及|或)?\s*'
    negative_list = negation + r'\s*' + item + r'(?:' + separator + item + r')*'
    affirmative = re.sub(negative_list, '', str(text or '').lower())
    requested = set()
    for clause in re.split(r'[，,。；;\n]', affirmative):
        if re.search(r'(?:各|所有|全部|三[个类])模块.{0,8}结果|完整量化报告|不要草稿', clause):
            requested.update(patterns)
        for module, pattern in patterns.items():
            if re.search(pattern, clause):
                requested.add(module)
    return tuple(module for module in patterns if module in requested)



def existing_results_only(text, *, prior=None):
    """Follow the latest explicit reuse or calculation instruction."""
    text = str(text or '')
    if prior and prior != text:
        text = f'{prior}\n{text}'
    reuse = re.compile(
        r'(?:仅|只|直接|就)?(?:需|要)?(?:使用|复用|采用|整理|沿用|用)'
        r'(?:本(?:任务|轮)(?:的)?)?(?:已有|现有|已完成|已计算|刚算过|刚算好|刚才(?:算过|算的)|前面(?:算过|算的))'
        r'(?:的)?(?:(?:计算|研究|分析)?(?:结果|数据)|(?:定价|估值|回测|收益分析|Pricer|Payoffer|Backtester)(?:结果)?)', re.I)
    calculation = re.compile(
        r'(?:需要|要|请|重新|继续|补做|补充|再|执行|进行|运行|重跑)'
        r'\s*(?:再|重新|继续)?(?:做|进行|执行|运行)?(?:重算|计算|定价|估值|回测|收益分析)')
    actions = []
    for pattern, kind in ((reuse, 'reuse'), (calculation, 'calculation')):
        for match in pattern.finditer(text):
            prefix = re.split(r'[，,。；;！？!?\n]|但是|但|而是|改为', text[:match.start()])[-1]
            negated = bool(re.search(
                r'(?:不要|不用|无需|无须|不必|不需要|不想|不能|别|不)\s*(?:再|直接|仅|只)?\s*$', prefix))
            if negated and kind == 'calculation' and not re.search(r'重算|计算|(?:再|重新)(?:估值|定价)', match[0]):
                continue
            actions.append((match.end(), kind == 'reuse' and not negated
                            or kind == 'calculation' and negated))
    actions.extend((match.end(), True) for match in re.finditer(
        r'(?:不要|不用|无需|无须|不必|别|不)\s*(?:再|重新)?(?:重算|再算一遍)', text))
    return max(actions, default=(0, False), key=lambda row: row[0])[1]


def excluded_report_modules(text):
    """An instruction not to recalculate does not hide the requested stored evidence."""
    from runtime.research_policy import blocked_research_modules
    text = str(text or '')
    if existing_results_only(text) and re.search(r'已有|现有|已完成|已计算|复用|沿用', text):
        text = re.sub(r'(?:不需要|不要|不用|无需|不必|别|不)\s*(?:再|重新)?计算(?!胜率|历史|波动率|收益率)', '', text)
    return blocked_research_modules(text)


def required_delivery_modules(text, template, *, has_recommendation=False):
    """Use one coverage policy; explicit prohibitions survive report defaults."""
    explicit = set(requested_analysis_modules(text))
    if template == 'quote':
        explicit.add('pricer')
    draft = _explicit_draft_request(text) or bool(re.search(r'只(?:需|要).{0,8}(?:整理|文字)', str(text)))
    if has_recommendation and template in {'card', 'report', 'multicard', 'multireport'} and not draft:
        explicit.update(('payoffer', 'pricer', 'backtester'))
    prohibited = excluded_report_modules(text)
    return tuple(module for module in ('payoffer', 'pricer', 'backtester')
                 if module in explicit and module not in prohibited)


def _document_markdown(content):
    """Keep headings and tables from an HTML draft; never execute its markup."""
    if not re.search(r'<(?:html|body|section|h[1-6]|p|table)\b', content, re.I):
        return content
    from bs4 import BeautifulSoup, NavigableString
    soup = BeautifulSoup(content, 'html.parser')
    for node in soup(['script', 'style', 'iframe', 'object', 'embed']):
        node.decompose()
    lines = []
    def visit(node):
        if isinstance(node, NavigableString):
            if str(node).strip(): lines.append(str(node).strip())
            return
        name = node.name or ''
        if name == 'table':
            rows = [[cell.get_text(' ', strip=True) for cell in row.find_all(['th', 'td'], recursive=False)]
                    for row in node.find_all('tr')]
            rows = [row for row in rows if row]
            if rows:
                lines.append('| ' + ' | '.join(rows[0]) + ' |')
                lines.append('| ' + ' | '.join('---' for _ in rows[0]) + ' |')
                lines.extend('| ' + ' | '.join(row) + ' |' for row in rows[1:])
                lines.append('')
        elif re.fullmatch(r'h[1-6]', name):
            lines.extend(['#' * int(name[1]) + ' ' + node.get_text(' ', strip=True), ''])
        elif name in {'p', 'li', 'blockquote'}:
            lines.extend([('- ' if name == 'li' else '') + node.get_text(' ', strip=True), ''])
        else:
            for child in node.children: visit(child)
    visit(soup.body or soup)
    return '\n'.join(lines)


def draft_sections(content, title):
    """Project document blocks into Designer nodes without flattening Markdown.

    Titles, paragraphs and pipe tables remain separate. Raw markup is never
    rendered; Designer owns escaping, table layout and mathematical notation.
    """
    def plain(value):
        value = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), value)
        value = re.sub(r"`([^`]+)`", r"\1", value)
        return value.strip()

    sections = []
    current = {"title": "研究摘要", "content": []}
    paragraph = []

    def flush():
        if paragraph:
            current["content"].append({"type": "paragraph", "text": plain(" ".join(paragraph))})
            paragraph.clear()

    def finish():
        flush()
        if current["content"]:
            sections.append({"id": f"research-{len(sections)+1}", **current})

    lines = content.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            level = len(heading.group(1))
            heading_text = plain(heading.group(2))
            if level >= 3:
                flush()
                current["content"].append({"type": "heading", "level": level, "text": heading_text})
            else:
                finish()
                # The document shell owns h1; h2 opens a section and keeps all
                # subordinate headings with their body in that same section.
                current = {"title": "研究摘要" if level == 1 or heading_text == title else heading_text, "content": []}
        elif index+1 < len(lines) and "|" in line and re.fullmatch(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*", lines[index+1]):
            flush()
            cells = lambda row: [plain(cell) for cell in row.strip().strip("|").split("|")]
            headers = cells(line)
            columns = [{"key": f"column-{n}", "label": label} for n, label in enumerate(headers)]
            rows = []
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                values = cells(lines[index])
                rows.append({column["key"]: values[n] if n < len(values) else "" for n, column in enumerate(columns)})
                index += 1
            current["content"].append({"type": "table", "columns": columns, "rows": rows})
            continue
        elif not line or re.fullmatch(r"[-*_]{3,}", line):
            flush()
        elif re.match(r"^(?:[-*+] |\d+[.)] )", line):
            flush()
            current["content"].append({"type": "paragraph", "text": plain(re.sub(r"^[-*+]\s+", "• ", line))})
        else:
            paragraph.append(re.sub(r"^>\s?", "", line))
        index += 1
    finish()
    return sections


class ReportDelivery:
    def __init__(self, editor, results, tasks, tools=None):
        self.editor, self.results, self.tasks, self.tools = editor, results, tasks, tools

    def current_document(self, identity, task_id):
        task = self.tasks.get(identity, task_id)
        for message in reversed(task.get('messages', [])):
            for block in reversed(message.get('content_blocks', [])):
                if block.get('type') == 'document':
                    return str(block['report_run_id'])
        return None

    def request_context(self, identity, task_id, message):
        """Resolve targets and their committed files from durable conversation history.

        Explicit requests start a new contract. A short continuation retains the
        latest contract and only its subsequent document receipts, so restarting
        the App cannot turn an unfinished batch into an unverified text success.
        """
        request = delivery_request(message)
        if request is not None:
            return {'request': request, 'source_message': str(message), 'report_ids': [], 'continued': False}
        messages = self.tasks.get(identity, task_id).get('messages', [])
        history = messages[:-1] if messages and messages[-1].get('role') == 'user' and messages[-1].get('content') == message else messages
        if not _continues_delivery(message, history):
            return None
        from runtime.workflow_policy import decide_workflow
        for index in range(len(history) - 1, -1, -1):
            row = history[index]
            if row.get('role') != 'user':
                continue
            content = str(row.get('content') or '')
            prior = delivery_request(content)
            if prior is not None:
                report_ids = list(dict.fromkeys(
                    str(block['report_run_id']) for reply in history[index + 1:]
                    if reply.get('role') == 'assistant'
                    for block in reply.get('content_blocks', [])
                    if block.get('type') == 'document' and block.get('report_run_id')))
                return {'request': prior, 'source_message': content,
                        'report_ids': report_ids, 'continued': True}
            # A later independent research action supersedes the old contract.
            if not delivery_discussion_only(content) and decide_workflow(content).analysis_path != 'consultation':
                break
        return None

    def _distinguish_downloads(self, identity, task_id, documents, reports=None):
        """Only disambiguate suggested filenames. Preserve stored titles and artifact URLs."""
        files = {(doc['report_run_id'], doc['format']): doc for doc in documents
                 if doc.get('report_run_id') and doc.get('title') and doc.get('format') and doc.get('download_url')}
        if len(files) < 2:
            return

        def filename_key(stem, fmt):
            # Native Save As normalizes path separators and appends the extension.
            return re.sub(r'[/\\:]', '-', stem.strip()).casefold(), fmt

        names = {key: filename_key(doc['title'], key[1]) for key, doc in files.items()}
        counts = Counter(names.values())
        if len(counts) == len(files):
            return
        if not reports:
            reports = {row['report_run_id']: row for row in self.results.list_report_runs(identity, task_id)}
        used = set(counts)
        for (report_id, fmt), doc in files.items():
            if counts[names[report_id, fmt]] == 1:
                continue
            label = _TEMPLATE_LABELS.get(_report_template(reports.get(report_id, {})), '报告')
            stem = doc['title'].strip()
            base = stem if stem.endswith(label) else f'{stem}-{label}'
            name = f'{base}-1' if base == stem else base
            index = 1
            while filename_key(name, fmt) in used:
                index += 1
                name = f'{base}-{index}'
            used.add(filename_key(name, fmt))
            url = doc['download_url'].partition('#')[0]
            doc['download_url'] = url + '#display_name=' + quote(f'{name}.{fmt}', safe='')

    def deliver_existing_results(self, identity, task_id, request):
        """Use the stored calculations directly for an explicit reuse request."""
        documents = []
        response = {}
        for target in delivery_targets(request):
            if self.tasks.is_cancelled(identity, task_id):
                response = {'status': 'cancelled', 'text': '交付已取消，已完成文件保留。'}
                break
            response = self.tools.call(identity, task_id, 'recommendation_delivery.run',
                                       {'kind': target['template'], 'format': target['format']})
            if response.get('document'):
                documents.append(dict(response['document']))
            if response.get('status') not in {'completed', 'succeeded'} or not response.get('document'):
                break
        text = response.get('text') or response.get('message') or '本任务尚无符合要求的已验证计算结果。'
        output = {**response, 'text': text}
        if documents:
            self._distinguish_downloads(identity, task_id, documents)
            if response.get('document'):
                output['document'] = documents[-1]
            output['documents'] = documents
            output['_assistant_blocks'] = [{'type': 'text', 'text': text}, *documents]
        return output

    def export_selection(self, identity, task_id, message):
        """Resolve existing files from this task without asking the model.

        A report belongs to its first delivery batch. Later format conversions
        repeat its identity and therefore cannot replace that original batch.
        ``None`` means this request still needs the normal research workflow.
        """
        request = delivery_request(message)
        if not request or not request['export_only'] or requested_analysis_modules(message):
            return None
        text = str(message or '')
        existing_reference = bool(re.search(r'刚才|之前|已有|原有|刚生成|刚.*报告|这[份些两三]|那[份些两三]|上[一次轮份]|保留.*(?:正文|标题|模板)', text))
        if re.search(r'(?:重新|新建|另行)生成|生成.{0,24}(?:并|再|然后|同时)导出', text) and not existing_reference:
            return None
        documents = {}
        batches = []
        last_ids = []
        for row in self.tasks.get(identity, task_id).get('messages', []):
            if row.get('role') not in {None, 'assistant'}:
                continue
            blocks = [block for block in row.get('content_blocks', [])
                      if block.get('type') == 'document' and block.get('report_run_id')]
            ids = list(dict.fromkeys(str(block['report_run_id']) for block in blocks))
            new_ids = [report_id for report_id in ids if report_id not in documents]
            if new_ids:
                batches.append(new_ids)
            for block in blocks:
                documents[str(block['report_run_id'])] = dict(block)
            if ids:
                last_ids = ids
        # Desk deliveries belong to this task even if no Chat card was posted.
        # Keep conversation batches intact; the library supplies named choices.
        title_index = {}
        for report_id, block in documents.items():
            title = str(block.get('title') or '').strip()
            if title:
                title_index.setdefault(title, set()).add(report_id)
        reports = {row['report_run_id']: row for row in self.results.list_report_runs(identity, task_id)}
        for report in reports.values():
            report_id = str(report.get('report_run_id') or '').strip()
            title = str(report.get('title') or '').strip()
            if not report_id or not title:
                continue
            documents.setdefault(report_id, dict(report))
            title_index.setdefault(title, set()).add(report_id)
        if not documents:
            if existing_reference:
                raise ValidationError('当前任务没有可转换的已交付报告，请先选择或生成报告。')
            return None

        known_titles = set(title_index)
        # Book-title brackets explicitly name a report. Other quote marks are
        # also used for formats such as “PDF”, so accept only known titles.
        explicit_titles = [title.strip() for title in re.findall(r'《([^》]+)》', text)]
        quoted_titles = [title.strip() for match in re.findall(r'“([^”]+)”|"([^\"]+)"', text)
                         for title in match if title.strip() in known_titles]
        mentioned_titles = sorted((title for title in known_titles if len(title) >= 4 and title in text),
                                  key=text.find)
        named_titles = explicit_titles or quoted_titles or mentioned_titles
        requested_templates = set(request.get('explicit_templates', []))
        if named_titles and not (explicit_titles or quoted_titles) and requested_templates:
            named_templates = {_report_template(reports[identifier])
                               for title in named_titles for identifier in title_index.get(title, ())
                               if identifier in reports}
            if not requested_templates.issubset(named_templates):
                # A generic family name can equal one saved title. It must not
                # consume another explicitly requested family from the batch.
                named_titles = []
        if named_titles:
            selected = []
            for title in dict.fromkeys(named_titles):
                matches = sorted(title_index.get(title, set()))
                if not matches:
                    raise ValidationError(f'当前任务未找到标题为“{title}”的报告，请使用报告卡片上的完整标题。')
                if len(matches) > 1:
                    raise ValidationError(f'当前任务有多份同名报告“{title}”，请从对应报告卡片打开编辑页导出。')
                selected.extend(matches)
        else:
            count_match = re.search(r'([一二两三四五六七八九十]|[1-9][0-9]*)份', text)
            counts = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}
            expected_count = (counts.get(count_match.group(1)) or int(count_match.group(1))) if count_match else None
            plural = expected_count not in {None, 1} or bool(re.search(r'两[个种]|全部|所有|各份|这些|都导出|均导出', text)) or request['multiple']
            if not batches:
                if len(documents) != 1 or plural:
                    raise ValidationError('当前任务报告库中有已保存报告，请说明要导出的完整标题；未将独立报告合并为同一批交付。')
                selected = list(documents)
            else:
                if requested_templates:
                    eligible_batches = [[identifier for identifier in batch
                        if identifier in reports and _report_template(reports[identifier]) in requested_templates]
                        for batch in batches]
                    eligible_batches = [batch for batch in eligible_batches if batch]
                    if not eligible_batches:
                        raise ValidationError('当前任务没有所要求类型的已交付文档，请说明完整标题或先生成该文档。')
                    selected = list(eligible_batches[-1]) if plural else [eligible_batches[-1][-1]]
                else:
                    selected = list(batches[-1]) if plural else [last_ids[-1]]
            if expected_count is not None and expected_count != len(selected):
                raise ValidationError(f'当前选择有{len(selected)}份报告，与要求的{expected_count}份不一致，请说明完整标题。')
        selected = list(dict.fromkeys(selected))
        if requested_templates:
            actual_templates = {_report_template(reports[identifier]) for identifier in selected if identifier in reports}
            if not requested_templates.issubset(actual_templates) or actual_templates - requested_templates:
                raise ValidationError('所选文档与要求的简报或报告类型不一致，请说明完整标题。')
        # Validate the entire selection before writing even the first export.
        for report_id in selected:
            if self.editor.editor_payload(identity, report_id)['task_id'] != task_id:
                raise ValidationError('报告不属于当前对话')
        return selected

    def export_documents(self, identity, task_id, report_ids, fmt, *, cancelled=None, reuse_completed=False, request=None):
        """Convert each selected document to each explicitly requested format.

        Existing documents share their immutable identity across formats. A
        failed format cannot erase successful files or mark the batch complete;
        cancellation stops before the next conversion and retains committed ones.
        """
        formats = [fmt] if isinstance(fmt, str) else list(dict.fromkeys(fmt))
        if not formats or any(value not in {'html', 'pdf', 'docx'} for value in formats):
            raise ValidationError('报告格式应为HTML、PDF或Word')
        blocks, documents, notices = [], [], []
        incomplete = stopped = False
        reports = ({row['report_run_id']: row for row in self.results.list_report_runs(identity, task_id)}
                   if request and request.get('explicit_templates') else {})
        for report_id in dict.fromkeys(report_ids):
            selected_formats = formats
            if reports:
                template = _report_template(reports.get(report_id, {}))
                selected_formats = [target['format'] for target in delivery_targets(request) if target['template'] == template]
                if not selected_formats:
                    raise ValidationError('所选文档类型不在本次交付目标中')
            for output_format in selected_formats:
                if cancelled and cancelled():
                    stopped = True
                    break
                title = self.editor.editor_payload(identity, report_id)['title']
                label = 'Word' if output_format == 'docx' else output_format.upper()
                try:
                    exported = self.export(identity, task_id, report_id, output_format,
                                           reuse_completed=reuse_completed)
                except ValidationError as error:
                    incomplete = True
                    detail = error.message if isinstance(error, UserActionError) else '导出未完成，请在报告编辑页重试。'
                    notices.append(f'{title}：{label}未导出。{detail}')
                    continue
                incomplete = incomplete or exported.get('status') != 'completed'
                blocks.extend(block for block in exported.get('_assistant_blocks', []) if block.get('type') == 'document')
                if exported.get('document'):
                    documents.append(exported['document'])
                notices.append(f'{title}：{label}已导出。' if exported.get('status') == 'completed'
                               else f'{title}：{exported.get("text") or label + "暂未导出。"}')
            if stopped:
                break
        if stopped:
            notices.append('已停止转换；已完成的文件仍可下载，其余格式未转换。')
        status = 'cancelled' if stopped else 'partial' if incomplete and documents else 'needs_input' if incomplete else 'completed'
        text = '\n'.join(notices)
        self._distinguish_downloads(identity, task_id, documents, reports)
        response = {'status': status, 'text': text, '_assistant_blocks': [{'type': 'text', 'text': text}, *blocks],
                    'documents': documents}
        if documents:
            response['document'] = documents[-1]
        return response

    def _with_requested_exports(self, identity, task_id, report_id, request, response, *, reuse_completed=False):
        exported = self.export_documents(identity, task_id, [report_id], request['formats'],
            cancelled=lambda: self.tasks.is_cancelled(identity, task_id), reuse_completed=reuse_completed)
        original_text = str(response.get('text') or '').strip()
        notice = str(exported.get('text') or '').strip()
        text = '\n\n'.join(dict.fromkeys(value for value in (original_text, notice) if value))
        blocks = [block for block in response.get('_assistant_blocks', [])
                  if block.get('type') != 'text' and not (block.get('type') == 'document'
                    and block.get('report_run_id') == report_id and block.get('format') in request['formats'])]
        blocks.extend(block for block in exported.get('_assistant_blocks', []) if block.get('type') == 'document')
        documents = []
        for document in [*(response.get('documents') or []), response.get('document') or {}, *(exported.get('documents') or [])]:
            if document.get('report_run_id') and document not in documents:
                documents.append(document)
        status = response.get('status') or 'completed'
        if status == 'completed' or exported['status'] == 'cancelled':
            status = exported['status']
        return {**response, **{key: value for key, value in exported.items() if key not in {'text', 'status', '_assistant_blocks'}},
                'status': status, 'text': text, 'documents': documents,
                **({'document': documents[-1]} if documents else {}),
                '_assistant_blocks': [{'type': 'text', 'text': text}, *blocks]}

    def export(self, identity, task_id, report_id, fmt, *, reuse_completed=False):
        document = self.editor.editor_payload(identity, report_id)
        if document['task_id'] != task_id:
            raise ValidationError('报告不属于当前对话')
        request = {'title': document['title'], 'html': document['html'],
                   'chart_specs': document['chart_specs'], 'format': fmt}
        failed_format = None
        saved = None
        if reuse_completed:
            # Only a report created in this conversation turn may use this path.
            # Store writes invalidate prior exports whenever editable content changes.
            current = self.results.get_report_document(identity, report_id)
            if current and all(current.get(key) == document.get(key) for key in ('title', 'html', 'chart_specs')):
                artifact = next((item for item in current.get('artifacts', [])
                                 if item.get('name') == f'report.{fmt}' and item.get('content')), None)
                if artifact:
                    saved = {'download_url': f'/api/reports/{report_id}/document-artifacts/report.{fmt}?download=1#display_name='
                             + quote(f'{document["title"]}.{fmt}', safe='')}
        try:
            if saved is None:
                saved = self.editor.save_edit(identity, report_id, request)
        except ValidationError:
            if fmt == 'html':
                raise
            failed_format = fmt
            fmt = 'html'
            saved = self.editor.save_edit(identity, report_id, {**request, 'format':'html'})
        ref = {'type':'document', 'report_run_id':report_id, 'title':document['title'],
               'format':fmt, 'preview_url':f'/api/reports/{report_id}/document-artifacts/report.html',
               'download_url':saved['download_url']}
        if failed_format:
            label = 'Word' if failed_format == 'docx' else 'PDF'
            notice = f'HTML报告已保存，{label}暂时无法导出。可在编辑页重试，或回复“再给{label}”。'
            return {'status':'partial','text':notice,'_assistant_blocks':[{'type':'text','text':notice},ref],'document':ref}
        return {'status':'completed','text':f'{document["title"]}已生成，可预览、编辑或下载。',
                '_assistant_blocks':[ref], 'document':ref}

    def _with_export(self, identity, task_id, report_id, fmt, response, *, reuse_completed=False):
        exported = self.export(identity, task_id, report_id, fmt, reuse_completed=reuse_completed)
        blocks = list(response.get('_assistant_blocks') or [])
        if not blocks and str(response.get('text') or '').strip():
            blocks.append({'type': 'text', 'text': response['text']})
        blocks = [block for block in blocks if not (block.get('type') == 'document' and block.get('report_run_id') == report_id)]
        blocks.extend(exported.get('_assistant_blocks') or [])
        status = response.get('status') or 'completed'
        if status == 'completed' and exported.get('status') != 'completed':
            status = exported['status']
        return {**response, 'status': status, '_assistant_blocks': blocks,
                'text': response.get('text') or exported.get('text') or '报告已生成，可预览、编辑或下载。',
                'document': exported['document']}

    def attach_documents(self, identity, task_id, response, report_ids):
        """Attach missing reports without collapsing one report's format cards."""
        blocks = list(response.get('_assistant_blocks') or [])
        if not blocks and str(response.get('text') or '').strip():
            blocks.append({'type': 'text', 'text': response['text']})
        existing = {(block.get('report_run_id'), block.get('format', 'html'))
                    for block in blocks if block.get('type') == 'document'}
        for report_id in dict.fromkeys(report_ids):
            if any(key[0] == report_id for key in existing):
                continue
            document = self.editor.editor_payload(identity, report_id)
            if document['task_id'] != task_id:
                raise ValidationError('报告不属于当前对话')
            edited = self.results.get_report_document(identity, report_id)
            source = 'document-artifacts/report.html' if edited else 'artifacts/' + quote(document['source_artifact_name'], safe='/')
            preview = f'/api/reports/{quote(report_id, safe="")}/{source}'
            blocks.append({'type': 'document', 'report_run_id': report_id,
                           'title': document['title'], 'format': 'html',
                           'preview_url': preview, 'download_url': preview + '?download=1#display_name=' + quote(document['title'] + '.html', safe='')})
        self._distinguish_downloads(identity, task_id, blocks)
        return {**response, '_assistant_blocks': blocks}

    def create_document(self, identity, task_id, arguments, *, request_id=None):
        task = self.tasks.get(identity, task_id)
        messages = task.get('messages', [])
        expected = delivery_request(messages[-1].get('content')) if messages and messages[-1].get('role') == 'user' else None
        latest = next((str(row.get('content', '')) for row in reversed(messages) if row.get('role') == 'user'), '')
        context = self.request_context(identity, task_id, latest)
        source_message = context['source_message'] if context else latest
        if existing_results_only(source_message) and not _explicit_draft_request(source_message):
            raise ValidationError('本次要求使用正式分析结果，不能改交对话草稿；缺少结果时请说明所需分析。')
        if not expected and _NEGATED_DELIVERY.search(latest):
            raise ValidationError('本轮明确不生成报告，请直接回答用户问题。')
        if delivery_discussion_only(latest):
            raise ValidationError('本轮是在询问报告或代码，没有要求生成文件。')
        if requested_analysis_modules(latest):
            raise ValidationError('本次要求实际计算结果，请先完成所需分析并从分析结果生成报告，不能改交草稿。')
        allowed = {'title','content','template','format','product_ids'}
        if set(arguments)-allowed:
            raise ValidationError('报告草稿只接受标题、正文、模板、格式和product_ids产品编号列表')
        template = str(arguments.get('template') or (expected['template'] if expected else 'report'))
        fmt = str(arguments.get('format') or 'html').lower()
        if expected:
            targets = delivery_targets(expected)
            matches = [target for target in targets if target['template'] == template]
            if not matches:
                if expected['multiple']:
                    raise ValidationError('报告模板不在本次明确要求的交付列表中')
                matches = targets
            selected = next((target for target in matches if target['format'] == fmt), matches[0])
            template, fmt = selected['template'], selected['format']
        if template not in {'card','report','multicard','multireport'} or fmt not in {'html','pdf','docx'}:
            raise ValidationError('请选择研究简报或报告，以及HTML、PDF或Word格式；报价需使用已验证结果')
        pending = self.tasks.pending_recommendation(identity, task_id)
        if latest and required_delivery_modules(latest, template, has_recommendation=bool((pending or {}).get('candidates'))):
            raise ValidationError('推荐型简报和报告需先完成收益分析、定价与回测，请继续推荐交付流程；只有明确要求草稿时才使用对话草稿入口。')
        content = str(arguments.get('content') or '').strip()
        if not content or len(content)>64000:
            raise ValidationError('报告正文必须非空且不超过64000字符')
        content = _document_markdown(content)
        content = re.sub(r'^```[^\n]*\n|\n```\s*$', '', content).strip()
        default_title = {'card':'结构研究简报','report':'结构研究报告','multicard':'多结构研究简报','multireport':'多结构研究报告'}[template]
        title = str(arguments.get('title') or default_title)[:120]
        candidates = sorted((pending or {}).get('candidates') or [], key=lambda item: (not bool(item.get('is_primary')), item.get('rank') if isinstance(item.get('rank'), (int,float)) else 1000000))
        # Explicit draft identities are catalog references, not recommendations or
        # contracts. Never infer them from generated prose or create pending state.
        explicit_products = 'product_ids' in arguments
        if explicit_products:
            product_ids = arguments['product_ids']
            if (not isinstance(product_ids, list) or not product_ids
                or any(not isinstance(item, str) or not item.strip() for item in product_ids)
                or len(product_ids) != len(set(product_ids))):
                raise UserActionError('draft_product_selection_invalid', 'product_ids必须是非空、不重复的产品编号列表。',
                                      next_step='查询产品目录后填写真实编号；修改产品选择后再试，不要重复原请求或启动计算。')
            resolver = getattr(self.tools, 'draft_product_identities', None)
            if not callable(resolver):
                raise UserActionError('draft_catalog_unavailable', '当前报告草稿无法读取产品目录。',
                                      next_step='保留草稿正文并说明目录不可用，不要通过计算或推荐绕过。')
            candidates = resolver(identity, task_id, product_ids)
        if template.startswith('multi') and len(candidates) < 2:
            raise UserActionError('draft_product_selection_required', '多产品草稿需要至少两个明确的产品编号。',
                                  next_step='用knowledger_search核对用户指定产品，将至少两个编号放入product_ids后重试。已有明确编号时不要重复询问；不需要推荐登记或计算。')
        kind = template.removeprefix('multi')
        def facts(candidate):
            label = str(candidate.get('product_name') or candidate.get('title') or candidate.get('product_id') or title)
            has_recommendation = bool(candidate) and not explicit_products
            return {'schema':'optionhelper.designer-payload','meta':{'title':title,'as_of_date':date.today().isoformat()},
                    'sections':['conclusion','recommendation','parameters','payoff','pricing','backtest','risk'],
                    'conclusion':{'structure_name':label,'has_recommendation':has_recommendation,'reasons':[]},
                    'recommendation':{'structure_name':label,'reason':'','reason_points':[],'has_recommendation':has_recommendation},
                    'parameters':{},'payoff':{'status':'not_run'},'pricing':{'status':'not_run'},'backtest':{'status':'not_run'},
                    'risk':{'items':['本草稿根据当前对话整理，未完成的定价和回测不构成计算结论。']}}
        payload = facts(candidates[0] if candidates else {})
        if template.startswith('multi'):
            payload['comparison']={'delivery_mode':'comparison','candidates':[
                {'label':f'方案{index+1}','rank':index+1,'is_primary':index==0 and not explicit_products,
                 'title':str(item.get('product_name') or item.get('product_id') or f'方案{index+1}'),
                 'facts':facts(item)} for index,item in enumerate(candidates)]}
        sections = draft_sections(content, title)
        payload['supplemental_sections'] = sections
        # Draft prose is a document, not a single recommendation-rationale field.
        template_id = template + '-standard'
        definition = load_template_definition(DesignerConfig(), template_id, kind)
        operations = [{'op':'hide_section','section':item.id} for item in definition.sections]
        operations.extend({'op':'add_section','section':section['id']} for section in sections)
        html = render(DesignerInput(payload=payload,output_type=kind,asset_mode='portable',
                      presentation_patch={'schema':'optionhelper.presentation-patch','operations':operations}))['html']
        report_id = 'chat-document-' + uuid5(NAMESPACE_URL, f'{identity.tenant_id}:{identity.principal_id}:{task_id}:{request_id}').hex if request_id else None
        saved = self.editor.import_document(identity,{'task_id':task_id,'title':title,'html':html,'chart_specs':{}},
                                            report_id=report_id, output_type=kind, comparison=template.startswith('multi'))
        return self.export(identity, task_id, saved['report_run_id'], fmt)

    def _complete_document_batch(self, identity, task_id, request, response, report_ids):
        """Verify each requested pair against current, owner-scoped stored files.

        A missing document family requires input; Host may convert a verified
        current document to another format, but never invents a missing report.
        """
        ids = list(dict.fromkeys(report_ids))
        for block in [*(response.get('_assistant_blocks') or []), *(response.get('documents') or []), response.get('document') or {}]:
            identifier = block.get('report_run_id') if isinstance(block, Mapping) else None
            if identifier and identifier not in ids:
                ids.append(identifier)
        rows = {row['report_run_id']: row for row in self.results.list_report_runs(identity, task_id)
                if row.get('report_run_id') in ids}
        documents, missing, incomplete_sources = [], [], []
        stopped = False
        for target in delivery_targets(request):
            if self.tasks.is_cancelled(identity, task_id):
                stopped = True
                break
            label = ('Word' if target['format'] == 'docx' else target['format'].upper()) + _TEMPLATE_LABELS[target['template']]
            candidates = [row for identifier, row in rows.items()
                          if ('multi' if row.get('comparison') else '') + row.get('output_type', 'report') == target['template']]
            if not candidates:
                missing.append(label)
                continue
            row = next((item for item in candidates if any(
                artifact.get('name') == 'report.' + target['format']
                for artifact in item.get('artifacts', []))), candidates[0])
            stored = self.results.get_owned_report_run(identity, row['report_run_id'])
            frozen_request = stored.get('report_request') or {}
            selected_modules = (frozen_request.get('subject_ref') or {}).get('selected_modules')
            required = dict(payoffer='payoff', pricer='pricing', backtester='backtest')
            requested_modules = {required[name] for name in required_delivery_modules(
                request.get('source_message', ''), target['template'], has_recommendation=True)}
            partial_coverage = (row.get('output_type') == 'report'
                and frozen_request.get('manual_edit') is not True
                and isinstance(selected_modules, list)
                and not requested_modules.issubset(selected_modules))
            if (partial_coverage or row.get('status') not in {'completed', 'succeeded'}) and label not in incomplete_sources:
                incomplete_sources.append(label)
            try:
                exported = self.export(identity, task_id, row['report_run_id'], target['format'], reuse_completed=True)
            except ValidationError:
                missing.append(label)
                continue
            document = exported.get('document')
            if isinstance(document, Mapping) and document not in documents:
                documents.append(dict(document))
            if exported.get('status') != 'completed' or not document or document.get('format') != target['format']:
                missing.append(label)
        if stopped:
            status, notice = 'cancelled', '交付已取消；已完成文件保留。'
        elif missing:
            status = 'partial' if documents else 'needs_input'
            notice = '尚未交付：' + '、'.join(missing) + '。请继续完成这些文档，已有文件保留。'
        elif incomplete_sources:
            status, notice = 'partial', '文件已保留，但以下文档的正式分析仍未完整：' + '、'.join(incomplete_sources) + '。'
        else:
            status = response.get('status', 'completed')
            notice = '要求的文档及格式已全部交付。'
        if missing and incomplete_sources:
            notice += '\n以下文档的正式分析仍未完整：' + '、'.join(incomplete_sources) + '。'
        text = notice if missing or stopped or incomplete_sources else '\n\n'.join(value for value in (str(response.get('text') or '').strip(), notice) if value)
        self._distinguish_downloads(identity, task_id, documents, rows)
        output = {**response, 'status': status, 'text': text, 'documents': documents,
                  'state': {**(response.get('state') or {}), 'code': status, 'terminal': True,
                            'retryable': status not in {'completed', 'cancelled'}},
                  '_assistant_blocks': [{'type': 'text', 'text': text},
                                        *[{**document, 'type': 'document'} for document in documents]]}
        if documents:
            output['document'] = documents[-1]
        else:
            output.pop('document', None)
        return output

    def complete(self, identity, task_id, message, response, *, request_id=None, report_id=None, report_ids=None, context=None):
        request = context['request'] if context else delivery_request(message)
        if not request or response.get('status') in {'cancelled','timed_out','unavailable','blocked'} or self.tasks.is_cancelled(identity,task_id):
            return response
        if context and context.get('continued'):
            message = context['source_message']
            report_ids = list(dict.fromkeys([*context.get('report_ids', []), *(report_ids or []), *([report_id] if report_id else [])]))
        if request['multiple'] or context and context.get('continued'):
            return self._complete_document_batch(identity, task_id, {**request, 'source_message': message},
                                                 response, report_ids or ([report_id] if report_id else []))
        # Questions and failed/partial analyses are not report content. An existing
        # verified document can still be exported without rerunning its analysis.
        if not report_id and response.get('status', 'completed') != 'completed':
            return response
        created_this_turn = bool(report_id)
        report_id = report_id or (response.get('document') or {}).get('report_run_id') or (self.current_document(identity,task_id) if request['export_only'] else None)
        if report_id:
            delivered = {block.get('format') for block in response.get('_assistant_blocks', [])
                         if block.get('type') == 'document'}
            if set(request['formats']).issubset(delivered):
                return response
            if len(request['formats']) > 1:
                return self._with_requested_exports(identity, task_id, report_id, request, response, reuse_completed=created_this_turn)
            return self._with_export(identity, task_id, report_id, request['format'], response, reuse_completed=created_this_turn)
        pending = self.tasks.pending_recommendation(identity,task_id)
        modules = required_delivery_modules(message, request['template'], has_recommendation=bool((pending or {}).get('candidates')))
        if modules and not self.tools:
            return {'status': 'needs_input', 'text': '本次要求实际计算结果，当前尚不能执行所需分析，未生成草稿。'}
        if self.tools and modules:
            result = self.tools.call(identity, task_id, 'recommendation_delivery.run',
                                     {'kind': request['template'], 'format': request['format']})
            result = {**result, 'text': result.get('text') or result.get('next_step') or result.get('message') or '所需计算尚未完成。'}
            reference = result.get('document') or result.get('report_run_ref') or {}
            if len(request['formats']) > 1 and reference.get('report_run_id'):
                return self._with_requested_exports(identity, task_id, reference['report_run_id'], request, result, reuse_completed=True)
            return result
        pending = self.tasks.pending_recommendation(identity,task_id)
        candidates = sorted((pending or {}).get('candidates') or [], key=lambda item: (not bool(item.get('is_primary')), item.get('rank') if isinstance(item.get('rank'), (int,float)) else 1000000))
        explicit_draft = _explicit_draft_request(message)
        if self.tools and not explicit_draft:
            args={'kind':request['template'].removeprefix('multi'),'format':'html',
                  'delivery_mode':'comparison' if request['template'].startswith('multi') else 'single'}
            if candidates:
                selected=candidates if request['template'].startswith('multi') else candidates[:1]
                ids=[item.get('candidate_id') for item in selected]
                if all(ids): args['candidate_ids']=ids
            # Never let a current recommendation fall back to unrelated historical runs.
            if not candidates or 'candidate_ids' in args:
                result=self.tools.call(identity,task_id,'reporter.run',args)
                result = _formal_report_response(result, response)
                ref=result.get('report_run_ref') or result.get('document') or {}
                report_id=ref.get('report_run_id') or result.get('report_run_id')
                if report_id and result['status'] in {'completed', 'partial'}:
                    if len(request['formats']) > 1:
                        return self._with_requested_exports(identity, task_id, report_id, request, result, reuse_completed=True)
                    return self._with_export(identity, task_id, report_id, request['format'], result)
                status = str(result.get('status') or 'needs_input')
                if status in {'completed', 'succeeded'}:
                    status = 'needs_input'
                text = str(result.get('message') or result.get('next_step') or result.get('text')
                           or '正式报告尚未形成可验证文件，请先完成或选择本任务的分析结果。')
                return {**result, 'status': status, 'text': text}
        if existing_results_only(message) and not explicit_draft:
            return {'status': 'needs_input', 'text': '本任务尚无可用的正式分析结果，请先完成或选择已有分析；未生成草稿。'}
        if request['template']=='quote':
            raise ValidationError('尚无可验证的报价结果，不能生成报价表。请提供报价来源或先完成估值。')
        text=str(response.get('text') or '').strip()
        if not text:
            raise ValidationError('报告内容尚未生成，请重试本次报告请求')
        first = request['formats'][0]
        created = self.create_document(identity,task_id,{'content':text,'template':request['template'],'format':first},request_id=request_id)
        if len(request['formats']) > 1 and created.get('document'):
            return self._with_requested_exports(identity, task_id, created['document']['report_run_id'], {**request, 'formats': request['formats'][1:]}, created, reuse_completed=True)
        return created
