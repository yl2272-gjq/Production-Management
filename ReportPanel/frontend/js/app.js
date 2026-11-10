/**
 * 扫码交检页逻辑。
 * 界面与交互逐项对照已验收 demo（E:\AIProjects\CNC\扫码报工demo\index.html），
 * 去脚手架（无模拟扫码/看板演示/演示种子/localStorage 数据层/跨标签页同步；设置页占位）。
 * 数据全部走后端 API（唯一契约 backend/API.md）。
 * 会话存 sessionStorage：每个标签页独立 = 每把扫码枪「当班」从各自登录开始算。
 */
"use strict";

/* ================= 班组主题色 =================
 * dark=顶栏/深色块, mid=按钮/徽章主色, light=浅底 —— 照抄 demo 原文
 */
const TEAM_COLORS = {
  "一班":   { dark: "#0d47a1", mid: "#1e6fd9", light: "#e3f2fd" },   // 蓝
  "二班":   { dark: "#1b5e20", mid: "#4caf50", light: "#e8f5e9" },   // 绿
  "三班":   { dark: "#616161", mid: "#9e9e9e", light: "#f5f5f5" },   // 灰
  "检验班": { dark: "#6a1b9a", mid: "#8e24aa", light: "#f3e5f5" },   // 紫
};
/* 兜底：班组改名后按 position 取色（检验班固定 position==3），保证 4 班颜色互不相同 */
const FALLBACK_COLORS = [
  TEAM_COLORS["一班"], TEAM_COLORS["二班"], TEAM_COLORS["三班"], TEAM_COLORS["检验班"],
  { dark: "#4e342e", mid: "#795548", light: "#efebe9" },
  { dark: "#00695c", mid: "#00897b", light: "#e0f2f1" },
];
function teamColor(team, position) {
  if (TEAM_COLORS[team]) return TEAM_COLORS[team];
  if (position == null) {
    const t = teams.find((x) => x.name === team);
    position = t ? t.position : 0;
  }
  return FALLBACK_COLORS[Math.max(0, position) % FALLBACK_COLORS.length];
}

/* ================= 会话（sessionStorage） ================= */
const SESSION_KEY = "scanReport.session.v1";
let session = loadSession();      // { session_id, team, position, login_at } | null
let teams = [];                   // GET /api/teams（按 position 排序）
let currentCard = null;           // 信息卡当前 { mapping_id, raw, card }，card 来自 /api/scan
let lastReport = null;            // 成功弹窗对应的那笔 { kind, record_id, ... , card }
let busy = false;                 // 确认报工防重复提交
let scanSequence = 0, scanInProgress = false;

function loadSession() {
  try { return JSON.parse(sessionStorage.getItem(SESSION_KEY)) || null; } catch (e) { return null; }
}
function setSession(s) {
  session = s;
  sessionStorage.setItem(SESSION_KEY, JSON.stringify(s));
}
function clearSession() {
  ++scanSequence; scanInProgress = false;
  session = null;
  lastReport = null;
  correctionRecord = null; historyMode=false;
  historyOffset=0;++listSequence;
  $('historyFilters').classList.add('hidden');
  $('historySfc').value='';$('historyTask').value='';$('historyChannel').value='';$('historyState').value='all';
  $('correctionDialog').close();
  $('historyBtn').textContent='历史记录';
  $('okMask').classList.add('hidden');
  hideScanAlert();
  $('scanInput').value = '';
  $('taskStatus').textContent = '未登录';
  $('entryStatus').textContent = '请先登录';
  $('entryStatus').dataset.tone = 'info';
  sessionStorage.removeItem(SESSION_KEY);
  closeCard();
  applyTeamUI();
  renderList();
}

/* ================= 工具 ================= */
const $ = (id) => document.getElementById(id);
const pad = (n) => String(n).padStart(2, "0");
/* "YYYY-MM-DD HH:MM:SS" → "HH:MM"（清单时间列） */
function fmtTime(s) {
  const t = String(s || "").split(" ")[1] || "";
  return t.slice(0, 5);
}
/* 仅显示：ISO 时间（含微秒/时区）→ "YYYY-MM-DD HH:MM"；无法识别时原样显示 */
function fmtStamp(s) {
  const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(String(s || ""));
  return m ? m[1] + " " + m[2] : (s || "—");
}
/* 检验班判定 = position==3（固定位置，与班组名无关） */
function isQc() {
  return !!session && session.mode === "quality";
}
function isInspectionEntry() {
  return isQc() || !!session && session.unit_code === 'ZL' && session.mode === 'direct';
}
function currentIdentity() {
  return session && JSON.stringify([session.session_id,session.unit_code,session.mode,session.team_id]);
}
function focusScan() {
  if (!$("loginMask").classList.contains("hidden")) return;   // 登录弹窗打开时不抢焦点
  if (busy || !$('okMask').classList.contains('hidden') || !$('setMask').classList.contains('hidden') || $('correctionDialog').open) return;
  $("scanInput").focus();
}

/* ================= Toast ================= */
let toastTimer = null;
function toast(msg, type, ms) {
  const status = $('entryStatus');
  if (status) { status.textContent = msg; status.dataset.tone = type || 'red'; }
  const el = $("toast");
  el.className = type || "red";
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.style.display = "none"; }, ms || 1600);
}

/* 扫码拒绝大提示：不自动消失；下一次扫码、点击或 Esc 关闭。不抢扫码框焦点。 */
function showScanAlert(msg, tone) {
  const status = $('entryStatus');
  if (status) { status.textContent = msg; status.dataset.tone = tone === 'orange' ? 'warning' : 'red'; }
  $('toast').style.display = 'none';
  $('scanAlertMsg').textContent = msg;
  $('scanAlert').dataset.tone = tone === 'orange' ? 'orange' : 'red';
  $('scanAlert').classList.remove('hidden');
}
function hideScanAlert() {
  $('scanAlert').classList.add('hidden');
}
function scanAlertOpen() {
  return !$('scanAlert').classList.contains('hidden');
}

/* ================= 时钟 ================= */
setInterval(() => {
  const d = new Date();
  $("clock").textContent =
    d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
    " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
}, 1000);

/* ================= API 错误统一处理 =================
 * 返回 true 表示「已处理，调用方应中止」。
 */
function handleApiError(data) {
  if (data.ok !== false) return false;
  if (data.code === "SESSION_INVALID") {
    busy = false;
    clearSession();
    openLogin("账号登录");
    toast(data.message, "red");
    return true;
  }
  return false;
}

/* ================= 登录 / 切换班组 ================= */
let teamChoice = null;

async function loadTeams() {
  const data = await apiGet("/teams");
  if (!data.ok) throw new Error(data.message || "获取班组列表失败");
  return (data.teams || []).slice().sort((a, b) => a.position - b.position);
}

async function openLogin(title, {force=false}={}) {
  const old = session;
  const waitForSave=async()=>{
    while(busy){await new Promise(resolve=>setTimeout(resolve,50));if(session!==old)return false;}
    return session===old;
  };
  if (busy) {
    if(!force){toast('正在保存，请稍后再换班', 'orange');return;}
    if(!await waitForSave())return;
  }
  if (old) { try { await apiPost('/logout', {session_id: old.session_id}); } catch (e) { if(!force){toast(e.message, 'red');return;} } }
  if(force&&!await waitForSave())return;
  clearSession();
  if (window.Settings && window.Settings.close) window.Settings.close();
  resetPasswordChange();
  $('loginTitle').textContent = title || '账号登录';
  $('loginPwd').value = '';
  $('loginUsername').value = '';
  $('loginErr').textContent = '';
  $('loginMask').classList.remove('hidden');
  $('loginUsername').focus();
}

function renderTeamCards() {}

let loginInProgress = false;
let passwordChangeIdentity = null;

function resetPasswordChange() {
  passwordChangeIdentity = null;
  $('loginView').classList.remove('hidden');
  $('passwordChangeView').classList.add('hidden');
  $('loginHint').textContent = '请输入账号和密码';
  for (const id of ['changeNewPwd','changeConfirmPwd']) {
    $(id).value = ''; $(id).type = 'password'; $(id).removeAttribute('aria-invalid');
    $(id+'Show').textContent = '显示'; $(id+'Show').setAttribute('aria-pressed','false');
  }
  $('loginPwd').value = '';
}

function setLoginBusy(value) {
  loginInProgress = value;
  for (const id of ['loginUsername','loginPwd','loginBtn','loginCancel','changeNewPwd','changeConfirmPwd',
      'changePasswordBtn','passwordBackBtn','changeNewPwdShow','changeConfirmPwdShow']) $(id).disabled = value;
  $('loginMask').setAttribute('aria-busy',String(value));
}

async function doLogin(credentials) {
  if (loginInProgress) return;
  const username = credentials && typeof credentials.username === 'string' ? credentials.username : $("loginUsername").value.trim();
  if (!username) return;
  const pwd = credentials && typeof credentials.pwd === 'string' ? credentials.pwd : $("loginPwd").value;
  let data;
  setLoginBusy(true);
  try { data = await apiPost("/login", { username, pwd }); }
  catch (e) { $("loginErr").textContent = e.message; return; }
  finally { setLoginBusy(false); }
  if (!data.ok) {
    if (data.code === 'PASSWORD_CHANGE_REQUIRED') {
      passwordChangeIdentity = {username,old_pwd:pwd};
      $('loginPwd').value = '';
      $('loginView').classList.add('hidden');
      $('passwordChangeView').classList.remove('hidden');
      $('loginTitle').textContent = '修改密码';
      $('loginHint').textContent = '首次登录请先修改密码，新密码至少8个字符';
      $('loginErr').textContent = '';
      $('changeNewPwd').focus();
      return;
    }
    /* 口令错误：红字提示，弹窗不关（AUTH_FAILED 文案用后端 message） */
    $("loginErr").textContent = data.message || "账号或密码错误";
    $("loginPwd").select();
    return;
  }
  resetPasswordChange();
  setSession(data);
  renderTaskStatus(data.task_status);
  $("loginMask").classList.add("hidden");
  closeCard();      // 切换班组后旧信息卡作废，避免报工归属混乱
  applyTeamUI();
  renderList();
  focusScan();
  $('entryStatus').textContent = '请扫描工序二维码';
  $('entryStatus').dataset.tone = 'info';
  return true;
}

async function doPasswordChange() {
  if (loginInProgress || !passwordChangeIdentity) return;
  const password = $('changeNewPwd').value, again = $('changeConfirmPwd').value;
  $('changeNewPwd').removeAttribute('aria-invalid'); $('changeConfirmPwd').removeAttribute('aria-invalid');
  let invalid = null, message = '';
  if (Array.from(password).length < 8) { invalid = $('changeNewPwd'); message = '新密码至少8个字符'; }
  else if (password !== again) { invalid = $('changeConfirmPwd'); message = '两次输入的密码不一致'; }
  else if (password === passwordChangeIdentity.old_pwd) { invalid = $('changeNewPwd'); message = '新密码不能与原密码相同'; }
  if (invalid) { $('loginErr').textContent = message; invalid.setAttribute('aria-invalid','true'); invalid.focus(); return; }
  const identity = passwordChangeIdentity;
  setLoginBusy(true); $('loginErr').textContent = '';
  let data;
  try { data = await apiPost('/account/password',{username:identity.username,old_pwd:identity.old_pwd,new_pwd:password}); }
  catch (e) { $('loginErr').textContent = e.message; return; }
  finally { setLoginBusy(false); }
  if (!data.ok) { $('loginErr').textContent = data.message || '密码修改失败，请重试'; return; }
  resetPasswordChange();
  $('loginTitle').textContent = '账号登录';
  if (!await doLogin({username:identity.username,pwd:password})) {
    $('loginErr').textContent = '密码已修改，请用新密码登录。'+$('loginErr').textContent;
    $('loginPwd').focus();
  }
}

$("teamBtn").onclick = () => openLogin("换班登录");
$("loginBtn").onclick = doLogin;
$("loginCancel").onclick = () => { if (loginInProgress) return; resetPasswordChange(); $("loginMask").classList.add("hidden"); };
$('changePasswordBtn').onclick = doPasswordChange;
$('passwordBackBtn').onclick = () => {
  if (loginInProgress) return;
  resetPasswordChange(); $('loginTitle').textContent = '账号登录'; $('loginErr').textContent = ''; $('loginPwd').focus();
};
for (const id of ['loginUsername','loginPwd','changeNewPwd','changeConfirmPwd']) $(id).addEventListener('keydown', e => {
  if (e.key !== 'Enter' || e.repeat || e.isComposing) return;
  e.preventDefault(); return passwordChangeIdentity ? doPasswordChange() : doLogin();
});
for (const id of ['changeNewPwd','changeConfirmPwd']) $(id+'Show').onclick = () => {
  const show = $(id).type === 'password'; $(id).type = show ? 'text' : 'password';
  $(id+'Show').textContent = show ? '隐藏' : '显示'; $(id+'Show').setAttribute('aria-pressed',String(show));
};

/* 设置：使用当前管理员身份打开设置页，实现在 js/settings.js */
$("settingsBtn").onclick = () => window.Settings.open();

/* ================= 班组主题 =================
 * 整页配色（--green 等 CSS 变量）+ 顶栏徽章 + 录入区切换（生产/检验）
 */
function applyTeamUI() {
  const btn = $("teamBtn");
  if (session) {
    const c = teamColor(session.team, session.position);
    const r = document.documentElement.style;
    r.setProperty("--green", c.dark);
    r.setProperty("--green2", c.mid);
    r.setProperty("--green-bg", c.light);
    btn.textContent = session.team;
    btn.style.background = c.mid;
    btn.style.fontWeight = "bold";
  } else {
    btn.textContent = "未登录";
    btn.style.background = "rgba(255,255,255,.18)";
    btn.style.fontWeight = "";
  }
  $("listTeamName").textContent = session ? session.team : "—";
  $('settingsBtn').classList.toggle('hidden', !(session && session.role === 'admin'));
  const selector = $('scopeSelect');
  selector.innerHTML = '';
  (session ? session.scopes || [] : []).forEach((scope,index) => {
    const option = document.createElement('option'); option.value = index;
    option.textContent = unitLabel(scope.unit_code) + ' · ' + modeLabel(scope.mode) + ' · ' + scope.team_id;
    option.selected = scope.unit_code===session.unit_code && scope.mode===session.mode && scope.team_id===session.team;
    selector.appendChild(option);
  });
  selector.classList.toggle('hidden', !(session && (session.scopes || []).length > 1));
  if (session) btn.textContent = session.username + ' · ' + (session.unit_code ? unitLabel(session.unit_code) : '管理') + ' · ' + modeLabel(session.mode) + ' · ' + session.team;
  for (const [id,value] of [['identityUnit',session && unitLabel(session.unit_code)],['identityTeam',session && session.team],['identityMode',session && modeLabel(session.mode)],['identityAccount',session && session.username]]) $(id).textContent = value || '未登录';
  $('quantityLabel').textContent = '本次' + productionLabel() + '数量';
  $('confirmBtn').textContent = session && session.mode==='direct' ? '确认合格登记' : '确认交检';
  syncModeUI();
}

function productionLabel() { return session && session.mode === "direct" ? "合格登记" : "交检"; }
function modeLabel(mode) { return ({production:'生产',quality:'检验',direct:'合格登记'})[mode] || '管理员'; }
function unitLabel(code) {
  return ({JJ:'机加车间',HGX:'修整车间',PQ:'喷涂车间',CG:'采购部',ZL:'质量部'})[code] || code || '—';
}
function renderTaskStatus(status) {
  const label={ok:'已更新',never_connected:'尚未获取',refresh_failed:'更新失败',unsupported:'版本不支持'};
  $('taskStatus').textContent = status ? unitLabel(status.unit_code) + ' · 任务数据第 ' + status.generation + ' 版 · ' + (label[status.state] || status.state) +
    (status.check_pending ? (status.cache_available ? ' · 正在检查新任务，可继续登记' : ' · 正在获取任务，暂不能登记') : '') +
    ' · 更新于 ' + fmtStamp(status.last_success_at) + (status.error ? ' · 更新失败：' + status.error : '') +
    (!status.error && status.last_failure_at ? ' · 上次失败 ' + fmtStamp(status.last_failure_at) + '：' + status.last_error : '') +
    (status.automatic_collection?.enabled ? ' · 自动接收' +
      (status.automatic_collection.error ? ' · 自动接收异常：'+status.automatic_collection.error : '') +
      (status.automatic_collection.receipt_error ? ' · 接收状态写入失败：'+status.automatic_collection.receipt_error : '') : '') : '管理员账号：可在“设置”中维护账号和任务';
}
async function updateTaskStatus() {
  if (!session) return;
  if (!session.unit_code) { renderTaskStatus(null); return; }
  const sid = session.session_id;
  const data = await apiGet('/tasks/status?unit_code='+session.unit_code, {'X-CNC-Session':sid});
  if (session && session.session_id===sid) renderTaskStatus(data);
}
// Status only; never clear the scan field or current production/inspection form.
async function pollAutomaticTaskStatus() {
  try {if(session)await updateTaskStatus();} catch(error) { /* existing form remains usable */ }
  finally {window.setTimeout(pollAutomaticTaskStatus,10000);}
}
window.setTimeout(pollAutomaticTaskStatus,10000);
$('scopeSelect').onchange = async () => {
  if (!session || busy) { applyTeamUI(); return; }
  if (apiPending(session)) { toast('上一笔结果未确认，请先点击“重新提交上一笔”','orange');applyTeamUI();return; }
  const scope = session.scopes[Number($('scopeSelect').value)];
  const data = await apiPost('/session/scope', {session_id:session.session_id,...scope});
  if (!data.ok) { toast(data.message,'red'); applyTeamUI(); return; }
  setSession({...data.session,session_id:session.session_id});
  lastReport=null; correctionRecord=null; $('correctionDialog').close();
  $('okMask').classList.add('hidden'); closeCard(); applyTeamUI(); renderList(); updateTaskStatus();
  ++scanSequence; scanInProgress=false; syncModeUI();
  focusScan();
};

/* 录入区切换：生产班 → 数量行；检验班 → 合格/不合格行；仅在信息卡显示时出现 */
function syncModeUI() {
  const qc = isInspectionEntry();
  $("qtyRow").classList.toggle("hidden", !(session && !qc && currentCard));
  $("qcRow").classList.toggle("hidden", !(session && qc && currentCard));
  $('qcConfirmBtn').textContent = session && session.mode === 'direct' ? '确认合格登记' : '确认检验';
  $('retryPendingBtn').classList.toggle('hidden', !apiPending(session));
  $('scopeSelect').disabled = busy || !!apiPending(session);
  for (const id of ['confirmBtn','qcConfirmBtn','qtyMinus','qtyPlus']) $(id).disabled = busy || scanInProgress || !!apiPending(session);
  $('scanInput').disabled = busy || !!apiPending(session);
  $('scanBox').setAttribute('aria-busy',String(scanInProgress));
  $('scanEmpty').classList.toggle('hidden',!!currentCard);
  syncFirstArticleButtons();
}

/* ================= 扫码（设计 §6.2/6.3 + §8 A 表） ================= */
async function handleScan(raw) {
  if (!session) { if ($("loginMask").classList.contains("hidden")) openLogin(); return; }
  raw = (raw || "").trim();
  if (!raw) return;
  if (busy || !$('okMask').classList.contains('hidden') || apiPending(session)) { toast('请先完成当前登记，再扫描下一张卡','orange'); return; }
  const sequence = ++scanSequence;
  hideScanAlert();
  closeCard(); scanInProgress = true; syncModeUI();
  $('entryStatus').textContent = '识别中…';
  $('entryStatus').dataset.tone='info';
  $("scanInput").value = "";   // 立即清空，扫码枪可连续扫

  const scanSession = session.session_id + session.unit_code + session.mode + session.team;
  let data;
  try { data = await apiPost("/scan", { session_id: session.session_id, raw }); }
  catch (e) { if(sequence===scanSequence) {scanInProgress=false;syncModeUI();showScanAlert(e.message, "red");focusScan();} return; }
  if (sequence!==scanSequence || !session || scanSession !== session.session_id + session.unit_code + session.mode + session.team) return;
  scanInProgress=false;syncModeUI();
  if (handleApiError(data)) return;

  if (data.ok && data.result === "material") {
    /* 物料码：后端静默成功，前端不弹任何提示，直接回焦扫码框 */
    focusScan();
    return;
  }
  if (!data.ok) {
    /* 所有扫码拒绝（无效码、无任务、已完成、已撤销、非本单位等）用大提示，停留到下一次扫码或手动关闭；不记录 */
    if (data.code === "DONE") closeCard();   // 数量缩减场景：信息卡一并收起
    showScanAlert(data.message, data.code === "DONE" || data.code === "NON_MACHINING" ? "orange" : "red");
    focusScan();
    return;
  }
  showInfoCard(data.mapping_id, data.card, raw);
  $('entryStatus').textContent = '请核对工序，填写本次数量后按回车提交';
}

function showInfoCard(mappingId, card, raw) {
  currentCard = { mapping_id: mappingId, raw, card };
  $("infoCard").classList.remove("hidden");
  syncModeUI();
  $("icOrderCode").textContent = card.production_order_code + (isQc() ? " · 检验" : " · " + productionLabel());
  $("icTeam").textContent = session.team;
  $("icTaskNo").textContent = card.task_no || "—";
  $("icDrawingNo").textContent = card.drawing_no || "—";
  $("icPartName").textContent = card.part_name || "—";
  $("icOpNo").textContent = card.op_no || "—";
  $("icContent").textContent = card.op_name || "—";
  $("icQty").textContent = (card.qty || 0) + " 件";
  if (isInspectionEntry()) {
    /* 检验：合格/不合格默认空，手动填 */
    $("qcOkInput").value = "";
    $("qcNgInput").value = "";
    $("qcOkInput").focus();
  } else {
    /* 生产：默认填剩余 */
    $("qtyInput").value = card.progress.remaining;
    $("qtyInput").focus(); $("qtyInput").select();
  }
  refreshInfoCard();
}

function refreshInfoCard() {
  if (!currentCard) return;
  const p = currentCard.card.progress;
  const total = p.total || 0;
  const count = isInspectionEntry() ? (p.qualified || 0) : p.done;
  const pct = total > 0 ? Math.round(count / total * 100) : 0;
  $("pbarFill").style.width = pct + "%";
  $("pbar").className = "pbar" + (count >= total ? " done" : "");
  if (isInspectionEntry()) {
    /* R#15：QC 会话 progress 权威含 qualified/rejected 拆分（done=两者之和） */
    $("progText").textContent = "合格 " + (p.qualified || 0) + " / " + total + " 件";
    $("progRemain").textContent = "报废 " + (p.rejected || 0) + " 件 · 还可检 " + p.remaining + " 件";
  } else {
    $("progText").textContent = "已" + productionLabel() + " " + p.done + " / " + total + " 件";
    $("progRemain").textContent = "剩余 " + p.remaining + " 件";
  }
  $("frozenNote").style.display = currentCard.card.frozen ? "block" : "none";
  renderFirstArticle();
}

function closeCard() {
  currentCard = null;
  renderFirstArticle();
  $("infoCard").classList.add("hidden");
  $("qtyInput").value = "";
  $("qcOkInput").value = "";
  $("qcNgInput").value = "";
  syncModeUI();
}

/* ================= 首件检验：独立于数量登记，不接管扫码或回车 ================= */
function firstArticleVisible() {
  return !!session && session.unit_code === 'JJ' && !!currentCard &&
    currentCard.card.first_article?.required === true;
}
function canVoidFirstArticle() {
  const snapshot = currentCard?.card.first_article;
  return firstArticleVisible() && isQc() && ['passed','failed'].includes(snapshot.state) &&
    typeof snapshot.record_uid === 'string' && snapshot.record_uid.length > 0 &&
    (session.role === 'admin' || session.correction_scope === 'unit' ||
      session.correction_scope === 'team' && snapshot.team_id === session.team_id);
}
function syncFirstArticleButtons() {
  const locked = !firstArticleVisible() || !isQc() || busy || scanInProgress || !!apiPending(session) ||
    !!currentCard?.firstArticleBusy || !!currentCard?.firstArticleUnconfirmed;
  const disabled = locked || currentCard?.card.first_article?.state === 'passed' || !!currentCard?.firstArticleVoidOpen;
  for (const id of ['firstArticlePass','firstArticleFail','firstArticleConfirmFail','firstArticleCancel']) $(id).disabled = disabled;
  $('firstArticleReason').disabled = disabled;
  $('firstArticleVoid').disabled = locked || !canVoidFirstArticle() || !!currentCard?.firstArticleVoidOpen;
  for (const id of ['firstArticleConfirmVoid','firstArticleVoidCancel','firstArticleVoidReason'])
    $(id).disabled = locked || !canVoidFirstArticle() || !currentCard?.firstArticleVoidOpen;
}
function renderFirstArticle() {
  const visible = firstArticleVisible(), qc = visible && isQc();
  $('firstArticleRow').classList.toggle('hidden', !qc);
  $('firstArticleVoid').classList.toggle('hidden', !canVoidFirstArticle());
  $('firstArticleVoidBox').classList.toggle('hidden', !canVoidFirstArticle() || !currentCard?.firstArticleVoidOpen);
  if (!qc) $('firstArticleActions').classList.add('hidden');
  $('firstArticleWarning').classList.add('hidden');
  if (!visible) {
    $('firstArticleText').textContent = '';
    $('firstArticleMessage').textContent = '';
    resetFirstArticleReason('firstArticleReason');
    resetFirstArticleReason('firstArticleVoidReason');
    $('firstArticleReasonBox').classList.add('hidden');
    $('firstArticleActions').classList.add('hidden');
    syncFirstArticleButtons();
    return;
  }
  const snapshot = currentCard.card.first_article;
  if (qc) {
    const detail = snapshot.state === 'passed' ? snapshot.username : snapshot.note;
    const suffix = [snapshot.checked_at && fmtStamp(snapshot.checked_at), detail].filter(Boolean).join(' · ');
    const label = ({none:'未检验',passed:'已合格',failed:'不合格',unknown:'状态暂时无法读取'})[snapshot.state] || '状态暂时无法读取';
    $('firstArticleText').textContent = label + (suffix ? '（' + suffix + '）' : '');
    $('firstArticleActions').classList.toggle('hidden', snapshot.state === 'passed' || !!currentCard.firstArticleReasonOpen || !!currentCard.firstArticleVoidOpen);
    $('firstArticleReasonBox').classList.toggle('hidden', !currentCard.firstArticleReasonOpen || snapshot.state === 'passed');
    $('firstArticleMessage').textContent = currentCard.firstArticleMessage || '';
    $('firstArticleRow').setAttribute('aria-busy', String(!!currentCard.firstArticleBusy));
  } else if (session.mode === 'production' && snapshot.state !== 'passed') {
    $('firstArticleWarning').textContent = ({none:'本工序首件未检验，请通知检验员',
      failed:'首件不合格，请处理后再通知检验',unknown:'首件状态暂时无法读取'})[snapshot.state] || '首件状态暂时无法读取';
    $('firstArticleWarning').classList.remove('hidden');
  }
  syncFirstArticleButtons();
}
function firstArticleReason(open) {
  if (!firstArticleVisible() || !isQc() || $('firstArticleFail').disabled) return;
  currentCard.firstArticleReasonOpen = open;
  currentCard.firstArticleVoidOpen = false;
  currentCard.firstArticleMessage = '';
  resetFirstArticleReason('firstArticleReason');
  renderFirstArticle();
}
function firstArticleVoidReason(open) {
  if (!canVoidFirstArticle() || (open ? $('firstArticleVoid').disabled : $('firstArticleVoidCancel').disabled)) return;
  currentCard.firstArticleVoidOpen = open;
  currentCard.firstArticleReasonOpen = false;
  currentCard.firstArticleMessage = '';
  resetFirstArticleReason('firstArticleReason');
  resetFirstArticleReason('firstArticleVoidReason');
  renderFirstArticle();
}
function resetFirstArticleReason(id) {
  $(id).value = ''; $(id).dataset.cleanReason = '';
  $(id).removeAttribute('aria-invalid');
}
function rejectFirstArticleScan(id) {
  const input = $(id);
  if (!/[{}"]/.test(input.value)) return false;
  input.value = input.dataset.cleanReason || '';
  toast('原因框读到了二维码，已恢复；请先完成首件操作，或点击扫码框重新扫描','orange',4000);
  return true;
}
async function submitFirstArticle(result) {
  if (!firstArticleVisible() || !isQc() || $('firstArticlePass').disabled) return;
  if (result === 'fail' && rejectFirstArticleScan('firstArticleReason')) return;
  const note = result === 'fail' ? $('firstArticleReason').value.trim() : '';
  if (result === 'fail' && (!note || Array.from(note).length > 200)) {
    currentCard.firstArticleMessage = note ? '不合格原因最多200字' : '请填写不合格原因';
    $('firstArticleReason').setAttribute('aria-invalid','true');
    renderFirstArticle();
    return;
  }
  return saveFirstArticle(() => apiFirstArticle({session_id:session.session_id,card_op_id:currentCard.card.card_op_id,result,note},session));
}
async function submitFirstArticleVoid() {
  if (!canVoidFirstArticle() || $('firstArticleConfirmVoid').disabled) return;
  if (rejectFirstArticleScan('firstArticleVoidReason')) return;
  const reason = $('firstArticleVoidReason').value.trim();
  if (!reason || Array.from(reason).length > 1000) {
    currentCard.firstArticleMessage = reason ? '作废原因最多1000字' : '请填写作废原因';
    $('firstArticleVoidReason').setAttribute('aria-invalid','true');
    renderFirstArticle();
    return;
  }
  return saveFirstArticle(() => apiFirstArticleVoid({session_id:session.session_id,record_uid:currentCard.card.first_article.record_uid,reason}));
}
async function saveFirstArticle(operation) {
  const target = currentCard, identity = currentIdentity();
  const quantityFocus = ['qcOkInput','qcNgInput'].includes(document.activeElement?.id) ? document.activeElement.id :
    target.firstArticleQuantityFocus || 'qcOkInput';
  target.firstArticleBusy = true;
  target.firstArticleMessage = '正在保存首件结果…';
  renderFirstArticle();
  try {
    const data = await operation();
    if (currentCard !== target || currentIdentity() !== identity) return;
    if (handleApiError(data)) return;
    if (!data.ok) { target.firstArticleMessage = data.message; return; }
    target.card.first_article = data.first_article;
    target.firstArticleReasonOpen = false;
    target.firstArticleVoidOpen = false;
    target.firstArticleMessage = '';
    resetFirstArticleReason('firstArticleReason');
    resetFirstArticleReason('firstArticleVoidReason');
    if (!busy && !scanInProgress && ['loginMask','okMask','setMask'].every(id=>$(id).classList.contains('hidden')) &&
        !$('correctionDialog').open && document.activeElement?.id !== 'scanInput') $(quantityFocus).focus();
    renderList();
  } catch (_) {
    if (currentCard !== target || currentIdentity() !== identity) return;
    target.firstArticleUnconfirmed = true;
    target.firstArticleMessage = '结果未确认，请重新扫码查看首件状态';
  } finally {
    target.firstArticleBusy = false;
    if (currentCard === target && currentIdentity() === identity) renderFirstArticle();
  }
}
$('firstArticlePass').onclick = () => submitFirstArticle('pass');
$('firstArticleFail').onclick = () => firstArticleReason(true);
$('firstArticleConfirmFail').onclick = () => submitFirstArticle('fail');
$('firstArticleCancel').onclick = () => firstArticleReason(false);
$('firstArticleVoid').onclick = () => firstArticleVoidReason(true);
$('firstArticleConfirmVoid').onclick = submitFirstArticleVoid;
$('firstArticleVoidCancel').onclick = () => firstArticleVoidReason(false);
for (const id of ['firstArticleReason','firstArticleVoidReason']) {
  $(id).addEventListener('input', () => {
    if (!/[{}"]/.test($(id).value)) $(id).dataset.cleanReason = $(id).value;
  });
  $(id).addEventListener('keydown', e => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    if (!e.isComposing && e.keyCode !== 229) rejectFirstArticleScan(id);
  });
}
for (const id of ['qcOkInput','qcNgInput']) $(id).addEventListener('focus', () => {
  if (currentCard) currentCard.firstArticleQuantityFocus = id;
});
for (const id of ['firstArticlePass','firstArticleFail','firstArticleConfirmFail','firstArticleCancel','firstArticleVoid','firstArticleConfirmVoid','firstArticleVoidCancel']) {
  // Mouse activation preserves the quantity/scanner focus; Enter is reserved for existing entry controls.
  $(id).addEventListener('pointerdown', e => e.preventDefault());
  $(id).addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
}

/* 重扫当前码：服务端 QTY_INVALID / REMAINING_CHANGED / DONE 后
 * 刷新信息卡进度、剩余输入重置（showInfoCard 会把数量输入重置为最新剩余）。 */
function refreshCardFromServer() {
  if (!currentCard) return;
  handleScan(currentCard.raw);
}

/* ================= 确认交检（生产班） ================= */
$("qtyMinus").onclick = () => stepQty(-1);
$("qtyPlus").onclick = () => stepQty(1);
function stepQty(d) {
  const v = parseInt($("qtyInput").value, 10) || 0;
  $("qtyInput").value = Math.max(1, v + d);
}

async function confirmReport() {
  /* 成功弹窗打开时禁止重复提交：Enter 会同时触发输入框确认与全局「确认」，
   * 若不拦截，焦点仍在输入框时会二次 POST 报工（评审 Important 1 双保险之一） */
  if (!$("okMask").classList.contains("hidden")) return;
  if (isInspectionEntry()) { confirmQc(); return; }
  if (!currentCard || busy || scanInProgress) return;
  const p = currentCard.card.progress;
  const raw = $("qtyInput").value.trim();
  const qty = Number(raw);

  /* 客户端预校验（§8 A 表；服务端同规则兜底，文案与 API.md 错误码表一致） */
  if (!/^\d+$/.test(raw) || !Number.isInteger(qty) || qty < 1) {
    toast("数量应为 1～" + p.remaining + " 的整数", "red");
    $("qtyInput").select();
    return;
  }
  if (qty > p.remaining) {
    toast("超过剩余数量，剩余 " + p.remaining + " 件", "red");
    $("qtyInput").select();
    return;
  }

  busy = true; syncModeUI();
  const identity = currentIdentity(), submittedCard = currentCard;
  let data;
  try {
    data = await apiMutation('/submit',
      { session_id: session.session_id, card_op_id: submittedCard.card.card_op_id, values:{production_qty:qty} }, session);
  }
  catch (e) { busy = false; if (identity === currentIdentity()) {toast(e.message, "red");syncModeUI();} return; }
  busy = false;
  if (identity !== currentIdentity()) return;
  syncModeUI();
  if (handleApiError(data)) return;
  if (!data.ok) {
    if (data.code === "QTY_INVALID" || data.code === "REMAINING_CHANGED") {
      /* 服务端权威校验失败（含多枪并发被抢报）：红 toast + 重扫刷新信息卡进度、剩余输入重置 */
      toast(data.message, "red", 2400);
      refreshCardFromServer();
    } else if (data.code === "DONE") {
      /* 数量缩减场景：事务内剩余≤0 → DONE（绝不显示负剩余），收起信息卡 */
      toast(data.message, "orange");
      closeCard();
    } else {
      toast(data.message, "red");
    }
    return;
  }
  submittedCard.card.first_article = data.first_article;
  renderFirstArticle();
  lastReport = { kind: "report", record_id: data.record_id, revision:data.revision, quantity: qty, card: submittedCard.card };
  showSuccessModal(lastReport, data.badge, data.publish_state);
  renderList();
}

/* ================= 确认检验（检验班） ================= */
async function confirmQc() {
  /* 同 confirmReport：成功弹窗打开时禁止重复提交（Enter 双保险之一） */
  if (!$("okMask").classList.contains("hidden")) return;
  if (!isInspectionEntry()) { confirmReport(); return; }
  if (!currentCard || busy || scanInProgress) return;
  const p = currentCard.card.progress;
  const okRaw = $("qcOkInput").value.trim();
  const ngRaw = $("qcNgInput").value.trim();
  const q1 = Number(okRaw) || 0;
  const q2 = Number(ngRaw) || 0;

  /* 客户端预校验（§8 A 表；服务端同规则兜底） */
  if ((okRaw !== "" && !/^\d+$/.test(okRaw)) || (ngRaw !== "" && !/^\d+$/.test(ngRaw))) {
    toast("数量应为 0～" + p.remaining + " 的整数", "red");
    return;
  }
  if (q1 + q2 < 1) {
    toast("合格数与报废数合计至少为 1", "red");
    return;
  }
  if (q1 + q2 > p.remaining) {
    toast("超过可检数量，还可检 " + p.remaining + " 件", "red");
    return;
  }

  busy = true; syncModeUI();
  const identity = currentIdentity(), submittedCard = currentCard;
  let data;
  try {
    data = await apiMutation('/submit',
      { session_id: session.session_id, card_op_id: submittedCard.card.card_op_id,
        values:{qualified_qty:q1,scrap_qty:q2} }, session);
  }
  catch (e) { busy = false; if (identity === currentIdentity()) {toast(e.message, "red");syncModeUI();} return; }
  busy = false;
  if (identity !== currentIdentity()) return;
  syncModeUI();
  if (handleApiError(data)) return;
  if (!data.ok) {
    if (data.code === "QTY_INVALID" || data.code === "REMAINING_CHANGED") {
      toast(data.message, "red", 2400);
      refreshCardFromServer();
    } else if (data.code === "DONE") {
      toast(data.message, "orange");
      closeCard();
    } else {
      /* QC_TOTAL_ZERO 等：红 toast，按后端 message 原文 */
      toast(data.message, "red");
    }
    return;
  }
  submittedCard.card.first_article = data.first_article;
  renderFirstArticle();
  lastReport = { kind: isQc() ? 'qc' : 'report', record_id: data.record_id, revision:data.revision,
                 qualified_qty: q1, rejected_qty: q2, card: submittedCard.card };
  showSuccessModal(lastReport, data.badge, data.publish_state);
  renderList();
}

$("confirmBtn").onclick = confirmReport;
$("qcConfirmBtn").onclick = confirmQc;

/* ================= 成功弹窗（停住，点按钮才关） ================= */
function showSuccessModal(r, badge, publishState) {
  if (r.qualified_qty !== undefined) {
    $("okTitle").textContent = session.mode === 'direct' ? '合格登记已保存' : '检验已保存';
    $("okQtyLine").innerHTML =
      '本次合格 <b id="okQty">' + r.qualified_qty + '</b> 件 · <span class="ng">报废 <b>' + r.rejected_qty + '</b> 件</span>';
  } else {
    $("okTitle").textContent = productionLabel() + '已保存';
    $("okQtyLine").innerHTML = '本次' + productionLabel() + ' <b id="okQty">' + r.quantity + '</b> 件';
  }
  $("okTask").textContent = r.card.task_no || "—";
  $("okPart").textContent = r.card.part_name || "—";
  $("okDrawing").textContent = r.card.drawing_no || "—";
  $("okOp").textContent = "工序" + (r.card.op_no || "—") + " " + (r.card.op_name || "") + "（" + session.team + "）";
  const b = $("okBadge");
  /* 状态徽章用服务端 badge 文案（half 橙 / full 绿含 🎉） */
  b.className = "badge " + (badge && badge.state === "full" ? "full" : "half");
  b.textContent = ((badge && badge.text) || "").replace(/交检/g, productionLabel());
  $('okPublicationState').textContent = publishState === 'published' ? '已同步到共享盘' :
    '共享盘暂未同步，无需重复登记';
  $('okCancel').classList.toggle('hidden', !session || session.correction_scope==='none');
  $('entryStatus').textContent = '已保存'; $('entryStatus').dataset.tone = 'info';
  $("okMask").classList.remove("hidden");
  $("okConfirm").focus();   // 全局 Enter 落在确认按钮上，不再经输入框 Enter 二次提交（双保险之二）
}

function okConfirm() {
  $("okMask").classList.add("hidden");
  lastReport = null;
  closeCard();
  $('entryStatus').textContent='已保存，请扫描下一张卡';
  focusScan();
}

/* 取消 = 当场撤销刚报的这笔（POST /api/void），撤销后进度回退、可重新报 */
async function okCancel() {
  const r = lastReport;
  if (session && session.correction_scope==='none') { okConfirm(); return; }
  if (r && session) {
    $('okMask').classList.add('hidden'); lastReport=null;
    await openCorrection({...r, mode:session.mode, unit_code:session.unit_code,
      op_name:r.card.op_name, task_no:r.card.task_no, scrap_qty:r.rejected_qty}, true);
    return;
  }
  $("okMask").classList.add("hidden");
  lastReport = null;
  /* 会话可能已被 SESSION_INVALID 清空（session=null），读 session.session_id 会 TypeError */
  if (!session || !r) return;
  let data;
  try { data = await apiPost("/void", { session_id: session.session_id, kind: r.kind, record_id: r.record_id }); }
  catch (e) { toast(e.message, "red"); return; }
  if (handleApiError(data)) return;
  if (!data.ok) {
    /* ALREADY_VOIDED / VOID_FORBIDDEN 等：提示后刷新清单 */
    toast(data.message, "orange");
    renderList();
    return;
  }
  const msg = r.kind === "qc"
    ? "已撤销本笔检验（合格 " + r.qualified_qty + "，报废 " + r.rejected_qty + "）"
    : "已撤销本笔交检（" + r.quantity + " 件）";
  toast(msg, "gray");
  renderList();
  refreshCardFromServer();   // 撤销后进度回退，重扫刷新信息卡
}
$("okConfirm").onclick = okConfirm;
$("okCancel").onclick = okCancel;
// Overlay lifecycle releases inert background before restoring the scanner focus.
for(const id of ['loginMask','okMask','setMask']) $(id).addEventListener('cnc:closed',focusScan);

/* 弹窗打开时全局：回车 = 确认、Esc = 取消。
   Enter 分支：Tab 聚焦到「取消」按钮时按 Enter 不执行确认（避免误确认刚报的一笔） */
document.addEventListener("keydown", (e) => {
  if(e.isComposing || e.keyCode===229) return;
  if (!$("okMask").classList.contains("hidden")) {
    if (e.key === "Enter") {
      if (document.activeElement === $("okCancel")) return;
      okConfirm();
    } else if (e.key === "Escape") {
      okCancel();
    }
  } else if (e.key === "Escape" && scanAlertOpen() && !$('correctionDialog').open) {
    hideScanAlert();
  }
});
$('scanAlert').addEventListener('click', () => { hideScanAlert(); focusScan(); });

/* ================= 今日清单（右列） ================= */
async function renderList(notifyError=message=>toast(message,'red')) {
  const ul = $("reportList");
  const qc = isInspectionEntry();
  $("listTitle").textContent = historyMode ? '历史记录' : session && session.mode === "direct" ? "今日合格登记" : qc ? "今日检验清单" : "今日交检清单";
  $("listTeamName").textContent = session ? session.team : "—";
  if (!session) {
    ul.innerHTML = '<li class="empty">登录后显示本班组今日记录</li>';
    $("dayTotal").innerHTML = "合计：<b>0</b> 件";
    return;
  }
  const listIdentity = session.session_id + session.unit_code + session.mode + session.team;
  let data;
  const filters=new URLSearchParams({sfc:$('historySfc').value.trim(),task_no:$('historyTask').value.trim(),mode:$('historyChannel').value,state:$('historyState').value,limit:50,offset:historyOffset});
  const requestPath=historyMode ? '/history?'+filters.toString() : '/list';
  const sequence=++listSequence;
  try { data = await apiGet(requestPath, {'X-CNC-Session':session.session_id}); }
  catch (e) { notifyError(e.message); return; }
  if (sequence!==listSequence || !session || listIdentity !== session.session_id + session.unit_code + session.mode + session.team) return;
  if (handleApiError(data)) return;
  if(historyMode){$('historyPrev').disabled=historyOffset===0;$('historyNext').disabled=historyOffset+50>=data.total_count;
    $('historyPage').textContent='第 '+(Math.floor(historyOffset/50)+1)+' 页 · '+data.total_count+' 笔';}

  /* 列表按时间倒序（服务端已按 id 倒序，这里再按 reported_at 倒序兜底） */
  const rows = (data.records || []).slice()
    .sort((a, b) => String(b.reported_at).localeCompare(String(a.reported_at)));
  const t = data.totals || {};
  if (qc) {
    $("dayTotal").innerHTML = (historyMode ? '查询结果' : '本班今日')+"合计：合格 <b>" + t.qualified_qty + "</b> 件 · 报废 <b style='color:var(--red)'>" + t.rejected_qty + "</b> 件";
  } else {
    $("dayTotal").innerHTML = (historyMode ? '查询结果' : '本班今日') + productionLabel() + "合计：<b>" + (t.quantity || 0) + "</b> 件";
  }
  if(data.source_unknown)$('dayTotal').textContent='合计暂无法确认（流程卡状态待核实），记录已保留';
  ul.innerHTML = "";
  if (!rows.length) {
    ul.innerHTML = historyMode ? '<li class="empty">没有符合条件的记录</li>' :
      '<li class="empty">今天还没有' + (qc ? "检验" : productionLabel()) + '记录</li>';
  } else {
    rows.forEach((r) => ul.appendChild(renderListRow(r)));
  }
}

function renderListRow(r) {
  const qc = r.mode === 'quality' || r.mode === 'direct' && r.unit_code === 'ZL';
  const li = document.createElement("li");
  li.className = r.voided ? "voided" : "";
  li.style.borderLeftColor = teamColor(session.team, session.position).mid;   // 班组色标

  const time = document.createElement("span");
  time.className = "t";
  time.textContent = historyMode ? r.reported_at : fmtTime(r.reported_at);

  const main = document.createElement("div");
  main.className = "main";
  const l1 = document.createElement("div");
  l1.className = "l1";
  l1.textContent = r.task_no || "";
  const l2 = document.createElement("div");
  l2.className = "l2";
  l2.textContent = (r.drawing_no || "—") + "　" + (r.part_name || "");
  const l3 = document.createElement("div");
  l3.className = "l3";
  l3.textContent = (r.unit_code ? unitLabel(r.unit_code) : '') + ' · ' + (r.team || '') + ' · ' + "工序" + (r.op_no || "—") + "　" + (r.op_name || "");
  main.appendChild(l1); main.appendChild(l2); main.appendChild(l3);
  if (!historyMode && session.unit_code === 'JJ' && session.mode === 'production' && r.unit_code === 'JJ' &&
      ['none','failed','unknown'].includes(r.first_article_state)) {
    const tag = document.createElement('span'); tag.className = 'first-article-tag';
    tag.textContent = r.first_article_state === 'failed' ? '首件不合格' : '未首检';
    main.appendChild(tag);
  }
  if(r.sfc){const s=document.createElement('div');s.textContent='卡号 '+r.sfc+' · '+(r.voided?'已作废':'有效')+(r.source_lifecycle==='revoked'?' · 流程卡已撤销，不计合计':r.source_lifecycle==='unknown'?' · 流程卡状态待核实，不计合计':'');main.appendChild(s);}

  const qty = document.createElement("span");
  qty.className = "rqty";
  if (qc) {
    const b = document.createElement("b");
    b.textContent = "+" + r.qualified_qty;
    const ng = document.createElement("span");
    ng.className = "ng";
    ng.textContent = "报废 " + (r.rejected_qty || r.scrap_qty || 0);
    qty.appendChild(document.createTextNode("合格"));
    qty.appendChild(b);
    qty.appendChild(document.createTextNode(" "));
    qty.appendChild(ng);
  } else {
    qty.textContent = productionLabel() + " +" + r.quantity;
  }

  li.appendChild(time); li.appendChild(main); li.appendChild(qty);

  if (r.can_correct) {
    const edit = document.createElement('button'); edit.className='ubtn';
    edit.textContent = '更正'; edit.onclick=()=>openCorrection(r);
    li.appendChild(edit);
    const action=document.createElement('button');action.className='ubtn';
    action.textContent=r.voided?'恢复':'作废';action.onclick=()=>openCorrection(r,r.voided?'restore':'delete');li.appendChild(action);
    if (r.voided) li.classList.add('voided');
    return li;
  }
  if(r.record_id){const status=document.createElement('span');status.textContent='无更正权限';li.appendChild(status);return li;}

  if (r.voided) {
    /* 已撤销：删除线 + 灰（CSS）+「已撤销」标签 */
    const s = document.createElement("span");
    s.style.cssText = "font-size:11px;color:#999;flex-shrink:0";
    s.textContent = "已撤销";
    li.appendChild(s);
  } else if (r.can_void) {
    /* R#16：can_void（服务端与 /api/void 当班规则一致）→ 可直接撤销 */
    const b = document.createElement("button");
    b.className = "ubtn";
    b.textContent = "撤销";
    b.onclick = () => inlineUndo(li, r);
    li.appendChild(b);
  } else {
    /* 跨班：需管理员操作（设置页 → 报工撤销） */
    const b = document.createElement("button");
    b.className = "ubtn lock";
    b.textContent = "无更正权限";
    b.title = "请联系授权组长或管理员更正";
    b.onclick = () => toast("请联系授权组长或管理员更正", "orange");
    li.appendChild(b);
  }
  return li;
}

function inlineUndo(li, r) {
  li.querySelectorAll("button").forEach((b) => b.remove());
  const box = document.createElement("span");
  box.className = "uinline";
  const yes = document.createElement("button");
  yes.className = "yes";
  yes.textContent = "确认撤销";
  const no = document.createElement("button");
  no.className = "no";
  no.textContent = "取消";
  yes.onclick = () => { voidRecord(r); };
  no.onclick = () => renderList();
  box.appendChild(yes); box.appendChild(no);
  li.appendChild(box);
}

/* 清单「撤销」→ POST /api/void（kind 由会话模式决定） */
async function voidRecord(r) {
  let data;
  try {
    data = await apiPost("/void",
      { session_id: session.session_id, kind: isQc() ? "qc" : "report", record_id: r.id });
  }
  catch (e) { toast(e.message, "red"); renderList(); return; }
  if (handleApiError(data)) return;
  if (!data.ok) {
    /* ALREADY_VOIDED / VOID_FORBIDDEN 等：提示后刷新清单 */
    toast(data.message, "orange");
  }
  renderList();
  if (currentCard && currentCard.mapping_id === r.mapping_id) refreshCardFromServer();
}

/* ================= 键盘 ================= */
$("scanInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.isComposing && e.keyCode!==229) {e.preventDefault();handleScan($("scanInput").value);}
});
/* 数量框回车：生产 = 确认交检；检验 = 合格框跳到报废框，报废框确认。
 * 长按回车（repeat）和输入法组字忽略；保存中的防重复由 confirmReport/confirmQc 的 busy 守卫负责。
 * 焦点停在数量框时扫码枪读入的二维码（JSON，含 { } "）不提交：恢复原值并提示。 */
function quantityEnter(e) {
  if (e.key !== "Enter") return false;
  e.preventDefault();
  return !(e.repeat || e.isComposing || e.keyCode === 229);
}
function rejectScannedText(input, restore) {
  if (!/[{}"]/.test(input.value)) return false;
  input.value = restore; input.select();
  toast("当前卡未登记，请先提交，或点击扫码框重新扫描", "orange", 4000);
  return true;
}
$("qtyInput").addEventListener("keydown", (e) => {
  if (!quantityEnter(e)) return;
  if (rejectScannedText($("qtyInput"), currentCard ? String(currentCard.card.progress.remaining) : "")) return;
  confirmReport();
});
$("qcOkInput").addEventListener("keydown", (e) => {
  if (!quantityEnter(e)) return;
  if (rejectScannedText($("qcOkInput"), "")) return;
  $("qcNgInput").focus(); $("qcNgInput").select();
});
$("qcNgInput").addEventListener("keydown", (e) => {
  if (!quantityEnter(e)) return;
  if (rejectScannedText($("qcNgInput"), "")) return;
  confirmQc();
});

let historyMode = false, correctionRecord = null, correctionAction='edit', correctionSource='report', listSequence=0,historyOffset=0;
$('historyBtn').onclick = () => {
  historyMode = !historyMode;
  $('historyBtn').textContent = historyMode ? '返回今日清单' : '历史记录';
  $('historyFilters').classList.toggle('hidden',!historyMode);
  renderList();
};
$('historySearch').onclick=()=>{historyOffset=0;renderList();};
$('historyPrev').onclick=()=>{historyOffset=Math.max(0,historyOffset-50);renderList();};
$('historyNext').onclick=()=>{historyOffset+=50;renderList();};
$('retryPendingBtn').onclick = async () => {
  if (!session || busy) return;
  busy = true; const identity = currentIdentity();
  try {
    const data = await apiRetryPending(session);
    if (identity !== currentIdentity()) return;
    if (handleApiError(data)) return;
    toast(data.ok ? '上一笔已保存，请查看清单' : data.message, data.ok ? 'gray' : 'red');
    renderList(); closeCard();
  } catch (e) { if (identity === currentIdentity()) toast(e.message,'red'); }
  finally { busy=false; syncModeUI(); }
};
async function openCorrection(record, action='edit', {source='report'}={}) {
  if (!session || busy || apiPending(session)) return;
  if (session.role!=='admin' && session.correction_scope==='none') {
    if(source==='settings')window.Settings.notify('corrections','无更正权限，本笔登记已保存','warn');
    else toast('无更正权限，本笔登记已保存','orange');
    syncModeUI();focusScan();return;
  }
  if(typeof action==='boolean')action=action?'delete':'edit';
  correctionRecord=record;
  correctionAction=action;
  correctionSource=source;
  $('correctionTitle').textContent=action==='delete'?'作废此记录':action==='restore'?'恢复此记录':'更正记录';
  $('correctionSave').textContent=action==='delete'?'确认作废':action==='restore'?'确认恢复':'保存';
  const quality=record.mode==='quality' || record.unit_code==='ZL';
  $('correctionRecord').textContent = (record.sfc ? '卡号 '+record.sfc+' · ' : '')+(record.task_no || '')+' · '+(record.team || '')+' · '+(record.op_name || '')+' · 第 '+record.revision+' 版'+(record.source_lifecycle==='revoked'?' · 流程卡已撤销，只更正历史记录':'');
  $('correctionProduction').style.display=quality ? 'none' : 'block';
  $('correctionQuality').style.display=quality ? 'block' : 'none';
  $('correctionQty').value=record.quantity || 1;
  $('correctionGood').value=record.qualified_qty || 0;
  $('correctionScrap').value=record.rejected_qty || record.scrap_qty || 0;
  $('correctionVoided').checked=action==='delete' || action==='edit' && !!record.voided;
  for(const id of ['correctionQty','correctionGood','correctionScrap','correctionVoided'])$(id).disabled=action!=='edit';
  $('correctionReason').value=''; $('correctionError').textContent=''; $('correctionAudit').textContent='读取中…';
  $('correctionDialog').showModal();
  $('correctionClose').focus();
  const identity=currentIdentity();
  try {
    const data=await apiGet('/audit?record_id='+encodeURIComponent(record.record_id), {'X-CNC-Session':session.session_id});
    if (identity!==currentIdentity() || correctionRecord!==record) return;
    $('correctionAudit').textContent = data.ok ? (data.audit.length ? data.audit.map(a=>{
      const before=a.before, after=a.after;
      const values=before.mode==='production' || before.unit_code==='CG' ? '数量 '+before.quantity+' → '+after.quantity :
        '合格 '+before.qualified_qty+' → '+after.qualified_qty+'；报废 '+(before.rejected_qty || before.scrap_qty || 0)+' → '+(after.rejected_qty || after.scrap_qty || 0);
      return a.changed_at+' · '+a.username+'\n'+a.reason+'\n'+values+'；'+(before.voided?'已作废':'有效')+' → '+(after.voided?'已作废':'有效');
    }).join('\n\n') : '无修改记录') : data.message;
  } catch (e) { if (identity===currentIdentity()) $('correctionAudit').textContent=e.message; }
}
$('correctionClose').onclick=()=>{if(!busy)$('correctionDialog').close();};
$('correctionDialog').addEventListener('cancel',e=>{if(busy)e.preventDefault();});
$('correctionDialog').addEventListener('close',()=>{correctionRecord=null;correctionSource='report';});
$('correctionSave').onclick=async()=>{
  if (!session || !correctionRecord || busy) return;
  const record=correctionRecord, identity=currentIdentity(), source=correctionSource;
  const listError=source==='settings'?message=>window.Settings.notify('corrections','读取失败：'+message,'error'):undefined;
  const reason=$('correctionReason').value.trim();
  if (!reason) { $('correctionError').textContent='请填写原因';return; }
  const quality=record.mode==='quality' || record.unit_code==='ZL';
  const values = correctionAction==='delete'?{voided:true}:correctionAction==='restore'?{voided:false}:$('correctionVoided').checked ? {voided:true} : quality ?
    {qualified_qty:Number($('correctionGood').value),scrap_qty:Number($('correctionScrap').value),voided:false} :
    {production_qty:Number($('correctionQty').value),voided:false};
  busy=true;
  for(const id of ['correctionSave','correctionClose','correctionReason','correctionQty','correctionGood','correctionScrap','correctionVoided'])$(id).disabled=true;
  syncModeUI();
  try {
    const data=await apiMutation('/correct',{session_id:session.session_id,record_id:record.record_id,
      expected_revision:record.revision,values,reason},session);
    if (identity!==currentIdentity()) return;
    if (!data.ok) { $('correctionError').textContent=data.message;renderList(listError);return; }
    $('correctionDialog').close();correctionRecord=null;
    if(source==='settings')window.Settings.notify('corrections','已保存，修改记录已保留','ok');
    else toast('已保存，修改记录已保留','gray');
    renderList(listError);if(window.refreshUndoHistory)window.refreshUndoHistory();if(currentCard&&source!=='settings')refreshCardFromServer();
  } catch(e) { if(identity===currentIdentity())$('correctionError').textContent=e.message; }
  finally {busy=false;for(const id of ['correctionSave','correctionClose','correctionReason'])$(id).disabled=false;
    for(const id of ['correctionQty','correctionGood','correctionScrap','correctionVoided'])$(id).disabled=correctionAction!=='edit';syncModeUI();}
};

/* ================= 启动 ================= */
(async function init() {
  if (session) {
    try {
      const data = await apiGet('/session', {'X-CNC-Session':session.session_id});
      if (!data.ok) clearSession(); else setSession({...data.session,session_id:session.session_id});
    } catch (e) { clearSession(); }
  }
  if (session) {
    applyTeamUI();
    renderList();
    updateTaskStatus();
    focusScan();
    $('entryStatus').textContent = '请扫描工序二维码';
    $('entryStatus').dataset.tone = 'info';
  } else {
    openLogin("账号登录");
  }
})();

/* ================= 设置页钩子 =================
 * 提供当前身份、任务状态刷新、记录更正与重新登录；保留班组信息刷新兼容钩子。 */
window.App = {
  openCorrection,
  getSession: () => session,
  updateTaskStatus,
  relogin: (message='账号已变更，请重新登录') => openLogin(message,{force:true}),
  async refreshTeamName() {
    try { teams = await loadTeams(); } catch (e) { return; }
    if (session) {
      const t = teams.find((x) => x.position === session.position);
      if (t && t.name !== session.team) {
        session.team = t.name;
        setSession(session);
      }
      applyTeamUI();
      renderList();
    }
  },
};
