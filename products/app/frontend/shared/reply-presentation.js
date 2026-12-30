/* Display-only normalization. Frozen results, references and model inputs stay exact. */
const terms = new Map([
  ['HTML Card', 'HTML研究简报'], ['Card', '研究简报'],
  ['monthly', '每月首个交易日入场'], ['daily', '每日入场'],
  ['complete_tenor=true', '仅使用完整期限合同'],
  ['complete_tenor=false', '允许非完整期限样本'],
  ['kind=card', '研究简报'], ['format=html', 'HTML格式'],
  ['payoffer_run', '收益结构分析'], ['pricer_run', '估值定价'],
  ['backtester_run', '历史回测'], ['reporter_run', '报告生成'],
  ['recommendation_delivery_run', '研究交付'], ['交付状态机', '报告交付流程'],
]);
const superscripts = {'-':'⁻','0':'⁰','1':'¹','2':'²','3':'³','4':'⁴','5':'⁵','6':'⁶','7':'⁷','8':'⁸','9':'⁹'};

export function withoutFactReferences(value, { streaming = false } = {}) {
  let text = String(value ?? '');
  if (streaming) {
    // A citation may be split across messages, even just after the opening bracket.
    const open = text.lastIndexOf('[');
    if (open !== -1) {
      const tail = text.slice(open + 1).replaceAll(/\s/g, '').toLowerCase();
      if ('fact:fact_'.startsWith(tail) || /^fact:fact_[a-f0-9]*$/.test(tail)) text = text.slice(0, open);
    }
  }
  return text.replace(/\[\s*fact\s*:\s*fact_[a-f0-9]{6,64}\s*\]|(?:fact\s*:\s*)?fact_[a-f0-9]{6,64}\b/gi, '');
}
function displayNumber(raw, percent, context) {
  const value = Number(raw.replaceAll('−', '-'));
  if (!Number.isFinite(value)) return raw;
  const risk = /Delta|Gamma|Vega|Theta|Rho|每点/i.test(context);
  const precision = percent && (risk || Math.abs(value) < .1) ? 8
    : percent && /净估值|净现值|理论权利金|剩余合同价值|标准误/.test(context) ? 6 : 2;
  if (value !== 0 && Math.abs(value) < (precision === 2 ? .01 : .0001)) {
    const [mantissa, exponent] = value.toExponential(2).split('e');
    return `${Number(mantissa).toString().replace('-', '−')}×10${String(Number(exponent)).split('').map(c => superscripts[c] || c).join('')}`;
  }
  return new Intl.NumberFormat('zh-CN', {maximumFractionDigits:precision,minimumFractionDigits:2}).format(value).replace('-', '−');
}
function prose(value) {
  for (const [term, label] of terms) {
    value = value.replace(new RegExp(`(?<![\\w])${term}(?![\\w])`, 'g'), label);
  }
  return value
    .replace(/\bchat-report-[a-f0-9]{12,64}\b/g, '历史报告')
    // Removing a citation can leave a second unit beyond the closing emphasis.
    .replace(/(\d\\?%)(\*{1,3}|_{1,3})?(?:[ \t]*\\?%)+/g, '$1$2')
    .replace(/(?<![\w./−-])([−-]?\d+(?:\.\d+)?(?:e[+−-]?\d+)?)\s*(%|CNY|count)(?![A-Za-z])/gi, (_, number, unit, offset, source) => {
      if (unit.toLowerCase() === 'count') return `${Number.isInteger(Number(number)) ? Number(number) : number}个`;
      const context = source.slice(Math.max(0, offset - 65), offset).split(/[。；\n]/).pop();
      return displayNumber(number, unit === '%', context) + (unit.toUpperCase() === 'CNY' ? '元' : '%');
    })
    .replace(/(?<![\w./-])-(?=\d)/g, '−');
}
export function presentAssistantReply(value) {
  // Keep executable examples, formulas, links and URLs byte-for-byte intact.
  return withoutFactReferences(value).split(/(```[\s\S]*?```|\$\$[\s\S]*?\$\$|\$[^$\n]+\$|\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]|\[[^\]\n]*\]\([^\s)]*\)|https?:\/\/[^\s<>]+|`[^`\n]+`)/g).map(part => {
    if (part.startsWith('`') && !part.startsWith('```')) {
      const raw = part.slice(1,-1);
      return terms.has(raw) ? terms.get(raw) : /^chat-report-[a-f0-9]{12,64}$/.test(raw) ? '历史报告' : part;
    }
    if (/^(?:```|\$|\\\(|\\\[|\[|https?:\/\/)/.test(part)) return part;
    return prose(part);
  }).join('');
}
