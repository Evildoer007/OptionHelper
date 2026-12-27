const presetStages = {
  "sequential-deliberation": {
    "roles": [
      "Interpreter",
      "Selector",
      "Reviewer"
    ],
    "tools": {
      "Interpreter": [],
      "Selector": [],
      "Reviewer": []
    },
    "depth_control": null,
    "continuable_roles": [],
    "display_name": "兼容顺序研判",
    "execution_strategy": "sequential",
    "max_parallel_agents": 1,
    "default_role_budget": 4,
    "model_timeout_seconds": 45.0,
    "stages": [
      "Interpreter",
      "Selector",
      "Reviewer"
    ],
    "public_mode": null
  },
  "product-trader-loop": {
    "roles": [
      "Structurer",
      "Trader",
      "Reviewer"
    ],
    "tools": {
      "Structurer": [
        "search_option_structures",
        "evaluate_research_candidate",
        "read_research_evidence"
      ],
      "Trader": [
        "evaluate_research_candidate",
        "read_research_evidence"
      ],
      "Reviewer": [
        "read_research_evidence"
      ]
    },
    "depth_control": "product_iterations",
    "continuable_roles": [
      "Structurer",
      "Trader",
      "Reviewer"
    ],
    "display_name": "产品交易循环",
    "execution_strategy": "structurer_trader_loop",
    "max_parallel_agents": 1,
    "default_role_budget": 32,
    "model_timeout_seconds": 45.0,
    "stages": [
      "Structurer",
      "Trader",
      "Reviewer"
    ],
    "public_mode": 1
  },
  "independent-council": {
    "roles": [
      "Framer",
      "Matcher",
      "Hedger",
      "Moderator"
    ],
    "tools": {
      "Framer": [],
      "Matcher": [
        "search_option_structures",
        "evaluate_research_candidate",
        "read_research_evidence"
      ],
      "Hedger": [
        "search_option_structures",
        "evaluate_research_candidate",
        "read_research_evidence"
      ],
      "Moderator": [
        "read_research_evidence"
      ]
    },
    "depth_control": "council_reviews",
    "continuable_roles": [
      "Matcher",
      "Hedger",
      "Moderator"
    ],
    "display_name": "独立评议",
    "execution_strategy": "independent_council",
    "max_parallel_agents": 2,
    "default_role_budget": 32,
    "model_timeout_seconds": 45.0,
    "stages": [
      "Framer",
      [
        "Matcher",
        "Hedger"
      ],
      "Moderator"
    ],
    "public_mode": 2
  },
  "constraint-ranking": {
    "roles": [
      "Specifier",
      "Generator",
      "Evaluator",
      "Reviewer"
    ],
    "tools": {
      "Specifier": [],
      "Generator": [
        "search_option_structures",
        "evaluate_research_candidate",
        "read_research_evidence"
      ],
      "Evaluator": [
        "evaluate_research_candidate",
        "read_research_evidence"
      ],
      "Reviewer": [
        "read_research_evidence"
      ]
    },
    "depth_control": "ranking_supplements",
    "continuable_roles": [
      "Generator",
      "Evaluator",
      "Reviewer"
    ],
    "display_name": "约束排序",
    "execution_strategy": "constraint_ranking",
    "max_parallel_agents": 4,
    "default_role_budget": 32,
    "model_timeout_seconds": 45.0,
    "stages": [
      "Specifier",
      "Generator",
      "Evaluator",
      "Ranker",
      "Reviewer"
    ],
    "public_mode": 3
  }
};

// Role stages come from the shared preset definition, supplied by the caller.
function projectWorkflow(runs, definitions, terminal = false) {
  const roles = new Map();
  for (const run of runs) {
    const name = run.role.split('.').at(-1);
    const previous = roles.get(name);
    roles.set(name, { ...run, role: name, count: (previous?.count || 0) + 1 });
  }
  const definition = roles.size ? Object.values(definitions).find(item => [...roles.keys()].every(role => item.roles.includes(role))) : null;
  if (!definition) return null;
  const latestRole = runs.at(-1)?.role.split(".").at(-1);
  const currentStage = definition.stages.findIndex(stage => (Array.isArray(stage) ? stage : [stage]).includes(latestRole));
  const stages = definition.stages.map((stage, stageIndex) => (Array.isArray(stage) ? stage : [stage]).map(role => {
    const run = roles.get(role);
    if (!definition.roles.includes(role)) return { role, status: 'automatic', count: 0 };
    if (!run) return { role, status: terminal ? 'not_run' : 'queued', count: 0 };
    if (!terminal && stageIndex > currentStage && run.status === "complete") return {...run, status:"previous_complete"};
    return { ...run, status: terminal && ['running','queued','waiting','cancelling'].includes(run.status) ? 'unconfirmed' : run.status };
  }));
  return { name: definition.display_name, stages, roleCount: roles.size, runCount: runs.length };
}
function renderWorkflow(host, runs, definitions, terminal, onSelect = () => {}, handoffs = []) {
  const workflow = projectWorkflow(runs, definitions, terminal);
  host.hidden = !workflow;
  if (!workflow) return;
  const doc = host.ownerDocument;
  const make = (tag, cls, text) => { const node=doc.createElement(tag); node.className=cls; if(text) node.textContent=text; return node; };
  const header=make('header','workflow-header');
  header.append(make('strong','','协作进度'),make('small','',`${workflow.roleCount}个角色，${workflow.runCount}次执行`));
  const scroll=make('div','workflow-scroll');
  const graph=make('div','workflow-network');
  const roles=workflow.stages.flat().filter(role=>role.status!=='automatic');
  const positions=new Map(roles.map((role,index)=>[role.role,80+(index+.5)*640/roles.length]));
  const svg=doc.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('viewBox','0 0 800 280');svg.setAttribute('preserveAspectRatio','none');svg.setAttribute('aria-hidden','true');
  const path = (d, kind, active) => {
    const line = doc.createElementNS(svg.namespaceURI, 'path');
    line.setAttribute('d', d);
    line.setAttribute('class', `workflow-link ${kind}`);
    svg.append(line);
    if (active && !terminal) {
      const energy = doc.createElementNS(svg.namespaceURI, 'g');
      energy.setAttribute('class', `workflow-pulse ${kind}`);
      // A bright head followed by progressively dimmer segments travels in
      // path order, so returned feedback flows toward its actual recipient.
      for (let index = 12; index >= 0; index--) {
        const segment = doc.createElementNS(svg.namespaceURI, 'path');
        segment.setAttribute('d', d);
        segment.setAttribute('pathLength', '1000');
        segment.setAttribute('class', index === 0 ? 'energy-segment energy-head' : 'energy-segment');
        segment.style.setProperty('--energy-lag', String(index * 14));
        segment.style.setProperty('--energy-alpha', String(index === 0 ? 1 : .9 * (1 - index / 13)));
        energy.append(segment);
      }
      svg.append(energy);
    }
    return line;
  };
  for(const role of roles){const x=positions.get(role.role);path(`M400 48 C400 100 ${x} 100 ${x} 170`,'host-link',false);}
  // Only explicit handoff events create role-to-role edges. Role order is not evidence.
  const valid=handoffs.map(event=>({...event,active:event.active===true && (!event.activeUntil || Date.now()<event.activeUntil)})).filter(event=>event.id && positions.has(event.from) && positions.has(event.to) && event.from!==event.to);
  const latest=new Map();for(const event of valid)latest.set(`${event.from}:${event.to}`,event);
  for(const event of latest.values()){
    const x=positions.get(event.from),y=positions.get(event.to),reverse=event.kind==='return';
    const direction=y>x?1:-1,start=x+direction*22,end=y-direction*22;
    const arch=Math.min(72,Math.abs(end-start)*.28)*(reverse?1:-1);
    const bend=(end-start)*.27;
    const line=path(`M${start} 184 C${start+bend} ${184+arch} ${end-bend} ${184+arch} ${end} 184`,reverse?'return-link':'handoff-link',event.active===true);
    const title=doc.createElementNS(svg.namespaceURI,'title');title.textContent=`${event.from} → ${event.to}：${event.label||'交接'}`;line.append(title);

  }
  graph.append(svg);
  const root=make('div','workflow-oh','OH');graph.append(root);
  const labels={previous_complete:'上次已完成',complete:'已完成',running:'运行中',failed:'失败',stopped:'已停止',cancelled:'已停止',cancelling:'正在停止',queued:'等待执行',waiting:'等待中',not_run:'未执行',unconfirmed:'状态待确认'};
  for(const role of roles){
    const node=make('button','workflow-node');node.type='button';node.dataset.state=role.status;node.style.left=`${positions.get(role.role)/8}%`;node.disabled=!role.count;
    if (!terminal && valid.some(event=>event.to===role.role && event.active===true)) node.className+=' receives-energy';
    const status=labels[role.status]||role.status;
    node.append(make('span','workflow-mark',role.status==='complete'?'✓':role.status==='failed'?'!':String(roles.indexOf(role)+1)),make('strong','',role.role),make('small','',status+(role.count>1?` · 第${role.count}次执行`:'')));
    node.setAttribute('aria-label',`${role.role}，${status}，${role.count}次执行`);node.addEventListener('click',()=>onSelect(role));graph.append(node);
  }
  scroll.append(graph);
  const notes=make('div','workflow-handoffs');
  for(const event of valid.slice(-2)){const row=make('p','workflow-handoff');row.append(make('span','',`${event.from} → ${event.to}`),make('small','',event.label||'交接'));notes.append(row);}
  if(!valid.length)notes.append(make('p','workflow-note','等待角色交接记录'));
  host.replaceChildren(header,scroll,notes);
}

import { createConversationScroll, createDeferredConversation, shouldDeferConversation } from "/app/frontend/shared/conversation-scroll.js";
import { createConversationOutline } from "/app/frontend/shared/conversation-outline.js";
import {ACTIVITY_VISUALS, activityForEvent} from '/app/frontend/shared/activity-motion.js';
import { createBloubAvatar } from '/app/frontend/shared/bloub-avatar.js';
import { bindComposerKeyboard, enhanceSelects, clearMessage, configureModelPicker, createReasoningDisclosure, initializeWorkspace, message, renderMessages, renderReports, renderTaskList, request, safeJson, settingsURLFor, openWorkspaceSettings, taskIdFromLocation } from "/app/frontend/shared/app.js";
import { withoutFactReferences } from "/app/frontend/shared/reply-presentation.js";
import { animateSurface, bindSearchDismissal, setMotionText, MODEL_CONFIGURATION_CHANGED, setCloseControl, setMessageActionIcon, setStatusIcon, operationActivity, reportPresentation } from "/app/frontend/shared/app.js";
import { prepareAttachmentFiles } from "/app/frontend/optchat/video-attachments.js";
import { ATTACHMENT_ACCEPT, attachmentMediaType, validateAttachments } from "/app/frontend/optchat/attachment-utils.js";
import { createThinkingOrb } from "/app/frontend/shared/thinking-orb.js";
import { createResearchControls } from "/app/frontend/shared/composer-research-controls.js";
import { createConversationTransition } from "/app/frontend/shared/conversation-transition.js";
import { createTransitionScope } from "/app/frontend/shared/transition-scope.js";
import { createWorkspaceHistory } from "/app/frontend/shared/workspace-history.js";
import { createWorkspaceModeMotion } from "/app/frontend/shared/workspace-mode-motion.js";
import { currentTheme, currentThemePreference, onThemeChange } from "/app/frontend/shared/theme.js";

const modules = new Map([["datafetcher", "数据获取"], ["payoffer", "收益结构"], ["pricer", "估值定价"], ["backtester", "历史回测"], ["reporter", "研究报告"]]);
const operationStates = new Map([
  ["queued", "等待运行"], ["running", "运行中"], ["recovering", "正在恢复"],
  ["cancel_requested", "正在取消"], ["succeeded", "已完成"], ["failed", "失败"],
  ["cancelled", "已取消"], ["interrupted", "已中断"],
]);
const operationOutcomeStates = new Map([
  ["needs_input", "等待输入"], ["pending_approval", "等待确认"], ["partial", "部分完成"],
  ["stopped_duplicate", "已安全停止"], ["max_rounds", "等待继续"], ["timed_out", "已超时"],
  ["blocked", "受限"], ["cancelled", "已取消"], ["unavailable", "暂不可用"],
]);
const activeOperationStates = new Set(["queued", "running", "recovering", "cancel_requested"]);
const terminalOperationStates = new Set(["succeeded", "failed", "cancelled", "interrupted"]);

export function decorateReportLibrary(target, reportRuns = [], onEdit = () => {}) {
  if (!target) return;
  const cards = [...target.querySelectorAll('.report-item')];
  reportRuns.forEach((report, index) => {
    const card = cards[index];
    const reportRunId = typeof report?.report_run_id === 'string' ? report.report_run_id.trim() : '';
    if (!card || !reportRunId) return;
    const copyLabel = report.manual_edit === true ? '编辑副本' : report.source_report_run_id ? '派生副本' : '';
    if (copyLabel) {
      const marker = document.createElement('small');
      marker.dataset.reportCopy = 'true';
      marker.textContent = copyLabel;
      const details = card.querySelector('.report-library__details');
      if (details) details.prepend(marker);
      else card.querySelector('.report-item__heading')?.after(marker);
    }
    if (String(report.status || '') !== 'succeeded') return;
    let actions = card.querySelector('.report-item__actions');
    if (!actions) {
      actions = document.createElement('div');
      actions.className = 'report-item__actions';
      card.append(actions);
    }
    const edit = document.createElement('a');
    edit.href = '#';
    edit.dataset.reportEdit = reportRunId;
    setMessageActionIcon(edit, `编辑${card.querySelector('strong')?.textContent || '报告'}`, 'm15 5 4 4M4 20l5-1L21 7a2.8 2.8 0 0 0-4-4L5 15l-1 5Z');
    edit.title = '编辑报告';
    edit.addEventListener('click', event => {
      event.preventDefault();
      onEdit(reportRunId);
    });
    actions.append(edit);
  });
}

function installWorkspaceReportLibrary(shell, onEdit) {
  const triggers = shell.querySelectorAll("[data-account-report-library], [data-open-library]");
  if (!triggers.length) return;
  const dialog = document.createElement("dialog");
  dialog.id = "workspace-report-library";
  dialog.className = "report-library";
  dialog.setAttribute("aria-labelledby", "workspace-report-library-title");
  dialog.innerHTML = `<header class="report-library__header">
    <h2 id="workspace-report-library-title" tabindex="-1" autofocus>报告库</h2>
    <button type="button" data-library-close></button>
  </header>
  <input type="search" class="report-library__search" aria-label="搜索报告或任务" placeholder="搜索报告或任务">
  <p class="report-empty" role="status" data-library-status hidden></p>
  <div class="report-list report-library__results" data-library-results></div>`;
  const close = dialog.querySelector("[data-library-close]");
  const search = dialog.querySelector("input");
  const status = dialog.querySelector("[data-library-status]");
  const results = dialog.querySelector("[data-library-results]");
  let rows = [];
  let load = null;
  let returnFocus = null;
  setCloseControl(close, "关闭报告库");
  document.body.append(dialog);
  const filterReports = () => {
    const query = search.value.trim().toLocaleLowerCase();
    let matches = 0;
    for (const { row, text } of rows) {
      row.hidden = !text.includes(query);
      if (!row.hidden) matches++;
    }
    status.hidden = matches > 0;
    if (!matches) status.textContent = query ? "没有匹配的报告。" : "暂无报告。";
    results.scrollTop = 0;
  };
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    load?.abort();
    rows = [];
    results.replaceChildren();
    returnFocus?.focus({ preventScroll: true });
  });
  bindSearchDismissal(dialog, () => dialog.close());
  search.addEventListener("input", filterReports);
  const openLibrary = async event => {
    if (dialog.open) return;
    returnFocus = event.currentTarget.closest(".mobile-task-drawer")
      ? event.currentTarget : shell.querySelector("[data-account-menu-toggle]");
    load?.abort();
    const controller = new AbortController();
    load = controller;
    search.disabled = true;
    search.value = "";
    results.replaceChildren();
    status.hidden = false;
    status.textContent = "正在读取报告…";
    dialog.showModal();
    try {
      const response = await request("/api/reports", { signal: controller.signal });
      if (controller.signal.aborted || !dialog.open) return;
      const reports = response.reports || [];
      if (reports.length) {
        renderReports(results, reports, { showTask: true });
        decorateReportLibrary(results, reports, onEdit);
      }
      rows = reports.map((report, index) => ({
        row: results.children[index],
        text: `${reportPresentation(report).title} ${report.task_subject || ""}`.toLocaleLowerCase(),
      }));
      search.disabled = false;
      filterReports();
    } catch {
      if (!controller.signal.aborted && dialog.open) status.textContent = "暂时无法读取报告库。请关闭后重试。";
    }
  };
  triggers.forEach(trigger => trigger.addEventListener("click", openLibrary));
}

const prioritizedOperationRows = (operations = [], limit = 8) => [...operations]
  .sort((left, right) => Number(activeOperationStates.has(right.state)) - Number(activeOperationStates.has(left.state))
    || String(right.updated_at || "").localeCompare(String(left.updated_at || "")))
  .slice(0, limit);

const loadOperationResultWithin = (loadResult, taskId, operationId, { signal, timeoutMs }) => new Promise((resolve, reject) => {
  const controller = new AbortController();
  let settled = false;
  let timer = 0;
  const finish = (callback, value) => {
    if (settled) return;
    settled = true;
    globalThis.clearTimeout(timer);
    signal?.removeEventListener?.("abort", abort);
    callback(value);
  };
  const abort = () => {
    controller.abort();
    const error = new Error("Operation result hydration aborted");
    error.name = "AbortError";
    finish(reject, error);
  };
  if (signal?.aborted) {
    abort();
    return;
  }
  signal?.addEventListener?.("abort", abort, { once: true });
  timer = globalThis.setTimeout(abort, Math.max(250, Number(timeoutMs) || 6_000));
  Promise.resolve()
    .then(() => loadResult(taskId, operationId, { signal: controller.signal }))
    .then((value) => finish(resolve, value), (error) => finish(reject, error));
});

export async function hydrateOperationHistory(taskId, operations = [], loadResult, { signal, timeoutMs = 6_000 } = {}) {
  if (!taskId || typeof loadResult !== "function") return operations;
  const visibleIds = new Set(prioritizedOperationRows(operations)
    .filter((operation) => terminalOperationStates.has(operation?.state))
    .map((operation) => operation.operation_id));
  const hydrated = await Promise.all(operations.map(async (operation) => {
    if (!visibleIds.has(operation?.operation_id)) return operation;
    let result;
    try {
      result = await loadOperationResultWithin(loadResult, taskId, operation.operation_id, { signal, timeoutMs });
    } catch (error) {
      const status = Number(error?.status);
      if (!Number.isInteger(status) || status < 400 || [401, 403, 404].includes(status)) return operation;
      result = error?.body && typeof error.body === "object" ? error.body : {};
    }
    const detail = result && typeof result === "object" ? result : {};
    return {
      ...operation,
      result: detail,
      failure_code: detail.failure_code || operation.failure_code,
      stage: detail.stage || operation.stage,
      next_step: detail.next_step || operation.next_step,
      diagnostic_id: detail.diagnostic_id || operation.diagnostic_id,
    };
  }));
  return hydrated;
}

const attachmentFileKey = (file) => `${String(file?.name || "file").slice(0, 160)}:${Number(file?.size) || 0}:${Number(file?.lastModified) || 0}:${globalThis.crypto?.randomUUID?.() || Math.random().toString(36).slice(2)}`;
const attachmentKindLabel = (referenceOrItem) => referenceOrItem?.kind === "image" || String(referenceOrItem?.media_type || referenceOrItem?.mediaType || "").startsWith("image/") ? "图片" : "文档";
const attachmentDisplayName = (value) => {
  const name = String(value?.name || "").trim();
  return name || (attachmentKindLabel(value) === "图片" ? "图片附件" : "研究文档");
};
const formatAttachmentBytes = (value) => {
  const bytes = Number(value) || 0;
  if (bytes < 1024) return `${bytes}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0)}MB`;
};
const randomAttachmentKey = () => globalThis.crypto?.randomUUID?.() || `attachment-${Date.now()}-${Math.random().toString(36).slice(2)}`;
const runtimeEventStatuses = new Set([
  "queued", "starting", "running", "waiting_tool", "waiting_parent", "started", "pending", "needs_input", "pending_approval", "partial",
  "reselecting", "unsupported", "revision_required", "excluded", "completed", "succeeded", "failed", "cancelled", "interrupted", "outcome_unknown", "timed_out", "timeout", "recovered", "stopped",
]);
const runtimeTerminalStatuses = new Set(["completed", "succeeded", "failed", "cancelled", "interrupted", "outcome_unknown", "timed_out", "timeout", "stopped"]);
const runtimeSensitiveText = /(?:system[ _-]?prompt|api[ _-]?key|access[ _-]?token|refresh[ _-]?token|bearer|secret|private[ _-]?key|tool[ _-]?arguments?|arguments?|run[ _-]?ref|module[ _-]?run[ _-]?ref|contract[ _-]?fingerprint|task[ _-]?id|request[ _-]?id|tenant[ _-]?id|principal[ _-]?id)/i;
const runtimeEventDeltaLimit = 64_000;
const runtimeAssistantTextLimit = 64_000;
const runtimeReasoningTextLimit = 512_000;
const runtimeSummaryLimit = 180;
const runtimeToolLabels = Object.freeze({
  "recommender.run": "筛选期权结构",
  "search_option_structures": "检索产品结构",
  "evaluate_research_candidate": "计算候选方案",
  "read_research_evidence": "读取计算证据",
  "payoffer": "收益结构",
  "payoffer.run": "收益结构",
  "pricer": "估值定价",
  "pricer.run": "估值定价",
  "backtester": "历史回测",
  "backtester.run": "历史回测",
  "datafetcher": "数据获取",
  "datafetcher.run": "数据获取",
  "knowledger.search": "查询产品资料",
  "datafetcher.status": "检查数据服务",
  "datafetcher.fetch": "获取行情",
  "datafetcher.fetch_calendar": "获取交易日历",
  "reporter.create_document": "生成报告",
  "recommendation_delivery.run": "整理推荐报告",
  "reporter": "交付材料",
  "reporter.run": "交付材料",
});

const isRecord = (value) => Boolean(value) && typeof value === "object" && !Array.isArray(value);
const clampRuntimeText = (value, limit = runtimeSummaryLimit) => {
  if (value === null || value === undefined || typeof value === "object" || typeof value === "function") return "";
  const text = String(value ?? "").trim();
  if (!text || runtimeSensitiveText.test(text)) return "";
  return text.length > limit ? `${text.slice(0, Math.max(0, limit - 1))}…` : text;
};
const runtimeDeltaText = (value, limit = runtimeEventDeltaLimit) => {
  if (value === null || value === undefined || typeof value === "object" || typeof value === "function") return "";
  const text = String(value);
  if (!text || runtimeSensitiveText.test(text)) return "";
  return text.length > limit ? text.slice(0, limit) : text;
};
export function appendRuntimeDelta(current, chunk, limit) {
  const combined = `${String(current ?? "")}${String(chunk ?? "")}`;
  return combined.length > limit ? `${combined.slice(0, Math.max(0, limit - 1))}…` : combined;
}
const safeRuntimeKey = (value) => String(value ?? "").trim().slice(0, 160);
const runtimeStatusFromType = (type) => ({
  started: "started",
  requested: "queued",
  queued: "queued",
  starting: "starting",
  running: "running",
  completed: "completed",
  succeeded: "succeeded",
  failed: "failed",
  cancelled: "cancelled",
  canceled: "cancelled",
  interrupted: "interrupted",
  recovered: "recovered",
  stopped: "stopped",
}[String(type || "").split(/[./]/).pop().toLowerCase()] || "started");
const runtimeStatus = (value, type = "") => {
  const normalized = String(value ?? "").trim().toLowerCase();
  return runtimeEventStatuses.has(normalized) ? normalized : runtimeStatusFromType(type);
};
const runtimeFamily = (type) => {
  const normalized = String(type || "").trim().toLowerCase();
  if (["request", "routing", "candidate_cycle"].includes(normalized) || normalized.startsWith("workflow")) return "workflow";
  if (normalized === "agent_run" || normalized === "agent" || normalized.startsWith("agent.")) return "agent";
  if (normalized === "turn" || normalized.startsWith("turn.")) return "turn";
  if (normalized === "step" || normalized.startsWith("step.")) return "step";
  if (normalized === "assistant.text_delta") return "assistant";
  if (normalized === "assistant.reasoning_delta") return "reasoning";
  if (normalized === "assistant.block_started" || normalized === "assistant.block_completed") return "block";
  if (normalized === "assistant.message" || normalized === "answer") return "assistant";
  if (normalized === "host_module" || normalized === "tool" || normalized.startsWith("tool.")) return "tool";
  if (normalized === "compaction" || normalized.startsWith("compaction.")) return "compaction";
  if (normalized === "usage" || normalized.startsWith("usage.")) return "usage";
  if (normalized === "terminal" || normalized === "recovery" || normalized === "runtime.recovered" || normalized === "runtime.closed" || normalized === "runtime.error" || normalized.startsWith("session.")) return "recovery";
  return "workflow";
};
const runtimeToolLabel = (value, summary = "") => {
  const key = String(value ?? "").trim().toLowerCase();
  const canonical = key.replace(/^(knowledger|datafetcher|payoffer|pricer|backtester|reporter|recommender|recommendation_delivery)_/, "$1.");
  if (runtimeToolLabels[canonical]) return runtimeToolLabels[canonical];
  const source = String(summary || "");
  if (source.includes("候选验证")) return "核验候选结果";
  return Object.entries(runtimeToolLabels).find(([module]) => module.endsWith(".run") && source.includes(runtimeToolLabels[module]))?.[1] || "研究模块";
};
const runtimeRoleLabel = (value) => {
  const label = clampRuntimeText(value, 48);
  return label && !/[{}<>\[\]]/.test(label) ? label : "Agent";
};
const runtimePayloadText = (row, payload, keys, limit = runtimeSummaryLimit) => {
  for (const key of keys) {
    const value = row?.[key] ?? payload?.[key];
    const text = clampRuntimeText(value, limit);
    if (text) return text;
  }
  return "";
};
export function conversationPlaybackOutcome(response) {
  const status = String(response?.status || response?.state?.code || "").toLowerCase();
  if (["cancelled", "interrupted", "stopped"].includes(status)) return status;
  if (["needs_input", "pending_approval"].includes(status)) return "needs_input";
  if (status === "partial") return "partial";
  if (["completed", "succeeded"].includes(status)) return "completed";
  return "failed";
}

const normalizeRuntimeUsage = (value) => {
  const usage = isRecord(value) ? value : {};
  const number = (...keys) => {
    for (const key of keys) {
      if (usage[key] === null || usage[key] === undefined || usage[key] === "") continue;
      const candidate = Number(usage[key]);
      if (Number.isFinite(candidate) && candidate >= 0) return Math.floor(candidate);
    }
    return null;
  };
  const inputTokens = number("input_tokens", "inputTokens", "prompt_tokens", "input");
  const outputTokens = number("output_tokens", "outputTokens", "completion_tokens", "output");
  const reasoningTokens = number("reasoning_tokens", "reasoningTokens", "reasoning");
  const toolTokens = number("tool_tokens", "toolTokens", "tool");
  // Reasoning/tool token counters may be subsets of completion tokens.
  const totalTokens = number("total_tokens", "totalTokens", "total")
    ?? (inputTokens !== null && outputTokens !== null ? inputTokens + outputTokens : null);
  const cachedTokens = number("cached_tokens", "cachedTokens", "cache_read_input_tokens");
  const calls = number("calls", "call_count");
  if (inputTokens === null && outputTokens === null && reasoningTokens === null && toolTokens === null && totalTokens === null && cachedTokens === null && calls === null) return null;
  return { inputTokens, outputTokens, reasoningTokens, toolTokens, totalTokens, cachedTokens, calls };
};
export function renderProcessUsage(target, usage) {
  target.className = "process-token-values";
  target.setAttribute("role", "group");
  target.setAttribute("aria-label", "Token用量");
  const previousUsage = target._lastUsage || {};
  target._lastUsage = { ...usage };
  const rows = [["输入", usage.inputTokens], ["输出", usage.outputTokens], ["总计", usage.totalTokens]];
  const prefix = target.ownerDocument.createElement("span");
  prefix.className = "process-token-prefix";
  prefix.textContent = "Token:";
  target.replaceChildren(prefix, ...rows.map(([label, value]) => {
    const item = target.ownerDocument.createElement("span");
    const name = target.ownerDocument.createElement("span");
    const amount = target.ownerDocument.createElement("b");
    name.textContent = label;
    amount.textContent = Number.isFinite(value) && value >= 0 ? value.toLocaleString("zh-CN") : "未提供";
    item.append(name, amount);
    const key = { 输入: "inputTokens", 输出: "outputTokens", 总计: "totalTokens" }[label];
    if (previousUsage[key] !== undefined && previousUsage[key] !== value) requestAnimationFrame(() => animateSurface(amount, "number"));
    return item;
  }));
}

const defaultRuntimeSummary = (family, status, role, toolLabel) => {
  const subject = family === "tool" ? (toolLabel || "研究模块") : "本轮处理";
  if (status === "unsupported") return `${subject}不适用，需调整验证方式。`;
  if (["reselecting", "revision_required"].includes(status)) return "正在按评估意见修订方案。";
  if (status === "partial") return `${subject}结果不完整，需继续核实。`;
  if (status === "excluded") return "候选不符合本轮约束，已排除。";
  if (status === "needs_input") return `${subject}等待补充条件。`;
  if (["failed", "error", "unavailable"].includes(status)) return `${subject}未完成。`;
  if (["cancelled", "canceled"].includes(status)) return `${subject}已停止。`;
  if (["outcome_unknown", "interrupted"].includes(status)) return `${subject}中断，结果尚未确认。`;
  if (["timed_out", "timeout"].includes(status)) return `${subject}超时。`;
  if (family === "agent") return `${role || "Agent"}${status === "completed" ? "已完成本轮处理。" : "正在处理本轮分工。"}`;
  if (family === "tool") return `${toolLabel || "研究模块"}${status === "completed" || status === "succeeded" ? "已返回结果。" : "正在运行。"}`;
  if (family === "compaction") return status === "completed" ? "上下文整理已完成。" : "正在整理上下文。";
  if (family === "usage") return "Token使用量已更新。";
  if (family === "recovery") return status === "recovered" ? "本轮进度已恢复。" : "正在恢复本轮进度。";
  if (family === "assistant") return status === "completed" ? "答复已整理完成。" : "正在生成答复。";
  if (family === "reasoning") return "正在生成深度思考。";
  if (family === "turn") return status === "completed" ? "当前对话轮次已完成。" : "正在处理当前对话轮次。";
  if (family === "step") return status === "completed" ? "当前步骤已完成。" : "正在执行当前步骤。";
  return status === "completed" ? "研究流程已完成。" : "正在组织本轮研究流程。";
};

export function normalizeRuntimeEvent(row) {
  if (!isRecord(row) || !Number.isInteger(row.seq) || row.seq <= 0) return null;
  const type = String(row.type || row.event_type || row.event || "").trim().toLowerCase();
  if (!type) return null;
  const payload = isRecord(row.payload) ? row.payload : (isRecord(row.data) ? row.data : {});
  const family = runtimeFamily(type);
  const status = runtimeStatus(row.status || payload.status, type);
  const role = runtimeRoleLabel(row.role || row.role_id || payload.role || payload.role_id || payload.agent_role);
  const rawTool = row.tool || row.tool_name || row.toolName || row.module || payload.tool || payload.tool_name || payload.toolName || payload.module;
  const summary = runtimePayloadText(row, payload, ["summary", "display_message", "label", "message"]);
  const toolLabel = runtimeToolLabel(rawTool, summary);
  const delta = family === "reasoning"
    ? runtimeDeltaText(row.delta ?? row.text ?? payload.delta ?? payload.text ?? payload.reasoning_delta ?? payload.reasoning)
    : family === "assistant"
      ? runtimeDeltaText(row.delta ?? row.text ?? payload.delta ?? payload.text)
      : "";
  const usage = family === "usage"
    ? normalizeRuntimeUsage(payload.usage || row.usage || payload || row)
    : normalizeRuntimeUsage(payload.usage || row.usage);
  return Object.freeze({
    seq: row.seq,
    type,
    family,
    scope: String(row.scope || payload.scope || "").trim().toLowerCase(),
    status,
    summary: family === "tool" ? defaultRuntimeSummary(family, status, role, toolLabel) : summary || defaultRuntimeSummary(family, status, role, toolLabel),
    createdAt: String(row.created_at || row.createdAt || row.timestamp || row.time || payload.created_at || payload.timestamp || "").trim(),
    role,
    handoff: type === "workflow.handoff" ? Object.freeze({
      id: safeRuntimeKey(payload.handoff_id || row.handoff_id || row.seq),
      from: clampRuntimeText(payload.from_role || row.from_role, 48),
      to: clampRuntimeText(payload.to_role || row.to_role, 48),
      kind: (payload.kind || row.kind) === "return" ? "return" : "handoff",
      label: clampRuntimeText(payload.label || row.label),
    }) : null,
    agentKey: safeRuntimeKey(row.agent_run_id || row.agentId || payload.agent_run_id || payload.agentId || (type === "agent_run" ? "legacy-agent" : "")),
    toolKey: safeRuntimeKey(row.call_id || row.tool_call_id || row.toolCallId || payload.call_id || payload.tool_call_id || payload.toolCallId || `${toolLabel}:${row.agent_run_id || payload.agent_run_id || "main"}`),
    toolLabel,
    activityContext: isRecord(payload.activity_context) ? payload.activity_context : null,
    detail: family === "tool" && ["failed", "error", "unavailable", "timed_out", "interrupted", "outcome_unknown", "unsupported", "partial", "needs_input"].includes(status)
      ? runtimePayloadText(row, payload, ["display_message", "message", "summary", "reason"]) : "",
    delta,
    turn: Number.isInteger(row.turn) && row.turn >= 0 ? row.turn : null,
    step: Number.isInteger(row.step) && row.step >= 0 ? row.step : null,
    blockIndex: Number.isInteger(payload.index) && payload.index >= 0 ? payload.index : null,
    blockType: String(payload.block_type || payload.block?.type || "").replaceAll("_", "-"),
    completedBlock: isRecord(payload.block) ? payload.block : null,
    reasoningAvailable: family === "reasoning" && Boolean(delta),
    reasoningChars: Number.isInteger(payload.chars) && payload.chars >= 0 ? payload.chars : null,
    truncated: family === "reasoning" && (payload.truncated === true || row.truncated === true),
    providerChars: Number.isInteger(payload.provider_chars) && payload.provider_chars >= 0
      ? payload.provider_chars
      : (Number.isInteger(row.provider_chars) && row.provider_chars >= 0 ? row.provider_chars : null),
    usage,
  });
}

export function projectRuntimeEvent(event) {
  if (!event) return null;
  const isDelta = event.type === "assistant.text_delta" || event.type === "assistant.reasoning_delta";
  const isMainAgent = event.scope === "main_agent";
  const mainAgentDetail = event.family === "tool" || event.family === "compaction" || event.family === "recovery";
  return Object.freeze({
    ...event,
    timelineLabel: event.summary,
    showTimeline: !isDelta && !["usage", "block", "tool", "turn", "step"].includes(event.family)
      && !(event.family === "agent" && event.type !== "agent_run")
      && event.summary !== "研究流程正在运行。" && (!isMainAgent || mainAgentDetail),
    showReasoning: event.family === "reasoning" && event.reasoningAvailable === true && Boolean(event.delta),
    assistantDelta: event.family === "assistant" && event.type === "assistant.text_delta" ? event.delta : "",
    reasoningDelta: event.family === "reasoning" ? event.delta : "",
    reasoningTruncationNotice: event.family === "reasoning" && Boolean(event.delta) && event.truncated
      ? "模型思考过程已按展示上限截断"
      : "",
    isTerminal: runtimeTerminalStatuses.has(event.status),
  });
}

export function consumeRuntimeEventRows(cursor, rows) {
  const pending = cursor?.pending instanceof Map ? new Map(cursor.pending) : new Map();
  let nextSeq = Number.isInteger(cursor?.nextSeq) && cursor.nextSeq >= 0 ? cursor.nextSeq : 0;
  for (const row of rows || []) {
    const event = normalizeRuntimeEvent(row);
    if (!event || event.seq <= nextSeq || pending.has(event.seq)) continue;
    pending.set(event.seq, event);
  }
  const emitted = [];
  while (pending.has(nextSeq + 1)) {
    const event = pending.get(nextSeq + 1);
    pending.delete(nextSeq + 1);
    emitted.push(event);
    nextSeq += 1;
  }
  return { nextSeq, pending, emitted };
}

const formatRuntimeTokens = (value) => Number.isFinite(value) ? value.toLocaleString("zh-CN") : "—";
const transientPrefix = "optionhelper.workspace.state";

// Keep streamed blocks in order, but expose one disclosure for each role.
export function updateRoleReasoning(card, running = false) {
  if (!card?.reasoningHost || !card.reasoningBlocks?.size) return;
  if (!card.reasoningDisclosure) {
    card.reasoningDisclosure = createReasoningDisclosure("", { compact: true });
    card.reasoningHost.append(card.reasoningDisclosure.element);
  }
  const text = [...card.reasoningBlocks.values()].map(block => block.text).filter(Boolean).join("\n\n");
  card.reasoningDisclosure.update(text, running);
  card.reasoningHost.hidden = card.reasoningDisclosure.element.hidden;
}

export function createProcessToolGroup(title, { progress = false } = {}) {
  const element = document.createElement("details");
  element.className = "process-tool-group";
  const summary = document.createElement("summary");
  const heading = document.createElement("span");
  heading.className = "process-tool-group__title";
  heading.textContent = title;
  const counts = document.createElement("span");
  counts.className = "process-tool-group__counts";
  const calls = document.createElement("div");
  calls.className = "process-tool-group__calls";
  const issue = document.createElement("p");
  issue.className = "process-tool-group__issue";
  issue.hidden = true;
  summary.append(heading, counts);
  const history = document.createElement("button");
  history.type = "button";
  history.className = "process-tool-group__history";
  history.hidden = true;
  let showCompleted = false;
  history.addEventListener("click", () => { showCompleted = !showCompleted; refresh(); });
  element.append(summary, issue, calls, history);
  const refresh = () => {
    const rows = [...calls.children];
    const totals = { complete: 0, failed: 0, stopped: 0, uncertain: 0, review: 0, waiting: 0, excluded: 0, active: 0 };
    for (const row of rows) {
      const activity = operationActivity(row.dataset.status);
      totals[Object.hasOwn(totals, activity) ? activity : "active"] += 1;
    }
    const parts = progress ? [] : [`${rows.length}次`];
    for (const [key, label] of [["active", "进行中"], ["complete", "完成"], ["failed", "失败"], ["stopped", "已停止"], ["review", "需调整"], ["waiting", "待补充"], ["excluded", "已排除"], ["uncertain", "待确认"]]) {
      if (totals[key]) parts.push(`${label}${totals[key]}`);
    }
    counts.replaceChildren(...parts.flatMap((part, index) => {
      const item = document.createElement("span");
      item.textContent = part;
      item.dataset.failure = String(part.startsWith("失败"));
      return index ? [document.createTextNode("，"), item] : [item];
    }));
    element.dataset.active = String(totals.active > 0);
    element.dataset.hasFailures = String(totals.failed > 0);
    // Group successful reads by their actual subject, retaining failures separately.
    const candidates = new Map();
    const completed = new Map();
    for (const row of rows) {
      const context = row.activityContext;
      let subject = "";
      if (context?.candidate_key) {
        if (!candidates.has(context.candidate_key)) candidates.set(context.candidate_key, candidates.size + 1);
        subject = `方案${candidates.get(context.candidate_key)}：`;
      }
      const description = context ? [context.module, context.section].filter(Boolean).join("／") : "";
      const title = subject + description || row.dataset.baseTitle || "读取记录";
      const key = JSON.stringify([context?.candidate_key || "", description, row.dataset.baseTitle]);
      const label = row.querySelector("[data-process-card-title]");
      if (label) label.textContent = title;
      row.hidden = false;
      if (!progress && operationActivity(row.dataset.status) === "complete") {
        const bucket = completed.get(key) || [];
        bucket.push(row); completed.set(key, bucket);
      }
    }
    const groups = [...completed.values()];
    for (const [index, bucket] of groups.entries()) {
      const [first, ...duplicates] = bucket;
      const label = first.querySelector("[data-process-card-title]");
      if (bucket.length > 1 && label) label.textContent += `（${bucket.length}次）`;
      for (const row of duplicates) row.hidden = true;
      first.hidden = groups.length > 6 && index >= 6 && !showCompleted;
      const detail = first.querySelector("[data-process-card-detail]");
      if (detail && bucket.length > 1) {
        detail.textContent = first.activityContext ? `已完成${bucket.length}次读取` : "旧记录未保存具体读取内容";
        detail.hidden = false;
      }
    }
    calls.hidden = rows.length > 0 && rows.every(row => row.hidden);
    history.hidden = groups.length <= 6;
    history.textContent = showCompleted ? "收起更多记录" : `查看其余${groups.length - 6}项`;
    history.setAttribute("aria-expanded", String(showCompleted));
    const notices = [];
    if (totals.active) notices.push(`当前有${totals.active}次调用进行中`);
    if (totals.failed) notices.push(`${totals.failed}次调用失败，可展开原因`);
    if (totals.uncertain) notices.push(`${totals.uncertain}次调用结果待确认，不代表整轮失败`);
    issue.textContent = notices.join("；") + (notices.length ? "。" : "");
    issue.hidden = !notices.length;

  };
  return { element, calls, refresh };
}

export async function startWorkspace(initialMode) {
  const shell = document.querySelector("[data-workspace-shell]");
  const workArea = shell.querySelector(".work-area");
  let workspaceRevealTimer = 0;
  let workspaceRevealed = false;
  const revealWorkspace = () => {
    if (workspaceRevealed) return;
    workspaceRevealed = true;
    window.clearTimeout(workspaceRevealTimer);
    shell.dataset.initializing = "false";
    shell.setAttribute("aria-busy", "false");
    document.body.classList.remove("workspace-body--initializing");
  };
  // Never leave the native window behind a loading surface if a local service
  // responds slowly or a module fails during initial restoration.
  workspaceRevealTimer = window.setTimeout(revealWorkspace, 2800);
  const taskLists = Array.from(document.querySelectorAll("[data-task-list]"));
  const stream = document.querySelector("#conversation-stream");
  const taskTransition = createConversationTransition(stream);
  const chatSurface = document.querySelector("#chat-surface");
  const chatScrollStage = document.querySelector("#chat-scroll-stage");
  const conversationOutline = createConversationOutline({ stream, container: chatScrollStage });
  const runtimeLiveStatus = document.querySelector("#runtime-live-status");
  const conversationTitle = document.querySelector("#conversation-title");
  const assistantTitle = document.querySelector("[data-assistant-title]");
  function syncTaskTitles(subject) {
    const label = String(subject || "").trim() || "开始研究";
    title.textContent = label;
    conversationTitle.textContent = label;
    if (assistantTitle) {
      assistantTitle.textContent = label;
      assistantTitle.title = label;
      assistantTitle.closest(".assistant-panel")?.setAttribute("aria-label", label);
    }
  }

  const assistant = document.querySelector(".assistant-region");
  const assistantPanel = assistant.querySelector(".assistant-panel");
  const assistantTranscript = document.querySelector("#assistant-transcript");
  const assistantToggle = document.querySelector("[data-assistant-toggle]");
  const assistantAvatar = createBloubAvatar();
  assistantToggle.replaceChildren(assistantAvatar.element);
  const assistantClose = document.querySelector("[data-assistant-close]");
  const assistantResize = document.querySelector("[data-assistant-resize]");
  const form = document.querySelector("#workspace-form");
  const input = form.elements.content;
  const questionPanel = document.createElement("section");
  questionPanel.className = "composer-question";
  questionPanel.hidden = true;
  questionPanel.setAttribute("aria-label", "补充研究条件");
  form.prepend(questionPanel);
  const defaultInputPlaceholder = input.placeholder;
  let composerQuestionId = "";
  const submit = form.querySelector("button[type=submit]");
  const modeMotion = createWorkspaceModeMotion({
    shell, workArea, form, send: submit, toggle: assistantToggle, avatar: assistantAvatar.element,
  });
  const followupQueue = document.createElement("section");
  followupQueue.className = "composer-followups";
  followupQueue.setAttribute("aria-label", "追加消息队列");
  followupQueue.hidden = true;
  form.prepend(followupQueue);
  const followupButtons = [];
  for (const [mode, label, path] of [
    ["queue", "排队发送：本轮结束后执行", "M3 5h14M3 10h8M3 15h4M21 16a6 6 0 1 1-12 0 6 6 0 0 1 12 0M15 12v4l2 1"],
    ["steer", "立即调整：停止本轮后优先执行", "M5 20v-8a5 5 0 0 1 5-5h9M15 3l4 4-4 4"],
  ]) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "composer-followup-control";
    button.dataset.followupMode = mode;
    button.setAttribute("aria-label", label);
    button.title = label;
    button.hidden = true;
    button.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`;
    submit.before(button);
    followupButtons.push(button);
  }
  let followupSubmitting = false;
  const watchingFollowups = new Set();
  const modelPicker = document.querySelector("#workspace-model-picker");
  const status = document.querySelector("#workspace-status");
  const title = document.querySelector("#task-title");
  const taskState = document.querySelector("#task-state");
  const reports = document.querySelector("#report-list");
  const operationList = document.querySelector("#operation-list");
  const reportFeedback = document.querySelector("#report-feedback");
  const reportActions = document.querySelector("[data-report-actions]");
  const attachmentDropTarget = document.querySelector("[data-attachment-drop-target]");
  const attachmentTrigger = document.querySelector("[data-attachment-trigger]");
  const attachmentInput = document.querySelector("[data-attachment-input]");
  if (attachmentInput) attachmentInput.accept = ATTACHMENT_ACCEPT;
  let attachmentPreparing = false;
  if (attachmentTrigger && !attachmentTrigger.querySelector(".composer-attach-label")) {
    const label = document.createElement("span");
    label.className = "composer-attach-label";
    label.textContent = "添加文件";
    attachmentTrigger.append(label);
  }
  const attachmentArea = document.querySelector("#composer-attachments");
  const attachmentList = attachmentArea?.querySelector("[data-attachment-list]");
  const attachmentCount = attachmentArea?.querySelector("[data-attachment-count]");
  const lightbox = document.querySelector("#attachment-lightbox");
  const lightboxImage = lightbox?.querySelector("[data-attachment-lightbox-image]");
  const lightboxName = lightbox?.querySelector("[data-attachment-lightbox-name]");
  const lightboxClose = lightbox?.querySelector("[data-attachment-lightbox-close]");
  const tabs = document.querySelector("#module-tabs");
  const moduleTabIndicator = tabs?.querySelector(".desk-module-tabs__indicator");
  const mount = document.querySelector("#module-mount");
  let currentMode = initialMode;
  let currentTask = null;
  const deferredConversation = createDeferredConversation({
    render: task => renderTaskConversation(task),
    clear: () => stream.replaceChildren(),
    restore: task => {
      if (!pendingConversationRequest || pendingConversationRequest.status === "failed") restoreLatestProcess(task);
    },
  });
  let currentModule = new URLSearchParams(location.search).get("module") || "datafetcher";
  let assistantOpen = false;
  const assistantDesktopQuery = window.matchMedia("(min-width: 701px)");
  let restoringScroll = false;
  let modeSwitchRevision = 0;
  let taskSelectionRevision = 0;
  let taskInteractionRevision = 0;
  let modeInteractionRevision = 0;
  const canRestoreStartup = () => taskInteractionRevision === 0 && modeInteractionRevision === 0;
  let reportListRequestRevision = 0;
  let moduleMountRevision = 0;
  let moduleNavigationController = null;
  let activeModeTransition = null;
  let workspaceStatusTimer = 0;
  let operationRefreshTimer = 0;
  let operationHistoryHydrationController = null;
  let operationHistoryLoadRevision = 0;
  let pendingConversationRequest = null;
  let latestConversationOperation = null;
  let pendingReportRequest = null;
  let pendingReportEditor = null;
  let activeProcessPlayback = null;
  let activeConversation = null;
  const reconnectingOperations = new Set();
  let operationRefreshHadActive = false;
  let draftAttachments = [];
  let attachmentDragDepth = 0;
  let attachmentDraftTaskId = "new";
  let attachmentDraftRevision = 0;
  const moduleFrames = new Map();
  const moduleContexts = new Map();
  const moduleContextVersions = new Map();
  const moduleContextRefreshes = new Map();
  const moduleContextRefreshGenerations = new Map();
  const moduleFrameLoadTimers = new Map();
  let moduleIndicatorFrame = 0;
  let composerClearanceFrame = 0;
  const panelLayoutKey = "optionhelper.desk-panel-widths";
  const clampPanelWidth = (value, minimum, maximum, fallback) => {
    const parsed = Number.parseInt(value, 10);
    return Number.isFinite(parsed) ? Math.max(minimum, Math.min(maximum, parsed)) : fallback;
  };
  const normalizePanelLayout = (layout) => ({
    left: clampPanelWidth(layout?.left, 200, 420, 250),
    right: clampPanelWidth(layout?.right, 200, 520, 250),
  });
  let sharedPanelLayout = (() => {
    try { return normalizePanelLayout(JSON.parse(localStorage.getItem(panelLayoutKey) || "null")); }
    catch { return normalizePanelLayout(null); }
  })();

  const syncComposerClearance = () => {
    window.cancelAnimationFrame(composerClearanceFrame);
    composerClearanceFrame = window.requestAnimationFrame(() => {
      composerClearanceFrame = 0;
      const desktop = window.matchMedia("(min-width: 701px)").matches;
      if (currentMode === "desk" && desktop) {
        const panelBounds = assistantPanel.getBoundingClientRect();
        const formBounds = form.getBoundingClientRect();
        if (formBounds.height > 0) {
          assistantPanel.style.setProperty("--desk-composer-clearance",
            `${Math.max(0, Math.ceil(panelBounds.bottom - formBounds.top + 12))}px`);
        }
      } else assistantPanel.style.removeProperty("--desk-composer-clearance");
      const usesFloatingComposer = currentMode === "chat" && desktop;
      if (!usesFloatingComposer) {
        workArea.style.removeProperty("--chat-composer-clearance");
        return;
      }
      const workAreaBounds = workArea.getBoundingClientRect();
      const composerBounds = form.getBoundingClientRect();
      if (composerBounds.height <= 0) return;
      const clearance = Math.max(0, Math.ceil(workAreaBounds.bottom - composerBounds.top + 12));
      workArea.style.setProperty("--chat-composer-clearance", `${clearance}px`);
    });
  };

  const syncComposerInputHeight = () => {
    input.style.height = "auto";
    const maximum = 120;
    const height = Math.min(maximum, Math.max(30, input.scrollHeight));
    input.style.height = `${height}px`;
    input.dataset.overflow = String(input.scrollHeight > maximum);
    syncComposerClearance();
  };

  const createModuleBridgeNonce = () => crypto.randomUUID
    ? crypto.randomUUID()
    : `bridge-${Date.now()}-${Math.random().toString(36).slice(2)}`;

  const clearWorkspaceStatus = () => {
    window.clearTimeout(workspaceStatusTimer);
    workspaceStatusTimer = 0;
    clearMessage(status);
    delete status.dataset.reason;
  };
  const showWorkspaceStatus = (text, isError = false, duration = 0) => {
    clearWorkspaceStatus();
    message(status, text, isError);
    if (duration > 0) {
      workspaceStatusTimer = window.setTimeout(() => clearMessage(status), duration);
    }
  };
  const showReportFeedback = (text, isError = false) => message(reportFeedback, text, isError);
  const clearReportFeedback = () => clearMessage(reportFeedback);
  const reportFailureMessage = (error) => {
    if (error?.status === 401 || error?.status === 403) return "当前账户没有生成该报告的权限。";
    if (error?.status === 404) return "当前任务或报告服务不存在，请重新选择任务后再试。";
    if (error?.status === 409) return error.body?.message || error.message || "当前任务状态不允许生成报告。";
    if (error?.status >= 500) {
      return error.body?.next_step
        || error.body?.error?.next_step
        || error.body?.message
        || error.message
        || "报告服务暂时不可用，请稍后重试。";
    }
    if (!error?.status) return "无法连接报告服务，请检查连接后重试。";
    return error.body?.message || error.message || "报告生成失败，请稍后重试。";
  };
  const conversationRequestIsActive = (pending) => Boolean(
    pending && !["uncertain", "failed"].includes(pending.status)
  );
  const composerRetryRequest = () => {
    const pending = pendingConversationRequest;
    if (!pending || pending.taskId !== currentTask?.task_id || conversationRequestIsActive(pending)
        || draftAttachments.length) return null;
    const draft = input.value.trim();
    if (draft && draft !== pending.content) return null;
    if (pending.status === "failed" && latestConversationOperation
        && (latestConversationOperation.operation_id !== pending.operationId
          || ["succeeded", "cancelled", "interrupted"].includes(latestConversationOperation.state))) return null;
    return pending;
  };
  const selectedConversationFailed = () => latestConversationOperation?.state === "failed"
    || (pendingConversationRequest?.status === "failed"
      && pendingConversationRequest.taskId === currentTask?.task_id
      && (!latestConversationOperation || (latestConversationOperation.operation_id === pendingConversationRequest.operationId
        && activeOperationStates.has(latestConversationOperation.state))));
  const syncAssistantFailure = () => {
    const sending = submit.dataset.sending === "true";
    const failed = !sending && selectedConversationFailed();
    assistantToggle.setAttribute("aria-label", failed ? "打开任务对话，最近一次处理失败" : "打开任务对话");
    if (failed) assistantAvatar.setActivity("failed");
    else if (!sending && assistantAvatar.element.dataset.activity === "failed") {
      assistantAvatar.setActivity(input.value.trim() ? "listening" : "idle");
    }
  };
  const recordConversationOperation = (operation) => {
    if (operation?.kind !== "conversation" || operation.task_id !== currentTask?.task_id) return;
    const previous = latestConversationOperation;
    const orderKey = previous?.operation_id === operation.operation_id ? "updated_at" : "created_at";
    if (previous && String(operation[orderKey] || "") < String(previous[orderKey] || "")) return;
    if (previous?.operation_id === operation.operation_id && previous.state === operation.state
        && previous.updated_at === operation.updated_at) return;
    latestConversationOperation = operation;
    syncAssistantFailure();
    syncComposerAvailability();
  };
  const setComposerSending = (button, sending) => {
    if (sending) button.classList.remove("is-sent");
    if (sending) assistantAvatar.setActivity("connecting");
    button.dataset.sending = String(sending);
    if (sending) {
      questionPanel.hidden = true;
      input.placeholder = defaultInputPlaceholder;
      composerQuestionId = "";
    }
    if (!sending) button.dataset.cancelRequested = "false";
    button.classList.toggle("is-generating", sending);
    form.classList.toggle("is-generating", sending);
    button.setAttribute("aria-busy", String(sending));
    syncAssistantFailure();
    syncComposerAvailability();
  };
  const syncComposerAvailability = () => {
    if (!modelPicker.disabled && modelPicker.value && status.dataset.reason === "model-required") clearWorkspaceStatus();
    const sending = submit.dataset.sending === "true";
    const retry = sending ? null : composerRetryRequest();
    for (const button of followupButtons) {
      button.hidden = !sending;
      const promoteQueued = button.dataset.followupMode === "steer" && !input.value.trim()
        && Boolean(followupQueue.querySelector("[data-prioritize-followup]:not(:disabled)"));
      button.disabled = followupSubmitting || (!promoteQueued && (!input.value.trim() || !modelPicker.value));
      button.title = promoteQueued ? "立即引导：优先执行第一条排队消息" : button.getAttribute("aria-label");
    }
    submit.classList.toggle("is-retry", Boolean(retry));
    submit.disabled = attachmentPreparing || submit.dataset.cancelRequested === "true"
      || (!sending && (modelPicker.disabled || !modelPicker.value || (!retry && !input.value.trim() && !draftAttachments.length)));
    submit.setAttribute("aria-label", sending
      ? (submit.dataset.cancelRequested === "true" ? "正在停止" : "停止")
      : retry?.status === "uncertain" ? "核对并重试发送" : retry ? "重试发送" : "发送");
    submit.title = sending ? submit.getAttribute("aria-label")
      : modelPicker.disabled || !modelPicker.value ? "请先配置可用模型"
        : submit.disabled ? "输入需求或添加附件后发送" : submit.getAttribute("aria-label");
    if (attachmentTrigger) {
      attachmentTrigger.disabled = sending || attachmentPreparing;
      attachmentTrigger.setAttribute("aria-disabled", String(sending));
      attachmentTrigger.title = sending ? "当前回复生成完成后可添加附件" : "添加图片、文档或视频；视频抽帧解析，不包含音频";
    }
    if (attachmentInput) attachmentInput.disabled = sending || attachmentPreparing;
  };
  let composerSentTimer = 0;
  const markComposerSent = (button) => {
    window.clearTimeout(composerSentTimer);
    const check = button.querySelector(".send-success");
    if (check?.getTotalLength) {
      check.style.setProperty("--success-path-length", String(Math.ceil(check.getTotalLength())));
    }
    button.classList.add("is-sent");
    composerSentTimer = window.setTimeout(() => {
      button.classList.remove("is-sent");
    }, 900);
  };
  const dissolveComposerInput = (content) => {
    if (!content || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const echo = document.createElement("span");
    echo.className = "composer-send-echo";
    echo.textContent = content;
    echo.setAttribute("aria-hidden", "true");
    form.append(echo);
    requestAnimationFrame(() => echo.classList.add("is-running"));
    window.setTimeout(() => echo.remove(), 360);
  };
  const conversationScroll = createConversationScroll(stream, form);
  const enterActiveConversation = () => {
    chatSurface.classList.remove("chat-surface--empty");
    for (const child of Array.from(stream.children)) {
      if (child.classList.contains("conversation-start")) child.remove();
    }
  };
  const appendPendingMessage = (content, attachments = []) => {
    enterActiveConversation();
    const pending = document.createElement("article");
    pending.className = "message message--user message--pending";
    const body = document.createElement("p");
    body.className = "message__body";
    body.textContent = content;
    if (content) pending.append(body);
    if (attachments.length) {
      const list = document.createElement("div");
      list.className = "message-attachments";
      for (const item of attachments) {
        const chip = document.createElement("span");
        chip.className = "message-attachment message-attachment--pending";
        chip.textContent = attachmentDisplayName(item);
        list.append(chip);
      }
      pending.append(list);
    }
    stream.append(pending);
    conversationScroll.beginTurn(pending);
    return pending;
  };
  const processEventsPath = (taskId, requestId, afterSeq = 0) => (
    `/api/tasks/${encodeURIComponent(taskId)}/conversation-requests/${encodeURIComponent(requestId)}/events?after_seq=${afterSeq}`
  );
  const runtimeStatusLabel = (status) => ({
    queued: "排队中",
    starting: "正在启动",
    running: "运行中",
    waiting_tool: "等待工具结果",
    waiting_parent: "等待主Agent汇总",
    started: "已开始",
    pending: "等待处理",
    needs_input: "等待补充条件",
    pending_approval: "等待确认",
    cancel_requested: "正在取消",
    blocked: "等待处理条件",
    reselecting: "正在修订方案",
    revision_required: "需要修订",
    unsupported: "计算不适用",
    partial: "待补充验证",
    excluded: "已排除",
    completed: "已完成",
    succeeded: "已完成",
    failed: "失败",
    outcome_unknown: "结果待确认",
    timed_out: "响应超时",
    timeout: "响应超时",
    cancelled: "已停止",
    interrupted: "已中断",
    recovered: "已恢复",
    stopped: "已停止",
  }[status] || "处理中");
  const runtimeOrbState = event => ACTIVITY_VISUALS[activityForEvent(event)].orb;
  const setRuntimeLiveStatus = (text) => {
    if (runtimeLiveStatus) runtimeLiveStatus.textContent = clampRuntimeText(text, 140);
  };
  const attachmentUrl = (taskId, attachmentId) => (
    `/api/tasks/${encodeURIComponent(taskId)}/attachments/${encodeURIComponent(attachmentId)}`
  );
  const closeAttachmentLightbox = () => {
    if (!lightbox) return;
    if (lightbox.open) lightbox.close();
    if (lightboxImage) lightboxImage.removeAttribute("src");
  };
  const showAttachmentLightbox = (source, name) => {
    if (!lightbox || !lightboxImage) return;
    lightboxImage.src = source;
    lightboxImage.alt = name;
    if (lightboxName) lightboxName.textContent = name;
    lightbox.showModal();
  };
  const openStoredAttachment = (reference, taskId = currentTask?.task_id) => {
    if (!taskId || !reference?.attachment_id) return;
    const source = attachmentUrl(taskId, reference.attachment_id);
    if (reference.kind === "image") {
      showAttachmentLightbox(source, attachmentDisplayName(reference));
      return;
    }
    const link = document.createElement("a");
    link.href = source;
    link.download = attachmentDisplayName(reference);
    document.body.append(link);
    link.click();
    link.remove();
  };
  const revokeDraftPreview = (item) => {
    if (item?.ownedPreviewUrl && item.previewUrl) URL.revokeObjectURL(item.previewUrl);
  };
  const draftTaskId = () => currentTask?.task_id || "new";
  const renderDraftAttachments = () => {
    if (!attachmentArea || !attachmentList) return;
    attachmentList.replaceChildren(...draftAttachments.map((item) => {
      const row = document.createElement("article");
      row.className = `composer-attachment composer-attachment--${attachmentKindLabel(item).toLowerCase()}`;
      const preview = document.createElement("button");
      preview.type = "button";
      preview.className = "composer-attachment__preview";
      preview.setAttribute("aria-label", `${attachmentKindLabel(item) === "图片" ? "预览" : "查看"}${item.name}`);
      if (attachmentKindLabel(item) === "图片" && item.previewUrl) {
        const image = document.createElement("img");
        image.src = item.previewUrl;
        image.alt = "";
        preview.append(image);
        preview.addEventListener("click", () => showAttachmentLightbox(item.previewUrl, item.name));
      } else {
        preview.textContent = "文";
        preview.disabled = true;
      }
      const text = document.createElement("span");
      text.className = "composer-attachment__text";
      const name = document.createElement("strong");
      name.textContent = item.name;
      const meta = document.createElement("small");
      meta.textContent = `${attachmentKindLabel(item)} ${formatAttachmentBytes(item.size)}`;
      text.append(name, meta);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "composer-attachment__remove";
      remove.textContent = "×";
      remove.setAttribute("aria-label", `移除${item.name}`);
      remove.addEventListener("click", async () => {
        attachmentDraftRevision += 1;
        const target = draftAttachments.find((candidate) => candidate.key === item.key);
        revokeDraftPreview(target);
        draftAttachments = draftAttachments.filter((candidate) => candidate.key !== item.key);
        renderDraftAttachments();
        if (target?.reference?.attachment_id && currentTask?.task_id) {
          await request(`/api/tasks/${encodeURIComponent(currentTask.task_id)}/attachment-drafts/discard`, {
            method: "POST",
            body: safeJson({ attachment_ids: [target.reference.attachment_id] }),
          }).catch(() => showWorkspaceStatus("附件草稿未能从当前任务移除，请稍后重试。", true));
        }
        syncComposerAvailability();
      });
      row.append(preview, text, remove);
      return row;
    }));
    attachmentArea.hidden = draftAttachments.length === 0;
    if (attachmentCount) attachmentCount.textContent = String(draftAttachments.length);
  };
  const addDraftFiles = async (files) => {
    if (attachmentPreparing) return false;
    if (submit.dataset.sending === "true") {
      showWorkspaceStatus("当前回复生成完成后再添加附件。", true);
      return false;
    }
    const incoming = Array.from(files || []).filter(Boolean);
    const error = validateAttachments(incoming, {
      existingCount: draftAttachments.length,
      existingBytes: draftAttachments.reduce((total, item) => total + item.size, 0),
    });
    if (error) {
      showWorkspaceStatus(error, true);
      return false;
    }
    const targetTaskId = draftTaskId();
    const revision = ++attachmentDraftRevision;
    let parsedFiles;
    attachmentPreparing = true;
    syncComposerAvailability();
    try {
      if (incoming.some(file => attachmentMediaType(file).startsWith("video/"))) {
        showWorkspaceStatus("正在本地提取视频画面，不包含音频。", false);
      }
      parsedFiles = await prepareAttachmentFiles(incoming, draftAttachments.length);
      const parsedError = validateAttachments(parsedFiles, {
        existingCount: draftAttachments.length,
        existingBytes: draftAttachments.reduce((total, item) => total + item.size, 0),
      });
      if (parsedError) throw new Error(parsedError);
    } catch (error) {
      if (targetTaskId === draftTaskId() && revision === attachmentDraftRevision) showWorkspaceStatus(error.message, true);
      return false;
    } finally {
      attachmentPreparing = false;
      syncComposerAvailability();
    }
    if (targetTaskId !== draftTaskId() || revision !== attachmentDraftRevision) return false;
    const prepared = [];
    for (const file of parsedFiles) {
      if (draftAttachments.some((item) => item.name === file.name && item.size === file.size && item.lastModified === file.lastModified)) continue;
      const mediaType = attachmentMediaType(file);
      prepared.push({
        key: attachmentFileKey(file),
        file,
        name: String(file.name || "附件").slice(0, 160),
        mediaType,
        media_type: mediaType,
        size: file.size,
        lastModified: file.lastModified,
        kind: mediaType.startsWith("image/") ? "image" : "document",
        previewUrl: mediaType.startsWith("image/") ? URL.createObjectURL(file) : "",
        ownedPreviewUrl: mediaType.startsWith("image/"),
      });
    }
    if (!prepared.length) return true;
    if (targetTaskId === "new") {
      // An unsent task has no server identity. Keep files local until Send.
      // Blob previews are disallowed by the workspace CSP, so use file chips.
      prepared.forEach(item => { revokeDraftPreview(item); item.previewUrl = ""; item.ownedPreviewUrl = false; });
      draftAttachments.push(...prepared);
      clearWorkspaceStatus();
      attachmentDraftTaskId = "new";
      renderDraftAttachments();
      syncComposerAvailability();
      return true;
    }
    showWorkspaceStatus("正在保存附件草稿。", false);
    let references;
    try {
      references = await uploadDraftAttachments(targetTaskId, prepared);
    } catch (uploadError) {
      prepared.forEach(revokeDraftPreview);
      if (targetTaskId !== draftTaskId()) return false;
      if (revision === attachmentDraftRevision) showWorkspaceStatus(uploadError.message || "附件保存未完成。", true);
      await restoreAttachmentDrafts();
      return false;
    }
    if (targetTaskId !== draftTaskId() || revision !== attachmentDraftRevision) {
      prepared.forEach(revokeDraftPreview);
      // Uploaded files remain bound to their original task. A newer draft
      // revision must reconcile the server list instead of appending stale rows.
      if (targetTaskId === draftTaskId()) await restoreAttachmentDrafts();
      return true;
    }
    prepared.forEach((item, index) => {
      item.reference = references[index];
      // Drafts become visible only after upload. Use the same authenticated,
      // task-scoped image endpoint as restored drafts instead of a blob URL
      // that the workspace's image CSP deliberately does not permit.
      revokeDraftPreview(item);
      item.previewUrl = item.kind === "image"
        ? attachmentUrl(targetTaskId, item.reference.attachment_id)
        : "";
      item.ownedPreviewUrl = false;
    });
    draftAttachments.push(...prepared);
    attachmentDraftTaskId = targetTaskId;
    renderDraftAttachments();
    clearWorkspaceStatus();
    syncComposerAvailability();
    return true;
  };
  const restoreAttachmentDrafts = async () => {
    const targetTaskId = draftTaskId();
    const revision = ++attachmentDraftRevision;
    const references = targetTaskId === "new"
      ? []
      : (await request(`/api/tasks/${encodeURIComponent(targetTaskId)}/attachment-drafts`).catch(() => ({ attachments: [] }))).attachments || [];
    if (revision !== attachmentDraftRevision || targetTaskId !== draftTaskId()) return;
    draftAttachments.forEach(revokeDraftPreview);
    draftAttachments = [];
    for (const reference of references) {
      draftAttachments.push({
        key: randomAttachmentKey(),
        reference,
        name: attachmentDisplayName(reference),
        mediaType: String(reference.media_type || ""),
        media_type: String(reference.media_type || ""),
        size: Number(reference.bytes) || 0,
        lastModified: 0,
        kind: reference.kind,
        previewUrl: reference.kind === "image" ? attachmentUrl(targetTaskId, reference.attachment_id) : "",
        ownedPreviewUrl: false,
      });
    }
    attachmentDraftTaskId = targetTaskId;
    renderDraftAttachments();
    syncComposerAvailability();
  };
  const fileBase64 = async (file) => {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = "";
    for (let offset = 0; offset < bytes.length; offset += 0x8000) {
      binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
    }
    return btoa(binary);
  };
  const uploadDraftAttachments = async (taskId, items) => {
    if (!items.length) return [];
    const references = [];
    for (const item of items) {
      if (item.reference?.attachment_id) {
        references.push(item.reference);
        continue;
      }
      const response = await request(`/api/tasks/${encodeURIComponent(taskId)}/attachments`, {
        method: "POST",
        body: safeJson({ files: [{
          data: await fileBase64(item.file),
          media_type: item.mediaType,
          name: item.name,
        }] }),
      });
      if (!Array.isArray(response.attachments) || response.attachments.length !== 1) {
        throw new Error(`${item.name}上传后未返回有效引用。`);
      }
      references.push(response.attachments[0]);
    }
    return references;
  };
  const clearDraftAttachments = async (taskId = draftTaskId()) => {
    const ownsVisibleDraft = attachmentDraftTaskId === taskId && draftTaskId() === taskId;
    if (ownsVisibleDraft) {
      attachmentDraftRevision += 1;
      draftAttachments.forEach(revokeDraftPreview);
      draftAttachments = [];
      renderDraftAttachments();
    }
    if (ownsVisibleDraft) syncComposerAvailability();
  };
  const createLiveAssistantMessage = () => {
    const article = document.createElement("article");
    article.className = "message message--assistant message--streaming";
    article.hidden = true;
    const content = document.createElement("div");
    content.className = "message__content";
    article.append(content);
    return { article, content, blocks: new Map() };
  };
  const runtimeBlockKey = (projection, fallbackType = "text") => [
    projection.agentKey || "main",
    projection.turn ?? 0,
    projection.step ?? 0,
    projection.blockIndex ?? fallbackType,
  ].join(":");
  const ensureLiveBlock = (live, projection, blockType) => {
    if (!live) return null;
    const key = runtimeBlockKey(projection, blockType);
    let block = live.blocks.get(key);
    if (block) return block;
    if (blockType === "reasoning") {
      const disclosure = live.reasoningDisclosure || createReasoningDisclosure("", { running: true });
      live.reasoningDisclosure = disclosure;
      const notice = document.createElement("p");
      notice.className = "assistant-reasoning__notice";
      notice.hidden = true;
      disclosure.element.append(notice);
      block = { type: "reasoning", text: "", element: disclosure.element, disclosure, notice };
    } else if (blockType === "text") {
      const element = document.createElement("p");
      element.className = "message__body";
      block = { type: "text", text: "", element };
    } else {
      return null;
    }
    live.blocks.set(key, block);
    if (!block.element.parentElement) {
      live.content.append(block.element);
      if (blockType === "text") animateSurface(block.element);
    }
    return block;
  };
  const updateLiveBlock = (live, projection, blockType, delta) => {
    const block = ensureLiveBlock(live, projection, blockType);
    if (!block || !delta) return;
    const limit = blockType === "reasoning" ? runtimeReasoningTextLimit : runtimeAssistantTextLimit;
    block.text = appendRuntimeDelta(block.text, delta, limit);
    if (blockType === "reasoning") block.disclosure.update(liveReasoningText(live), true);
    else block.element.textContent = withoutFactReferences(block.text, { streaming: true });
    live.article.hidden = false;
  };
  const liveReasoningText = live => [...live.blocks.values()]
    .filter(block => block.type === "reasoning")
    .map(block => withoutFactReferences(block.text, { streaming: true })).filter(Boolean).join("\n\n");
  const settleLiveReasoning = (live, projection = null) => {
    if (!live) return;
    for (const [key, block] of live.blocks) {
      if (block.type !== "reasoning") continue;
      if (projection && key !== runtimeBlockKey(projection, "reasoning")) continue;
      block.disclosure.update(liveReasoningText(live), false);
    }
  };
  const appendProcessPanel = () => {
    const panel = document.createElement("article");
    panel.className = "message message--assistant message--process";
    panel.dataset.runtimeProcess = "true";
    panel.hidden = false;
    const details = document.createElement("details");
    details.open = false;
    const summary = document.createElement("summary");
    const geometry = createThinkingOrb({ state: "shaping", size: 20, className: "thinking-orbs process-geometry" });
    const orb = { ...geometry, setState(state) {
      // Keep the lower indicator geometric; the adjacent label carries the real phase.
      geometry.element.dataset.activityState = state;
    } };
    orb.element.setAttribute("aria-hidden", "true");
    const summaryLabel = document.createElement("span");
    summaryLabel.textContent = "正在连接";
    summaryLabel.className = "runtime-state-label";
    const detailIcon = document.createElement("span");
    detailIcon.className = "process-detail-icon";
    detailIcon.hidden = true;
    setMessageActionIcon(detailIcon, "运行详情", "M4 6h16M4 12h10M4 18h13");
    detailIcon.setAttribute("aria-hidden", "true");
    summary.append(orb.element, detailIcon, summaryLabel);
    const state = document.createElement("span");
    state.className = "process-state";
    state.textContent = "正在获取进度";
    const events = document.createElement("ol");
    events.className = "process-events";
    events.dataset.processTimeline = "true";
    const actions = document.createElement("div");
    actions.className = "process-actions";
    actions.append(state);

    const createSection = (label, className, child) => {
      const section = document.createElement("section");
      section.className = className;
      section.hidden = true;
      const heading = document.createElement("p");
      heading.className = "process-section-label";
      heading.textContent = label;
      section.setAttribute("aria-label", label);
      if (!["process-tool-section", "process-token-usage"].includes(className)) section.append(heading);
      section.append(child);
      return section;
    };
    const agentCards = document.createElement("div");
    agentCards.className = "process-agent-cards";
    agentCards.dataset.processAgents = "true";
    const collaboration = document.createElement("section");
    collaboration.className = "process-collaboration";
    collaboration.hidden = true;
    const toolCards = document.createElement("div");
    toolCards.className = "process-tool-cards";
    toolCards.dataset.processTools = "true";
    const usageValue = document.createElement("span");
    usageValue.dataset.processUsageValue = "true";
    usageValue.textContent = "暂无数据";
    const usageSection = createSection("用量", "process-token-usage", usageValue);
    usageSection.dataset.processUsage = "true";

    details.append(
      summary,
      actions,
      events,
      createSection("分工", "process-agent-section", agentCards),
      createSection("工具调用", "process-tool-section", toolCards),
      usageSection,
    );
    // Keep the collaboration map visible when detailed logs collapse for a question.
    panel.append(collaboration, details);
    const revealProcessDetails = () => {
      requestAnimationFrame(() => {
        // The height animation reports its final geometry separately.
        if (details.open && !details.dataset.motionTarget) conversationScroll.reveal(details);
      });
    };
    details.addEventListener("toggle", revealProcessDetails);
    details.addEventListener("disclosure-revealed", revealProcessDetails);
    stream.append(panel);
    if (!conversationScroll.refresh()) stream.scrollTop = stream.scrollHeight;
    return {
      panel,
      details,
      summaryLabel,
      state,
      events,
      orb,
      agentCards,
      collaboration,
      toolCards,
      usageSection,
      usageValue,
      agentCardMap: new Map(),
      toolCardMap: new Map(),
      toolGroupMap: new Map(),
      pendingRows: new Map(),
      nextSeq: 0,
      usage: null,
      failures: 0,
      outcome: "",
      runtimeScope: "",
    };
  };
  const updateProcessCard = (map, parent, key, title, event, kind) => {
    const cardKey = key || `${kind}:main`;
    let card = map.get(cardKey);
    if (!card) {
      card = document.createElement("article");
      card.className = `process-${kind}-card`;
      card.dataset.processCard = kind;
      const heading = document.createElement("strong");
      heading.dataset.processCardTitle = "true";
      const status = document.createElement(kind === "tool" ? "button" : "span");
      if (kind === "tool") status.type = "button";
      status.dataset.processCardStatus = "true";
      const detail = document.createElement("p");
      detail.dataset.processCardDetail = "true";
      const reasoningHost = document.createElement("div");
      reasoningHost.className = "process-agent-reasoning";
      reasoningHost.hidden = true;
      reasoningHost.dataset.processAgentReasoning = "true";
      if (kind === "tool") status.addEventListener("click", () => {
        detail.hidden = !detail.hidden;
        status.setAttribute("aria-expanded", String(!detail.hidden));
      });
      card.append(heading, status, detail, reasoningHost);
      card.reasoningHost = reasoningHost;
      card.reasoningBlocks = new Map();
      parent.append(card);
      map.set(cardKey, card);
    }
    card.dataset.status = event.status;
    card.dataset.baseTitle = title;
    if (event.activityContext) card.activityContext = event.activityContext;
    const heading = card.querySelector("[data-process-card-title]");
    if (!heading.textContent || !/^(?:agent|研究模块)$/i.test(title)) {
      heading.textContent = title;
    }
    const status = card.querySelector("[data-process-card-status]");
    const label = runtimeStatusLabel(event.status);
    if (kind === "tool") {
      const failed = ["failed", "error", "unavailable", "timed_out", "timeout"].includes(event.status);
      const uncertain = ["outcome_unknown", "interrupted"].includes(event.status);
      const complete = ["completed", "succeeded"].includes(event.status);
      const stopped = ["cancelled", "canceled", "stopped"].includes(event.status);
      const activity = operationActivity(event.status);
      const waiting = ["queued", "waiting", "cancelling"].includes(activity);
      const review = activity === "review";
      const path = review ? "M8 7H4V3M4 7a9 9 0 1 1-1 8" : activity === "excluded" ? "M5 12h14" : waiting ? "M12 7v5l3 2M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z" : complete ? "m5 12 4 4L19 6" : failed ? "M12 8v5m0 3v.1M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z" : uncertain ? "M12 8v4l3 2M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z" : stopped ? "M7 7h10v10H7Z" : "M12 3a9 9 0 1 1-9 9";
      setMessageActionIcon(status, failed || uncertain || review ? `${label}，查看原因` : label, path);
      status.disabled = !(failed || uncertain || review);
      status.dataset.state = activity;
      if (failed) status.setAttribute("aria-expanded", "false");
      else status.removeAttribute("aria-expanded");
    } else {
      status.textContent = label;
      if (["complete", "failed", "stopped", "waiting", "uncertain"].includes(operationActivity(event.status))) {
        updateRoleReasoning(card);
      }
    }
    const detail = card.querySelector("[data-process-card-detail]");
    let detailText = event.detail && !/(?:正在运行|正在处理)/.test(event.detail) ? event.detail : event.summary;
    for (const [name, label] of Object.entries(runtimeToolLabels)) {
      if (name.includes("_") || name.includes(".")) detailText = detailText.split(name).join(label);
    }
    detail.textContent = detailText;
    if (kind === "agent" && /正在处理本轮分工/.test(detail.textContent)) detail.textContent = "";
    if (kind === "tool" && card.activityContext && operationActivity(event.status) === "complete") {
      const { offset, limit } = card.activityContext;
      detail.textContent = Number.isInteger(offset) && Number.isInteger(limit)
        ? `请求范围：第${offset + 1}至${offset + limit}项` : "读取完成";
      detail.hidden = false;
    } else detail.hidden = kind === "tool" || !detail.textContent;

    parent.parentElement.hidden = false;
  };
  const renderCollaboration = (playback) => {
    const host = playback.collaboration;
    if (!host) return;
    const runs = [...playback.agentCardMap.values()].map(card => ({
      role: card.querySelector("[data-process-card-title]").textContent,
      status: operationActivity(card.dataset.status), card,
    }));
    const terminal = playback.panel.dataset.terminal === "true";
    const signature = JSON.stringify([terminal, runs.map(({role,status}) => [role,status]), playback.handoffs || []]);
    if (host.dataset.snapshot === signature) return;
    host.dataset.snapshot = signature;
    renderWorkflow(host, runs, presetStages, terminal, ({card}) => {
      playback.details.open = true;
      card.scrollIntoView({block:"nearest", behavior:matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth"});
      const heading=card.querySelector("[data-process-card-title]");
      heading.tabIndex=-1; heading.focus({preventScroll:true});
    }, playback.handoffs || []);
  };
  const appendProcessTimeline = (playback, projection) => {
    if (!projection.showTimeline) return;
    const phase = projection.type === "agent_run"
      ? projection.timelineLabel.replace(/^(?:已完成|未完成|正在)/, "").replace(/[。.]$/, "") : "";
    const existing = phase && [...playback.events.children].find(item => item.dataset.phase === phase);
    const item = existing || document.createElement("li");
    item.dataset.status = projection.status;
    item.dataset.runtimeFamily = projection.family;
    if (phase) item.dataset.phase = phase;
    item.textContent = phase ? `${phase}：${runtimeStatusLabel(projection.status)}` : projection.timelineLabel;
    if (!existing) playback.events.append(item);
  };
  const appendRuntimeProjection = (playback, event) => {
    if (event.type === "workflow.handoff") {
      const handoff = event.handoff;
      if (handoff?.id && handoff.from && handoff.to) {
        playback.handoffs ||= [];
        if (!playback.handoffs.some(item => item.id === handoff.id)) playback.handoffs.push({
          ...handoff,
          label: handoff.kind === "return" ? `需修订：${handoff.label || "补充验证后继续"}` : handoff.label || "交接",
          active: ["started", "running"].includes(event.status),
          activeUntil: (Date.parse(event.createdAt || "") || 0) + 7200,
        });
        renderCollaboration(playback);
        if (handoff.kind === "return") {
          playback.state.textContent = `${handoff.from}提出修订意见，交给${handoff.to}继续处理`;
          setRuntimeLiveStatus(playback.state.textContent);
        }
      }
      return;
    }
    const projection = projectRuntimeEvent(event);
    if (!projection) return;
    if (projection.scope === "main_agent" && playback.runtimeScope !== "main_agent") {
      playback.runtimeScope = "main_agent";
      setMotionText(playback.summaryLabel, "正在回复");
      playback.panel.hidden = false;
      playback.events.replaceChildren();
    }
    const legacyBoilerplate = ["request", "routing", "answer", "terminal"].includes(projection.type);
    const hasProcessDetail = projection.family === "tool"
      || projection.family === "compaction"
      || projection.family === "recovery"
      || (!legacyBoilerplate && playback.runtimeScope !== "main_agent" && ["workflow", "agent", "turn", "step"].includes(projection.family));
    if (hasProcessDetail) { playback.panel.hidden = false; playback.panel.dataset.hasDetails = "true"; }
    if (!legacyBoilerplate) appendProcessTimeline(playback, projection);
    if (projection.family === "agent" && projection.role !== "MainAgent" && projection.scope !== "main_agent") {
      updateProcessCard(
        playback.agentCardMap,
        playback.agentCards,
        projection.agentKey || projection.role,
        projection.role || "Agent",
        projection,
        "agent",
      );
      renderCollaboration(playback);
    }
    if (projection.family === "tool") {
      const roleCard = playback.agentCardMap.get(projection.agentKey);
      const roleTitle = roleCard?.querySelector("[data-process-card-title]")?.textContent;
      const title = roleTitle && projection.toolLabel !== "研究模块" ? `${roleTitle}：${projection.toolLabel}` : projection.toolLabel;
      const groupKey = JSON.stringify([projection.agentKey, projection.toolLabel]);
      let group = playback.toolGroupMap.get(groupKey);
      if (!group) {
        group = createProcessToolGroup(title, { progress: projection.type === "host_module" });
        playback.toolGroupMap.set(groupKey, group);
        playback.toolCards.append(group.element);
      }
      updateProcessCard(playback.toolCardMap, group.calls, projection.toolKey,
        projection.toolLabel, projection, "tool");
      group.refresh();
      playback.toolCards.parentElement.hidden = false;
    }
    if (projection.family === "block" && projection.scope === "main_agent" && projection.blockType) {
      if (projection.type === "assistant.block_started") {
        ensureLiveBlock(playback.liveAssistant, projection, projection.blockType);
      } else if (projection.type === "assistant.block_completed") {
        const block = ensureLiveBlock(playback.liveAssistant, projection, projection.blockType);
        const completedText = runtimeDeltaText(projection.completedBlock?.text, projection.blockType === "reasoning" ? runtimeReasoningTextLimit : runtimeAssistantTextLimit);
        if (block && completedText && !block.text) {
          block.text = completedText;
          if (block.type === "reasoning") block.disclosure.update(liveReasoningText(playback.liveAssistant), false);
          else block.element.textContent = withoutFactReferences(block.text);
          playback.liveAssistant.article.hidden = false;
        }
        if (projection.blockType === "reasoning") settleLiveReasoning(playback.liveAssistant, projection);
      }
    }
    if (projection.assistantDelta && projection.scope === "main_agent") {
      settleLiveReasoning(playback.liveAssistant);
      updateLiveBlock(playback.liveAssistant, projection, "text", projection.assistantDelta);
    }
    if (projection.showReasoning && projection.reasoningDelta) {
      if (projection.scope === "main_agent") {
        updateLiveBlock(playback.liveAssistant, projection, "reasoning", projection.reasoningDelta);
        const block = ensureLiveBlock(playback.liveAssistant, projection, "reasoning");
        if (block?.notice && projection.reasoningTruncationNotice) {
          block.notice.textContent = projection.reasoningTruncationNotice;
          block.notice.hidden = false;
        }
      } else {
        const card = playback.agentCardMap.get(projection.agentKey);
        if (card?.reasoningHost) {
          let roleBlock = card.reasoningBlocks.get(runtimeBlockKey(projection, "reasoning"));
          if (!roleBlock) {
            roleBlock = { text: "" };
            card.reasoningBlocks.set(runtimeBlockKey(projection, "reasoning"), roleBlock);
          }
          roleBlock.text = appendRuntimeDelta(roleBlock.text, projection.reasoningDelta, runtimeReasoningTextLimit);
          updateRoleReasoning(card, true);
        }
      }
    }
    if (projection.usage) {
      playback.usage = projection.usage;
      const usage = projection.usage;
      const parts = [];
      if (usage.inputTokens !== null) parts.push(`输入${formatRuntimeTokens(usage.inputTokens)}`);
      if (usage.outputTokens !== null) parts.push(`输出${formatRuntimeTokens(usage.outputTokens)}`);
      if (usage.reasoningTokens !== null) parts.push(`思考${formatRuntimeTokens(usage.reasoningTokens)}`);
      if (usage.toolTokens !== null) parts.push(`工具${formatRuntimeTokens(usage.toolTokens)}`);
      if (usage.totalTokens !== null) parts.push(`合计${formatRuntimeTokens(usage.totalTokens)}`);
      if (usage.cachedTokens !== null) parts.push(`缓存${formatRuntimeTokens(usage.cachedTokens)}`);
      if (usage.calls !== null) parts.push(`调用${formatRuntimeTokens(usage.calls)}`);
      renderProcessUsage(playback.usageValue, usage);
      playback.usageValue.title = parts.join("，");

      playback.usageSection.hidden = false;
    }
    const orbState = runtimeOrbState(projection);
    playback.orb.setState(orbState);
    if (currentTask?.task_id === playback.taskId && submit.dataset.sending === "true") {
      assistantAvatar.setActivity(activityForEvent(projection));
    }
    playback.orb.element.hidden = false;
    playback.orb.setPaused(false);
    setMotionText(playback.summaryLabel, ACTIVITY_VISUALS[activityForEvent(projection)].label);
    playback.panel.hidden = false;
    if ((projection.family === "workflow" || projection.family === "recovery") && runtimeTerminalStatuses.has(projection.status)) {
      playback.outcome = projection.status;
    }
    if (projection.family === "recovery" && projection.status === "recovered") {
      playback.state.textContent = "进度已恢复，正在继续读取";
      setRuntimeLiveStatus("本轮进度已恢复，正在继续读取。");
    } else if (["reselecting", "revision_required", "unsupported", "partial", "needs_input", "excluded"].includes(projection.status)) {
      playback.state.textContent = projection.summary;
      setRuntimeLiveStatus(projection.summary);
    } else if (projection.status === "failed") {
      playback.state.textContent = `${projection.toolLabel || projection.role || "当前步骤"}未完成`;
      setRuntimeLiveStatus(projection.summary);
    } else if (projection.status === "cancelled" || projection.status === "interrupted") {
      playback.state.textContent = `${projection.toolLabel || projection.role || "当前步骤"}已取消`;
      setRuntimeLiveStatus(projection.summary);
    } else if (projection.status === "running" || projection.status === "started") {
      playback.state.textContent = projection.summary;
      setRuntimeLiveStatus(projection.summary);
    }
  };
  const finishProcessPlayback = (playback) => {
    const outcome = playback.outcome || "completed";
    const terminalCopy = {
      failed: "本轮处理未完成",
      cancelled: "本轮处理已取消",
      interrupted: "本轮处理已中断",
      stopped: "本轮处理已停止",
      needs_input: "等待补充信息",
      partial: "本轮部分完成",
    }[outcome] || "本轮处理已结束";
    playback.state.textContent = terminalCopy;
    playback.panel.dataset.terminal = "true";
    playback.panel.dataset.outcome = outcome;
    renderCollaboration(playback);
    if (currentTask?.task_id === playback.taskId && submit.dataset.sending === "true") {
      assistantAvatar.setActivity(outcome === "partial" ? "needs_input" : ["interrupted", "stopped"].includes(outcome) ? "cancelled" : outcome);
    }
    playback.orb.setPaused(true);
    playback.orb.element.hidden = true;
    playback.state.hidden = true;
    settleLiveReasoning(playback.liveAssistant);
    for (const card of playback.agentCardMap.values()) {
      updateRoleReasoning(card);
    }
    playback.details.open = false;
    setMotionText(playback.summaryLabel, "运行详情");
    playback.panel.querySelector(".process-detail-icon").hidden = false;
    if (playback.runtimeScope === "main_agent") {
      if (outcome === "completed" && !playback.panel.querySelector('[data-process-card="tool"]') && playback.agentCardMap.size === 0 && playback.events.childElementCount === 0) {
        playback.panel.hidden = !playback.usage;
        if (playback.usage) {
          playback.panel.dataset.usageOnly = "true";
          const usage = playback.usage;
          const count = value => value === null ? "未提供" : formatRuntimeTokens(value);
          playback.summaryLabel.textContent = `Token: 输入${count(usage.inputTokens)}　输出${count(usage.outputTokens)}　总计${count(usage.totalTokens)}`;
          // A token-only turn has no run steps to expand. Keep one static summary.
          playback.details.hidden = true;
          let usageSummary = playback.panel.querySelector(".process-usage-summary");
          if (!usageSummary) {
            usageSummary = document.createElement("p");
            usageSummary.className = "process-usage-summary";
            playback.panel.append(usageSummary);
          }
          usageSummary.textContent = playback.summaryLabel.textContent;
        }
      }
    }
    setRuntimeLiveStatus(terminalCopy);
  };
  const appendProcessEvents = (playback, rows, terminal = false) => {
    if (!rows?.length && !playback.pendingRows.size && !terminal) return;
    const followTail = stream.scrollHeight - stream.clientHeight - stream.scrollTop < 72;
    const drained = consumeRuntimeEventRows(playback, rows);
    playback.nextSeq = drained.nextSeq;
    playback.pendingRows = drained.pending;
    for (const event of drained.emitted) appendRuntimeProjection(playback, event);
    if (terminal && playback.pendingRows.size === 0) finishProcessPlayback(playback);
    else if (playback.nextSeq > 0 && !playback.panel.dataset.terminal) playback.state.textContent = "正在运行";
    if (!conversationScroll.refresh() && followTail) stream.scrollTop = stream.scrollHeight;
  };
  const startProcessPlayback = (taskId, requestId, { restore = false, onTerminal = null } = {}) => {
    const playback = appendProcessPanel();
    playback.liveAssistant = restore ? null : createLiveAssistantMessage();
    if (playback.liveAssistant) playback.panel.after(playback.liveAssistant.article);
    let stopped = false;
    let timer = 0;
    const poll = async () => {
      if (stopped) return;
      try {
        const payload = await request(processEventsPath(taskId, requestId, playback.nextSeq));
        if (stopped) return;
        if (playback.failures > 0) {
          playback.state.textContent = "进度连接已恢复，正在同步";
          setRuntimeLiveStatus("进度连接已恢复，正在同步。");
          playback.failures = 0;
        }
        appendProcessEvents(playback, payload.events, payload.terminal === true);
        if (payload.terminal === true && playback.pendingRows.size === 0) {
          await onTerminal?.();
          stopped = true;
          return;
        }
      } catch (error) {
        if (stopped) return;
        playback.failures += 1;
        playback.state.textContent = error.status === 404
          ? "正在等待本轮进度"
          : "进度连接暂时中断，正在恢复";
        playback.orb.setState("connecting");
        playback.orb.element.hidden = false;
        playback.orb.setPaused(false);
        assistantAvatar.setActivity(error.status === 404 ? "connecting" : "recovering");
        playback.summaryLabel.textContent = error.status === 404 ? "正在连接" : "正在恢复连接";
        setRuntimeLiveStatus(playback.state.textContent);
      }
      if (!stopped) timer = window.setTimeout(poll, 350);
    };
    void poll();
    return {
      ...playback,
      taskId,
      requestId,
      stop({ outcome } = {}) {
        if (!stopped && outcome && (!playback.panel.dataset.terminal || playback.outcome !== outcome)) {
          playback.outcome = outcome;
          finishProcessPlayback(playback);
        }
        stopped = true;
        window.clearTimeout(timer);
        // The scheduler releases detached canvases; mounted ones settle in place.
        playback.orb.setPaused(true);
        settleLiveReasoning(playback.liveAssistant);
        for (const card of playback.agentCardMap.values()) {
          updateRoleReasoning(card);
        }
      },
      restore,
    };
  };
  const publishModuleOperationCancel = (moduleName, operationId) => {
    const frame = moduleFrames.get(moduleName);
    if (!frame || !operationId) return;
    try {
      const FrameCustomEvent = frame.contentWindow?.CustomEvent;
      if (FrameCustomEvent) {
        frame.contentWindow.dispatchEvent(new FrameCustomEvent("optionhelper.module-operation-cancel", {
          detail: { module: moduleName, operation_id: operationId },
        }));
        return;
      }
    } catch {
      // A not-yet-loaded frame falls through to the controlled bridge message.
    }
    frame.contentWindow?.postMessage({
      type: "optionhelper.module-operation-cancel",
      module: moduleName,
      operation_id: operationId,
      bridge_nonce: frame.dataset.bridgeNonce,
    }, location.origin);
  };
  const cancelOperationRequest = async (taskId, operationId, { requestId = "", module = "" } = {}) => {
    if (!taskId || !operationId) return;
    if (activeConversation?.taskId === taskId && activeConversation.requestId === requestId) {
      submit.dataset.cancelRequested = "true";
      submit.disabled = true;
      submit.setAttribute("aria-label", "正在停止");
    }
    if (activeProcessPlayback?.taskId === taskId && activeProcessPlayback.requestId === requestId) {
      activeProcessPlayback.state.textContent = "正在停止";
    }
    if (activeOperationPolls.has(operationId)) cancellingOperations.add(operationId);
    wakeOperationPoll(operationId);
    try {
      await request(`/api/tasks/${encodeURIComponent(taskId)}/operations/${encodeURIComponent(operationId)}/cancel`, {
        method: "POST",
        body: safeJson({}),
      });
      wakeOperationPoll(operationId);
      if (module) publishModuleOperationCancel(module, operationId);
      clearWorkspaceStatus();
      setRuntimeLiveStatus("正在停止。");
    } catch (error) {
      cancellingOperations.delete(operationId);
      if (activeConversation?.taskId === taskId && activeConversation.requestId === requestId) {
        submit.dataset.cancelRequested = "false";
        syncComposerAvailability();
      }
      showWorkspaceStatus(error.message || "取消请求未完成，请稍后重试。", true);
    }
  };
  const cancelConversationRequest = async (taskId, requestId, operationId) => {
    if (!taskId || !requestId) return;
    if (!operationId) {
      if (activeConversation?.taskId === taskId && activeConversation.requestId === requestId) {
        activeConversation.cancelWhenAccepted = true;
        submit.dataset.cancelRequested = "true";
        submit.disabled = true;
        submit.setAttribute("aria-label", "正在停止");
      }
      return;
    }
    await cancelOperationRequest(taskId, operationId, { requestId });
  };
  const lastConversationRequestId = (messages) => {
    const last = [...(messages || [])].reverse().find((entry) => entry?.role === "assistant");
    const match = String(last?.message_id || "").match(/^request-(.+)-assistant$/);
    return match?.[1] || "";
  };
  const restoreLatestProcess = (task) => {
    const requestId = lastConversationRequestId(task?.messages);
    if (!requestId || currentTask?.task_id !== task.task_id) return;
    const responseMessage = [...stream.children].reverse().find(message =>
      message.matches(".message--assistant:not(.message--process):not(.message--streaming)"));
    activeProcessPlayback?.stop();
    activeProcessPlayback = startProcessPlayback(task.task_id, requestId, {
      restore: true,
    });
    if (responseMessage) stream.insertBefore(activeProcessPlayback.panel, responseMessage);
  };
  const newWorkspaceRequestId = () => globalThis.crypto?.randomUUID?.()
    || `chat-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  const conversationResponsePath = (taskId, requestId) => (
    `/api/tasks/${encodeURIComponent(taskId)}/conversation-requests/${encodeURIComponent(requestId)}`
  );
  const selectedModel = () => {
    const raw = document.querySelector("#workspace-model-picker")?.value || "";
    if (!raw) return null;
    try { return JSON.parse(raw); } catch { return null; }
  };
  const selectedModelSupportsImages = () => {
    const option = modelPicker?.selectedOptions?.[0];
    try {
      const modalities = JSON.parse(option?.dataset.inputModalities || '["text"]');
      return Array.isArray(modalities) && modalities.includes("image");
    } catch {
      return false;
    }
  };
  const explicitSelectedModel = () => (
    modelPicker?.dataset.userExplicitSelection === "true" ? selectedModel() : null
  );
  const sendConversation = (taskId, content, requestId, modelSelection, attachments = [], followupMode = "queue") => request(
    `/api/tasks/${encodeURIComponent(taskId)}/messages`,
    { method: "POST", body: safeJson({ content, attachments, model_selection: modelSelection, background: true, followup_mode: followupMode }), headers: { "X-Request-Id": requestId } },
  );
  const readOperationResult = async (taskId, operationId, onUpdate) => {
    let failures = 0;
    while (true) {
      try {
        return await request(`/api/tasks/${encodeURIComponent(taskId)}/operations/${encodeURIComponent(operationId)}/result`);
      } catch (error) {
        if ([401, 403, 404].includes(error.status)) throw error;
        failures += 1;
        onUpdate?.({ state: "recovering", message: "计算已完成，正在恢复结果读取。", recovery_attempts: failures });
        await new Promise((resolve) => window.setTimeout(resolve, Math.min(4_000, 500 * (2 ** Math.min(failures - 1, 3)))));
      }
    }
  };
  const readOperationFailure = async (taskId, operationId, operation) => {
    try {
      await request(`/api/tasks/${encodeURIComponent(taskId)}/operations/${encodeURIComponent(operationId)}/result`);
    } catch (source) {
      const sourceStatus = Number(source.status);
      if (!Number.isInteger(sourceStatus) || sourceStatus < 400) throw source;
      if ([401, 403, 404].includes(sourceStatus)) throw source;
      const body = source.body && typeof source.body === "object" ? source.body : {};
      const detail = [body.message || operation.message, body.next_step, body.error?.next_step]
        .filter(Boolean)
        .join(" ");
      const error = new Error(detail || "后台运行未完成。");
      error.status = sourceStatus;
      error.body = body;
      error.operationTerminal = true;
      error.operationState = operation.state;
      throw error;
    }
    const error = new Error(operation.message || "后台运行未完成。");
    error.status = operation.state === "failed" ? 500 : 409;
    error.body = {};
    error.operationTerminal = true;
    error.operationState = operation.state;
    throw error;
  };
  // Cancellation wakes status polling without pretending the worker has stopped.
  const cancellingOperations = new Set();
  const activeOperationPolls = new Set();
  const operationPollWaiters = new Map();
  const wakeOperationPoll = (operationId) => {
    for (const wake of operationPollWaiters.get(operationId) || []) wake();
  };
  const waitForOperationPoll = (operationId, delay) => new Promise((resolve) => {
    const waiters = operationPollWaiters.get(operationId) || new Set();
    operationPollWaiters.set(operationId, waiters);
    const wake = () => {
      window.clearTimeout(timer);
      waiters.delete(wake);
      if (!waiters.size) operationPollWaiters.delete(operationId);
      resolve();
    };
    const timer = window.setTimeout(wake, delay);
    waiters.add(wake);
  });
  const waitForOperation = async (taskId, operationId, onUpdate = null) => {
    let failures = 0;
    activeOperationPolls.add(operationId);
    if (activeConversation?.operationId === operationId && submit.dataset.cancelRequested === "true") {
      cancellingOperations.add(operationId);
    }
    try {
      while (true) {
        try {
          const { operation } = await request(`/api/tasks/${encodeURIComponent(taskId)}/operations/${encodeURIComponent(operationId)}?include_result=false`);
          failures = 0;
          onUpdate?.(operation);
          if (operation.state === "succeeded") return readOperationResult(taskId, operationId, onUpdate);
          if (["failed", "cancelled", "interrupted"].includes(operation.state)) {
            return readOperationFailure(taskId, operationId, operation);
          }
        } catch (error) {
          if (error.operationTerminal || [401, 403, 404].includes(error.status)) throw error;
          failures += 1;
          onUpdate?.({ state: "recovering", message: "状态连接暂时中断，正在恢复。", recovery_attempts: failures });
          await waitForOperationPoll(operationId, Math.min(4_000, 500 * (2 ** Math.min(failures - 1, 3))));
          continue;
        }
        await waitForOperationPoll(operationId, cancellingOperations.has(operationId) ? 100 : 750);
      }
    } finally {
      activeOperationPolls.delete(operationId);
      cancellingOperations.delete(operationId);
      wakeOperationPoll(operationId);
    }
  };
  const lookupConversationResponse = async (taskId, requestId) => {
    try {
      return (await request(conversationResponsePath(taskId, requestId))).response || null;
    } catch (error) {
      if (error.status === 404) return null;
      throw error;
    }
  };
  const submitConversation = async (taskId, content, requestId, modelSelection, attachments = [], onAccepted = null) => {
    const submitted = await sendConversation(taskId, content, requestId, modelSelection, attachments);
    const operationId = submitted.operation?.operation_id;
    if (!operationId) throw new Error("后台对话未返回操作标识。");
    await onAccepted?.(operationId);
    void loadTasks()
      .then(() => currentTask?.task_id === taskId ? loadCurrentTaskOperations(taskId) : null)
      .catch(() => {});
    return waitForOperation(taskId, operationId, (operation) => {
      if (activeConversation?.taskId === taskId && activeConversation.requestId === requestId) {
        activeConversation.operationId = operationId;
        activeConversation.state = operation.state;
      }
      if (currentTask?.task_id === taskId) {
        recordConversationOperation(operation);
        setRuntimeLiveStatus(operation.message || operationStates.get(operation.state) || "正在处理当前请求。");
      }
    });
  };
  const operationDetailText = (operation) => {
    const result = operation?.result && typeof operation.result === "object" ? operation.result : {};
    const resultStatus = String(result.status || "").trim().toLowerCase();
    const resultMessage = typeof result.message === "string" ? result.message : "";
    const operationMessage = typeof operation?.message === "string" ? operation.message : "";
    const primary = (operation?.state === "succeeded" && resultStatus && resultStatus !== "completed" ? resultMessage : "")
      || operationMessage
      || (activeOperationStates.has(operation?.state) ? "正在处理当前请求。" : "本次运行已结束。");
    const recovery = Number(operation?.recovery_attempts) > 0
      ? `已恢复${Number(operation.recovery_attempts)}次。`
      : "";
    const nextStep = operation?.state === "failed" ? String(result.next_step || operation?.next_step || "") : "";
    return [primary, recovery, nextStep].filter(Boolean).join(" ");
  };
  const renderTaskOperations = (operations = [], taskId = currentTask?.task_id) => {
    if (!operationList) return;
    if (!taskId) {
      operationList.innerHTML = '<p class="operation-empty">选择任务后查看运行状态。</p>';
      return;
    }
    const rows = prioritizedOperationRows(operations);
    if (!rows.length) {
      operationList.innerHTML = '<p class="operation-empty">当前任务暂无后台运行。</p>';
      return;
    }
    operationList.replaceChildren(...rows.map((operation) => {
      const card = document.createElement("article");
      card.className = "operation-item";
      card.dataset.state = String(operation.state || "");
      const heading = document.createElement("div");
      heading.className = "operation-item__heading";
      const name = document.createElement("strong");
      name.textContent = modules.get(operation.module) || (operation.kind === "conversation" ? "任务对话" : "后台任务");
      const state = document.createElement("span");
      state.className = "operation-item__state";
      const resultStatus = String(operation?.result?.status || "").trim().toLowerCase();
      state.textContent = operation.state === "succeeded" && operationOutcomeStates.has(resultStatus)
        ? operationOutcomeStates.get(resultStatus)
        : operationStates.get(operation.state) || "状态未知";
      setStatusIcon(state, state.textContent, operation.state === "succeeded" && resultStatus ? resultStatus : operation.state);
      heading.append(name, state);
      const detail = document.createElement("p");
      detail.textContent = operationDetailText(operation);
      card.append(heading, detail);
      if (operation.diagnostic_id) {
        const diagnostic = document.createElement("small");
        diagnostic.className = "operation-item__diagnostic";
        diagnostic.textContent = `诊断编号：${operation.diagnostic_id}`;
        card.append(diagnostic);
      }
      if (activeOperationStates.has(operation.state)) {
        const cancel = document.createElement("button");
        cancel.type = "button";
        cancel.className = "operation-item__cancel";
        setMessageActionIcon(cancel, operation.state === "cancel_requested" ? "正在取消" : "取消任务", "M6 6h12v12H6Z");
        cancel.disabled = operation.state === "cancel_requested";
        cancel.addEventListener("click", async () => {
          cancel.disabled = true;
          try {
            await cancelOperationRequest(taskId, operation.operation_id, { module: operation.module });
            await loadCurrentTaskOperations(taskId);
          } catch (error) {
            showWorkspaceStatus(error.message || "取消请求未完成。", true);
            cancel.disabled = false;
          }
        });
        card.append(cancel);
      }
      return card;
    }));
  };
  const loadCurrentTaskOperations = async (taskId) => {
    const loadRevision = ++operationHistoryLoadRevision;
    operationHistoryHydrationController?.abort();
    operationHistoryHydrationController = null;
    if (!taskId) { renderTaskOperations([], ""); return []; }
    const { operations = [] } = await request(`/api/tasks/${encodeURIComponent(taskId)}/operations?include_result=false`);
    if (loadRevision !== operationHistoryLoadRevision) return operations;
    if (currentTask?.task_id === taskId) {
      const latestConversation = operations.reduce((latest, operation) => (
        operation.kind === "conversation" && (!latest || operation.created_at > latest.created_at) ? operation : latest
      ), null);
      recordConversationOperation(latestConversation);
      renderTaskOperations(operations, taskId);
    }
    const controller = new AbortController();
    operationHistoryHydrationController = controller;
    void hydrateOperationHistory(taskId, operations, (ownedTaskId, operationId, options) => request(
      `/api/tasks/${encodeURIComponent(ownedTaskId)}/operations/${encodeURIComponent(operationId)}/result`,
      options,
    ), { signal: controller.signal }).then((hydrated) => {
      if (!controller.signal.aborted && currentTask?.task_id === taskId) renderTaskOperations(hydrated, taskId);
    }).finally(() => {
      if (operationHistoryHydrationController === controller) operationHistoryHydrationController = null;
    });
    return operations;
  };
  const resumePendingConversation = async (pending) => {
    if (!pending?.operationId || pending.taskId !== currentTask?.task_id) return;
    const key = `conversation:${pending.operationId}`;
    // Rebind the visible composer even when this task already has a poller.
    // A different task's cancellation flag must never disable its stop button.
    activeConversation = {
      taskId: pending.taskId,
      requestId: pending.requestId,
      operationId: pending.operationId,
      cancelWhenAccepted: false,
    };
    submit.dataset.cancelRequested = String(cancellingOperations.has(pending.operationId));
    setComposerSending(submit, true);
    if (reconnectingOperations.has(key)) return;
    reconnectingOperations.add(key);
    try {
      const response = await waitForOperation(pending.taskId, pending.operationId, (operation) => {
        if (activeConversation?.operationId === pending.operationId) activeConversation.state = operation.state;
        if (currentTask?.task_id === pending.taskId) {
          recordConversationOperation(operation);
          setRuntimeLiveStatus(operation.message || operationStates.get(operation.state) || "正在恢复后台对话。");
        }
      });
      settleConversationRequest(pending.taskId, pending.requestId);
      if (currentTask?.task_id === pending.taskId) {
        applyConversationStatus(response, status, taskState);
        await selectTask(pending.taskId, false);
      }
    } catch (error) {
      const recovered = await lookupConversationResponse(pending.taskId, pending.requestId).catch(() => null);
      const retryStatus = error.operationState === "failed"
        && (!recovered || conversationPlaybackOutcome(recovered) === "failed") ? "failed" : null;
      settleConversationRequest(pending.taskId, pending.requestId, { retryStatus });
      if (recovered) {
        if (currentTask?.task_id === pending.taskId) {
          applyConversationStatus(recovered, status, taskState);
          await selectTask(pending.taskId, false).catch(() => {});
        }
      } else {
        if (currentTask?.task_id === pending.taskId) showWorkspaceStatus(error.message || "后台对话未完成。", true);
      }
    } finally {
      if (activeConversation?.operationId === pending.operationId) activeConversation = null;
      reconnectingOperations.delete(key);
      if (currentTask?.task_id === pending.taskId && !conversationRequestIsActive(pendingConversationRequest)) {
        setComposerSending(submit, false);
      }
    }
  };
  const resumePendingReport = async (pending) => {
    if (!pending?.operationId || pending.taskId !== currentTask?.task_id) return;
    const key = `report:${pending.operationId}`;
    if (reconnectingOperations.has(key)) return;
    reconnectingOperations.add(key);
    try {
      const result = await waitForOperation(pending.taskId, pending.operationId, (operation) => {
        if (pendingReportRequest?.operationId === pending.operationId) pendingReportRequest.status = operation.state;
        if (currentTask?.task_id === pending.taskId) {
          showReportFeedback(operation.message || operationStates.get(operation.state) || "正在恢复报告生成。", false);
        }
      });
      settleReportRequest(pending.taskId, pending.requestId);
      if (currentTask?.task_id === pending.taskId) {
        if (result.status === "completed") {
          showReportFeedback("交付物处理完成。报告列表已更新。", false);
          autoPreviewGeneratedHtml(result);
        } else {
          showReportFeedback("报告暂未生成。请先完成当前任务的正式分析结果。", true);
        }
        await selectTask(pending.taskId, false);
      }
    } catch (error) {
      settleReportRequest(pending.taskId, pending.requestId);
      if (currentTask?.task_id === pending.taskId) showReportFeedback(reportFailureMessage(error), true);
    } finally {
      reconnectingOperations.delete(key);
      syncReportActions();
    }
  };
  const resumeTransientOperations = () => {
    if (pendingConversationRequest?.operationId && pendingConversationRequest.status !== "failed") {
      void resumePendingConversation({ ...pendingConversationRequest });
    }
    if (pendingReportRequest?.operationId) void resumePendingReport({ ...pendingReportRequest });
  };
  const syncReportActions = () => {
    const hasTask = Boolean(currentTask?.task_id);
    reportActions?.querySelectorAll("[data-report-kind]").forEach((button) => {
      const kind = button.dataset.reportKind;
      const permitted = button.dataset.permitted !== "false";
      button.disabled = !hasTask || !permitted;
      button.hidden = !permitted;
      if (!permitted) button.removeAttribute("aria-describedby");
      else button.setAttribute("aria-describedby", "report-feedback");
      button.title = !hasTask
        ? "请先选择任务"
        : kind === "report" ? "生成详细报告" : kind === "quote" ? "生成参考报价" : "生成简单报告";
    });
  };
  const autoPreviewGeneratedHtml = (result) => {
    const raw = String(result?.preview_url || "").trim();
    if (!raw) return false;
    let target;
    try { target = new URL(raw, location.origin); } catch { return false; }
    if (target.origin !== location.origin
      || !target.pathname.startsWith("/api/reports/")
      || !target.pathname.includes("/artifacts/")
      || !target.pathname.toLowerCase().endsWith(".html")) return false;
    return Boolean(window.open(target.href, "_blank", "noopener"));
  };

  const transientKey = (taskId = currentTask?.task_id || "new") => `${transientPrefix}.${taskId}`;
  const readTransient = (taskId) => {
    try { return JSON.parse(sessionStorage.getItem(transientKey(taskId)) || "{}"); }
    catch { return {}; }
  };
  const migrateTransient = (fromTaskId, taskId) => {
    const state = readTransient(fromTaskId);
    if (!Object.keys(state).length) return;
    try {
      sessionStorage.setItem(transientKey(taskId), JSON.stringify(state));
      sessionStorage.removeItem(transientKey(fromTaskId));
    } catch { /* Tab state is optional. */ }
  };
  const updateTransient = (taskId, updates) => {
    const state = { ...readTransient(taskId), ...updates };
    try { sessionStorage.setItem(transientKey(taskId), JSON.stringify(state)); } catch { /* Tab state is optional. */ }
    return state;
  };
  const acceptConversationRequest = (taskId, requestId, operationId) => {
    const pending = pendingConversationRequest?.taskId === taskId && pendingConversationRequest.requestId === requestId
      ? pendingConversationRequest : readTransient(taskId).pendingConversation;
    if (!pending || pending.requestId !== requestId) return;
    const accepted = { ...pending, operationId, status: "accepted" };
    updateTransient(taskId, { pendingConversation: accepted });
    if (currentTask?.task_id === taskId) pendingConversationRequest = accepted;
  };
  const settleConversationRequest = (taskId, requestId, { draft, retryStatus = null } = {}) => {
    const state = readTransient(taskId);
    const pending = state.pendingConversation;
    if (pending?.taskId !== taskId || pending?.requestId !== requestId) return;
    const livePending = pendingConversationRequest?.taskId === taskId
      && pendingConversationRequest.requestId === requestId
      ? pendingConversationRequest
      : pending;
    const retry = retryStatus ? { ...livePending, status: retryStatus } : null;
    updateTransient(taskId, {
      draft: draft ?? state.draft ?? "",
      pendingConversation: retry,
    });
    if (currentTask?.task_id === taskId && pendingConversationRequest?.taskId === taskId
      && pendingConversationRequest.requestId === requestId) {
      pendingConversationRequest = retry;
    }
  };
  const settleReportRequest = (taskId, requestId, { keepPending = false } = {}) => {
    const state = readTransient(taskId);
    const pending = state.pendingReport;
    if (pending?.taskId !== taskId || pending?.requestId !== requestId) return;
    updateTransient(taskId, {
      pendingReport: keepPending ? pending : null,
    });
    if (currentTask?.task_id === taskId && pendingReportRequest?.taskId === taskId
      && pendingReportRequest.requestId === requestId) {
      pendingReportRequest = keepPending ? pendingReportRequest : null;
    }
  };
  const saveTransient = () => {
    const previous = readTransient();
    const deferred = deferredConversation.hasPending(currentTask?.task_id);
    const maxScroll = Math.max(0, stream.scrollHeight - stream.clientHeight);
    const scrollRatio = maxScroll > 0 ? stream.scrollTop / maxScroll : 0;
    const atBottom = maxScroll > 0 && maxScroll - stream.scrollTop <= 2;
    const state = {
      ...previous,
      draft: input.value,
      chatScrollTop: currentMode === "chat" ? stream.scrollTop : (previous.chatScrollTop || 0),
      deskScrollTop: currentMode === "desk" && !deferred ? stream.scrollTop : (previous.deskScrollTop || 0),
      chatScrollRatio: currentMode === "chat" ? scrollRatio : (previous.chatScrollRatio || 0),
      deskScrollRatio: currentMode === "desk" && !deferred ? scrollRatio : (previous.deskScrollRatio || 0),
      chatAtBottom: currentMode === "chat" ? atBottom : Boolean(previous.chatAtBottom),
      deskAtBottom: currentMode === "desk" && !deferred ? atBottom : Boolean(previous.deskAtBottom),
      assistantOpen,
      pendingConversation: pendingConversationRequest?.taskId === currentTask?.task_id
        ? pendingConversationRequest
        : null,
      pendingReport: pendingReportRequest?.taskId === currentTask?.task_id
        ? pendingReportRequest
        : null,
    };
    try { sessionStorage.setItem(transientKey(), JSON.stringify(state)); } catch { /* Tab state is optional. */ }
    return state;
  };

  const setAssistantOpen = (open, { focus = false, persist = true } = {}) => {
    if (focus) modeMotion.stop();
    assistantOpen = Boolean(open);
    const visibleInDesk = currentMode === "desk" && assistantOpen;
    const revealed = visibleInDesk && deferredConversation.reveal(currentTask?.task_id);
    assistant.classList.toggle("is-open", visibleInDesk);
    assistantToggle.setAttribute("aria-expanded", String(visibleInDesk));
    assistantAvatar.setActive(currentMode === "desk" && !visibleInDesk);
    const hiddenInDesk = currentMode === "desk" && assistantDesktopQuery.matches && !assistantOpen;
    assistantPanel.setAttribute("aria-hidden", String(hiddenInDesk));
    assistantPanel.inert = hiddenInDesk;
    if (revealed) stream.scrollTop = Number(readTransient().deskScrollTop) || 0;
    if (focus && visibleInDesk) {
      input.focus({ preventScroll: true });
      if (submit.dataset.sending === "true") {
        const openingTaskId = currentTask?.task_id;
        window.requestAnimationFrame(() => {
          if (currentMode === "desk" && assistantOpen && currentTask?.task_id === openingTaskId
              && submit.dataset.sending === "true") stream.scrollTop = stream.scrollHeight;
        });
      }
    }
    if (persist) saveTransient();
  };

  assistantDesktopQuery.addEventListener("change", () => {
    modeMotion.stop();
    setAssistantOpen(assistantOpen, { persist: false });
    syncComposerClearance();
  });

  const restoreTransient = () => {
    const state = readTransient();
    input.value = state.draft || "";
    syncComposerInputHeight();
    const pending = state.pendingConversation || (state.queuedConversations || []).find(item => item.operationId);
    if (pending && !state.pendingConversation) updateTransient(pending.taskId, { pendingConversation: pending });
    pendingConversationRequest = pending
      && pending.taskId === currentTask?.task_id
      && typeof pending.requestId === "string"
      && typeof pending.content === "string"
      ? pending
      : null;
    setComposerSending(submit, conversationRequestIsActive(pendingConversationRequest));
    if (pendingConversationRequest && pending.status !== "failed" && (activeProcessPlayback?.taskId !== pending.taskId
        || activeProcessPlayback?.requestId !== pending.requestId)) {
      activeProcessPlayback?.stop();
      activeProcessPlayback?.panel.remove();
      const alreadyStored = (currentTask.messages || []).some(message => message.message_id === `request-${pending.requestId}-user`);
      if (!alreadyStored) appendPendingMessage(pending.content, pending.attachments || []);
      activeProcessPlayback = startProcessPlayback(
        pendingConversationRequest.taskId,
        pendingConversationRequest.requestId,
        {
          // A navigation can happen before POST returns its operation id.
          // Recover the durable response by request id without sending another turn.
          onTerminal: pending.operationId ? null : async () => {
            const response = await lookupConversationResponse(pending.taskId, pending.requestId);
            if (!response) throw new Error("正在同步已完成的回答。");
            settleConversationRequest(pending.taskId, pending.requestId);
            if (currentTask?.task_id === pending.taskId) {
              applyConversationStatus(response, status, taskState);
              await selectTask(pending.taskId, false);
            }
          },
        },
      );
    }
    const pendingReport = state.pendingReport;
    pendingReportRequest = pendingReport
      && pendingReport.taskId === currentTask?.task_id
      && typeof pendingReport.requestId === "string"
      && typeof pendingReport.kind === "string"
      ? pendingReport
      : null;
    assistantOpen = Boolean(state.assistantOpen);
    setAssistantOpen(assistantOpen, { persist: false });
    requestAnimationFrame(() => {
      stream.scrollTop = Number(currentMode === "desk" ? state.deskScrollTop : state.chatScrollTop) || 0;
    });
    resumeTransientOperations();
    renderFollowups();
    for (const item of state.queuedConversations || []) if (item.operationId) void watchFollowup(item);
  };

  const updateFollowup = (item, remove = false) => {
    const state = readTransient(item.taskId);
    const rows = [...(state.queuedConversations || [])];
    const index = rows.findIndex(row => row.requestId === item.requestId);
    if (remove) { if (index >= 0) rows.splice(index, 1); }
    else if (index >= 0) rows[index] = item;
    else rows.push(item);
    updateTransient(item.taskId, { queuedConversations: rows });
    if (currentTask?.task_id === item.taskId) { renderFollowups(); syncComposerAvailability(); }
  };
  const prioritizeFollowup = async (item) => {
    const response = await request(`/api/tasks/${encodeURIComponent(item.taskId)}/operations/${encodeURIComponent(item.operationId)}/prioritize`, {
      method: "POST", body: "{}",
    });
    const latest = (readTransient(item.taskId).queuedConversations || []).find(row => row.requestId === item.requestId);
    if (latest) updateFollowup({ ...latest, mode: "steer", state: response.operation.state });
  };
  const seenFollowupMotion = new Set();
  const renderFollowups = () => {
    const rows = readTransient().queuedConversations || [];
    followupQueue.hidden = rows.length === 0;
    followupQueue.replaceChildren(...rows.map(item => {
      const row = document.createElement("div");
      row.className = "composer-followup-row";
      const text = document.createElement("span");
      const label = item.state === "uncertain" ? "接收未确认" : operationStates.get(item.state) || "排队中";
      const badge = document.createElement("span");
      badge.className = "composer-followup-state";
      badge.dataset.state = operationActivity(item.state);
      badge.textContent = item.mode === "steer" && item.state === "queued" ? "优先执行" : label;
      text.className = "composer-followup-content";
      text.textContent = item.content;
      text.title = item.content;
      const button = document.createElement("button");
      button.type = "button";
      const actionLabel = item.operationId ? "取消" : "重试";
      setMessageActionIcon(button, `${actionLabel}追加消息：${item.content}`,
        item.operationId ? "M6 6l12 12M18 6L6 18" : "M3 11a9 9 0 1 1 3 7M3 4v7h7");
      button.disabled = !item.operationId && item.state !== "uncertain";
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          if (item.operationId) await cancelOperationRequest(item.taskId, item.operationId, { requestId: item.requestId });
          else await acceptFollowup(item);
        } catch (error) {
          if (currentTask?.task_id === item.taskId) showWorkspaceStatus(error.message || `${actionLabel}未完成，请重试。`, true);
        } finally { button.disabled = false; }
      });
      row.append(badge, text);
      if (item.operationId && item.state === "queued" && item.mode !== "steer") {
        const steer = document.createElement("button");
        steer.type = "button";
        steer.dataset.prioritizeFollowup = "true";
        setMessageActionIcon(steer, `立即引导：${item.content}`, "M5 20v-8a5 5 0 0 1 5-5h9M15 3l4 4-4 4");
        steer.addEventListener("click", async () => {
          steer.disabled = true;
          try { await prioritizeFollowup(item); }
          catch (error) { showWorkspaceStatus(error.message || "未能优先执行，请重试。", true); }
          finally { steer.disabled = false; syncComposerAvailability(); }
        });
        row.append(steer);
      }
      row.append(button);
      const motionKey = `${item.taskId}:${item.requestId}`;
      if (!seenFollowupMotion.has(motionKey)) {
        seenFollowupMotion.add(motionKey);
        requestAnimationFrame(() => { animateSurface(row); animateSurface(badge, "number"); });
      }
      return row;
    }));
  };
  const watchFollowup = async (item) => {
    if (watchingFollowups.has(item.operationId)) return;
    watchingFollowups.add(item.operationId);
    try {
      await waitForOperation(item.taskId, item.operationId, operation => {
        const latest = (readTransient(item.taskId).queuedConversations || []).find(row => row.requestId === item.requestId);
        item = { ...(latest || item), state: operation.state };
        updateFollowup(item);
      });
    } catch (error) {
      if (currentTask?.task_id === item.taskId && item.state !== "cancelled") {
        showWorkspaceStatus(error.message || "追加消息未完成，可在当前会话继续。", true);
      }
    } finally {
      watchingFollowups.delete(item.operationId);
      updateFollowup(item, true);
      settleConversationRequest(item.taskId, item.requestId);
      if (currentTask?.task_id === item.taskId) await selectTask(item.taskId, false).catch(() => {});
    }
  };
  const acceptFollowup = async (item) => {
    try {
      const response = await sendConversation(item.taskId, item.content, item.requestId, item.modelSelection, [], item.mode);
      const operationId = response.operation?.operation_id;
      if (!operationId) throw new Error("尚未确认后台接收，请重试同一条消息。");
      item = { ...item, operationId, state: response.operation.state };
      updateFollowup(item);
      if (currentTask?.task_id === item.taskId && input.value.trim() === item.content) {
        input.value = "";
        syncComposerInputHeight();
        saveTransient();
      }
      void watchFollowup(item);
    } catch (error) {
      updateFollowup({ ...item, state: "uncertain" });
      if (currentTask?.task_id === item.taskId) showWorkspaceStatus("追加消息接收未确认，点击队列中的重试可核对同一请求。", true);
    }
  };
  const queueFollowup = async (mode = "queue") => {
    if (followupSubmitting || !currentTask) return;
    if (mode === "steer" && !input.value.trim()) {
      const queued = (readTransient().queuedConversations || []).find(item => item.operationId && item.state === "queued" && item.mode !== "steer");
      if (!queued) return;
      followupSubmitting = true;
      syncComposerAvailability();
      try { await prioritizeFollowup(queued); }
      catch (error) { showWorkspaceStatus(error.message || "未能优先执行，请重试。", true); }
      finally { followupSubmitting = false; syncComposerAvailability(); }
      return;
    }
    if (!input.value.trim() || !selectedModel()) return;
    followupSubmitting = true;
    syncComposerAvailability();
    const unresolved = (readTransient().queuedConversations || []).find(item => item.state === "uncertain" && item.content === input.value.trim() && item.mode === mode);
    const item = unresolved || { taskId: currentTask.task_id, requestId: newWorkspaceRequestId(), content: input.value.trim(),
      modelSelection: selectedModel(), mode, state: "submitting" };
    try { await researchControls.whenSettled(); updateFollowup(item); await acceptFollowup(item); }
    catch (error) { showWorkspaceStatus(error.message || "预设未保存，请重试。", true); }
    finally { followupSubmitting = false; syncComposerAvailability(); }
  };
  for (const button of followupButtons) button.addEventListener("click", () => { void queueFollowup(button.dataset.followupMode); });

  const placeConversation = () => {
    input.placeholder = defaultInputPlaceholder;
    if (currentMode === "desk") {
      if (stream.parentElement !== assistantTranscript) assistantTranscript.append(stream);
    } else {
      if (stream.parentElement !== chatScrollStage) chatScrollStage.append(stream);
    }
    setAssistantOpen(assistantOpen, { persist: false });
    syncComposerClearance();
  };

  const workspaceHistory = createWorkspaceHistory();
  const setTaskLocation = (module = currentModule) => workspaceHistory.replace({
    mode: currentMode, taskId: currentTask?.task_id, module,
  });
  const syncReportSurface = (mode) => {
    const desk = mode === "desk";
    const reportToggle = shell.querySelector("[data-report-toggle]");
    const panel = shell.querySelector("#task-context");
    const openLabel = desk ? "打开当前任务报告" : "打开任务与交付";
    const closeLabel = desk ? "收起当前任务报告" : "收起任务与交付";
    if (reportToggle) {
      reportToggle.dataset.openLabel = openLabel;
      reportToggle.dataset.closeLabel = closeLabel;
      const label = shell.dataset.reportOpen === "true" ? closeLabel : openLabel;
      reportToggle.setAttribute("aria-label", label);
      reportToggle.setAttribute("title", label);
      const accessibleText = reportToggle.querySelector(".sr-only");
      if (accessibleText) accessibleText.textContent = label;
    }
    if (panel) panel.setAttribute("aria-label", desk ? "当前任务报告" : "任务与交付");
    const kicker = panel?.querySelector("[data-report-panel-kicker]");
    const heading = panel?.querySelector("[data-report-panel-title]");
    const close = panel?.querySelector("[data-report-close]");
    const operations = panel?.querySelector("[data-report-task-operations]");
    const copy = panel?.querySelector("[data-report-panel-copy]");
    if (kicker) kicker.textContent = desk ? "报告" : "当前任务";
    if (heading) heading.textContent = desk ? "当前任务报告" : "任务与交付";
    if (close) close.setAttribute("aria-label", closeLabel);
    if (operations) {
      operations.hidden = desk;
      operations.inert = desk;
    }
    if (copy) {
      copy.textContent = desk
        ? "交付保存在当前设备，可按需预览、下载或切换格式。"
        : "运行状态与交付物均绑定当前任务。结果状态未知时不会自动重算。";
    }
  };
  const applyMode = async (mode, { updateHistory = true, restoreStartup = false } = {}) => {
    taskTransition.cancel();
    if (!restoreStartup) ++modeInteractionRevision;
    activeModeTransition?.dispose();
    const nextMode = mode === "desk" ? "desk" : "chat";
    const state = restoringScroll ? readTransient() : saveTransient();
    const revision = ++modeSwitchRevision;
    const transition = createTransitionScope();
    activeModeTransition = transition;
    const isCurrentTransition = () => (
      activeModeTransition === transition && transition.isActive() && revision === modeSwitchRevision
    );
    const releaseTransition = () => {
      transition.dispose();
      if (activeModeTransition === transition) activeModeTransition = null;
    };
    restoringScroll = true;
    const previousMode = currentMode;
    const enteringDeskFromChat = previousMode === "chat" && nextMode === "desk";
    const movingFrom = previousMode !== nextMode ? modeMotion.capture(previousMode) : null;
    shell.dataset.assistantSwitching = "false";
    if (enteringDeskFromChat) {
      // Chat renders this same region as its in-flow composer. Desk turns it
      // into a floating assistant panel, so never carry a hidden Chat state
      // into an open Desk drawer or let the in-flow composer repaint mid-swap.
      setAssistantOpen(false, { persist: false });
      shell.dataset.assistantSwitching = "true";
    }
    currentMode = nextMode;
    if (currentMode === "chat") deferredConversation.reveal(currentTask?.task_id);
    if (previousMode !== currentMode) clearWorkspaceStatus();
    shell.dataset.switching = "true";
    shell.dataset.mode = currentMode;
    syncReportSurface(currentMode);
    document.title = currentMode === "desk" ? "OptDesk | OptionHelper" : "OptChat | OptionHelper";
    const deskSurface = document.querySelector("#desk-surface");
    chatSurface.inert = currentMode !== "chat";
    deskSurface.inert = currentMode !== "desk";
    chatSurface.setAttribute("aria-hidden", String(chatSurface.inert));
    deskSurface.setAttribute("aria-hidden", String(deskSurface.inert));
    if (nextMode !== "desk") activateFrame(null);
    document.querySelectorAll("button[data-mode]").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.mode === currentMode)));
    placeConversation();
    if (movingFrom && modeMotion.play(movingFrom, nextMode)) shell.dataset.assistantSwitching = "false";
    if (updateHistory) setTaskLocation();
    if (nextMode === "desk" && currentTask) await mountModule(currentModule, false);
    if (!isCurrentTransition()) return;
    const desiredScrollTop = Number(currentMode === "desk" ? state.deskScrollTop : state.chatScrollTop) || 0;
    const desiredScrollRatio = Number(currentMode === "desk" ? state.deskScrollRatio : state.chatScrollRatio);
    const desiredAtBottom = Boolean(currentMode === "desk" ? state.deskAtBottom : state.chatAtBottom);
    const targetSurface = currentMode === "desk" ? document.querySelector("#desk-surface") : chatSurface;
    const restoreModeScroll = () => {
      const maxScroll = Math.max(0, stream.scrollHeight - stream.clientHeight);
      stream.scrollTop = desiredAtBottom
        ? maxScroll
        : Number.isFinite(desiredScrollRatio) ? desiredScrollRatio * maxScroll : desiredScrollTop;
    };
    const finishModeScroll = () => {
      if (!isCurrentTransition()) {
        releaseTransition();
        return;
      }
      releaseTransition();
      restoreModeScroll();
      restoringScroll = false;
      saveTransient();
      shell.dataset.switching = "false";
      shell.dataset.assistantSwitching = "false";
      conversationOutline.refresh();
    };
    transition.frame(() => {
      if (!isCurrentTransition()) return;
      restoreModeScroll();
      transition.frame(() => {
        if (!isCurrentTransition()) return;
        restoreModeScroll();
        const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
        if (previousMode === currentMode || reducedMotion) {
          finishModeScroll();
          return;
        }
        const onTransitionEnd = (event) => {
          if (event.target !== targetSurface || event.propertyName !== "transform") return;
          finishModeScroll();
        };
        transition.listen(targetSurface, "transitionend", onTransitionEnd);
        // WebKit can suppress transitionend when a surface becomes inert while
        // its sibling is mounting an iframe.  The fallback closes the same
        // transition state without changing geometry or forcing a repaint.
        transition.delay(finishModeScroll, 640);
      });
    });
  };

  async function createTask(subject = "新建研究任务") {
    const { task } = await request("/api/tasks", { method: "POST", body: safeJson({ subject }) });
    return task;
  }

  const taskListSnapshots = new WeakMap();
  const pendingTaskPins = new Set();
  async function toggleTaskPinned(task) {
    if (pendingTaskPins.has(task.task_id)) return;
    pendingTaskPins.add(task.task_id);
    try {
      await request(`/api/tasks/${encodeURIComponent(task.task_id)}/pin`, {
        method: "POST", body: safeJson({ pinned: task.pinned !== true }),
      });
      await loadTasks();
      const selected = taskLists.find(list => !list.closest("[hidden], [inert]"));
      Array.from(selected?.querySelectorAll(".task-item") || [])
        .find(button => button.dataset.taskId === task.task_id)?.focus({ preventScroll: true });
    } catch (error) {
      showWorkspaceStatus(error.message, true);
    } finally {
      pendingTaskPins.delete(task.task_id);
    }
  }

  let taskActivitySummaries = [];
  let showingArchived = false;
  let taskListRevision = 0;
  const archiveToggles = shell.querySelectorAll("[data-archive-toggle]");
  const pendingArchives = new Set();

  function showTaskArchive(archived) {
    if (showingArchived === archived) return;
    showingArchived = archived;
    shell.querySelector("[data-recent-label]").hidden = archived;
    shell.querySelector(".rail-archive-back").hidden = !archived;
    shell.querySelector("[data-mobile-task-title]").textContent = archived ? "归档任务" : "最近任务";
    for (const toggle of archiveToggles) {
      const label = toggle.querySelector("span");
      if (label) label.textContent = archived ? "返回最近任务" : "归档任务";
    }
    renderLoadedTasks(taskActivitySummaries);
    taskLists.forEach(list => { list.scrollTop = 0; });
  }

  for (const toggle of archiveToggles) {
    toggle.addEventListener("click", () => {
      showTaskArchive(!showingArchived);
      if (toggle.closest(".mobile-task-drawer")) return;
      const target = showingArchived ? ".rail-archive-back" : "#rail-task-list [data-task-id]";
      (shell.querySelector(target) || shell.querySelector("[data-account-menu-toggle]"))?.focus({ preventScroll: true });
    });
  }

  async function toggleTaskArchive(task) {
    const taskId = task.task_id;
    const archived = task.archived !== true;
    if (pendingArchives.has(taskId)) return;
    if (archived && (submittingTasks.has(taskId) || task.active_operations?.length)) {
      showWorkspaceStatus("请等待任务运行结束后再归档。", true);
      return;
    }
    pendingArchives.add(taskId);
    try {
      const { task: saved } = await request(`/api/tasks/${encodeURIComponent(taskId)}/archive`, {
        method: "POST", body: safeJson({ archived }),
      });
      if (saved?.task_id !== taskId || saved.archived !== archived) throw new Error("任务列表未更新，请重试。");
      // Only move the list entry. Leave open drafts, module frames and report ownership intact.
      ++taskListRevision;
      taskActivitySummaries = taskActivitySummaries.map(item => item.task_id === taskId ? { ...item, archived } : item);
      if (currentTask?.task_id === taskId) currentTask.archived = archived;
      if (showingArchived && !taskActivitySummaries.some(item => item.archived)) showTaskArchive(false);
      else renderLoadedTasks(taskActivitySummaries);
      showWorkspaceStatus(archived ? "已移至归档任务。" : "已恢复到最近任务。", false, 2500);
    } catch (error) {
      showWorkspaceStatus(error.message, true);
    } finally {
      pendingArchives.delete(taskId);
    }
  }

  let selectingTaskId = "";
  // UI acknowledgement belongs to this submission, not to whichever task is open later.
  const submittingTasks = new Map();
  function beginTaskSubmission(taskId) {
    const token = Symbol("submission");
    if (taskId) submittingTasks.set(taskId, token);
    renderLoadedTasks(taskActivitySummaries);
    return {
      move(nextTaskId) {
        if (submittingTasks.get(taskId) === token) submittingTasks.delete(taskId);
        taskId = nextTaskId;
        if (taskId) submittingTasks.set(taskId, token);
        renderLoadedTasks(taskActivitySummaries);
      },
      finish() {
        if (submittingTasks.get(taskId) === token) submittingTasks.delete(taskId);
        renderLoadedTasks(taskActivitySummaries);
      },
    };
  }
  let taskActivityRequest = null;
  async function loadTaskActivity() {
    if (taskActivityRequest) return taskActivityRequest;
    taskActivityRequest = (async () => {
      const { active_operations_by_task = {} } = await request("/api/runtime/active-operations");
      taskActivitySummaries = taskActivitySummaries.map(task => ({
        ...task, active_operations: active_operations_by_task[task.task_id] || [],
      }));
      renderLoadedTasks(taskActivitySummaries);
    })().finally(() => { taskActivityRequest = null; });
    return taskActivityRequest;
  }

  async function loadTasks() {
    const revision = ++taskListRevision;
    const { tasks } = await request("/api/tasks?view=summary");
    if (revision !== taskListRevision) return taskActivitySummaries;
    taskActivitySummaries = tasks;
    renderLoadedTasks(tasks);
    // A run can finish while the task list is in flight.
    void loadTaskActivity().catch(() => {});
    return tasks;
  }

  function renderLoadedTasks(tasks) {
    const activeCount = tasks.reduce((total, task) => total + (task.active_operations?.length || 0), 0);
    const selectedTask = tasks.find((task) => task.task_id === currentTask?.task_id);
    if (selectedTask?.active_operations?.length) {
      renderTaskOperations(selectedTask.active_operations, selectedTask.task_id);
    } else if (operationRefreshHadActive && activeCount === 0 && currentTask?.task_id) {
      void loadCurrentTaskOperations(currentTask.task_id).catch(() => {});
    }
    operationRefreshHadActive = activeCount > 0;
    window.webkit?.messageHandlers?.optionhelperRuntime?.postMessage({type: "active_operations", state: "ready", count: activeCount});
    window.clearTimeout(operationRefreshTimer);
    if (activeCount > 0) {
      operationRefreshTimer = window.setTimeout(() => {
        loadTaskActivity().catch(() => {});
      }, 900);
    }
    const visibleTasks = tasks.filter(task => (task.archived === true) === showingArchived)
      .map(task => ({ ...task, local_activity: submittingTasks.has(task.task_id) ? "running" : "" }));
    const selectedTaskId = selectingTaskId || currentTask?.task_id;
    const listSnapshot = JSON.stringify([showingArchived, visibleTasks.map(task => [
      task.task_id, task.subject, task.pinned === true, task.updated_at || task.created_at, task.local_activity, task.active_operations?.map(operation => operation.state),
    ])]);
    taskLists.forEach((taskList) => {
      // Polling an unchanged task must not replace focused buttons or close its menu.
      if (taskListSnapshots.get(taskList) === listSnapshot) {
        taskList.querySelectorAll(".task-item").forEach(button => {
          button.setAttribute("aria-current", String(button.dataset.taskId === selectedTaskId));
        });
        return;
      }
      taskListSnapshots.set(taskList, listSnapshot);
      taskList.dataset.archived = String(showingArchived);
      renderTaskList(
        taskList,
        visibleTasks,
        selectedTaskId,
        (id) => selectTask(id)
          .then(() => {
            if (taskList.matches("[data-mobile-task-list]")) document.querySelector("[data-task-history-close]")?.click();
          })
          .catch((error) => showWorkspaceStatus(error.message, true)),
        { onPin: toggleTaskPinned, onRename: openTaskRenameDialog, onArchive: toggleTaskArchive, onDelete: openTaskDeleteDialog },
      );
    });
    return tasks;
  }

  function resetTaskSelection({ updateLocation = true } = {}) {
    conversationScroll.reset();
    renderComposerQuestion(null);
    currentTask = null;
    deferredConversation.reset();
    pendingConversationRequest = null;
    latestConversationOperation = null;
    assistantAvatar.setActivity("idle");
    syncAssistantFailure();
    pendingReportRequest = null;
    pendingReportEditor = null;
    clearReportFeedback();
    disposeModuleFrames();
    syncReportActions();
    syncTaskTitles("");
    taskState.textContent = "发送第一条消息后创建任务，或选择已有任务。";
    renderMessages(stream, [], "发送第一条消息后创建任务，并按需生成简单报告、详细报告或参考报价。");
    renderReports(reports, []);
    renderTaskOperations([], "");
    chatSurface.classList.add("chat-surface--empty");
    mount?.replaceChildren(createModuleStart());
    if (updateLocation) setTaskLocation("");
    void restoreAttachmentDrafts();
  }

  function createModuleStart() {
    const start = document.createElement("div");
    start.className = "conversation-start";
    const content = document.createElement("div");
    const heading = document.createElement("h2");
    heading.textContent = "选择研究模块";
    const copy = document.createElement("p");
    copy.className = "conversation-start__copy";
    copy.textContent = "各研究模块独立执行，运行记录与研究报告统一归入当前任务。";
    content.append(heading, copy);
    start.append(content);
    return start;
  }

  function moduleLoadingSurface(moduleName) {
    return Array.from(mount?.querySelectorAll("[data-module-loading]") || [])
      .find((surface) => surface.dataset.module === moduleName) || null;
  }

  function syncModuleStageState(moduleName = currentModule) {
    if (!mount) return;
    let activeSurface = null;
    mount.querySelectorAll("[data-module-loading]").forEach((surface) => {
      const active = surface.dataset.module === moduleName;
      surface.hidden = !active;
      if (active) activeSurface = surface;
    });
    const state = activeSurface?.dataset.state || "ready";
    mount.dataset.loading = activeSurface ? state : "false";
    mount.setAttribute("aria-busy", String(state === "loading"));
  }

  function showModuleLoading(moduleName, { replace = false } = {}) {
    if (!mount) return;
    if (replace) mount.replaceChildren();
    let loading = moduleLoadingSurface(moduleName);
    if (!loading) {
      loading = document.createElement("div");
      loading.className = "module-stage__loading";
      loading.dataset.moduleLoading = "true";
      mount.append(loading);
    }
    loading.dataset.module = moduleName;
    loading.dataset.state = "loading";
    loading.classList.remove("module-stage__loading--error");
    loading.setAttribute("role", "status");
    loading.setAttribute("aria-live", "polite");
    loading.textContent = `正在打开${modules.get(moduleName) || "研究模块"}…`;
    syncModuleStageState();
  }

  function showModuleRecovering(moduleName, taskId) {
    if (!mount || currentTask?.task_id !== taskId) return;
    const loading = moduleLoadingSurface(moduleName);
    if (!loading || loading.dataset.state !== "loading") return;
    loading.textContent = `正在恢复${modules.get(moduleName) || "研究模块"}连接…`;
    syncModuleStageState(moduleName);
  }

  function clearModuleLoading(moduleName, taskId) {
    if (!mount || currentTask?.task_id !== taskId) return;
    moduleLoadingSurface(moduleName)?.remove();
    syncModuleStageState();
  }

  function showModuleLoadFailure(moduleName, taskId, detail = "") {
    if (!mount || currentTask?.task_id !== taskId) return;
    let loading = moduleLoadingSurface(moduleName);
    if (!loading) {
      loading = document.createElement("div");
      loading.className = "module-stage__loading";
      loading.dataset.moduleLoading = "true";
      loading.dataset.module = moduleName;
      mount.append(loading);
    }
    const message = document.createElement("p");
    message.textContent = detail || `${modules.get(moduleName) || "研究模块"}暂未就绪。`;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "module-stage__retry";
    retry.textContent = "重新打开";
    retry.addEventListener("click", () => {
      void mountModule(moduleName, true, { forceRetry: true });
    });
    loading.replaceChildren(message, retry);
    loading.dataset.state = "error";
    loading.classList.add("module-stage__loading--error");
    loading.setAttribute("role", "alert");
    loading.removeAttribute("aria-live");
    syncModuleStageState();
  }

  function openTaskDialog({ title: dialogTitle, description, confirmLabel, danger = false, initialSubject = "", onConfirm }) {
    const dialog = document.createElement("dialog");
    dialog.className = "task-dialog";
    dialog.setAttribute("aria-labelledby", "task-dialog-title");
    const form = document.createElement("form");
    form.className = "task-dialog__form";
    const heading = document.createElement("h2");
    heading.id = "task-dialog-title";
    heading.textContent = dialogTitle;
    const copy = document.createElement("p");
    copy.className = "task-dialog__copy";
    copy.textContent = description;
    const feedback = document.createElement("p");
    feedback.className = "task-dialog__feedback";
    feedback.hidden = true;
    feedback.setAttribute("role", "alert");
    let subjectInput = null;
    if (initialSubject) {
      const label = document.createElement("label");
      label.className = "task-dialog__field";
      label.textContent = "任务名称";
      subjectInput = document.createElement("input");
      subjectInput.className = "task-rename-input";
      subjectInput.type = "text";
      subjectInput.name = "subject";
      subjectInput.value = initialSubject;
      subjectInput.maxLength = 160;
      subjectInput.required = true;
      label.append(subjectInput);
      form.append(heading, copy, label, feedback);
    } else {
      form.append(heading, copy, feedback);
    }
    const actions = document.createElement("div");
    actions.className = "task-dialog__actions";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "button-secondary";
    cancel.textContent = "取消";
    cancel.addEventListener("click", () => dialog.close());
    const confirm = document.createElement("button");
    confirm.type = "submit";
    confirm.className = danger ? "button-danger" : "button-primary";
    confirm.textContent = confirmLabel;
    actions.append(cancel, confirm);
    form.append(actions);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const subject = subjectInput?.value.trim();
      if (subjectInput && !subject) {
        feedback.textContent = "请输入任务名称。";
        feedback.hidden = false;
        subjectInput.focus();
        return;
      }
      confirm.disabled = true;
      cancel.disabled = true;
      try {
        await onConfirm(subject);
        dialog.close();
      } catch (error) {
        feedback.textContent = error.message || "操作未完成，请稍后重试。";
        feedback.hidden = false;
        confirm.disabled = false;
        cancel.disabled = false;
      }
    });
    dialog.addEventListener("close", () => dialog.remove(), { once: true });
    dialog.append(form);
    document.body.append(dialog);
    dialog.showModal();
    requestAnimationFrame(() => (subjectInput || confirm).focus());
  }

  function openTaskRenameDialog(task) {
    openTaskDialog({
      title: "重命名任务",
      description: "仅更新任务在任务栏中的名称，不影响对话和模块结果。",
      confirmLabel: "保存名称",
      initialSubject: String(task.subject || ""),
      onConfirm: async (subject) => {
        const { task: updated } = await request(`/api/tasks/${encodeURIComponent(task.task_id)}/rename`, {
          method: "POST",
          body: safeJson({ subject }),
        });
        if (currentTask?.task_id === updated.task_id) {
          currentTask = { ...currentTask, ...updated };
          syncTaskTitles(updated.subject);
        }
        await loadTasks();
        showWorkspaceStatus("任务名称已更新。", false, 3500);
      },
    });
  }

  function openTaskDeleteDialog(task) {
    openTaskDialog({
      title: "删除任务？",
      description: "将删除该任务及其对话记录。模块的原始结果、报告和数据资产不会被删除。",
      confirmLabel: "删除任务",
      danger: true,
      onConfirm: async () => {
        await request(`/api/tasks/${encodeURIComponent(task.task_id)}/delete`, {
          method: "POST",
          body: safeJson({}),
        });
        if (currentTask?.task_id === task.task_id) resetTaskSelection();
        await loadTasks();
        showWorkspaceStatus("任务已删除。", false, 3500);
      },
    });
  }

  function renderComposerQuestion(task) {
    const messages = task?.messages || [];
    let question = null;
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      if (messages[index].role === "user") break;
      if (messages[index].role === "assistant") {
        question = (messages[index].content_blocks || []).find(block => block.type === "question");
        break;
      }
    }
    const key = question ? `${task.task_id}:${question.question_id || question.prompt}` : "";
    if (key && key === composerQuestionId) return;
    composerQuestionId = key;
    questionPanel.replaceChildren();
    questionPanel.hidden = !question;
    input.placeholder = question ? "填写自定义回答，或选择上方选项" : defaultInputPlaceholder;
    input.oninput = null;
    if (!question) return;
    const prompt = document.createElement("p");
    prompt.className = "composer-question__prompt";
    prompt.textContent = question.prompt || question.text || "请补充研究条件";
    const choices = document.createElement("div");
    choices.className = "composer-question__choices";
    choices.setAttribute("role", "radiogroup");
    choices.setAttribute("aria-label", prompt.textContent);
    const radios = [];
    const select = (value, custom) => {
      input.value = custom ? "" : value;
      input.dispatchEvent(new Event("input", { bubbles: true }));
      if (custom) input.focus();
    };
    for (const [index, option] of [...(question.options || []).slice(0, 3), null].entries()) {
      const label = document.createElement("label");
      label.className = "composer-question__option";
      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "clarification-choice";
      radio.value = String(index);
      const text = document.createElement("span");
      const title = document.createElement("strong");
      title.textContent = option ? `${option.label}${option.recommended ? "（推荐）" : ""}` : "自定义回答";
      text.append(title);
      if (option?.description) {
        const detail = document.createElement("small");
        detail.textContent = option.description;
        text.append(detail);
      }
      radio.addEventListener("change", () => select(String(option?.value || option?.label || ""), !option));
      radios.push(radio);
      label.append(radio, text);
      choices.append(label);
    }
    // Typing is always a custom answer; choosing a preset still uses the one Send control.
    input.oninput = () => {
      const selected = radios.findIndex(radio => radio.checked);
      const option = (question.options || [])[selected];
      if (!option || input.value !== String(option.value || option.label || "")) radios.at(-1).checked = true;
    };
    questionPanel.append(prompt, choices);
  }

  function renderTaskConversation(task) {
    deferredConversation.reset();
    renderComposerQuestion(task);
    renderMessages(stream, task?.messages || [], "可直接输入任务要求，或选择一个研究起点。", {
      conversationId: task?.task_id,
      questionInComposer: true,
      onAttachmentOpen: (reference) => openStoredAttachment(reference, task.task_id),
      onQuestionAnswer: (answer) => {
        if (submit.dataset.sending === "true" || currentTask?.task_id !== task.task_id) return;
        input.value = String(answer || "").trim();
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.focus();
        if (input.value) form.requestSubmit();
      },
    });
    conversationOutline.refresh();
  }

  async function refreshReportLibrary(taskId = currentTask?.task_id) {
    if (!taskId || taskId !== currentTask?.task_id || shell.dataset.reportOpen !== "true") return false;
    const selectionRevision = taskSelectionRevision;
    const requestRevision = ++reportListRequestRevision;
    const { reports: reportRuns } = await request(`/api/tasks/${encodeURIComponent(taskId)}/reports`);
    if (taskId !== currentTask?.task_id || shell.dataset.reportOpen !== "true" || selectionRevision !== taskSelectionRevision
        || requestRevision !== reportListRequestRevision) return false;
    renderReports(reports, reportRuns || []);
    decorateReportLibrary(reports, reportRuns || [], reportRunId => {
      void openStoredReportEditor(reportRunId);
    });
    return true;
  }

  function readTaskSnapshot(taskId) {
    const readStartedAt = performance.now();
    return request(`/api/tasks/${encodeURIComponent(taskId)}`).then(({ task }) => ({ task, readStartedAt }));
  }

  async function selectTask(taskId, updateLocation = true, { restoreStartup = false, taskRead = null } = {}) {
    if (!restoreStartup) ++taskInteractionRevision;
    const readingPosition = currentTask?.task_id === taskId && submit.dataset.sending === "true"
      && stream.scrollHeight - stream.clientHeight - stream.scrollTop >= 72 ? stream.scrollTop : null;
    const selectionRevision = ++taskSelectionRevision;
    taskTransition.cancel();
    moduleMountRevision += 1;
    // A pending mode animation owns the previous task's scroll snapshot.
    // Release it before loading another task so its frames cannot restore stale state.
    activeModeTransition?.dispose();
    activeModeTransition = null;
    modeMotion.stop();
    modeSwitchRevision += 1;
    restoringScroll = false;
    shell.dataset.switching = "false";
    shell.dataset.assistantSwitching = "false";
    const isCurrentSelection = () => selectionRevision === taskSelectionRevision;
    if (currentTask) saveTransient();
    activeProcessPlayback?.stop();
    activeProcessPlayback = null;
    selectingTaskId = taskId;
    renderLoadedTasks(taskActivitySummaries);
    stream.setAttribute("aria-busy", "true");
    form.inert = true;
    const animateTask = !restoreStartup && currentMode === "chat" && currentTask?.task_id
      && currentTask.task_id !== taskId;
    // Let feedback and data loading overlap; never fade to an empty screen.
    const departure = animateTask ? taskTransition.exit() : Promise.resolve(true);
    let committed = false;
    try {
      const [{ task, readStartedAt }] = await Promise.all([taskRead || readTaskSnapshot(taskId), departure]);
      if (!isCurrentSelection() || (restoreStartup && !canRestoreStartup())) return null;
      if (currentTask?.task_id && currentTask.task_id !== task.task_id) {
        disposeModuleFrames();
        if (currentMode === "desk") showModuleLoading(currentModule, { replace: true });
      }
      if (currentTask?.task_id !== task.task_id) {
        conversationScroll.reset();
        latestConversationOperation = null;
        assistantAvatar.setActivity("idle");
      }
      currentTask = task;
      window.dispatchEvent(new CustomEvent("optionhelper.task-selected", { detail: { task, readStartedAt } }));
      clearWorkspaceStatus();
      setRuntimeLiveStatus("");
      pendingConversationRequest = null;
      pendingReportRequest = null;
      pendingReportEditor = null;
      clearReportFeedback();
      syncReportActions();
      syncTaskTitles(task.subject);
      taskState.textContent = "当前任务会保留对话、模块运行记录和关联报告。";
      const conversationRendered = deferredConversation.show(task, {
        defer: shouldDeferConversation(currentMode, readTransient(task.task_id)),
      });
      // Restore task-owned requests before async reports/rail updates can save scroll state.
      restoreTransient();
      if ((!pendingConversationRequest || pendingConversationRequest.status === "failed") && conversationRendered) {
        restoreLatestProcess(task);
      }
      if (readingPosition !== null) stream.scrollTop = readingPosition;
      if (animateTask) taskTransition.enter();
      committed = true;
      if (updateLocation) setTaskLocation();
      renderLoadedTasks(taskActivitySummaries);
      renderReports(reports, []);
      // These independent reads already guard their own task/revision on completion.
      void refreshReportLibrary(taskId).catch(() => {});
      const operationsReady = loadCurrentTaskOperations(taskId).catch(() => {
        if (isCurrentSelection()) renderTaskOperations([], taskId);
      });
      // The initial task list was already fetched before restoring the URL's task.
      const tasksReady = restoreStartup ? Promise.resolve() : loadTasks().catch(() => {});
      const moduleReady = currentMode === "desk" ? mountModule(currentModule, false) : Promise.resolve();
      const draftsReady = restoreAttachmentDrafts().then(() => {
        if (isCurrentSelection()) form.inert = false;
      });
      await Promise.all([operationsReady, tasksReady, moduleReady, draftsReady]);
      if (!isCurrentSelection()) return null;
      return task;
    } finally {
      if (isCurrentSelection()) {
        selectingTaskId = "";
        form.inert = false;
        stream.removeAttribute("aria-busy");
        if (!committed) taskTransition.cancel();
        renderLoadedTasks(taskActivitySummaries);
      }
    }
  }

  function disposeModuleFrames() {
    moduleMountRevision += 1;
    moduleNavigationController?.abort();
    moduleNavigationController = null;
    for (const timer of moduleFrameLoadTimers.values()) window.clearTimeout(timer);
    moduleFrameLoadTimers.clear();
    for (const frame of moduleFrames.values()) {
      frame.src = "about:blank";
      frame.remove();
    }
    moduleFrames.clear();
    moduleContexts.clear();
    moduleContextVersions.clear();
    moduleContextRefreshes.clear();
    moduleContextRefreshGenerations.clear();
  }

  function syncModuleTabIndicator(animate = true) {
    window.cancelAnimationFrame(moduleIndicatorFrame);
    moduleIndicatorFrame = window.requestAnimationFrame(() => {
      const active = tabs?.querySelector('[data-module][aria-selected="true"]');
      if (!active || !moduleTabIndicator) return;
      const tabsRect = tabs.getBoundingClientRect();
      const activeRect = active.getBoundingClientRect();
      if (activeRect.width <= 0 || tabsRect.width <= 0) return;
      if (!animate) moduleTabIndicator.style.transition = "none";
      moduleTabIndicator.style.width = `${activeRect.width}px`;
      moduleTabIndicator.style.transform = `translate3d(${activeRect.left - tabsRect.left + tabs.scrollLeft}px, 0, 0)`;
      moduleTabIndicator.dataset.ready = "true";
      if (!animate) {
        void moduleTabIndicator.offsetWidth;
        moduleTabIndicator.style.removeProperty("transition");
      }
    });
  }

  function setActiveModule(moduleName, animate = true) {
    tabs.querySelectorAll("[data-module]").forEach((button) => {
      const active = button.dataset.module === moduleName;
      button.setAttribute("aria-selected", String(active));
      button.tabIndex = active ? 0 : -1;
    });
    syncModuleTabIndicator(animate);
  }

  function notifyModuleVisibility(frame, active) {
    if (!frame) return;
    frame.contentWindow?.postMessage({
      type: "optionhelper.module-visibility",
      active,
      bridge_nonce: frame.dataset.bridgeNonce,
    }, location.origin);
  }

  function activateFrame(moduleName) {
    for (const [name, frame] of moduleFrames) {
      const active = name === moduleName;
      frame.classList.toggle("is-active", active);
      frame.setAttribute("aria-hidden", String(!active));
      frame.inert = !active;
      if (!active && document.activeElement === frame) frame.blur();
      frame.tabIndex = active ? 0 : -1;
      notifyModuleVisibility(frame, active);
    }
    syncModuleStageState(moduleName);
  }

  function deliverContext(moduleName) {
    const frame = moduleFrames.get(moduleName);
    const context = moduleContexts.get(moduleName);
    const bridgeNonce = frame?.dataset.bridgeNonce;
    if (frame?.dataset.ready === "true") notifyModuleVisibility(frame, currentMode === "desk" && currentModule === moduleName);
    if (frame?.dataset.ready === "true" && context && bridgeNonce) {
      frame.contentWindow?.postMessage({
        type: "optionhelper.module-host-context",
        context,
        context_version: moduleContextVersions.get(moduleName) || 1,
        bridge_nonce: bridgeNonce,
      }, location.origin);
      frame.contentWindow?.postMessage({ type: "optionhelper.desk-panel-layout", layout: sharedPanelLayout, bridge_nonce: bridgeNonce }, location.origin);
      frame.contentWindow?.postMessage({
        type: "optionhelper.module-theme",
        theme: currentTheme(),
        preference: currentThemePreference(),
        bridge_nonce: bridgeNonce,
      }, location.origin);
    }
  }

  function broadcastModuleTheme() {
    for (const frame of moduleFrames.values()) {
      frame.contentWindow?.postMessage({
        type: "optionhelper.module-theme",
        theme: currentTheme(),
        preference: currentThemePreference(),
        bridge_nonce: frame.dataset.bridgeNonce,
      }, location.origin);
    }
  }

  function setModuleContext(moduleName, context) {
    moduleContexts.set(moduleName, context);
    moduleContextVersions.set(moduleName, (moduleContextVersions.get(moduleName) || 0) + 1);
  }

  async function refreshModuleContext(moduleName, { force = false } = {}) {
    if (force) {
      moduleContextRefreshGenerations.set(moduleName, (moduleContextRefreshGenerations.get(moduleName) || 0) + 1);
    }
    const generation = moduleContextRefreshGenerations.get(moduleName) || 0;
    const existing = moduleContextRefreshes.get(moduleName);
    if (existing && !force) return existing;
    if (!currentTask || !moduleFrames.has(moduleName)) return null;
    const taskId = currentTask.task_id;
    const frame = moduleFrames.get(moduleName);
    const task = `?task_id=${encodeURIComponent(taskId)}`;
    let refresh;
    refresh = (async () => {
      let failures = 0;
      const started = Date.now();
      while (
        currentTask?.task_id === taskId
        && moduleFrames.get(moduleName) === frame
        && (moduleContextRefreshGenerations.get(moduleName) || 0) === generation
      ) {
        try {
          const { context } = await request(`/api/module-host/${encodeURIComponent(moduleName)}${task}`);
          if (
            currentTask?.task_id !== taskId
            || moduleFrames.get(moduleName) !== frame
            || (moduleContextRefreshGenerations.get(moduleName) || 0) !== generation
          ) return null;
          setModuleContext(moduleName, context);
          deliverContext(moduleName);
          if (frame.dataset.ready === "true") clearModuleLoading(moduleName, taskId);
          return context;
        } catch (error) {
          const terminal = [401, 403, 404, 409].includes(error.status);
          if (terminal) throw error;
          failures += 1;
          if (Date.now() - started >= 8_000) showModuleRecovering(moduleName, taskId);
          const delay = Math.min(4_000, 500 * (2 ** Math.min(failures - 1, 3)));
          await new Promise((resolve) => window.setTimeout(resolve, delay));
        }
      }
      return null;
    })().finally(() => {
      if (moduleContextRefreshes.get(moduleName) === refresh) moduleContextRefreshes.delete(moduleName);
    });
    moduleContextRefreshes.set(moduleName, refresh);
    return refresh;
  }

  async function refreshMountedModuleContexts() {
    return Promise.all([...moduleFrames.keys()].map((moduleName) => refreshModuleContext(moduleName, { force: true })));
  }

  function childNeedsFreshModuleContext(moduleName, contextVersion) {
    if (!moduleContexts.has(moduleName)) return true;
    const childVersion = Number(contextVersion);
    const parentVersion = moduleContextVersions.get(moduleName) || 0;
    // A matching version means the child has exhausted the same lease Desk
    // still holds.  Refresh through the App so the new signed context keeps
    // the current task, permission and contract binding.  A lagging child
    // receives the already-issued context without another server request.
    return Number.isSafeInteger(childVersion) && childVersion >= parentVersion;
  }

  function createModuleFrame(moduleName, taskId) {
    const bridgeNonce = createModuleBridgeNonce();
    const frame = document.createElement("iframe");
    frame.title = modules.get(moduleName);
    frame.src = `/capability/assets/pages/${encodeURIComponent(moduleName)}/${encodeURIComponent(moduleName)}.html?host=optdesk&bridge_nonce=${encodeURIComponent(bridgeNonce)}`;
    frame.className = "module-frame";
    frame.dataset.bridgeNonce = bridgeNonce;
    frame.dataset.taskId = taskId;
    frame.setAttribute("aria-hidden", "true");
    frame.inert = true;
    frame.tabIndex = -1;
    frame.addEventListener("load", () => {
      if (moduleFrames.get(moduleName) !== frame || currentTask?.task_id !== taskId) return;
      window.clearTimeout(moduleFrameLoadTimers.get(moduleName));
      moduleFrameLoadTimers.delete(moduleName);
      frame.dataset.ready = "true";
      window.dispatchEvent(new CustomEvent("optionhelper.module-parameters-ready", {detail: {frame, moduleName, taskId}}));
      delete frame.dataset.loadError;
      window.OptionHelperUIScale?.syncFrame?.(frame);
      deliverContext(moduleName);
      deliverPendingReportEditor();
      if (moduleContexts.has(moduleName)) clearModuleLoading(moduleName, taskId);
    });
    frame.addEventListener("error", () => {
      if (moduleFrames.get(moduleName) !== frame || currentTask?.task_id !== taskId) return;
      window.clearTimeout(moduleFrameLoadTimers.get(moduleName));
      moduleFrameLoadTimers.delete(moduleName);
      frame.dataset.loadError = "true";
      showModuleLoadFailure(moduleName, taskId, `${modules.get(moduleName)}页面未能载入。`);
    });
    moduleFrames.set(moduleName, frame);
    mount.querySelector(".conversation-start")?.remove();
    mount.append(frame);
    moduleFrameLoadTimers.set(moduleName, window.setTimeout(() => {
      if (moduleFrames.get(moduleName) !== frame || frame.dataset.ready === "true" || currentTask?.task_id !== taskId) return;
      frame.dataset.loadError = "true";
      showModuleLoadFailure(moduleName, taskId, `${modules.get(moduleName)}页面打开超时。`);
    }, 12_000));
    return frame;
  }

  async function mountModule(moduleName, updateLocation = true, { forceRetry = false } = {}) {
    if (!modules.has(moduleName) || !currentTask) return;
    const taskId = currentTask.task_id;
    moduleMountRevision += 1;
    currentModule = moduleName;
    setActiveModule(moduleName);
    if (updateLocation) setTaskLocation();

    let frame = moduleFrames.get(moduleName);
    if (forceRetry && frame?.dataset.loadError === "true") {
      window.clearTimeout(moduleFrameLoadTimers.get(moduleName));
      moduleFrameLoadTimers.delete(moduleName);
      frame.src = "about:blank";
      frame.remove();
      moduleFrames.delete(moduleName);
      moduleContexts.delete(moduleName);
      moduleContextVersions.delete(moduleName);
      frame = null;
    }
    if (!frame) frame = createModuleFrame(moduleName, taskId);
    activateFrame(moduleName);

    if (!forceRetry && moduleContexts.has(moduleName)) {
      if (frame.dataset.ready === "true") {
        deliverContext(moduleName);
        clearModuleLoading(moduleName, taskId);
      }
      return frame;
    }

    showModuleLoading(moduleName);
    void refreshModuleContext(moduleName).catch((error) => {
      if (currentTask?.task_id !== taskId || moduleFrames.get(moduleName) !== frame) return;
      const invalidRuleRevision = error.status === 409
        && error.body?.error === "product_rule_revision_invalid";
      const detail = invalidRuleRevision
        ? (error.body?.message || "当前产品规则修订已失效。请重新选择产品并确认本次输入。")
        : (error.body?.message || `${modules.get(moduleName)}上下文不可用。`);
      showModuleLoadFailure(moduleName, taskId, detail);
      showWorkspaceStatus(detail, true, 7000);
    });
    return frame;
  }

  function deliverPendingReportEditor() {
    const pending = pendingReportEditor;
    const frame = moduleFrames.get('reporter');
    if (!pending || pending.taskId !== currentTask?.task_id || frame?.dataset.ready !== 'true') return false;
    frame.contentWindow?.postMessage({
      type: 'optionhelper.report-editor-open',
      module: 'reporter',
      bridge_nonce: frame.dataset.bridgeNonce,
      report_run_id: pending.reportRunId,
    }, location.origin);
    pendingReportEditor = null;
    return true;
  }

  async function openStoredReportEditor(reportRunId) {
    if (typeof reportRunId !== 'string' || !reportRunId.trim()) return false;
    window.open(`/reports/${encodeURIComponent(reportRunId.trim())}/edit`, '_blank', 'noopener');
    return true;
  }
  installWorkspaceReportLibrary(shell, openStoredReportEditor);

  window.addEventListener("message", (event) => {
    const moduleName = event.data?.module;
    const frame = moduleFrames.get(moduleName);
    // WKWebView may replace the iframe WindowProxy while a capability page is
    // navigating.  The bridge nonce is created by Desk and is the stable
    // per-frame binding, so do not discard a valid ready message merely
    // because WebKit changed the proxy object identity.
    if (event.origin !== location.origin || !frame) return;
    if (event.data?.bridge_nonce !== frame?.dataset.bridgeNonce) return;
    if (event.data?.type === "optionhelper.module-operation-changed") {
      // Read only live state: loading all conversations can outlast the run.
      // Never trust a frame-supplied activity or result.
      void loadTaskActivity().catch(() => {});
      return;
    }
    if (event.data?.type === "optionhelper.module-result-saved") {
      if (!["payoffer", "pricer", "backtester"].includes(moduleName)
          || event.data.task_id !== currentTask?.task_id) return;
      const reporter = moduleFrames.get("reporter");
      reporter?.contentWindow?.postMessage({
        type: "optionhelper.report-sources-changed", bridge_nonce: reporter.dataset.bridgeNonce,
      }, location.origin);
      return;
    }
    if (event.data?.type === "optionhelper.report-saved") {
      if (moduleName !== "reporter" || event.data.task_id !== currentTask?.task_id
          || typeof event.data.report_run_id !== "string" || !event.data.report_run_id.trim()) return;
      void refreshReportLibrary(event.data.task_id).catch(() => {
        showWorkspaceStatus("报告已保存，报告库暂未刷新。重新打开报告库可重试。", true, 7000);
      });
      return;
    }
    if (event.data?.type === "optionhelper.open-settings") {
      const section = event.data?.section === "data" ? "data" : "";
      openWorkspaceSettings(section);
      return;
    }
    if (event.data?.type === "optionhelper.desk-panel-layout-change") {
      sharedPanelLayout = normalizePanelLayout(event.data.layout);
      try { localStorage.setItem(panelLayoutKey, JSON.stringify(sharedPanelLayout)); } catch { /* optional */ }
      for (const target of moduleFrames.values()) {
        target.contentWindow?.postMessage({
          type: "optionhelper.desk-panel-layout",
          layout: sharedPanelLayout,
          bridge_nonce: target.dataset.bridgeNonce,
        }, location.origin);
      }
      return;
    }
    if (event.data?.type === "optionhelper.module-host-context-ack") {
      frame.dataset.contextVersion = String(event.data.context_version || "");
      return;
    }
    if (event.data?.type === "optionhelper.module-host-context-request") {
      frame.dataset.ready = "true";
      const refresh = childNeedsFreshModuleContext(moduleName, event.data.context_version)
        ? refreshModuleContext(moduleName)
        : Promise.resolve(deliverContext(moduleName));
      void refresh.catch(() => {
        showWorkspaceStatus("模块上下文暂未同步。请稍后重试。", true, 7000);
      });
      return;
    }
    if (event.data?.type === "optionhelper.module-contract-updated") {
      void loadTasks()
        .then(() => currentTask?.task_id ? loadCurrentTaskOperations(currentTask.task_id) : null)
        .catch(() => {});
      void refreshMountedModuleContexts().catch(() => {
        showWorkspaceStatus("产品方案已更新，但模块上下文暂未同步。请稍后重试。", true, 7000);
      });
      return;
    }
    if (event.data?.type !== "optionhelper.module-host-ready") return;
    frame.dataset.ready = "true";
    deliverContext(moduleName);
    deliverPendingReportEditor();
  });
  onThemeChange(() => {
    modeMotion.stop();
    broadcastModuleTheme();
  });

  shell.addEventListener("optionhelper:report-opened", () => {
    void refreshReportLibrary().catch(() => {
      showWorkspaceStatus("报告库暂未刷新，请稍后重新打开。", true, 7000);
    });
  });

  tabs.addEventListener("click", (event) => {
    const button = event.target.closest("[data-module]");
    if (button) mountModule(button.dataset.module).catch(() => showWorkspaceStatus("模块暂未就绪，请稍后重试。", true, 7000));
  });
  tabs.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    const moduleTabs = Array.from(tabs.querySelectorAll("[data-module]"));
    const current = moduleTabs.indexOf(document.activeElement);
    if (current < 0) return;
    event.preventDefault();
    const nextIndex = event.key === "Home" ? 0
      : event.key === "End" ? moduleTabs.length - 1
        : (current + (event.key === "ArrowRight" ? 1 : -1) + moduleTabs.length) % moduleTabs.length;
    const next = moduleTabs[nextIndex];
    next.focus();
    mountModule(next.dataset.module).catch(() => showWorkspaceStatus("模块暂未就绪，请稍后重试。", true, 7000));
  });
  const moduleTabsResizeObserver = new ResizeObserver(() => syncModuleTabIndicator(false));
  moduleTabsResizeObserver.observe(tabs);
  const composerResizeObserver = new ResizeObserver(syncComposerClearance);
  composerResizeObserver.observe(form);
  composerResizeObserver.observe(assistantPanel);
  composerResizeObserver.observe(assistant);
  composerResizeObserver.observe(workArea);
  syncComposerClearance();
  tabs.addEventListener("scroll", () => syncModuleTabIndicator(false), { passive: true });
  window.addEventListener("resize", () => {
    modeMotion.stop();
    syncModuleTabIndicator(false);
    syncComposerClearance();
  }, { passive: true });
  form.addEventListener("focusin", modeMotion.stop);
  assistantToggle.addEventListener("pointerenter", () => assistantAvatar.interact());
  assistantToggle.addEventListener("focus", () => assistantAvatar.interact());
  assistantToggle.addEventListener("click", () => setAssistantOpen(!assistantOpen, { focus: true }));
  assistantClose.addEventListener("click", () => {
    modeMotion.stop();
    setAssistantOpen(false);
    assistantToggle.focus();
  });
  // Resize from the upper-left corner while keeping the bottom-right dock fixed.
  const resizeAssistant = (width, height) => {
    const bounds = assistantPanel.getBoundingClientRect();
    const maxWidth = Math.max(0, Math.min(window.innerWidth - 24, bounds.right - 12));
    const maxHeight = Math.max(0, Math.min(window.innerHeight - 24, bounds.bottom - 12));
    assistantPanel.style.width = `${Math.min(maxWidth, Math.max(Math.min(360, maxWidth), width))}px`;
    assistantPanel.style.height = `${Math.min(maxHeight, Math.max(Math.min(360, maxHeight), height))}px`;
  };
  let assistantDrag = null;
  assistantResize.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || shell.dataset.mode !== "desk") return;
    const bounds = assistantPanel.getBoundingClientRect();
    assistantDrag = { x: event.clientX, y: event.clientY, width: bounds.width, height: bounds.height };
    assistantResize.setPointerCapture(event.pointerId);
    assistantPanel.classList.add("is-resizing");
    event.preventDefault();
  });
  assistantResize.addEventListener("pointermove", (event) => {
    if (!assistantDrag) return;
    resizeAssistant(assistantDrag.width + assistantDrag.x - event.clientX, assistantDrag.height + assistantDrag.y - event.clientY);
  });
  const finishAssistantResize = () => {
    assistantDrag = null;
    assistantPanel.classList.remove("is-resizing");
  };
  assistantResize.addEventListener("pointerup", finishAssistantResize);
  assistantResize.addEventListener("pointercancel", finishAssistantResize);
  assistantResize.addEventListener("lostpointercapture", finishAssistantResize);
  assistantResize.addEventListener("keydown", (event) => {
    const delta = { ArrowLeft: [24, 0], ArrowRight: [-24, 0], ArrowUp: [0, 24], ArrowDown: [0, -24] }[event.key];
    if (!delta || shell.dataset.mode !== "desk") return;
    event.preventDefault();
    const bounds = assistantPanel.getBoundingClientRect();
    resizeAssistant(bounds.width + delta[0], bounds.height + delta[1]);
  });
  window.addEventListener("resize", () => {
    if (shell.dataset.mode !== "desk" || !assistantPanel.style.width) return;
    resizeAssistant(parseFloat(assistantPanel.style.width), parseFloat(assistantPanel.style.height));
  }, { passive: true });
  stream.addEventListener("scroll", () => {
    if (!restoringScroll) saveTransient();
  }, { passive: true });
  input.addEventListener("input", () => {
    if (submit.dataset.sending !== "true" && !selectedConversationFailed()) {
      assistantAvatar.setActivity(input.value.trim() ? "listening" : "idle");
    }
    if (pendingConversationRequest && !conversationRequestIsActive(pendingConversationRequest)) {
      pendingConversationRequest = null;
    }
    saveTransient();
    syncComposerInputHeight();
    syncComposerAvailability();
  });
  attachmentTrigger?.addEventListener("click", () => {
    if (submit.dataset.sending === "true") {
      showWorkspaceStatus("当前回复生成完成后再添加附件。", true);
      return;
    }
    attachmentInput?.click();
  });
  attachmentInput?.addEventListener("change", () => {
    void addDraftFiles(attachmentInput.files).finally(() => { attachmentInput.value = ""; });
  });
  input.addEventListener("paste", (event) => {
    const files = Array.from(event.clipboardData?.files || []);
    if (!files.length) return;
    event.preventDefault();
    void addDraftFiles(files);
  });
  attachmentDropTarget?.addEventListener("dragenter", (event) => {
    if (!event.dataTransfer?.types?.includes("Files")) return;
    event.preventDefault();
    attachmentDragDepth += 1;
    attachmentDropTarget.dataset.dragging = "true";
  });
  attachmentDropTarget?.addEventListener("dragover", (event) => {
    if (!event.dataTransfer?.types?.includes("Files")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  });
  attachmentDropTarget?.addEventListener("dragleave", () => {
    attachmentDragDepth = Math.max(0, attachmentDragDepth - 1);
    if (attachmentDragDepth === 0) attachmentDropTarget.dataset.dragging = "false";
  });
  attachmentDropTarget?.addEventListener("drop", (event) => {
    if (!event.dataTransfer?.files?.length) return;
    event.preventDefault();
    attachmentDragDepth = 0;
    attachmentDropTarget.dataset.dragging = "false";
    void addDraftFiles(event.dataTransfer.files);
  });
  lightboxClose?.addEventListener("click", closeAttachmentLightbox);
  lightbox?.addEventListener("click", (event) => {
    if (event.target === lightbox) closeAttachmentLightbox();
  });
  modelPicker.addEventListener("change", syncComposerAvailability);
  stream.addEventListener("click", (event) => {
    const starter = event.target.closest("[data-starter-prompt]");
    if (!starter) return;
    input.value = starter.dataset.starterPrompt || "";
    syncComposerInputHeight();
    saveTransient();
    input.focus();
  });
  window.addEventListener("keydown", (event) => {
    if (event.defaultPrevented) return;
    if (event.key === "Escape" && currentMode === "desk" && assistantOpen) {
      event.preventDefault();
      setAssistantOpen(false);
      assistantToggle.focus();
    }
  });
  document.querySelector("[data-new-task]").addEventListener("click", () => {
    showTaskArchive(false);
    // Repeated clicks on the blank composer are idempotent, including while
    // its first submission is acquiring a task identity.
    if (!currentTask && !selectingTaskId) { input.focus(); return; }
    ++taskInteractionRevision;
    ++taskSelectionRevision;
    if (currentTask) saveTransient();
    activeProcessPlayback?.stop();
    activeProcessPlayback = null;
    activeConversation = null;
    selectingTaskId = "";
    taskTransition.cancel();
    resetTaskSelection();
    input.value = "";
    input.oninput = null;
    form.inert = false;
    stream.removeAttribute("aria-busy");
    clearWorkspaceStatus();
    setRuntimeLiveStatus("");
    setComposerSending(submit, false);
    syncComposerInputHeight();
    syncComposerAvailability();
    renderLoadedTasks(taskActivitySummaries);
    input.focus();
  });

  submit.addEventListener("click", (event) => {
    if (submit.dataset.sending !== "true") return;
    event.preventDefault();
    if (submit.dataset.cancelRequested === "true") return;
    const taskId = currentTask?.task_id;
    const owned = activeConversation?.taskId === taskId ? activeConversation : pendingConversationRequest;
    const requestId = owned?.requestId;
    const operationId = owned?.operationId;
    void cancelConversationRequest(taskId, requestId, operationId);
  });

  let preparingConversation = false;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (preparingConversation || attachmentPreparing || form.inert) return;
    if (submit.dataset.sending === "true") { await queueFollowup(); return; }
    const retry = composerRetryRequest();
    const submittedContent = retry?.content ?? input.value.trim();
    const submittedDrafts = [...draftAttachments];
    const submittedAttachments = retry?.attachments ?? submittedDrafts;
    if ((!submittedContent && submittedAttachments.length === 0) || !selectedModel()) {
      if (!selectedModel()) {
        showWorkspaceStatus("请先在设置中心添加并保存一个可用模型。", true);
        status.dataset.reason = "model-required";
      }
      return;
    }
    if (submittedAttachments.some((item) => item.kind === "image") && !selectedModelSupportsImages()) {
      showWorkspaceStatus("当前模型未声明图片输入能力，请切换支持图片的模型后发送。", true);
      return;
    }
    preparingConversation = true;
    const originTaskId = currentTask?.task_id || "";
    const submissionFeedback = beginTaskSubmission(originTaskId);
    try { await researchControls.whenSettled(); }
    catch (error) {
      submissionFeedback.finish();
      showWorkspaceStatus(error.message || "预设未保存，请重试。", true);
      return;
    }
    finally { preparingConversation = false; }
    if ((currentTask?.task_id || "") !== originTaskId || form.inert) {
      submissionFeedback.finish();
      return;
    }
    let pendingMessage;
    let processPlayback;
    let playbackOutcome = null;
    let submittedTaskId = "";
    let requestId = "";
    let acceptedOperationId = "";
    setComposerSending(submit, true);
    clearWorkspaceStatus();
    try {
      if (!currentTask) {
        ++taskInteractionRevision;
        const task = await createTask();
        showTaskArchive(false);
        migrateTransient("new", task.task_id);
        submissionFeedback.move(task.task_id);
        const selected = await selectTask(task.task_id);
        if (!selected || currentTask?.task_id !== task.task_id) return;
      }
      submittedTaskId = currentTask.task_id;
      const retryRequest = retry?.taskId === submittedTaskId ? retry : null;
      const previousRequest = retryRequest?.status === "uncertain" ? retryRequest : null;
      const effectiveContent = submittedContent;
      const explicitModelSelection = previousRequest ? previousRequest.modelSelection : explicitSelectedModel();
      const attachmentReferences = retryRequest
        ? (retryRequest.attachments || [])
        : await uploadDraftAttachments(submittedTaskId, submittedDrafts);
      requestId = previousRequest ? previousRequest.requestId : newWorkspaceRequestId();
      const submittedRequest = {
        taskId: submittedTaskId,
        requestId,
        content: effectiveContent,
        modelSelection: explicitModelSelection,
        attachments: attachmentReferences,
        operationId: previousRequest?.operationId || "",
        status: "submitting",
      };
      updateTransient(submittedTaskId, { pendingConversation: submittedRequest });
      if (currentTask?.task_id === submittedTaskId) {
        pendingConversationRequest = submittedRequest;
        pendingMessage = appendPendingMessage(effectiveContent, attachmentReferences);
        if (input.value.trim() === submittedContent) {
          dissolveComposerInput(submittedContent);
          input.value = "";
        }
        syncComposerInputHeight();
        saveTransient();
        setComposerSending(submit, true);
        activeConversation = { taskId: submittedTaskId, requestId,
          operationId: submittedRequest.operationId, cancelWhenAccepted: false };
        activeProcessPlayback?.stop();
        processPlayback = startProcessPlayback(submittedTaskId, requestId, {
        });
        activeProcessPlayback = processPlayback;
      }
      const response = await submitConversation(
        submittedTaskId,
        effectiveContent,
        requestId,
        explicitModelSelection,
        attachmentReferences,
        async (operationId) => {
          acceptedOperationId = operationId;
          reconnectingOperations.add(`conversation:${operationId}`);
          acceptConversationRequest(submittedTaskId, requestId, operationId);
          if (activeConversation?.requestId === requestId) {
            activeConversation.operationId = operationId;
            if (activeConversation.cancelWhenAccepted) {
              await cancelConversationRequest(submittedTaskId, requestId, operationId);
            }
          }
          await clearDraftAttachments(submittedTaskId);
        },
      );
      submissionFeedback.finish();
      playbackOutcome = conversationPlaybackOutcome(response);
      processPlayback?.stop({ outcome: playbackOutcome });
      settleConversationRequest(submittedTaskId, requestId);
      if (currentTask?.task_id === submittedTaskId) {
        modelPicker.dataset.userExplicitSelection = "false";
        markComposerSent(submit);
        syncComposerInputHeight();
        saveTransient();
        applyConversationStatus(response, status, taskState);
        await selectTask(submittedTaskId, false);
      }
    } catch (error) {
      if (!submittedTaskId || !requestId) {
        showWorkspaceStatus(error.message || "新建任务未完成，请稍后重试。", true);
        return;
      }
      // A completed response can be durable even when its HTTP response was
      // interrupted on the way back to the browser. Recover by request id,
      // never by comparing message text or creating another model turn.
      const recoveredResponse = submittedTaskId && requestId
        ? await lookupConversationResponse(submittedTaskId, requestId).catch(() => null)
        : null;
      if (recoveredResponse) {
        playbackOutcome = conversationPlaybackOutcome(recoveredResponse);
        processPlayback?.stop({ outcome: playbackOutcome });
        pendingMessage?.remove();
        await clearDraftAttachments(submittedTaskId);
        const retryStatus = error.operationState === "failed" && playbackOutcome === "failed" ? "failed" : null;
        settleConversationRequest(submittedTaskId, requestId, { retryStatus });
        if (currentTask?.task_id === submittedTaskId) {
          modelPicker.dataset.userExplicitSelection = "false";
          syncComposerInputHeight();
          saveTransient();
          applyConversationStatus(recoveredResponse, status, taskState);
          await selectTask(submittedTaskId, false).catch(() => {});
        }
        return;
      }
      if (processPlayback) pendingMessage?.classList.remove("message--pending");
      else {
        pendingMessage?.remove();
        if (currentTask?.task_id === submittedTaskId) renderTaskConversation(currentTask);
      }
      const retryableTransport = !error.operationTerminal && ![401, 403, 404].includes(error.status);
      const retryStatus = error.operationState === "failed" ? "failed" : retryableTransport ? "uncertain" : null;
      const retainedDraft = readTransient(submittedTaskId).draft || submittedContent;
      playbackOutcome = error.operationState || playbackOutcome;
      settleConversationRequest(submittedTaskId, requestId, {
        draft: retainedDraft,
        retryStatus,
      });
      const recovery = error.body?.error?.next_step || error.body?.next_step;
      const invalidRuleRevision = error.status === 409
        && error.body?.error === "product_rule_revision_invalid";
      const failureMessage = invalidRuleRevision
        ? (error.body?.message || "当前产品规则修订已失效。请重新选择产品并确认本次输入。")
        : error.status === 503
        ? `${recovery || "模型暂不可用，请在设置中心检查模型服务。"}任务内容已保留。`
        : (error.body?.message || error.message);
      if (currentTask?.task_id === submittedTaskId) {
        if (!input.value.trim()) input.value = retainedDraft;
        syncComposerInputHeight();
        saveTransient();
        showWorkspaceStatus(failureMessage, true);
      }
    } finally {
      submissionFeedback.finish();
      void loadTaskActivity().catch(() => {});
      processPlayback?.stop({ outcome: playbackOutcome || (submit.dataset.cancelRequested === "true" ? "cancelled" : "failed") });
      if (acceptedOperationId) reconnectingOperations.delete(`conversation:${acceptedOperationId}`);
      if (activeConversation?.taskId === submittedTaskId && activeConversation.requestId === requestId) {
        activeConversation = null;
      }
      if (!submittedTaskId || currentTask?.task_id === submittedTaskId) {
        setComposerSending(submit, conversationRequestIsActive(pendingConversationRequest));
      }
    }
  });
  bindComposerKeyboard(form);
  syncComposerInputHeight();
  syncComposerAvailability();

  document.querySelectorAll("[data-report-kind]").forEach((button) => button.addEventListener("click", async () => {
    if (!currentTask) { showReportFeedback("请先新建或选择任务。", true); return; }
    button.disabled = true;
    const taskId = currentTask.task_id;
    const kind = button.dataset.reportKind;
    const requestId = pendingReportRequest?.taskId === taskId
      && pendingReportRequest.kind === kind
      ? pendingReportRequest.requestId
      : newWorkspaceRequestId();
    pendingReportRequest = { taskId, kind, requestId };
    saveTransient();
    let operationId = "";
    try {
      const response = await request(`/api/tasks/${encodeURIComponent(taskId)}/reports`, {
        method: "POST",
        body: safeJson({ kind, background: true }),
        headers: { "X-Request-Id": requestId },
      });
      operationId = response.operation?.operation_id || "";
      if (operationId) {
        if (pendingReportRequest?.requestId === requestId) {
          pendingReportRequest.operationId = operationId;
          pendingReportRequest.status = "accepted";
          saveTransient();
        }
        void loadTasks()
          .then(() => currentTask?.task_id === taskId ? loadCurrentTaskOperations(taskId) : null)
          .catch(() => {});
      }
      const result = operationId
        ? await waitForOperation(taskId, operationId, (operation) => {
          if (pendingReportRequest?.requestId === requestId) pendingReportRequest.status = operation.state;
          showReportFeedback(operation.message || operationStates.get(operation.state) || "正在生成交付物。");
        })
        : response?.result || {};
      settleReportRequest(taskId, requestId);
      if (result.status === "needs_input") {
        showReportFeedback("当前任务还没有可用于生成报告的正式结果。请先完成收益结构、估值定价或历史回测中的至少一项分析。", true);
      } else if (result.status === "completed") {
        const label = ({ card: "简单报告", report: "详细报告", quote: "参考报价" })[kind] || "交付物";
        showReportFeedback(`${label}处理完成。报告列表会明确显示完整完成或部分完成状态。`);
        autoPreviewGeneratedHtml(result);
      } else {
        showReportFeedback("报告暂未生成。请先完成当前任务的正式分析结果。", true);
      }
      if (result.status === "completed" && currentTask?.task_id === taskId) await selectTask(taskId, false);
    } catch (error) {
      if (error.operationTerminal) settleReportRequest(taskId, requestId);
      else settleReportRequest(taskId, requestId, { keepPending: true });
      showReportFeedback(reportFailureMessage(error), true);
    } finally {
      syncReportActions();
    }
  }));

  window.addEventListener("pagehide", () => {
    modeMotion.destroy();
    workspaceHistory.cancelPending();
    taskTransition.cancel();
    conversationOutline.destroy();
    assistantAvatar.destroy();
    composerResizeObserver.disconnect();
    window.cancelAnimationFrame(composerClearanceFrame);
    saveTransient();
  }, { once: true });
  window.addEventListener("popstate", async () => {
    workspaceHistory.cancelPending();
    const nextMode = location.pathname.startsWith("/optdesk") ? "desk" : "chat";
    if (nextMode === "desk" && shell.dataset.hasDesk !== "true") {
      location.replace(`/optchat${location.search}`);
      return;
    }
    const requested = taskIdFromLocation();
    const requestedModule = new URLSearchParams(location.search).get("module");
    if (modules.has(requestedModule)) currentModule = requestedModule;
    const taskRevision = taskInteractionRevision;
    const transition = applyMode(nextMode, { updateHistory: false });
    const modeRevision = modeInteractionRevision;
    await transition;
    if (taskRevision !== taskInteractionRevision || modeRevision !== modeInteractionRevision) return;
    if (requested && requested !== currentTask?.task_id) await selectTask(requested, false).catch(() => {});
    if (!requested && currentTask) resetTaskSelection({ updateLocation: false });
  });

  const session = await initializeWorkspace(initialMode, { onModeChange: async (mode) => {
    await applyMode(mode);
    if (!currentTask && mode === "desk") {
      showWorkspaceStatus("请先新建或选择任务后再使用研究模块。", true);
    }
  } });
  if (!session) return;
  document.querySelectorAll("[data-report-kind]").forEach((button) => {
    const capability = ({
      card: "report.card.request",
      quote: "report.quote.request",
      report: "report.full.request",
    })[button.dataset.reportKind];
    button.dataset.permitted = String(session.capabilities.includes(capability));
  });
  syncReportActions();
  const researchControls = createResearchControls({
    container: form.querySelector(".composer-actions__leading"),
    request, enhanceSelects,
    canChoosePreset: session.capabilities.some(value => ["settings.model.local.write", "settings.model.write"].includes(value)),
    onError: error => showWorkspaceStatus(error.message, true),
  });
  const startupTaskId = currentMode === "desk" && canRestoreStartup() ? taskIdFromLocation() : null;
  const startupTaskRead = startupTaskId ? readTaskSnapshot(startupTaskId) : null;
  // Read an explicitly requested Desk task alongside the rail, then use the
  // normal selection guards before restoring it to the workspace.
  void startupTaskRead?.catch(() => {});
  const initialTaskReady = loadTasks().then(async () => {
    // The loading fallback can already have let the user choose a task or mode.
    if (!canRestoreStartup()) return;
    const requested = taskIdFromLocation();
    if (requested) {
      if (taskActivitySummaries.some(task => task.task_id === requested && task.archived)) showTaskArchive(true);
      await selectTask(requested, false, {
        restoreStartup: true,
        taskRead: requested === startupTaskId ? startupTaskRead : null,
      }).catch(() => {});
    }
  });
  await Promise.all([
    researchControls.refresh().catch(() => researchControls.hide()),
    configureModelPicker(modelPicker).catch(() => {}),
    initialTaskReady,
  ]);
  // A workspace entry never creates or silently resumes a task. A task exists
  // only after an explicit rail action, task URL, or the first submitted chat
  // message; this keeps a fresh OptDesk entry unbound and product-neutral.
  if (!currentTask) {
    syncTaskTitles("");
    taskState.textContent = "发送第一条消息后创建任务，或选择已有任务。";
    renderMessages(stream, [], "发送第一条消息后创建任务，并按需生成简单报告、详细报告或参考报价。");
    renderTaskOperations([], "");
  }
  if (modeInteractionRevision === 0) {
    await applyMode(currentMode, { updateHistory: false, restoreStartup: true });
  }
  if (!currentTask && !selectingTaskId) restoreTransient();
  syncComposerAvailability();
  let modelRefresh = null;
  let modelRefreshQueued = false;
  const refreshModels = () => {
    modelRefreshQueued = true;
    if (modelRefresh) return modelRefresh;
    modelRefresh = (async () => {
      while (modelRefreshQueued) {
        modelRefreshQueued = false;
        try {
          await configureModelPicker(modelPicker);
          syncComposerAvailability();
        } catch { /* Keep the current selection and retry on the next activation. */ }
      }
    })().finally(() => { modelRefresh = null; });
    return modelRefresh;
  };
  window.addEventListener("focus", refreshModels);
  window.addEventListener("pageshow", refreshModels);
  window.addEventListener(MODEL_CONFIGURATION_CHANGED, refreshModels);
  window.addEventListener("storage", event => {
    if (event.key === MODEL_CONFIGURATION_CHANGED) refreshModels();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refreshModels();
    else modeMotion.stop();
  });
  requestAnimationFrame(() => requestAnimationFrame(revealWorkspace));
}

function applyConversationStatus(response, status, taskState) {
  clearMessage(status);
  const state = String(response?.status || "").trim().toLowerCase();
  const taskCopy = {
    completed: "任务助手已更新当前任务对话。",
    needs_input: "等待补充信息后继续处理。",
    pending_approval: "等待确认后继续处理。",
    partial: "本次处理已保留，可以继续补充需求。",
    stopped_duplicate: "本次处理已安全停止，可以调整需求后继续。",
    max_rounds: "本次处理步骤较多，可以继续发送需求。",
    timed_out: "本次处理超时，任务内容已保留。",
    blocked: "当前操作受到限制，任务内容已保留。",
    cancelled: "本次任务已取消。",
    unavailable: "相关服务暂不可用，任务内容已保留。",
  };
  taskState.textContent = taskCopy[state] || "任务状态已更新。";
  const panels = status.ownerDocument.querySelectorAll('[data-runtime-process="true"][data-terminal="true"]');
  const panel = panels[panels.length - 1];
  if (panel && ["unavailable", "timed_out", "blocked"].includes(state)) {
    let notice = panel.querySelector(".process-failure");
    if (!notice) {
      notice = status.ownerDocument.createElement("p");
      notice.className = "process-failure";
      notice.setAttribute("role", "status");
      panel.prepend(notice);
    }
    notice.textContent = response?.error?.next_step || {
      unavailable: "本轮未完成，已保留对话。可继续发送需求重试。",
      timed_out: "本轮处理超时，已保留对话。可继续发送需求重试。",
      blocked: "本轮未完成，请查看运行详情后调整需求。",
    }[state];
    return;
  }
  if (state === "unavailable") {
    message(status, response?.error?.next_step || "相关服务暂不可用，请检查设置后重试。", true);
  } else if (state === "timed_out") {
    message(status, "本次处理超时，任务内容已保留；请稍后重试。", false);
  } else if (state === "blocked") {
    message(status, "当前操作受到限制，请调整需求后继续。", true);
  }
}

export function showWorkspaceStartupFailure(error) {
  const shell = document.querySelector("[data-workspace-shell]");
  shell?.setAttribute("aria-busy", "false");
  if (shell) shell.dataset.initializing = "false";
  document.body.classList.remove("workspace-body--initializing");
  const status = document.querySelector("#workspace-status");
  const signedOut = error?.status === 401 || error?.status === 403;
  message(
    status,
    signedOut
      ? "登录状态已失效，请重新登录。"
      : `工作台初始化未完成：${error?.message || "请确认OptionHelper服务可用后重试。"}`,
    true,
  );
}

if (location.pathname.startsWith("/optchat")) {
  void startWorkspace("chat").catch(showWorkspaceStartupFailure);
}
