"use strict";
const $ = (s) => document.querySelector(s);

let state = { task: null, outDir: "", defaults: null, parsing: false };

async function api(url, body) {
  const opt = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const r = await fetch(url, opt);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || `请求失败(${r.status})`);
  return d;
}

function showErr(el, msg) {
  el.textContent = msg;
  el.hidden = !msg;
}

function esc(s) {
  return String(s).replace(/[&<>"]/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
}

// Collapsed-header status line; display only, never drives business state.
function foldState(id, text, warn = false) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("is-warn", Boolean(warn));
}

function basename(p) {
  return String(p || "").split(/[\\/]/).pop();
}

async function scanDir() {
  try {
    const d = await api("/api/scan", { path: $("#cardDir").value.trim() });
    renderCards(d.subdirs, d.files);
    showErr($("#formErr"), "");
  } catch (e) {
    showErr($("#formErr"), e.message);
  }
}

function renderCards(subdirs, files) {
  const list = $("#cardsList");
  list.innerHTML = "";
  if (subdirs.length) {
    const line = document.createElement("div");
    line.className = "subdirs";
    line.appendChild(document.createTextNode("子目录："));
    for (const d of subdirs) {
      const a = document.createElement("button");
      a.type = "button";
      a.textContent = d;
      a.addEventListener("click", (ev) => {
        ev.preventDefault();
        const base = $("#cardDir").value.trim().replace(/[\\/]+$/, "");
        $("#cardDir").value = base + "\\" + d;
        scanDir();
      });
      line.appendChild(a);
      line.appendChild(document.createTextNode(" "));
    }
    list.appendChild(line);
  }
  for (const f of files) {
    const label = document.createElement("label");
    label.className = "file";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = true;
    cb.value = f;
    label.appendChild(cb);
    label.appendChild(document.createTextNode(f));
    list.appendChild(label);
  }
  updateCount();
}

function checkedCards() {
  return [...document.querySelectorAll("#cardsList input:checked")]
    .map((c) => c.value);
}

function updateCount() {
  const files = document.querySelectorAll("#cardsList input");
  $("#cardCount").textContent = files.length
    ? `已勾选 ${checkedCards().length}/${files.length}`
    : "（目录内没有 .xls/.pdf）";
}

function setAll(on) {
  for (const c of document.querySelectorAll("#cardsList input")) c.checked = on;
  updateCount();
}

function dbPayload() {
  const mode = $("#dbMode").value;
  return mode === "custom"
    ? { db_mode: "custom", db_path: $("#dbPath").value.trim() }
    : { db_mode: mode, db_path: "" };
}

function updateDbHint(mode) {
  const d = state.defaults;
  if (!d) return;
  if (mode === "custom") {
    $("#dbHint").textContent = "自定义：填文件夹或 .db 文件（文件夹取其中最新 scheduler_*.db）";
  } else if (mode === "live") {
    $("#dbHint").textContent = `live 库：${d.live_db}`;
  } else {
    $("#dbHint").textContent = d.latest_backup
      ? `最新备份：${d.latest_backup}`
      : "最新备份：未找到——请改用 live 库或自定义路径";
  }
}

async function startParse() {
  if(state.parsing)return;
  const queue=CncUploads.queues.cards;
  if(!queue||queue.busy)return;
  const directoryMode=$("#cardDirectoryMode").checked;
  const cards = checkedCards();
  if (directoryMode?!cards.length:!queue.files.length) return showErr($("#formErr"), "未选择流程卡");
  state.parsing=true;queue.lock(true);
  showErr($("#formErr"), "");
  try {
    const r = directoryMode ? await api("/api/parse", {
      cards,
      card_dir: $("#cardDir").value.trim(),
      ...dbPayload(),
      out_dir: $("#outDir").value.trim(),
    }) : await api('/api/uploads/parse',{batch:await queue.send(),out_dir:$('#outDir').value.trim()});
    queue.batch=null;queue.statuses('解析中');queue.notice('正在解析，完成后请在下方核对。');
    state.task = r.task;
    state.outDir = $("#outDir").value.trim();
    $("#formCard").hidden = true;
    $("#progressCard").hidden = false;
    $("#barFill").style.width = "0%";
    $('#btnParseStatusRetry').hidden=true;
    $('#btnParseStatusRetry').disabled=true;
    poll();
  } catch (e) {
    await queue.release();state.parsing=false;queue.statuses(queue.cancelled?'已取消，可重试':'处理失败，可重试');queue.lock(false);
    showErr($("#formErr"), e.message);
  }
}

const PHASE_TEXT = { "提取二维码": "提取二维码", "清洗": "清洗数据",
                     "匹配": "核对二维码归属", "写文件": "生成草稿" };

async function poll() {
  try {
    const s = await api("/api/status?task=" + state.task);
    if (s.error) return fail(s.error);
    const [i, n] = s.progress;
    $("#barFill").style.width = (i / Math.max(n, 1)) * 100 + "%";
    $("#phaseText").textContent = i === 0 ? "准备解析…"
      : `正在解析第 ${i}/${n} 张卡 · ${PHASE_TEXT[s.phase] || s.phase}`;
    if (s.done) {
      if (s.error) return fail(s.error);
      CncUploads.queues.cards?.notice(s.warning||'解析完成，请在“核对与分发”中核对。',Boolean(s.warning));
      return showResult(await api("/api/result?task=" + state.task));
    }
    setTimeout(poll, 500);
  } catch (e) {
    $('#phaseText').textContent='解析状态未确认：'+e.message+'。当前批次已保留，请重新查询状态。';
    $('#btnParseStatusRetry').hidden=false;
    $('#btnParseStatusRetry').disabled=false;
  }
}

function fail(msg) {
  state.parsing=false;CncUploads.queues.cards?.statuses('解析状态未确认，请核查后重试');CncUploads.queues.cards?.lock(false);
  $("#progressCard").hidden = true;
  $("#formCard").hidden = false;
  showErr($("#formErr"), "解析失败：" + msg);
}

const KIND_LABEL = { machining: "机加", non_machining: "非机加",
                     material: "物料" };
const LEVEL_LABEL = { warn: "标黄" };

function renderCardsResult(cards) {
  const box = $("#cardsResult");
  box.innerHTML = "";
  for (const card of cards) {
    const det = document.createElement("details");
    det.open = true;
    const sum = document.createElement("summary");
    sum.textContent = `${card.card_file}（${card.production_order_code}）→ task ${card.task.task_no || "未定位"}`;
    det.appendChild(sum);
    const table = document.createElement("table");
    table.innerHTML = "<thead><tr><th>码</th><th>类别</th><th>工序</th>"
      + "<th>顺序号</th><th>op_no</th><th>operation_id</th><th>匹配</th>"
      + "<th>标黄</th></tr></thead>";
    const tbody = document.createElement("tbody");
    for (const c of card.codes) {
      const tr = document.createElement("tr");
      const missingId = c.kind === "machining"
        && (c.operation_id === null || c.operation_id === undefined);
      tr.className = c.kind + (c.warning ? " warn" : "")
        + (missingId ? " missing-id" : "");
      const cells = c.kind === "machining"
        ? [c.code, "机加", c.name, c.seq, c.op_no || "",
           c.operation_id === null || c.operation_id === undefined
             ? "" : c.operation_id,
           c.match_level || "",
           c.warning ? "⚠ " + c.warning : ""]
        : [c.code, KIND_LABEL[c.kind] || c.kind, c.name, "", "", "", "", ""];
      for (const v of cells) {
        const td = document.createElement("td");
        td.textContent = v;
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    det.appendChild(table);
    box.appendChild(det);
  }
}

function renderWarnings(ws) {
  $("#warnings").innerHTML = ws.length
    ? ws.map((w) => `<div class="warn">${esc(w.card)}`
        + `${w.code ? " [" + esc(w.code) + "]" : ""}`
        + `（${esc(LEVEL_LABEL[w.level] || "标黄")}）：${esc(w.msg)}</div>`).join("")
    : "无。";
}

function renderCleaning(cleaning) {
  const box = $("#cleaning");
  box.innerHTML = "";
  for (const fname of Object.keys(cleaning)) {
    const log = cleaning[fname];
    const det = document.createElement("details");
    const sum = document.createElement("summary");
    sum.textContent = fname;
    det.appendChild(sum);
    const parts = [];
    for (const a of log.actions) {
      parts.push(`<div>${esc(a.field)}：${esc(a.raw)} → ${esc(a.cleaned)}</div>`);
    }
    for (const y of log.yellows) {
      parts.push(`<div class="warn">⚠ ${esc(y.field)}：${esc(y.raw)} → ${esc(y.note)}</div>`);
    }
    const div = document.createElement("div");
    div.innerHTML = parts.length ? parts.join("") : "无清洗动作。";
    det.appendChild(div);
    box.appendChild(det);
  }
}

function renderNoCard(tasks) {
  $("#noCardTasks").innerHTML = tasks.length
    ? tasks.map((t) => `<div>任务 ${esc(t.id)}：${esc(t.task_no || "")} / `
        + `${esc(t.drawing_no || "")} / ${esc(t.part_name || "")}</div>`).join("")
    : "无。";
}

function renderCardErrors(errors) {
  const el = $("#cardErrors");
  el.hidden = !errors.length;
  el.innerHTML = errors.map((e) => `解析失败 · ${esc(e.card)}：${esc(e.error)}`)
    .join("<br>");
}

function showResult(r) {
  if (r.error) return fail(r.error);
  state.parsing=false;CncUploads.queues.cards?.statuses(r.limit_exceeded?'超过100张，请分批':'已解析，请核查草稿');CncUploads.queues.cards?.lock(false);
  $("#progressCard").hidden = true;
  $("#resultCard").hidden = false;
  $("#resultCard > details").open = true;
  if (r.draft) {
    const n = r.counts;
    $("#summary").textContent = `输入 ${n.input_cards} 张 / 候选 ${n.candidate_cards} / 待核查 ${n.quarantined_cards} / 重复跳过 ${n.duplicate_inputs} / 冲突 ${n.conflict_inputs}；卡面工序 ${n.card_operations} / 工序码 ${n.operation_qrs} / 已绑定 ${n.bound_operations}`;
    foldState("resultFoldState", `输入 ${n.input_cards} 张 · 候选 ${n.candidate_cards} · 待核查 ${n.quarantined_cards}`, n.quarantined_cards > 0 || r.errors.length > 0);
    $("#cardErrors").hidden = !r.errors.length;
    $("#cardErrors").textContent = r.errors.map(e => `${e.display_name || e.file || "批次"} / ${e.sheet || ""} / ${e.sfc || ""} / 序号 ${e.seq ?? ""}：${e.reason}`).join("\n");
    $("#cardErrors").style.whiteSpace = "pre-wrap";
    const box = $("#cardsResult"); box.innerHTML = "";
    for (const c of [...r.cards, ...r.conflicts]) {
      const det = document.createElement("details"); det.open = c.status !== "candidate";
      const sum = document.createElement("summary");
      sum.textContent = `${c.sfc} · ${c.task_no} · ${c.status === "candidate" ? "待分配部门" : "待核查"} · ${c.source_location.display_name || c.source_location.file} / ${c.source_location.sheet}`;
      det.appendChild(sum);
      const info = document.createElement("p");
      info.textContent = `${c.material_code} / ${c.drawing_no} / 数量 ${c.quantity ?? "无效"}；卡面 ${c.counts.card_operations} 道 / 工序码 ${c.counts.operation_qrs} 个 / 已绑定 ${c.counts.bound_operations} 道`;
      det.appendChild(info);
      for (const o of c.operations) {
        const line = document.createElement("div");
        line.textContent = `序号 ${o.seq} · ${o.procedure_code} · ${o.name} · 数量 ${o.quantity} · 原件行 ${(o.source_location?.row ?? -1) + 1} / 列 ${(o.source_location?.column ?? -1) + 1}`;
        det.appendChild(line);
      }
      box.appendChild(det);
    }
    $("#duplicates").textContent = r.duplicates.length ? r.duplicates.map(d => `${d.sfc} · ${d.source_location.display_name || d.source_location.file} / ${d.source_location.sheet}`).join("；") : "无。";
    renderWarnings(r.mapping.warnings); renderCleaning(r.cleaning);
    const out = r.outputs || {};
    $("#outputs").textContent = `已保存解析结果：${basename(out.json)}、${basename(out.md)}；尚未确认分发。`;
    if (typeof refreshBatches === "function") {
      guarded("#reviewMessage", () => refreshBatches(r.batch_id));
    }
    return;
  }
  const m = r.mapping;
  const kinds = { machining: 0, non_machining: 0, material: 0 };
  let l1 = 0;
  for (const card of m.cards) {
    for (const c of card.codes) {
      kinds[c.kind]++;
      if (c.kind === "machining" && c.match_level === "L1") l1++;
    }
  }
  const total = kinds.machining + kinds.non_machining + kinds.material;
  $("#summary").textContent =
    `${m.cards.length} 张卡 / ${total} 个码 / 机加 ${kinds.machining}（L1 ${l1} 道）/ `
    + `非机加 ${kinds.non_machining} / 物料 ${kinds.material} / 标黄 ${m.warnings.length} 条`;
  renderCardErrors(r.card_errors);
  renderCardsResult(m.cards);
  renderWarnings(m.warnings);
  renderCleaning(r.cleaning);
  renderNoCard(r.no_card_tasks);
  const out = r.outputs || {};
  $("#outputs").innerHTML = `已导出：<b>${esc(basename(out.json))}</b> 与 <b>${esc(basename(out.md))}</b> 到 ${esc(state.outDir)}`;
}

function init() {
  api("/api/defaults").then((d) => {
    state.defaults = d;
    CncUploads.setup(d);
    $("#cardDir").value = d.card_dir;
    $("#outDir").value = d.out_dir;
    updateDbHint($("#dbMode").value);
    return scanDir();
  }).catch((e) => showErr($("#formErr"), e.message));
  $("#btnBrowse").addEventListener("click", scanDir);
  $("#cardDir").addEventListener("keydown", (e) => {
    if (e.key === "Enter") scanDir();
  });
  $("#dbMode").addEventListener("change", () => {
    $("#dbPath").hidden = $("#dbMode").value !== "custom";
    updateDbHint($("#dbMode").value);
  });
  $("#btnAll").addEventListener("click", () => setAll(true));
  $("#btnNone").addEventListener("click", () => setAll(false));
  $("#btnParse").addEventListener("click", startParse);
  $('#btnParseStatusRetry').addEventListener('click',()=>{$('#btnParseStatusRetry').hidden=true;$('#btnParseStatusRetry').disabled=true;poll();});
  $("#btnOpenDir").addEventListener("click", () =>
    api("/api/open_dir", { path: state.outDir }).catch((e) => {$("#formErr").hidden=false;$("#formErr").textContent=e.message;}));
  $("#btnAgain").addEventListener("click", () => {
    $("#resultCard").hidden = true;
    $("#formCard").hidden = false;
  });
}

init();

// Exact local identity confirmation; no downstream record counts are inferred.
const revokeState = { preview: null, sequence: 0, busy: false, enabled: false, needsCheck: true };
function lifecycleGate(status) {
  revokeState.needsCheck = status.needs_check;
  revokeState.enabled = status.catalog_v2_enabled && !status.needs_check;
  $("#lifecycleGate").textContent = status.needs_check ? "恢复后待核查：确认、撤销和发布已暂停，请先在“备份与恢复”完成接管。"
    : status.catalog_v2_enabled ? "撤销已启用；发布后请在各模块刷新并核对。" : `${status.catalog_v2_gate_error || "排产、报工、看板尚未全部支持撤销，撤销未启用"}，分发照常。`;
  foldState("lifecycleFoldState", status.needs_check ? "恢复后待接管" : status.catalog_v2_enabled ? "撤销已启用" : "撤销未启用", status.needs_check);
  $("#btnRevokeConfirm").disabled = revokeState.busy || !revokeState.enabled || !revokeState.preview?.can_revoke;
  const review = typeof localState === "undefined" ? null : localState.review;
  $("#btnPublish").disabled = status.needs_check || !review?.can_publish;
  $("#btnRetryPublish").disabled = status.needs_check;
}
function revokeMessage(text, error = false) {
  const el = $("#revokeMessage");el.textContent = text;el.className = error ? "err" : "local-message";
}
async function previewRevoke() {
  const sequence = ++revokeState.sequence;
  revokeState.preview = null;$("#btnRevokeConfirm").disabled = true;
  $("#revokePreview").hidden = true;$("#revokeFields").hidden = true;
  $("#revokeConfirmation").value = "";revokeMessage("正在读取本地源卡…");
  const result = await api("/api/cards/revoke-preview?sfc=" + encodeURIComponent($("#revokeSfc").value.trim()));
  if (sequence !== revokeState.sequence) return;
  revokeState.preview = result;lifecycleGate(result.publication);
  const c = result.card, l = c.lifecycle;
  const units = {JJ:"机加车间",HGX:"修整车间",PQ:"喷涂车间",CG:"采购部",ZL:"质量部"};
  $("#revokePreview").innerHTML = `<b>${esc(c.sfc)} · ${l.status === "revoked" ? "源卡已撤销" : "源卡有效"}</b><br>任务 ${esc(c.task_no)} · 零件 ${esc(c.material_code)} / ${esc(c.material_name)} · 图号 ${esc(c.drawing_no)} · 数量 ${esc(c.quantity)}<br>状态修订 ${l.revision} · 变更时间 ${esc(l.changed_at || "初始状态，无变更时间")}<br>共享 ${esc(result.publication.shared_state === "published" ? "已发布" : "未更新，待发布或重试")} · 发布版本 ${result.publication.generation}<br>`
    + c.operations.map(o => `序号 ${o.seq} · ${esc(o.procedure_code)} · ${esc(o.name)} · ${esc(units[o.unit_code])}`).join("<br>");
  $("#revokePreview").hidden = false;$("#revokeFields").hidden = !result.can_revoke;
  revokeMessage(result.can_revoke ? result.impact_notice : l.status === "revoked" ? "该SFC已撤销，不能通过重复导入恢复；发布未成功时可重试累计发布。" : $("#lifecycleGate").textContent);
  if (result.can_revoke) $("#revokeConfirmation").focus();
}
async function confirmRevoke() {
  if (revokeState.busy || !revokeState.enabled || !revokeState.preview?.can_revoke) return;
  const view = revokeState.preview;
  for (const [selector,valid,text] of [
    ["#revokeConfirmation",$("#revokeConfirmation").value === view.card.sfc,"请精确重新输入所预览的SFC"],
    ["#revokeReason",Boolean($("#revokeReason").value.trim()),"请填写撤销原因"],
    ["#revokeActor",Boolean($("#revokeActor").value.trim()),"请填写操作人姓名（非登录账号）"]]) {
    $(selector).setAttribute("aria-invalid",String(!valid));
    if (!valid) {revokeMessage(text,true);$(selector).focus();return;}
  }
  const body = {sfc:view.card.sfc,confirmation_sfc:$("#revokeConfirmation").value,reason:$("#revokeReason").value.trim(),actor:$("#revokeActor").value.trim(),expected_revision:view.expected_revision};
  revokeState.busy = true;$("#btnRevokeConfirm").disabled = true;$("#btnRevokeConfirm").setAttribute("aria-busy","true");
  ["#btnRevokePreview","#revokeSfc","#revokeConfirmation","#revokeReason","#revokeActor"].forEach(s=>$(s).disabled=true);
  let saved = null, canceled = false;
  try {
    if (!await CncUI.confirm(`撤销流程卡 ${body.sfc}？卡片和历史记录保留，暂不支持恢复。发布后请在各模块刷新，并核对已有排产和报工。`,"确认撤销")) {canceled = true;revokeMessage("已取消撤销，本地状态保持不变。");return;}
    revokeMessage("正在保存本地撤销并发布…");
    const result = await api("/api/cards/revoke",body);saved = result;
    revokeState.preview.can_revoke = false;$("#revokeFields").hidden = true;
    await previewRevoke();revokeMessage(result.message,result.shared_state !== "published");
    await refreshPublication();
  } catch (error) {
    revokeState.preview = null;
    revokeMessage(saved ? `${saved.message}。状态重新读取失败：${error.message}；请重新预览核查。` : `撤销保存或响应未确认：${error.message}。请重新预览核查本地状态；若已撤销，仅重试发布。`,true);
  } finally {
    revokeState.busy = false;$("#btnRevokeConfirm").removeAttribute("aria-busy");
    ["#btnRevokePreview","#revokeSfc","#revokeConfirmation","#revokeReason","#revokeActor"].forEach(s=>$(s).disabled=false);
    $("#btnRevokeConfirm").disabled = !revokeState.enabled || !revokeState.preview?.can_revoke;
    if (canceled) $("#btnRevokeConfirm").focus();
  }
}
$("#btnRevokePreview").addEventListener("click",async () => {
  if (revokeState.busy) return;
  $("#btnRevokePreview").disabled = true;
  try {await previewRevoke();} catch(error) {revokeMessage(error.message,true);} finally {$("#btnRevokePreview").disabled = false;}
});
$("#revokeSfc").addEventListener("input",() => {++revokeState.sequence;revokeState.preview = null;$("#btnRevokeConfirm").disabled = true;$("#revokeFields").hidden = true;$("#revokePreview").hidden = true;});
$("#btnRevokeConfirm").addEventListener("click",confirmRevoke);
api("/api/publication/status").then(lifecycleGate).catch(error => {$("#lifecycleGate").textContent = "撤销状态读取失败，撤销已暂停，请刷新页面重试。";foldState("lifecycleFoldState","状态未知",true);revokeMessage("无法读取撤销状态：" + error.message,true);});
