/**
 * 面板渲染冒烟测试（不需要浏览器）
 *
 * 做法：拼装 tools/ui/ 分片，用假 DOM 执行页面脚本，调 renderLive(真实 API 响应)，
 * 检查每个渲染分支是否抛错、关键字段是否被赋值。曾经靠它抓到
 * /api/live 漏传 trades 导致「最近成交」整块空白的问题。
 *
 * 用法：先起面板，然后
 *   curl -s --noproxy '*' "http://127.0.0.1:8765/api/live" -o live_probe.json
 *   node tools/smoke_dashboard.js            # 也可指定探针：node tools/smoke_dashboard.js other.json
 *
 * 断言原则：**期望值一律从探针现算，不写死账户数字。**
 * 以前这里写死了旧账户的 11.60 USD / -119.03，换个账户就整片报错——
 * 那种失败跟渲染对不对无关，只会让人误判。
 */
const fs = require('fs');
const { assemble } = require('./ui_assemble');
const src = assemble('tools/ui');
const probePath = process.argv[2] || 'live_probe.json';

let liveJson;
try {
  liveJson = JSON.parse(fs.readFileSync(probePath, 'utf8'));
} catch (e) {
  console.log(`读不到探针 ${probePath}：${e.message}`);
  console.log('先起面板，再抓一份：curl -s --noproxy \'*\' "http://127.0.0.1:8765/api/live" -o live_probe.json');
  process.exit(2);
}

const script = src.match(/<script>([\s\S]*?)<\/script>/)[1];

const made = {};
function makeEl(id) {
  const el = {
    id, textContent: '', innerHTML: '', className: '', disabled: false, title: '',
    value: '', placeholder: '',
    dataset: {}, children: [],
    // style 必须有：renderLive 会写 syncEl.style.display，缺这个字段整块渲染直接抛错
    style: {},
    classList: {
      _s: new Set(['hidden']),
      add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
      toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); },
      contains(c) { return this._s.has(c); }
    },
    querySelectorAll() { return []; },
    setAttribute() {}, appendChild(c) { this.children.push(c); return c; },
    insertBefore(c) { this.children.unshift(c); return c; },
    focus() {}, blur() {},
    addEventListener() {},
  };
  made[id] = el;
  return el;
}
global.document = {
  getElementById: id => made[id] || makeEl(id),
  // renderAutoTrade 末尾会调 fitActive() 撑满视口，它走 document.querySelector
  // 找卡片。返回 null 后 fitPane 第一行就 return（`!card` 分支），
  // 这比造一个没有 offsetParent/getBoundingClientRect 的假卡片更省事。
  querySelector: () => null,
  querySelectorAll: () => [],
  createElementNS: () => makeEl('svg' + Math.random()),
  createElement: tag => makeEl('created_' + tag + '_' + Math.random()),
  // body 必须存在：切换标签页会写 document.body.dataset.view（用来控制
  // 只属于某一页的顶部 pill），没有 body 整段脚本会在这里炸。
  body: makeEl('body'),
  hidden: false,
  // fitPane 会读 document.documentElement.scrollHeight 做自校验。假 DOM 里
  // 卡片没有 offsetParent、fitPane 提前返回，这里只是不留未定义的口子。
  documentElement: { scrollHeight: 900, clientHeight: 900, clientWidth: 1440 },
  addEventListener() {},
};
// 记下每次 fetch，用来断言「该拦的请求真的没发出去」
const fetchCalls = [];
let llmJson = null;
global.fetch = async (url, opts) => {
  const u = String(url);
  fetchCalls.push({ url: u, opts });
  if (u.includes('/api/llm/switch')) {
    return { json: async () => ({ ok: true, model: 'deepseek-flash', reply: '可用', elapsed: 1.5 }) };
  }
  if (u.includes('/api/llm')) return { json: async () => llmJson || { ok: false } };
  // 教训库：跨场次统计。返回一段真实形状的文本，用来断言面板把它渲染出来了。
  if (u.includes('/api/lessons')) {
    return { json: async () => ({
      ok: true,
      report: { lessons: 3, sessions: [{ start: 'a', end: 'b', n: 2, closes: 5 }] },
      text: '教训库 3 条 · 1 个场次\n场 1: a → b  平仓 5 笔  教训 2 条',
    }) };
  }
  return { json: async () => liveJson };
};
global.setInterval = () => 0;
// 排版调度（review.js / app-exit.js / sig-modal.js 顶层都会调）。假 DOM 没有
// 布局，回调不执行即可；缺了它整段脚本在第一句就抛，冒烟从「渲染有没有错」
// 退化成「跑不起来」。
global.requestAnimationFrame = () => 0;
global.cancelAnimationFrame = () => {};
global.URLSearchParams = class { constructor() {} set() {} toString() { return ''; } };
// window 必须有：模板末尾是裸的 window.addEventListener('resize'|'load', …)，
// 那是浏览器专用写法（不该为测试改成 typeof 判断）。缺了它整段脚本在第
// 一个 addEventListener 就抛，冒烟从「渲染有没有错」退化成「跑不起来」。
// innerHeight/scrollY 是 fitPane 量高度用的；这里给的值不重要——假 DOM 的
// 卡片没有 offsetParent，fitPane 会直接 return。
global.window = {
  innerWidth: 1440, innerHeight: 900, scrollY: 0, scrollTo() {},
  addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};

let failed = false;
(async () => {
try {
  const body = script.replace(/pollState\(\);[\s\S]*$/, '');
  const fn = new Function(body + '\n; return {renderLive, renderQuality, renderAutoTrade, atSay, atErrHtml, startAutoTrade, stopAutoTrade, resetAutoTrade, loadLessons, lpDeleteCurrent, enterTradingFullscreen, exitTradingFullscreen, updateCurtain, loadLlm, onLlmProviderChange, switchLlm, closeModal, reasonCn, mins, money, fmt, ts2str, renderTradeDetail, PROG_DIR_TEXT, atSpreadCostUsd, atSymbol, atSymbolLabel, fillSymbolOptions, atLots, paintAcctClock, qualKey};');
  const api = fn();
  api.renderLive(liveJson);
  console.log(`renderLive 执行成功（账户 ${liveJson.account && liveJson.account.login}）`);

  // 账户条的秒针（2026-11-09）：秒数要 1 秒一跳（本机时钟），
  // 但**数据滞后必须说实话**——以前那格时间是 3 秒一次的 loadLive 顺手取的，
  // 秒数一次跳 3，看着像卡住；改成本地心跳后，得靠滞后判定守住"没在假装实时"。
  const clk = String(made.acctSync.textContent || '');
  const clkOk = /^实时 · \d{2}:\d{2}:\d{2}$/.test(clk)
    && String(made.acctSync.className) === 'badge-live';
  console.log(`  秒针每秒走（本机时钟） ${clkOk ? '✓' : '✗'}（${clk}）`);
  if (!clkOk) failed = true;
  console.log(`  秒针有 1 秒心跳 ${src.includes('setInterval(paintAcctClock, 1000)') ? '✓' : '✗'}`);
  if (!src.includes('setInterval(paintAcctClock, 1000)')) failed = true;
  // 12 秒没拿到新数据 → 必须改口，不能继续写「实时」
  const realNow = Date.now;
  Date.now = () => realNow() + 12000;
  api.paintAcctClock();
  Date.now = realNow;
  const lagTxt = String(made.acctSync.textContent || '');
  const lagOk = /^滞后 \d+s$/.test(lagTxt)
    && String(made.acctSync.className) === 'badge-off';
  console.log(`  数据超过 8 秒不更新就说滞后 ${lagOk ? '✓' : '✗'}（${lagTxt}）`);
  if (!lagOk) failed = true;
  api.paintAcctClock();                 // 恢复，后面的断言仍看实时态

  const a = liveJson.account || {};
  const s = liveJson.stats || {};
  const mode = a.trade_mode === 'real' ? '真实账户'
    : (a.trade_mode === 'demo' ? '模拟账户' : (a.trade_mode || '—'));
  const checks = [
    ['账户', made.acctLogin.textContent, a.login ? '#' + a.login : '—'],
    ['模式', made.acctMode.textContent, mode],
    ['余额', made.acctBalance.textContent, `${api.fmt(a.balance)} ${a.currency || ''}`],
    ['累计净利', made.lvNet.textContent, api.money(s.net)],
    ['回撤', made.lvDd.textContent, s.max_dd_pct != null ? api.fmt(s.max_dd_pct, 1) + '%' : '—'],
  ];
  for (const [name, val, want] of checks) {
    const ok = want ? String(val).includes(want) : true;
    console.log(`  ${ok ? '✓' : '✗'} ${name}: ${val}`);
    if (!ok) failed = true;
  }

  const q = liveJson.quality || {};
  console.log(`\n近期质量：${(q.windows || []).length} 个窗口，滚动点 ${(q.rolling || []).length}`);
  const tabsHtml = made.winTabs.innerHTML;
  const tabCount = (tabsHtml.match(/class="win-tab/g) || []).length;
  console.log(`  窗口按钮 ${tabCount} 个 ${tabCount === 5 ? '✓' : '✗'}`);
  if (tabCount !== 5) failed = true;
  const kpiCount = (made.qualKpis.innerHTML.match(/class="qcell"/g) || []).length;
  console.log(`  指标卡 ${kpiCount} 个 ${kpiCount === 6 ? '✓' : '✗'}`);
  if (kpiCount !== 6) failed = true;

  // 过程指标：行数固定 5；说明列必须来自数据，不许是写死文案
  const proc = [...made.qualProc.innerHTML.matchAll(
    /<tr><td>(.*?)<\/td><td class="mono">(.*?)<\/td><td class="mini">(.*?)<\/td><\/tr>/g)];
  console.log(`  过程指标 ${proc.length} 行 ${proc.length === 5 ? '✓' : '✗'}`);
  if (proc.length !== 5) failed = true;
  for (const [, name, val, note] of proc) console.log(`    ${name} ${val} | ${note}`);
  // 用**实际渲染的窗口**判断：qualKey 默认 '20n'，windows[0] 未必是它。
  // 以前硬取 windows[0]，那个窗口样本不足、渲染窗口却足够，于是误报成
  // 「说明列仍在给结论」。护栏本身没错，错的是前提。
  const c = ((q.windows || []).find(w => w.key === api.qualKey)
             || (q.windows || [])[0] || {}).current || {};
  if (c.low_sample && proc.some(([, , , note]) => !note.includes('样本不足'))) {
    console.log('  ✗ 窗口样本不足，但说明列仍在给结论');
    failed = true;
  }

  console.log(`  滚动图: ${made.chartRolling.children.length ? '已绘制' : '空'}`);
  const warn = made.qualWarn.innerHTML;
  console.log(`  样本护栏: ${warn.includes('warn-strip') ? '已触发（该窗口样本不足或期望为负）' : '未触发'}`);

  console.log(`\n风险标记 ${(made.flagBox.innerHTML.match(/class="flag /g) || []).length} 条`);
  const markRows = (made.rowsMark.innerHTML.match(/<tr>/g) || []).length;
  console.log(`行为标记累计 ${markRows} 种 ${(liveJson.mark_summary || []).length === markRows ? '✓' : '✗'}`);
  if ((liveJson.mark_summary || []).length !== markRows) failed = true;
  if (made.rowsMark.innerHTML.includes('undefined') || made.rowsMark.innerHTML.includes('NaN')) {
    console.log('  ✗ 行为标记表出现 undefined / NaN');
    failed = true;
  }
  console.log(`AI 建议 ${(made.adviceBox.innerHTML.match(/class="n"/g) || []).length} 条`);
  console.log(`最近交易 ${(made.rowsTrade.innerHTML.match(/<tr>/g) || []).length} 行`);
  const noteInputs = (made.rowsTrade.innerHTML.match(/class="note-in"/g) || []).length;
  const noteCount = Object.keys(liveJson.trade_notes || {}).length;
  console.log(`  进场理由输入框 ${noteInputs} 个（已填 ${noteCount} 条）${noteInputs ? '✓' : '✗'}`);
  if (!noteInputs) failed = true;
  if (/value="undefined"|value="null"/.test(made.rowsTrade.innerHTML)) {
    console.log('  ✗ 进场理由输入框出现 undefined/null');
    failed = true;
  }
  console.log(`余额图: ${made.chartEquity.children.length ? '已绘制' : '空'}  日盈亏图: ${made.chartDaily.children.length ? '已绘制' : '空'}`);
  const sc = liveJson.scoring || {};
  console.log(`\n交易评分：等级 ${made.scoreGrade.textContent} (class=${made.scoreGrade.className})`);
  const dimRows = (made.scoreDims.innerHTML.match(/class="dim-row"/g) || []).length;
  console.log(`  维度行 ${dimRows} 个 ${dimRows === 6 ? '✓' : '✗'}`);
  if (dimRows !== 6) failed = true;
  console.log(`  平衡边际: ${made.beValue.textContent} | ${made.beSub.textContent}`);
  const beRows = (made.beTable.innerHTML.match(/<tr/g) || []).length;
  console.log(`  平衡线速查表 ${beRows} 行 ${beRows === 6 ? '✓' : '✗'}`);
  if (beRows !== 6) failed = true;
  if (!made.scoreGrade.textContent || made.scoreGrade.textContent === '—') failed = true;
  console.log(`API 计费表: ${made.apiMeter.textContent || '(空)'}`);
  const adviceHtml = made.adviceBox.innerHTML;
  const adviceMode = adviceHtml.includes('已过期') ? '旧复盘已过期（等重新生成）'
    : adviceHtml.includes('尚未生成复盘') ? '等待确认（不会自动调 API）'
    : adviceHtml.includes('advice-head') ? '显示缓存结果' : '空';
  console.log(`AI 面板模式: ${adviceMode}`);
  if (adviceMode === '空' && liveJson.ok) { console.log('  ✗ AI 面板空白'); failed = true; }

  // ---- AI 实时做单：用合成数据测渲染，不依赖有没有真跑过 ----
  // 重点是钉住「开仓理由」和「平仓理由」是两列：合成一条平仓记录，
  // 它的 entry_reason 来自当初的开仓行，reason 来自这次的离场判断。
  const atSample = {
    ok: true, running: true, dry_run: true, stale: false, stop_reason: null,
    symbol: 'BTCUSDm',
    symbols: [
      { symbol: 'XAUUSDm', label: '黄金 XAUUSD', point: 0.001, contract: 100.0, spread: 240, digits: 3 },
      { symbol: 'BTCUSDm', label: '比特币 BTCUSD', point: 0.01, contract: 1.0, spread: 640, digits: 2 },
    ],
    position: { direction: 1, lots: 0.01, price_open: 4000.5, p_up: 0.62, peak_pnl: 2.2 },
    float_pnl: 1.23,
    last_decision: { ts: 1790000000, kind: 'entry', p_up: 0.62, direction: 1, act: false },
    // closed/wins 刻意配成「1 赚 1 止损」：hit_rate=50%，而剔掉硬止损的
    // llm_hit_rate=100%。两个数差这么远就是为了钉住「卡片必须显示前者」。
    trades: 3, closed: 2, wins: 1, hit_rate: 0.5, pnl: -2.54,
    // 今日口径：4 笔里 1 笔硬止损，真实 3 胜 1 负。
    closed_today: 4, wins_today: 3, losses_today: 1, pnl_today: 7.86,
    llm_closes: 1, llm_hit_rate: 1.0,
    // sl_closes 必须和 closed 同源自洽：2 笔平仓里 1 笔是止损，
    // 写成 2 就会出现「1 胜 1 负，硬止损 2 笔」这种自相矛盾的副标题。
    sl_closes: 1, sl_usd: 3.0, tp_min_usd: 3.25,
    // 停滞唤醒（2026-10-29）：默认开、180 秒。面板必须把它画出来，
    // 否则「面板显示 3.25、实际还多一条放行规则」又是两套口径。
    stale_wake: true, stale_sec: 180,
    max_hold_sec: 3600, guard_sec: 5.0, cfg: { interval_sec: 60, lots: 0.2 },
    pending_reviews: 1, next_review_ts: Math.floor(Date.now() / 1000) + 240,
    dir_recent: { n: 10, long: 9, short: 1, skew: true },
    cache: { calls: 3, hit_tokens: 896, miss_tokens: 1094, hit_rate: 0.4503 },
    // 态势带（2026-11-05）：打法由后端按 regime + cfg 现算，空仓也有文案。
    // 这里故意造一个已过期的状态 + 一笔逆模型成交，钉住大字与描金边。
    playbook: {
      regime: 'range', name: '震荡市', action: '低买高卖',
      detail: 'tp 3.25 / 1h · 等待锚点生效', interval_sec: 60,
      ts: 1790000000, age_sec: 840, stale: true,
    },
    vs_actual: {
      slots: [
        { ts: 1790000000, p_up: 0.44, model_dir: -1, actual_dir: 0, ticket: null, magic: null, pnl: null, against: false },
        { ts: 1790000060, p_up: 0.45, model_dir: -1, actual_dir: 0, ticket: null, magic: null, pnl: null, against: false },
        { ts: 1790000120, p_up: 0.62, model_dir: 1, actual_dir: -1, ticket: 1001, magic: 0, pnl: -7.51, against: true },
        { ts: 1790000180, p_up: 0.45, model_dir: -1, actual_dir: 0, ticket: null, magic: null, pnl: null, against: false },
        { ts: 1790000240, p_up: 0.44, model_dir: -1, actual_dir: 0, ticket: null, magic: null, pnl: null, against: false },
        { ts: 1790000300, p_up: 0.62, model_dir: 1, actual_dir: 1, ticket: 1002, magic: 20261022, pnl: 2.2, against: false },
        { ts: 1790000360, p_up: 0.44, model_dir: -1, actual_dir: 0, ticket: null, magic: null, pnl: null, against: false },
        { ts: 1790000420, p_up: 0.42, model_dir: -1, actual_dir: 0, ticket: null, magic: null, pnl: null, against: false },
      ],
      against: 1, net: -7.51, trades: 2, interval_sec: 60,
    },
    recent: [
      { ts: 1790000000, kind: 'open', ticket: 1001, direction: 1, p_up: 0.62,
        reason: '近 5 根连阳', source: 'llm' },
      { ts: 1790000060, kind: 'close', ticket: 1001, direction: 1, pnl: 0.88,
        peak_pnl: 2.2, entry_reason: '近 5 根连阳', reason: '动能衰竭', source: 'llm' },
      { ts: 1790000120, kind: 'skip', reason: '平仓后冷却中，还需 20 秒' },
      { ts: 1790000180, kind: 'review', direction: 1, pnl: 0.88,
        lesson: '第一根大阳线后追多容易吃回撤' },
      { ts: 1790000240, kind: 'close', ticket: 1002, direction: -1, pnl: -3.42,
        peak_pnl: 0.0, entry_reason: '跌破前低', source: 'sl',
        reason: '硬止损：浮亏 -3.42 触及 -3.00' },
    ],
  };
  api.renderAutoTrade(atSample);
  // 默认过滤掉「跳过 / 继续持有」：样例 5 行里有 1 行 skip，所以只该剩 4 行。
  // 这条钉住的是「一小时的流水里 90% 是 skip 行、会把平仓行冲掉」这个教训。
  const atRows = (made.rowsAuto.innerHTML.match(/<tr/g) || []).length;
  console.log(`\nAI 做单表默认 ${atRows} 行 ${atRows === 4 ? '✓' : '✗'}（跳过被过滤）`);
  if (atRows !== 4) failed = true;
  const hintTxt = String(made.atRowsHint.textContent || '');
  console.log(`  计数提示 ${hintTxt.includes('共 5 条') && hintTxt.includes('显示 4 条') ? '✓' : '✗'} (${hintTxt})`);
  if (!(hintTxt.includes('共 5 条') && hintTxt.includes('显示 4 条'))) failed = true;
  // 勾上开关必须能看到全量
  made.atShowSkip.checked = true;
  api.renderAutoTrade(atSample);
  const atRowsAll = (made.rowsAuto.innerHTML.match(/<tr/g) || []).length;
  console.log(`  勾选后显示全量 ${atRowsAll} 行 ${atRowsAll === 5 ? '✓' : '✗'}`);
  if (atRowsAll !== 5) failed = true;
  made.atShowSkip.checked = false;
  api.renderAutoTrade(atSample);
  const atCols = (made.rowsAuto.innerHTML.match(/<td/g) || []).length / Math.max(atRows, 1);
  // 6 列是 2026-11-04 定的：原来 11 列里「来源 / 开仓理由 / 平仓理由 / 详情」
  // 占四列，1280 宽下必须横向滚才看得到盈亏。现在来源并进动作徽章，
  // 两种理由各留一列（带 title 全文）。这条守住「不许再涨回两位数」。
  console.log(`  每行 ${atCols} 列 ${atCols === 6 ? '✓' : '✗'}（开仓理由 / 平仓理由 / 详情 分列）`);
  if (atCols !== 6) failed = true;
  const detailBtns = (made.rowsAuto.innerHTML.match(/tradeDetailShow/g) || []).length;
  console.log(`  open/close 行带「详情」按钮 ${detailBtns >= 2 ? '✓' : '✗'}（${detailBtns} 个）`);
  if (detailBtns < 2) failed = true;

  // 每秒轮询时数据大多数时候一个字都没变，表格不该重画（重画会清掉文字选中、
  // 把滚动弹回顶部）。探针：先塞一个哨兵，再用**同一份数据**渲染——哨兵还在
  // 就说明跳过了；换成新数据必须真重画，否则就成了「卡住不更新」。
  made.rowsAuto.innerHTML = 'SENTINEL';
  api.renderAutoTrade(atSample);
  const noRepaintOk = made.rowsAuto.innerHTML === 'SENTINEL';
  console.log(`  相同数据不重画表格 ${noRepaintOk ? '✓' : '✗'}`);
  if (!noRepaintOk) failed = true;
  const changedSample = JSON.parse(JSON.stringify(atSample));
  changedSample.recent[0].reason = '换了一条理由';
  api.renderAutoTrade(changedSample);
  const repaintOk = made.rowsAuto.innerHTML !== 'SENTINEL'
    && made.rowsAuto.innerHTML.includes('换了一条理由');
  console.log(`  数据变了必须重画 ${repaintOk ? '✓' : '✗'}`);
  if (!repaintOk) failed = true;
  api.renderAutoTrade(atSample);        // 还原，后面的断言仍看原始数据

  // 品种选择：下拉框必须由后端 symbols 填充，且运行中锁定并显示实际在跑的品种
  const symHtml = String(made.atSymbol.innerHTML || '');
  const optCount = (symHtml.match(/<option/g) || []).length;
  console.log(`  品种下拉 ${optCount} 个 ${optCount === 2 ? '✓' : '✗'}`);
  if (optCount !== 2) failed = true;
  console.log(`  下拉含 BTC ${symHtml.includes('BTCUSDm') ? '✓' : '✗'}`);
  if (!symHtml.includes('BTCUSDm')) failed = true;
  console.log(`  运行中锁定品种 ${made.atSymbol.disabled === true ? '✓' : '✗'}`);
  if (made.atSymbol.disabled !== true) failed = true;
  console.log(`  对齐到实际在跑的品种 ${made.atSymbol.value === 'BTCUSDm' ? '✓' : '✗'}（${made.atSymbol.value}）`);
  if (made.atSymbol.value !== 'BTCUSDm') failed = true;
  // 点差成本必须按品种算：BTC 640×0.01×0.01×1 = 0.064，不是黄金的 0.24
  const btcCost = api.atSpreadCostUsd(0.01);
  const costOk = btcCost != null && Math.abs(btcCost - 0.064) < 1e-9;
  console.log(`  BTC 点差成本按品种计算 ${costOk ? '✓' : '✗'}（${btcCost}）`);
  if (!costOk) failed = true;
  // 手数（2026-11-09）：界面上说几手，就必须发几手。三件事都要对上——
  // 运行中锁住、对齐到实际在跑的那一档、点差估算按这一档算。
  // 少了任何一条，界面说 0.01 而实际发 0.2 手，止损金额也差 20 倍。
  console.log(`  运行中锁定手数 ${made.atLots.disabled === true ? '✓' : '✗'}`);
  if (made.atLots.disabled !== true) failed = true;
  console.log(`  对齐到实际手数 ${made.atLots.value === '0.2' ? '✓' : '✗'}（${made.atLots.value}）`);
  if (made.atLots.value !== '0.2') failed = true;
  const bigCost = api.atSpreadCostUsd(0.2);
  const costScales = bigCost != null && Math.abs(bigCost - 0.064 * 20) < 1e-9;
  console.log(`  点差成本随手数放大 ${costScales ? '✓' : '✗'}（${bigCost}）`);
  if (!costScales) failed = true;
  const lotsHint = String(made.atModeHint.textContent || '');
  console.log(`  提示条写明手数 ${lotsHint.includes('0.2 手') ? '✓' : '✗'}（${lotsHint}）`);
  if (!lotsHint.includes('0.2 手')) failed = true;
  // 兜底：控件被摘掉时不能按 0 手发单（0 手 = 券商直接拒），必须回落到 0.01
  const keepLots = made.atLots.value;
  made.atLots.value = '';
  console.log(`  读不到控件时回落 0.01 ${api.atLots() === 0.01 ? '✓' : '✗'}（${api.atLots()}）`);
  if (api.atLots() !== 0.01) failed = true;
  made.atLots.value = keepLots;
  if (made.rowsAuto.innerHTML.includes('undefined') || made.rowsAuto.innerHTML.includes('NaN')) {
    console.log('  ✗ AI 做单表出现 undefined / NaN');
    failed = true;
  }
  console.log(`  平仓行带开仓理由 ${made.rowsAuto.innerHTML.includes('近 5 根连阳') ? '✓' : '✗'}`);
  const lessonShown = made.rowsAuto.innerHTML.includes('第一根大阳线后追多容易吃回撤');
  console.log(`  复盘行显示结论 ${lessonShown ? '✓' : '✗'}`);
  if (!lessonShown) failed = true;
  // 胜率口径（全部已平仓单，硬止损算在内）。原来这块有独立的 KPI 卡
  // （atHit / atHitSub），做单台 v2 改版时并入状态带：现在只有「3 胜 1 负」
  // 这种胜负笔数，**不再出现命中率百分比**——那个数字的分母会剔掉硬止损，
  // 样例里 2 笔平仓 1 笔止损，写成命中率就是 100% 的自我安慰。
  // 断言因此从「显示 50.0%」变成「必须写胜负笔数、且不许出现命中」。
  const cacheTxt = String(made.atCache.textContent || '');
  console.log(`  缓存命中率显示 ${cacheTxt.includes('45.0%') ? '✓' : '✗'} (${cacheTxt.trim() || '空'})`);
  if (!cacheTxt.includes('45.0%')) failed = true;

  // 平仓后要等 7 根 K 线才复盘：等待期间面板必须说清"还要走几根"，
  // 否则用户看到平仓了却没有复盘，会以为坏了。
  const pendTxt = String(made.atPending.textContent || '');
  console.log(`  待复盘提示 ${pendTxt.includes('待复盘') ? '✓' : '✗'} (${pendTxt.trim() || '空'})`);
  if (!pendTxt.includes('待复盘')) failed = true;

  // 只做多这种偏置必须能一眼看出来：多空分布 + 偏斜警告
  const dirTxt = String(made.atDir.textContent || '');
  console.log(`  多空偏斜提示 ${dirTxt.includes('偏斜') ? '✓' : '✗'} (${dirTxt.trim() || '空'})`);
  if (!dirTxt.includes('偏斜')) failed = true;

  // ---- 单笔交易溯源弹窗：程序建议 vs 模型判断必须两列都显示 ----
  // 这两份数据钉住两个分支：(1) 完整档案（终端在线、重建出结构）
  // (2) 降级档案（终端离线，原料不可得）——降级时绝不能显示假数据，
  //     必须出现"原始行情没存盘"的说明。
  const tradeFull = {
    ok: true, ticket: 12345,
    open: { ts: 1790000000, kind: 'open', ticket: 12345, direction: -1, lots: 0.01,
            price: 4027.413, p_up: 0.2, reason: '贴上沿，窄幅震荡，考虑做空', source: 'llm' },
    close: { ts: 1790000060, kind: 'close', ticket: 12345, pnl: 0.68, hit: true,
             held_sec: 60, reason: '连续 1 根阴线', source: 'llm' },
    review: { lesson: '等反抽再空', regime: 'range' },
    result: { pnl: 0.68, hit: true, held_sec: 60, exit_source: 'llm' },
    recon: { bars: 'T-13  10-23 11:33  4022.8  4023.8  4021.8  4022.8',
             structure: '结构 ER=0.08（净移动 -0.412（下行）/ 总行程 5.100）｜位置判定：贴上沿（程序倾向：可考虑做空）',
             prog_dir: -1, ticks: 'tick 合计 1800 笔', note: null,
             feat: { ok: true, symbol: 'XAUUSDm', tf: 'M1', n: 14,
                     er: 0.08, drift: -0.412, pos: 0.92, span: 5.1,
                     streak: -3, atr: 0.412, span_atr: 12.38,
                     regime: 'range', prog_dir: -1,
                     mtf: { tf: 'M5', er: 0.62, pos: 0.88, regime: '单边上行', span_atr: 5.2 } },
             mtf: { tf: 'M5', er: 0.62, pos: 0.88, regime: '单边上行', span_atr: 5.2 } },
    judgement: { prog_dir: -1, model_dir: -1, agree_field: true, p_up: 0.2,
                 model_reason: '贴上沿，窄幅震荡，考虑做空', verdict: '一致' },
  };
  const htmlFull = api.renderTradeDetail(tradeFull);
  const fullChecks = [
    ['方向/手数', htmlFull.includes('空 0.01 手')],
    ['开仓价', htmlFull.includes('4027.413')],   // 字段名写错会退化成「@ —」
    ['盈亏金额', htmlFull.includes('0.68')],
    ['平仓方式', htmlFull.includes('模型判断平仓')],
    ['程序建议', htmlFull.includes('做空')],
    ['模型 p_up', htmlFull.includes('20%')],
    ['裁决', htmlFull.includes('一致')],
    ['结构行', htmlFull.includes('ER=0.08')],
    ['K 线原料', htmlFull.includes('T-13')],
    ['复盘教训', htmlFull.includes('等反抽再空')],
    // 特征快照（2026-10-26 起落盘）：快照优先，重建只是补充
    ['快照标注', htmlFull.includes('决策时刻落盘')],
    ['ER 数值', htmlFull.includes('0.08')],
    ['ATR 倍数', htmlFull.includes('12.4')],
    ['M5 背景', htmlFull.includes('M5 背景') && htmlFull.includes('单边上行')],
  ];
  for (const [name, ok] of fullChecks) {
    console.log(`  溯源·${name} ${ok ? '✓' : '✗'}`);
    if (!ok) failed = true;
  }
  if (htmlFull.includes('undefined') || htmlFull.includes('NaN')) {
    console.log('  ✗ 溯源弹窗出现 undefined / NaN');
    failed = true;
  }

  const tradeDegraded = JSON.parse(JSON.stringify(tradeFull));
  tradeDegraded.recon = { bars: null, structure: null, prog_dir: null, ticks: null,
                          note: '终端未连接，历史行情无法重建' };
  tradeDegraded.judgement = { prog_dir: null, model_dir: -1, agree_field: null,
                              p_up: 0.2, model_reason: '贴上沿', verdict: null };
  const htmlDeg = api.renderTradeDetail(tradeDegraded);
  console.log(`  溯源·降级说明 ${htmlDeg.includes('原始行情没存盘') ? '✓' : '✗'}`);
  if (!htmlDeg.includes('原始行情没存盘')) failed = true;
  console.log(`  溯源·降级不说假话 ${!htmlDeg.includes('ER=') && !htmlDeg.includes('T-13') ? '✓' : '✗'}`);
  if (htmlDeg.includes('ER=') || htmlDeg.includes('T-13')) failed = true;
  console.log(`  溯源·旧数据无建议时标注 ${htmlDeg.includes('旧数据未记录') ? '✓' : '✗'}`);
  if (!htmlDeg.includes('旧数据未记录')) failed = true;

  // 程序止损笔数必须显示：止损多 = 入场方向差，和"模型平得差"不是一回事
  const slTxt = String(made.atSl.textContent || '');
  const slOk = slTxt.includes('程序止损 1 笔') && slTxt.includes('3.00') && slTxt.includes('3.25');
  console.log(`  程序止损提示 ${slOk ? '✓' : '✗'} (${slTxt.trim() || '空'})`);
  if (!slOk) failed = true;

  // 出场闸门胶囊：数字必须来自实际 cfg。页面写 3.25 而实际跑 0（关掉）
  // 是最坏的一种谎——用户会以为有保护，其实没有。
  const gSl = String(made.atGateSlV.textContent || '');
  const gTp = String(made.atGateTpV.textContent || '');
  const gGuard = String(made.atGateGuardV.textContent || '');
  const gHold = String(made.atGateHoldV.textContent || '');
  const gateOk = gSl.includes('3.00') && gTp.includes('3.25')
    && gGuard.includes('5') && gHold.includes('60');
  console.log(`  出场闸门胶囊 ${gateOk ? '✓' : '✗'} (止损 ${gSl} / 快查 ${gGuard} / 止盈 ${gTp} / 上限 ${gHold})`);
  if (!gateOk) failed = true;

  // 金额必须带货币单位（2026-11-09）：手数可选后这格会变（0.01 手 −3.00、
  // 0.05 手 −15.00），而美分户的 15.00 是 15 分。只写数字时「−15.00」
  // 会被读成 15 美元——差 100 倍，而且看起来完全正常。
  const unitOk = gSl.includes('USD') && gTp.includes('USD');
  api.renderAutoTrade({ ...atSample, money_unit: 'USC' });
  const centSl = String(made.atGateSlV.textContent || '');
  const centTp = String(made.atGateTpV.textContent || '');
  const centOk = centSl.includes('USC') && centTp.includes('USC');
  api.renderAutoTrade(atSample);
  console.log(`  金额带货币单位 ${unitOk && centOk ? '✓' : '✗'}（USD: ${gSl} / USC: ${centSl} / ${centTp}）`);
  if (!(unitOk && centOk)) failed = true;

  // 停滞唤醒胶囊：180 秒 → 「每 3 分钟」。它不改阈值，但改变了「模型什么时候
  // 能看到这笔单」，属于必须可见的那一类规则。
  const gStale = String(made.atGateStaleV.textContent || '');
  const staleOk = gStale.includes('3 分钟');
  console.log(`  停滞唤醒胶囊 ${staleOk ? '✓' : '✗'} (${gStale})`);
  if (!staleOk) failed = true;

  // 关掉的规则必须标 off 并显示「关闭」，不能留着一个不存在的数字
  const savedAt = { ...atSample };
  api.renderAutoTrade({ ...atSample, sl_usd: 0, guard_sec: 0, tp_min_usd: 0 });
  const offOk = String(made.atGateSlV.textContent).includes('关闭')
    && String(made.atGateGuardV.textContent).includes('关闭')
    && String(made.atGateTpV.textContent).includes('关闭')
    && String(made.atGateSl.className).includes('off')
    && String(made.atGateGuard.className).includes('off');
  console.log(`  闸门关闭时显示「关闭」 ${offOk ? '✓' : '✗'}`);
  if (!offOk) failed = true;

  // 快查间隔 ≥ 决策间隔等于没开（_wait_next 会夹到 interval_sec），也要标关闭
  api.renderAutoTrade({ ...atSample, guard_sec: 90, cfg: { interval_sec: 60 } });
  const clampOk = String(made.atGateGuardV.textContent).includes('关闭');
  console.log(`  快查间隔不小于决策间隔时标关闭 ${clampOk ? '✓' : '✗'}`);
  if (!clampOk) failed = true;
  api.renderAutoTrade(savedAt);

  // 到过门槛后的复核标记（2026-10-29）：position.tp_reached_ts 存在时，
  // 状态带必须写明「每 N 秒复核」。否则用户看到 reason 里那句「暂不调模型」，
  // 会以为程序把这笔单忘了——10-29 那笔空单（峰值 +7.39 回落到 +6.08）
  // 就是这么被问出来的。
  const reaskLd = {
    ts: 1790000100, kind: 'exit', close: false, source: 'tp_recheck',
    reason: '浮盈 +6.08 已回落到门槛 7.00 以内，但本笔到过门槛；40s 后复核，暂不调模型',
  };
  api.renderAutoTrade({ ...atSample, tp_reask_sec: 60,
                        position: { ...atSample.position, tp_reached_ts: 1790000000 },
                        last_decision: reaskLd });
  const reaskTag = String(made.atWhyTag.textContent || '');
  const reaskOk = reaskTag.includes('60s 复核');
  console.log(`  到过门槛的复核标记 ${reaskOk ? '✓' : '✗'} (${reaskTag})`);
  if (!reaskOk) failed = true;
  // 理由原话现在写在决策环（ringWhy）。状态带刻意只留一个标签：
  // 上一版那条带子挂 3 行、104px 高，而环里有更大的版面写同一件事。
  const reaskWhy = String(made.ringWhy.textContent || '');
  console.log(`  复核理由原样上屏 ${reaskWhy.includes('到过门槛') ? '✓' : '✗'} (${reaskWhy.trim()})`);
  if (!reaskWhy.includes('到过门槛')) failed = true;
  // 关掉（tp_reask_sec=0）→ 退回普通「持仓中」，不许留一个不存在的节拍
  api.renderAutoTrade({ ...atSample, tp_reask_sec: 0,
                        position: { ...atSample.position, tp_reached_ts: 1790000000 },
                        last_decision: reaskLd });
  const plainTag = String(made.atWhyTag.textContent || '');
  console.log(`  规则关闭时不标复核 ${plainTag === '持仓中' ? '✓' : '✗'} (${plainTag})`);
  if (plainTag !== '持仓中') failed = true;
  // 没到过门槛的普通持仓 → 同样不许标复核
  api.renderAutoTrade({ ...atSample, tp_reask_sec: 60, last_decision: reaskLd });
  const noMarkTag = String(made.atWhyTag.textContent || '');
  console.log(`  未到过门槛不标复核 ${noMarkTag === '持仓中' ? '✓' : '✗'} (${noMarkTag})`);
  if (noMarkTag !== '持仓中') failed = true;

  // 冷静期（2026-11-09）：超时 / 否决后那 180 秒，标签必须写「还要等多久」，
  // 不能写「超时未答」这种过去式——11-09 实盘用户看到「过期」以为线程死了，
  // 实际是设计内的静默（入场侧这段连模型都不调）。
  const T0 = 1790000000;
  const cdLd = { ts: T0, kind: 'entry', act: true, p_up: 0.5, direction: 1,
                 answer: 'expired', deny_until: T0 + 125 };
  api.renderAutoTrade({ ...atSample, position: null, server_ts: T0,
                        assist_deny_until: { entry: T0 + 125 },
                        assist_cfg: { deny_cooldown: 180 }, last_decision: cdLd });
  const cdTag = String(made.atWhyTag.textContent || '');
  const cdCls = String(made.atWhyTag.className || '');
  const cdTip = String(made.atWhyTag.title || '');
  const cdOk = cdTag === '冷静期 · 还剩 2:05' && cdCls.includes('is-cool')
    && cdTip.includes('不调模型');
  console.log(`  冷静期写成倒计时 ${cdOk ? '✓' : '✗'} (${cdTag})`);
  if (!cdOk) failed = true;
  // 每秒轮询就会重算：server_ts 前进 1 秒，倒计时要跟着少 1 秒。
  api.renderAutoTrade({ ...atSample, position: null, server_ts: T0 + 1,
                        assist_deny_until: { entry: T0 + 125 }, last_decision: cdLd });
  const cdTick = String(made.atWhyTag.textContent || '');
  console.log(`  冷静期逐秒递减 ${cdTick === '冷静期 · 还剩 2:04' ? '✓' : '✗'} (${cdTick})`);
  if (cdTick !== '冷静期 · 还剩 2:04') failed = true;
  // 到期后必须退回普通标签，不许留一个 0:00 的倒计时。
  api.renderAutoTrade({ ...atSample, position: null, server_ts: T0 + 200,
                        assist_deny_until: { entry: T0 + 125 }, last_decision: cdLd });
  const cdEnd = String(made.atWhyTag.textContent || '');
  console.log(`  冷静期结束退回标签 ${cdEnd === '超时未答' ? '✓' : '✗'} (${cdEnd})`);
  if (cdEnd !== '超时未答') failed = true;
  // 出场槽位含义不同：只是不弹窗，模型仍在评估。混着写会让人以为全停了。
  api.renderAutoTrade({ ...atSample, server_ts: T0,
                        assist_deny_until: { exit: T0 + 72 },
                        last_decision: { ts: T0, kind: 'exit', close: false,
                                         reason: '人工否决平仓，继续持有' } });
  const exTag = String(made.atWhyTag.textContent || '');
  const exTip = String(made.atWhyTag.title || '');
  const exOk = exTag === '持仓中 · 暂停弹窗 1:12' && exTip.includes('模型仍在评估');
  console.log(`  出场冷静期单独措辞 ${exOk ? '✓' : '✗'} (${exTag})`);
  if (!exOk) failed = true;
  // 线程已停：state 里的 assist_deny_until 不会被清掉，但这会儿没有"还在等"。
  // 显示倒计时等于骗人——用户会以为过几分钟它会自己恢复。
  api.renderAutoTrade({ ...atSample, running: false, position: null, server_ts: T0,
                        assist_deny_until: { entry: T0 + 125 }, last_decision: cdLd });
  const cdStop = String(made.atWhyTag.textContent || '');
  console.log(`  停止后不显示冷静期 ${!cdStop.includes('冷静期') ? '✓' : '✗'} (${cdStop})`);
  if (cdStop.includes('冷静期')) failed = true;
  api.renderAutoTrade(savedAt);

  // 峰值浮盈：持仓卡和流水行都要有。跟实际盈亏并排看才分得清
  // 「摸到了又吐回去」和「一路没回头」——两者要改的地方完全相反。
  // 「峰值」二字在持仓卡的行标签里（静态 HTML），这里查数字落位。
  const posSub = String(made.posPeak.textContent || '');
  const peakOk = posSub.includes('2.20');
  console.log(`  持仓显示峰值浮盈 ${peakOk ? '✓' : '✗'} (${posSub})`);
  if (!peakOk) failed = true;
  const peakRowOk = String(made.rowsAuto.innerHTML).includes('峰 +2.20');
  console.log(`  流水行显示峰值 ${peakRowOk ? '✓' : '✗'}`);
  if (!peakRowOk) failed = true;

  // 趋势单的止盈线其实是**复核门槛**（2026-11-09）：浮盈 65、线上写 35，
  // 用户会拿它当目标价，于是"早就该平了却没平"看起来像失控。
  api.renderAutoTrade({ ...atSample, tp_min_trend: 35.0, tp_reask_sec: 60,
                        position: { ...atSample.position, plan: 'trend' } });
  const tCap = String(made.rTpCap.textContent || '');
  const tTip = String(made.rTpCap.title || '');
  const tOk = tCap === '复核门槛 35.00' && tTip.includes('不自动平仓');
  console.log(`  趋势单止盈线改名复核门槛 ${tOk ? '✓' : '✗'} (${tCap})`);
  if (!tOk) failed = true;
  // 震荡单维持「止盈」：那一档摸到门槛模型就给平，叫门槛没歧义。
  api.renderAutoTrade({ ...atSample, position: { ...atSample.position, plan: 'range' } });
  const rCap = String(made.rTpCap.textContent || '');
  console.log(`  震荡单仍写止盈 ${rCap === '止盈 3.25' ? '✓' : '✗'} (${rCap})`);
  if (rCap !== '止盈 3.25') failed = true;

  // 过门槛之后刻度尺必须继续有信息量（2026-11-09 实盘）：浮盈 72.47、门槛 35，
  // 原来轴上限恒为 35，填充条和峰值线双双钉在右端——赚多少、回吐多少长得一样，
  // 用户原话"这种表现都没意义了"。轴按峰值阶梯放大后：门槛线左移、峰值线可见、
  // 条子留得住进展。轴上限 = niceCeil(73.07 × 1.15 = 84.03) = 100。
  api.renderAutoTrade({ ...atSample, tp_min_trend: 35.0, float_pnl: 72.47,
                        position: { ...atSample.position, plan: 'trend', peak_pnl: 73.07 } });
  const fw = String(made.rFill.style.width || '');
  const pkL = String(made.rPeak.style.left || '');
  const tpL = String(made.rTp.style.left || '');
  const rlb = String(made.rulerLb.textContent || '');
  const rv = String(made.rulerV.textContent || '');
  const scaleOk = fw === '72.5%' && pkL === '73.1%' && tpL === '35.0%';
  console.log(`  过门槛后刻度尺不被钉死 ${scaleOk ? '✓' : '✗'} (填 ${fw} / 峰 ${pkL} / 门槛 ${tpL})`);
  if (!scaleOk) failed = true;
  const rlbOk = rlb.includes('满格 100.00');
  console.log(`  放大时标出满格 ${rlbOk ? '✓' : '✗'} (${rlb})`);
  if (!rlbOk) failed = true;
  const rvOk = rv === '已过门槛 +72.47 · 回吐 0.60';
  console.log(`  过门槛后报回吐 ${rvOk ? '✓' : '✗'} (${rv})`);
  if (!rvOk) failed = true;
  // 门槛线翻到右侧：线落在左半边时标签贴左侧会压住保本触发那根线的标签
  const tpFlipOk = String(made.rTp.style.right) === 'auto';
  console.log(`  门槛线标签避让 ${tpFlipOk ? '✓' : '✗'} (right=${made.rTp.style.right})`);
  if (!tpFlipOk) failed = true;
  // 正好在峰值时不能算出"回吐 0.00"（浮点噪声会写成 0.0000000001）
  api.renderAutoTrade({ ...atSample, tp_min_trend: 35.0, float_pnl: 73.07,
                        position: { ...atSample.position, plan: 'trend', peak_pnl: 73.07 } });
  const rvPeak = String(made.rulerV.textContent || '');
  const peakLbOk = rvPeak === '已过门槛 +73.07 · 在峰值';
  console.log(`  峰值处写「在峰值」 ${peakLbOk ? '✓' : '✗'} (${rvPeak})`);
  if (!peakLbOk) failed = true;
  // 没跨门槛时轴仍然等于 tp：这一档的像素表现必须与本版之前完全一致，
  // 否则震荡单（门槛 3.25、浮盈 1.23 → 37.8%）会被顺手改掉。
  api.renderAutoTrade(savedAt);
  const flatTp = String(made.rTp.style.left || '');
  const flatFill = String(made.rFill.style.width || '');
  const flatLb = String(made.rulerLb.textContent || '');
  const flatOk = flatTp === '100.0%' && flatFill === '37.8%' && !flatLb.includes('满格');
  console.log(`  未过门槛时轴不变 ${flatOk ? '✓' : '✗'} (门槛 ${flatTp} / 填 ${flatFill})`);
  if (!flatOk) failed = true;
  api.renderAutoTrade(savedAt);

  // 常驻状态带：三件事——在不在跑 / 有没有仓 / 现在多少。
  // 这条是给「瞄一眼」服务的，所以任何一处写错都等于整个面板失去意义。
  const sbState = String(made.atBarState.textContent || '');
  const sbPos = String(made.atBarPos.innerHTML || '');
  const sbStat = String(made.atBarStat.innerHTML || '');
  const sbStateOk = sbState.includes('运行中') && sbState.includes('纸面')
    && String(made.atBar.className).includes('on');
  console.log(`  状态带·运行状态 ${sbStateOk ? '✓' : '✗'} (${sbState})`);
  if (!sbStateOk) failed = true;
  const sbPosOk = sbPos.includes('多') && sbPos.includes('4000.500')
    && sbPos.includes('+1.23') && sbPos.includes('+2.20');
  console.log(`  状态带·持仓与浮盈 ${sbPosOk ? '✓' : '✗'}`);
  if (!sbPosOk) failed = true;
  const sbStatOk = sbStat.includes('已平') && sbStat.includes('累计')
    && sbStat.includes('3 胜 1 负') && !sbStat.includes('命中');
  console.log(`  状态带·战绩 ${sbStatOk ? '✓' : '✗'}`);
  if (!sbStatOk) failed = true;
  console.log(`  运行中「关闭并清仓」可用 ${made.atBarStop.disabled === false ? '✓' : '✗'}`);
  if (made.atBarStop.disabled !== false) failed = true;

  // 空仓 + 未运行：状态带不能还显示持仓，按钮必须禁用
  api.renderAutoTrade({ ...atSample, running: false, position: null, float_pnl: null });
  const sbIdle = String(made.atBarPos.innerHTML || '');
  const sbIdleState = String(made.atBarState.textContent || '');
  const sbIdleOk = sbIdle.includes('空仓')
    && !sbIdleState.includes('运行中')
    && made.atBarStop.disabled === true;
  console.log(`  状态带·未运行时空仓且禁用按钮 ${sbIdleOk ? '✓' : '✗'}`);
  if (!sbIdleOk) failed = true;
  api.renderAutoTrade(savedAt);

  // 全屏提醒幕布：按钮点了要能盖上、要显示当前持仓，Esc/退出全屏要能收掉
  api.enterTradingFullscreen();
  const curtainUp = !made.atCurtain.classList.contains('hidden');
  console.log(`  全屏幕布可打开 ${curtainUp ? '✓' : '✗'}`);
  if (!curtainUp) failed = true;
  const curtTxt = String(made.atCurtainStat.innerHTML || '');
  console.log(`  幕布显示当前状态 ${curtTxt.includes('当前持仓') ? '✓' : '✗'}`);
  if (!curtTxt.includes('当前持仓')) failed = true;

  // 三种状态的标题必须各不相同。这块屏是「路人第一眼看到的东西」，
  // 停着还写「请勿操作」、或者读不到后端就断言「AI 已停止」，都是撒谎。
  const curtTitle = () => String(made.atCurtainTitle.textContent || '');
  api.updateCurtain(atSample);
  const cRun = curtTitle().includes('请勿操作')
    && String(made.atCurtainState.textContent).includes('运行中')
    && !made.atCurtain.classList.contains('is-stopped');
  console.log(`  幕布·运行中 ${cRun ? '✓' : '✗'} (${curtTitle()})`);
  if (!cRun) failed = true;

  // 幕布上的「今日累计」必须带胜负笔数，**不许写命中率**：
  // 那个百分比的分母剔掉了硬止损，4 笔里 1 笔止损会显示成 100%。
  const curtStatHtml = String(made.atCurtainStat.innerHTML || '');
  const cTally = curtStatHtml.includes('3 胜 1 负')
    && curtStatHtml.includes('今日累计')
    && !curtStatHtml.includes('命中');
  console.log(`  幕布·今日累计写胜负不写命中率 ${cTally ? '✓' : '✗'}`);
  if (!cTally) failed = true;
  const cTodayMoney = curtStatHtml.includes('+7.86');
  console.log(`  幕布·今日累计用今日口径 ${cTodayMoney ? '✓' : '✗'}`);
  if (!cTodayMoney) failed = true;

  api.updateCurtain({ ...atSample, running: false, position: null, float_pnl: null });
  const cStop = curtTitle().includes('已停止')
    && made.atCurtain.classList.contains('is-stopped');
  console.log(`  幕布·已停止转红 ${cStop ? '✓' : '✗'} (${curtTitle()})`);
  if (!cStop) failed = true;

  api.updateCurtain({ ok: false });
  const cUnknown = curtTitle().includes('状态未知')
    && !made.atCurtain.classList.contains('is-stopped');
  console.log(`  幕布·读不到后端不冒充已停止 ${cUnknown ? '✓' : '✗'} (${curtTitle()})`);
  if (!cUnknown) failed = true;

  // 空仓时不摆一张空的「浮动盈亏」卡
  api.updateCurtain({ ...atSample, position: null, float_pnl: null });
  const curtIdle = String(made.atCurtainStat.innerHTML || '');
  const cIdle = curtIdle.includes('空仓') && !curtIdle.includes('浮动盈亏');
  console.log(`  幕布·空仓不摆浮动卡 ${cIdle ? '✓' : '✗'}`);
  if (!cIdle) failed = true;
  api.updateCurtain(atSample);

  api.exitTradingFullscreen();
  if (!made.atCurtain.classList.contains('hidden')) {
    console.log('  ✗ 幕布收不起来（按 Esc 也没用）');
    failed = true;
  }

  // act=false 时决策环的大字必须是「不做」，不能只显示一个 62% 让人误解。
  // 做单台 v2 之后这块叫 ringWord（环里的大字），不是旧的 atCallSub 副标题。
  const verb = String(made.ringWord.textContent || '');
  console.log(`  act=false 显示为「不做」 ${verb.includes('不做') ? '✓' : '✗'} (${verb})`);
  if (!verb.includes('不做')) failed = true;
  console.log(`  状态徽标: ${made.atState.textContent} | 运行中时「开始」按钮 disabled=${made.atStart.disabled}`);
  if (!made.atStart.disabled) { console.log('  ✗ 运行中却没禁用「开始做单」'); failed = true; }

  // ---- 「点了没反应」回归测试 ----
  // atNote 每 15 秒被轮询覆写一次。失败提示曾经写在 atNote 里，
  // 于是写进去的下一秒就被清空，用户看到的就是「没反应」。
  // 现在结果写在 atMsg，轮询不许碰它。
  api.atSay('<b>启动失败：终端未开启算法交易</b>', 'err');
  api.renderAutoTrade(atSample);
  const kept = String(made.atMsg.innerHTML || '');
  console.log(`\n失败提示不被轮询清空 ${kept.includes('启动失败') ? '✓' : '✗'}`);
  if (!kept.includes('启动失败')) failed = true;
  console.log(`  结果条样式: ${made.atMsg.className}`);
  if (!String(made.atMsg.className).includes('err')) { console.log('  ✗ 失败没标成 err'); failed = true; }

  const hintHtml = api.atErrHtml('终端未开启算法交易（AutoTrading 按钮）');
  console.log(`  AutoTrading 错误带操作步骤 ${hintHtml.includes('Ctrl+E') ? '✓' : '✗'}`);
  if (!hintHtml.includes('Ctrl+E')) failed = true;
  const otherHtml = api.atErrHtml('手数必须大于 0');
  console.log(`  普通错误原样展示 ${otherHtml.includes('手数必须大于 0') ? '✓' : '✗'}`);
  if (!otherHtml.includes('手数必须大于 0')) failed = true;

  // 按钮真的接上处理函数了吗？「点了没反应」有一半是 handler 没挂上/没定义。
  //
  // 「清空经验」已经删掉（2026-11-17）：它和「删除这个包」语义重复，而且清完
  // 留下一个名字不变、看着在用、实际为空的废包。断言从 resetLessons 换成
  // lpDeleteCurrent，同时钉死"清空经验不能再出现"——别哪天又被加回来。
  const wired = src.includes('onclick="startAutoTrade()"') &&
                src.includes('onclick="stopAutoTrade()"') &&
                src.includes('onclick="resetAutoTrade()"') &&
                src.includes('onclick="lpDeleteCurrent()"') &&
                src.includes('onclick="enterTradingFullscreen()"') &&
                typeof api.startAutoTrade === 'function' &&
                typeof api.stopAutoTrade === 'function' &&
                typeof api.resetAutoTrade === 'function' &&
                typeof api.lpDeleteCurrent === 'function' &&
                typeof api.enterTradingFullscreen === 'function';
  console.log(`  开始/关闭/重置战绩/删除经验包/全屏按钮已接 handler ${wired ? '✓' : '✗'}`);
  if (!wired) failed = true;
  // 只看**实际接线**，不看注释：desk-prefs.js 里刻意留了一段说明，讲了为什么
  // 删掉这个按钮、接口为什么保留，里面就带着那个路径——用 includes(路径) 判断
  // 会把注释当成代码，报出假阳性。
  const noClearLessons = !src.includes('onclick="resetLessons()"') &&
                         !src.includes("fetch('/api/autotrade/reset_lessons'");
  console.log(`  清空经验入口已移除（清经验=删包）${noClearLessons ? '✓' : '✗'}`);
  if (!noClearLessons) failed = true;
  console.log(`  弹窗可用 ${typeof api.closeModal === 'function' ? '✓' : '✗'}`);
  if (typeof api.closeModal !== 'function') failed = true;

  // ---- 教训库（跨场次）----
  // 钉两件：折叠块真的存在、点开能拉到数据并渲染出「N 条 · M 场」。
  // 这一块要扫归档流水数平仓笔，绝不能塞进 1 秒轮询里，所以只在用户点开时请求。
  const lessonsWired = src.includes('id="atLessons"') && typeof api.loadLessons === 'function';
  await api.loadLessons();
  const lessonsText = String((made.atLessonsText || {}).textContent || '');
  const lessonsHint = String((made.atLessonsHint || {}).textContent || '');
  const lessonsOk = lessonsText.includes('教训库 3 条') && lessonsHint.includes('3 条');
  console.log(`  教训库面板点开可渲染跨场次统计 ${lessonsWired && lessonsOk ? '✓' : '✗'}`);
  if (!(lessonsWired && lessonsOk)) failed = true;

  // ---- 模型切换条 ----
  // 这块最容易出「看着切了、其实没生效」：界面显示新模型，实际还在调老的。
  // 两级下拉：供应商 → 模型；DeepSeek 的「思考/不思考」是同一个模型名的两项。
  llmJson = {
    ok: true, provider: 'zhipu', provider_name: '智谱 GLM',
    base_url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash',
    variant_index: 0,
    key_set: true, key_tail: '716f', key_source: 'LLM_API_KEY',
    thinking: false, thinking_supported: false, thinking_effective: false,
    providers: [
      { id: 'deepseek', name: 'DeepSeek 开放平台', label: 'DeepSeek',
        base_url: 'https://api.deepseek.com', default_model: 'deepseek-flash',
        models: ['deepseek-flash'], note: '',
        variants: [
          { model: 'deepseek-flash', thinking: false, label: 'deepseek-flash' },
          { model: 'deepseek-flash', thinking: true, label: 'deepseek-flash（深度思考）' },
        ] },
      { id: 'zhipu', name: '智谱 GLM', label: '智谱 GLM',
        base_url: 'https://open.bigmodel.cn/api/paas/v4', default_model: 'glm-4-flash',
        models: ['glm-4-flash', 'glm-4-air'], note: '',
        variants: [
          { model: 'glm-4-flash', thinking: false, label: 'glm-4-flash' },
          { model: 'glm-4-air', thinking: false, label: 'glm-4-air' },
        ] },
    ],
  };
  await api.loadLlm();
  const nowTxt = String(made.atLlmNow.innerHTML || '');
  const showsModel = nowTxt.includes('glm-4-flash') && nowTxt.includes('716f');
  console.log(`\n模型切换条显示当前模型 ${showsModel ? '✓' : '✗'} (${nowTxt || '空'})`);
  if (!showsModel) failed = true;

  // 模型下拉：选项是「序号 + 可读标签」，回填按 variant_index
  const filled = String(made.atLlmModel.value || '') === '0'
    && String(made.atLlmModel.innerHTML || '').includes('glm-4-flash');
  console.log(`  模型下拉回填当前项 ${filled ? '✓' : '✗'} (value=${made.atLlmModel.value})`);
  if (!filled) failed = true;

  // 换供应商 → 模型清单跟着换（DeepSeek 两项：不思考 / 深度思考）
  made.atLlmKey.value = '';
  made.atLlmProvider.value = 'deepseek';
  api.onLlmProviderChange();
  const dsOpts = String(made.atLlmModel.innerHTML || '');
  const modelSwitched = String(made.atLlmModel.value || '') === '0'
    && dsOpts.includes('deepseek-flash') && dsOpts.includes('（深度思考）')
    && (dsOpts.match(/<option/g) || []).length === 2;
  console.log(`  换供应商→DeepSeek 两个模型项 ${modelSwitched ? '✓' : '✗'} (${dsOpts.replace(/<[^>]+>/g, '|')})`);
  if (!modelSwitched) failed = true;

  const callsBefore = fetchCalls.length;
  made.atMsg.innerHTML = '';
  await api.switchLlm();
  const blocked = String(made.atMsg.innerHTML || '').includes('换供应商要填 key')
    && fetchCalls.length === callsBefore;
  console.log(`  换供应商不给 key 被拦下、且没发请求 ${blocked ? '✓' : '✗'}`);
  if (!blocked) failed = true;

  const llmWired = src.includes('onclick="switchLlm()"')
    && typeof api.switchLlm === 'function'
    && typeof api.loadLlm === 'function'
    && typeof api.onLlmProviderChange === 'function';
  console.log(`  模型切换按钮已接 handler ${llmWired ? '✓' : '✗'}`);
  if (!llmWired) failed = true;

  // ---- 做单台态势带（2026-11-05）：大字打法 + 模型/我方向对照 ----
  api.renderAutoTrade(atSample);
  const ctxRegime = String(made.ctxRegime.textContent || '');
  const ctxPlay = String(made.ctxPlay.textContent || '');
  const ctxBigOk = ctxRegime === '震荡市' && ctxPlay === '低买高卖'
    && !ctxPlay.includes('–');
  console.log(`\n态势带·大字打法 ${ctxBigOk ? '✓' : '✗'} (${ctxRegime} 按 ${ctxPlay})`);
  if (!ctxBigOk) failed = true;
  const ctxStaleOk = made.ctxState.classList.contains('stale')
    && String(made.ctxStale.textContent || '').includes('状态已过期');
  console.log(`  过期状态标记 ${ctxStaleOk ? '✓' : '✗'} (${made.ctxStale.textContent})`);
  if (!ctxStaleOk) failed = true;
  const modelCells = (made.cmpModel.innerHTML.match(/class="cmp-cell/g) || []).length;
  const mineCells = (made.cmpMine.innerHTML.match(/class="cmp-cell/g) || []).length;
  const againstCells = (made.cmpMine.innerHTML.match(/cmp-cell (up|down) against/g) || []).length;
  console.log(`  固定 8 格 ${modelCells === 8 && mineCells === 8 ? '✓' : '✗'} (模型 ${modelCells} / 我 ${mineCells})`);
  if (modelCells !== 8 || mineCells !== 8) failed = true;
  console.log(`  逆模型描金边 ${againstCells === 1 ? '✓' : '✗'} (${againstCells} 格)`);
  if (againstCells !== 1) failed = true;
  const noteHtml = String(made.cmpNote.innerHTML || '');
  const noteOk = noteHtml.includes('逆模型 1 笔') && noteHtml.includes('-7.51');
  console.log(`  逆模型计数与净盈亏 ${noteOk ? '✓' : '✗'} (${noteHtml})`);
  if (!noteOk) failed = true;
  const tipOk = String(made.cmpMine.innerHTML).includes('ticket ')
    && String(made.cmpMine.innerHTML).includes('手动');
  console.log(`  色块 title 可对账 ${tipOk ? '✓' : '✗'}`);
  if (!tipOk) failed = true;
  // 后端没下发这两个字段（旧版本 / 读失败）必须降级成占位文案，不能留 –
  api.renderAutoTrade({ ...atSample, playbook: null, vs_actual: null });
  const fallbackOk = String(made.ctxPlay.textContent) === '等待首轮判定'
    && String(made.ctxPlay.textContent).indexOf('–') < 0;
  console.log(`  无后端字段时降级不抛错 ${fallbackOk ? '✓' : '✗'} (${made.ctxPlay.textContent})`);
  if (!fallbackOk) failed = true;

  // ---- 左图右字（2026-11-05）：结构顺序 + 宽度策略 + 过期章不占位 ----
  // 假 DOM 没有布局，量不到 786/268 这样的像素；几何留给 headless 截图量，
  // 这里只卡「会静默退化」的三件事：图列必须在字列之前（读屏与 Tab 顺序）、
  // 字列宽度必须带 clamp（写死 px 在 1600 宽会塌成一根窄条）、
  // 过期章必须绝对定位（参与流式布局会把三个大字顶下去 14px）。
  const visIdx = src.indexOf('<div class="ring-vis">');
  const sideIdx = src.indexOf('<div class="ring-side"');
  const orderOk = visIdx > 0 && sideIdx > visIdx;
  console.log(`  左图在左、字在右 ${orderOk ? '✓' : '✗'} (${visIdx} < ${sideIdx})`);
  if (!orderOk) failed = true;
  const sideWidthOk = /\.ring-side\s*\{[^}]*flex:\s*0 0 clamp\(268px, 25%, 320px\)/.test(src);
  console.log(`  字列宽度用 clamp 而非写死 ${sideWidthOk ? '✓' : '✗'}`);
  if (!sideWidthOk) failed = true;
  const stalePosOk = /\.ctx-stale\s*\{[^}]*position:\s*absolute/.test(src);
  console.log(`  过期章绝对定位（切换不顶动大字） ${stalePosOk ? '✓' : '✗'}`);
  if (!stalePosOk) failed = true;
  const noDupAct = src.indexOf('id="fAct"') < 0;
  console.log(`  环头不再重复 act ${noDupAct ? '✓' : '✗'}`);
  if (!noDupAct) failed = true;
  // 「本轮判断」是「不做」的标签，必须紧贴在它前面。回到环头（卡片左上角）
  // 就又变成标签离值 740px；两处都出现则是同一标题重复。
  const sideBlock = src.slice(sideIdx, sideIdx + 900);
  const labelIdx = sideBlock.indexOf('<span class="k">本轮判断</span>');
  const wordIdx = sideBlock.indexOf('id="ringWord"');
  const labelOk = labelIdx > 0 && wordIdx > labelIdx
    && src.indexOf('class="t">本轮判断') < 0;
  console.log(`  「本轮判断」紧跟「不做」且不再出现在环头 ${labelOk ? '✓' : '✗'}`);
  if (!labelOk) failed = true;
  // 行高必须是 auto / 1fr：回到 1.05fr 让环跟着拉伸，宽屏又会在「理由」和
  // 「模型/我」之间堆出上百像素的空洞（1600×900 实测 96px）。
  const rowOk = /\.at-grid\s*\{[^}]*grid-template-rows:\s*auto minmax\(0, 1fr\)/.test(src);
  console.log(`  做单台行高 auto / 1fr（环按内容定高） ${rowOk ? '✓' : '✗'}`);
  if (!rowOk) failed = true;
} catch (e) {
  failed = true;
  console.log('渲染抛错:', e.message);
  console.log(e.stack.split('\n').slice(0, 8).join('\n'));
}
console.log(failed ? '\n结果：失败' : '\n结果：全部通过');
process.exit(failed ? 1 : 0);
})();
