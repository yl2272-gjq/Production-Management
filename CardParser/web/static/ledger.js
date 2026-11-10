"use strict";
const localState = { revision: 0, preview: null, review: null, rows: [], selected: new Set() };
let ledgerRequestSequence=0;
let batchRequestSequence=0;
let reviewRequestSequence=0;
let batchOffset=0;
let batchTotal=0;
const batchPageSize=50;
const unitLabels = { JJ: "机加车间", HGX: "修整车间", PQ: "喷涂车间", CG: "采购部", ZL: "质量部" };
// Only codes affect assignments; labels here are presentation, never classification.
function unitText(v) { return v ? (unitLabels[v] || v) : "待补齐"; }
function localActor() { return $("#localActor").value.trim(); }
function message(target, text, error = false) {
  const el = $(target); el.textContent = text; el.className = error ? "err" : "local-message";
}
async function guarded(target, fn) {
  try { await fn(); } catch (e) { message(target, e.message, true); }
}
async function refreshLedger() {
  const sequence=++ledgerRequestSequence;
  const d = await api("/api/ledger?query=" + encodeURIComponent($("#ledgerQuery").value));
  if(sequence!==ledgerRequestSequence)return;
  localState.revision = d.ledger_revision; localState.rows = d.rows;
  $("#ledgerCount").textContent = `共 ${d.rows.length} 行 · 台账版本 ${d.ledger_revision}（导出包含全部）`;
  foldState("ledgerFoldState", `${$("#ledgerQuery").value.trim() ? "筛选" : "共"} ${d.rows.length} 行 · 版本 ${d.ledger_revision}`);
  $("#ledgerRows").innerHTML = `<table><thead><tr><th>工序代码</th><th>工序名称</th><th>默认部门</th><th>备注</th><th>修订</th><th>操作</th></tr></thead><tbody>` + d.rows.map((r, i) =>
    `<tr><td>${esc(r.procedure_code)}</td><td>${esc(r.name)}</td><td>${esc(unitText(r.unit_code))}</td><td>${esc(r.note)}</td><td>${r.revision}</td><td><button type="button" data-edit="${i}">修改</button></td></tr>`).join("") + `</tbody></table>`;
  $("#ledgerRows").querySelectorAll("[data-edit]").forEach(b => b.addEventListener("click", () => {
    const r = localState.rows[Number(b.dataset.edit)];
    $("#ledgerCode").value = r.procedure_code; $("#ledgerCode").disabled = true;
    $("#ledgerName").value = r.name; $("#ledgerUnit").value = r.unit_code || ""; $("#ledgerNote").value = r.note;
    message("#ledgerMessage", "已载入该工序，代码不可修改；代码有误请新增正确代码并核对关联。其他原始列会保留。");
  }));
}
function renderPreview(d) {
  localState.preview = d; const el = $("#ledgerPreview"); el.hidden = false;
  el.innerHTML = `<p>新增 ${d.new.length} · 相同 ${d.same.length} · 冲突 ${d.conflicts.length} · 无效 ${d.invalid.length}。默认不勾选覆盖，新增有效行会导入。</p>`
    + `<div class="table-scroll"><table><thead><tr><th>覆盖</th><th>代码 / Excel 行</th><th>本地值</th><th>导入值 / 问题</th></tr></thead><tbody>`
    + d.conflicts.map((e, i) => `<tr><td><input type="checkbox" data-conflict="${i}" aria-label="覆盖 ${esc(e.row.procedure_code)}"></td><td>${esc(e.row.procedure_code)} / ${e.excel_row}</td><td>${esc(e.local.name)} · ${esc(unitText(e.local.unit_code))} · ${esc(e.local.note)}<details><summary>全部业务列</summary><pre>${esc(JSON.stringify(e.local.columns, null, 2))}</pre></details></td><td>${esc(e.row.name)} · ${esc(unitText(e.row.unit_code))} · ${esc(e.row.note)}<details><summary>全部业务列</summary><pre>${esc(JSON.stringify(e.row.columns, null, 2))}</pre></details></td></tr>`).join("")
    + d.new.map(e => `<tr><td>新增</td><td>${esc(e.row.procedure_code)} / ${e.excel_row}</td><td>无</td><td>${esc(e.row.name)} · ${esc(unitText(e.row.unit_code))}</td></tr>`).join("")
    + d.invalid.map(e => `<tr class="warn"><td>阻止</td><td>${esc(e.procedure_code)} / ${e.excel_row}</td><td></td><td>${esc(e.reason)}</td></tr>`).join("")
    + `</tbody></table></div><button type="button" id="btnApplyImport">应用新增及选中冲突</button>`;
  $("#btnApplyImport").addEventListener("click", () => guarded("#ledgerMessage", async () => {
    const queue=CncUploads.queues.ledger;if(queue.busy)return;queue.lock(true);
    try {
    const codes = Array.from(el.querySelectorAll("[data-conflict]:checked"), c => d.conflicts[Number(c.dataset.conflict)].row.procedure_code);
    if(!await CncUI.confirm(`应用 ${d.new.length} 个新增条目，并覆盖 ${codes.length} 个已勾选冲突；相同行跳过，Excel缺行不删除。`,'确认应用工序台账'))return;
    message('#ledgerMessage','正在应用预览…');
    const result = await api("/api/ledger/apply", { preview_id: d.preview_id, overwrite_codes: codes, actor: localActor() });
    el.hidden = true; localState.preview = null;
    await refreshLedger(); await refreshReview();
    message("#ledgerMessage", `已应用 ${result.applied_count} 行，保留 ${result.kept_conflicts} 个本地冲突值；阻止 ${result.invalid_count} 个无效行。`);
    queue.statuses('已应用');
    } finally {queue.lock(false);}
  }));
}
async function refreshBatches(selectId,offset=batchOffset) {
  if(selectId)offset=0; // Newly parsed batches are always on the newest page.
  const sequence=++batchRequestSequence;
  $("#btnBatchPrev").disabled=true;$("#btnBatchNext").disabled=true;
  $("#batchRange").textContent="正在读取批次";
  let d;
  try { d=await api(`/api/drafts?limit=${batchPageSize}&offset=${offset}`); }
  catch(e) {
    if(sequence===batchRequestSequence){$("#batchRange").textContent="读取失败，保留原批次；请重试";$("#btnBatchPrev").disabled=batchOffset===0;$("#btnBatchNext").disabled=batchOffset+batchPageSize>=batchTotal;}
    throw e;
  }
  if(sequence!==batchRequestSequence)return;
  if(offset>=d.total && offset>0)return refreshBatches(selectId,Math.max(0,Math.floor((d.total-1)/batchPageSize)*batchPageSize));
  batchOffset=offset;batchTotal=d.total;
  const previous = selectId || $("#draftBatch").value;
  $("#draftBatch").innerHTML = `<option value="">请选择批次</option>` + d.batches.map(b => `<option value="${esc(b.batch_id)}">${esc(b.generated_at || b.batch_id)} · ${b.card_count} 张 · ${b.state === "draft" ? "草稿" : "已确认"}</option>`).join("");
  if (d.batches.some(b => b.batch_id === previous)) $("#draftBatch").value = previous;
  else if (d.batches.length) $("#draftBatch").value = d.batches[0].batch_id;
  $("#batchRange").textContent=d.total ? `批次 ${offset+1}—${offset+d.batches.length} / 共 ${d.total} 批` : "暂无批次，请先解析流程卡";
  $("#btnBatchPrev").disabled=offset===0;$("#btnBatchNext").disabled=offset+batchPageSize>=d.total;
  await refreshReview();
}
const cardStateLabels = { candidate: "待核对", confirmed: "已确认", duplicate: "已登记，重复导入不再登记", conflict: "与已登记卡内容不同，不分发", revoked: "已撤销，不能重新导入", quarantined: "解析异常", isolated: "已隔离，不分发", conflict_input: "本批内同 SFC 内容不同" };
function renderBatchCards(r) {
  const cards = r?.cards || [];
  $("#batchCardCount").textContent = r ? `（${cards.length} 张）` : "";
  $("#batchCardRows").innerHTML = cards.length ? `<table><thead><tr><th>SFC</th><th>任务号</th><th>零件号</th><th>图号</th><th>零件名</th><th>数量</th><th>工序数</th><th>状态</th><th>来源文件 / sheet</th></tr></thead><tbody>`
    + cards.map(c => `<tr class="${["candidate", "confirmed"].includes(c.state) ? "" : "warn"}"><td>${esc(c.sfc || "")}</td><td>${esc(c.task_no || "")}</td><td>${esc(c.material_code || "")}</td><td>${esc(c.drawing_no || "")}</td><td>${esc(c.material_name || "")}</td><td>${esc(c.quantity ?? "")}</td><td>${c.operation_count}</td><td>${esc(cardStateLabels[c.state] || c.state)}</td><td>${esc(c.display_name || "")}<br>${esc(c.sheet || "")}</td></tr>`).join("") + `</tbody></table>` : "";
}
async function refreshReview() {
  const sequence=++reviewRequestSequence;
  const id = $("#draftBatch").value;
  localState.review=null;localState.selected.clear();
  $("#btnPublish").disabled=true;$("#btnAssign").disabled=true;$("#btnIsolate").disabled=true;$("#btnRecheck").disabled=true;$("#btnDiscard").disabled=true;
  renderBatchCards(null);
  if (!id) { $("#reviewRows").innerHTML = "";$("#reviewSummary").textContent="请选择批次。";foldState("reviewFoldState","未选批次");$("#reviewErrors").textContent="";await refreshPublication(); return; }
  $("#reviewSummary").textContent="正在读取批次";
  const r = await api("/api/drafts/review?batch_id=" + encodeURIComponent(id));
  if(sequence!==reviewRequestSequence || $("#draftBatch").value!==id)return;
  localState.review = r; localState.selected.clear();
  renderBatchCards(r);
  const newCards = (r.cards || []).filter(c => c.state === "candidate").length;
  $("#reviewSummary").textContent = `${r.card_count} 张卡 · 待分配 ${r.unassigned_count} 道（涉及 ${r.unassigned_cards} 张）· 异常 ${r.invalid_count} · 需重新检查 ${r.stale_review_count} · 已隔离 ${r.excluded.length} 项。${r.state === "confirmed" ? "本批已确认，部门分配已锁定。" : r.can_publish ? (newCards ? "检查通过，可确认分发。" : "检查通过；本批卡片均已登记过，确认不会新增卡。") : "暂不能分发，请先处理待分配、异常或需重新检查的工序。"}`;
  foldState("reviewFoldState", r.state === "confirmed" ? `${r.card_count} 张卡 · 已确认` : `${r.card_count} 张卡 · 待分配 ${r.unassigned_count} 道 · ${r.can_publish ? (newCards ? "可分发" : "无新卡（均已登记）") : "暂不能分发"}`, r.state !== "confirmed" && !r.can_publish);
  $("#btnPublish").disabled = !r.can_publish || revokeState.needsCheck;
  $("#btnIsolate").disabled = r.state !== "draft";
  $("#btnRecheck").disabled = r.state !== "draft";
  $("#btnDiscard").disabled = r.state !== "draft" || Boolean(r.discarded);
  const issues = [...r.errors, ...r.registry_conflicts];
  $("#reviewErrors").hidden = !issues.length && !r.excluded.length && !(r.material_warnings || []).length;
  $("#reviewErrors").style.whiteSpace = "pre-wrap";
  $("#reviewErrors").textContent = issues.map(e => `${e.display_name || e.file || "批次"} / ${e.sheet || ""} / ${e.sfc || ""} / 序号 ${e.seq ?? ""}：${e.reason}`).join("\n") + (r.excluded.length ? "\n不参与本次发布的解析异常：\n" + r.excluded.map(e => `${e.sfc || ""} ${e.reason || (e.reasons || []).map(i => i.reason).join("；")}`).join("\n") : "");
  renderReviewRows();
  if ((r.material_warnings || []).length) $("#reviewErrors").textContent += '\n图号差异待核查（各卡分别保留）：\n' + r.material_warnings.map(w=>`${w.card.material_code} · ${w.card.sfc} / ${w.card.task_no} / ${w.card.drawing_no} / ${w.card.source_location?.display_name || w.card.source_location?.file || ''} / ${w.card.source_location?.sheet || ''} ↔ ${w.other.sfc} / ${w.other.task_no} / ${w.other.drawing_no} / ${w.other.source_location?.display_name || w.other.source_location?.file || ''} / ${w.other.source_location?.sheet || ''}`).join('\n');
  await refreshPublication();
}
let publicationStatusSequence=0;
async function refreshPublication() {
  const sequence=++publicationStatusSequence;
  try {
  const r = await api("/api/publication/status");
  if(sequence!==publicationStatusSequence)return;
  lifecycleGate(r);
  const labels = {pending: "待发布", failed: "发布失败，可重试", published: "已发布", never_published: "尚未发布", unknown:"状态未知"};
  $("#publicationStatus").textContent = `${r.confirmed_cards==null ? '已确认卡数未知' : `已确认 ${r.confirmed_cards} 张`} · 共享发布：${labels[r.shared_state] || r.shared_state} · 版本 ${r.generation ?? '未知'}${r.needs_check ? " · 恢复后待核查，发布已暂停" : ""}${r.error ? " · " + r.error : ""}`;
  const publishTrouble = r.needs_check || ["failed","pending","unknown"].includes(r.shared_state);
  foldState("publishFoldState", publishTrouble ? `共享发布：${r.needs_check ? "已暂停" : labels[r.shared_state] || r.shared_state}` : "", publishTrouble);
  renderBackupHealth(r);
  } catch(error) {
    if(sequence!==publicationStatusSequence)return;
    lifecycleGate({needs_check:true,catalog_v2_enabled:false,catalog_v2_gate_error:'状态读取失败，请核查服务后重新载入页面'});
    $('#publicationStatus').textContent='发布状态读取失败，当前状态未知，请核查服务后重新载入页面。';
    $('#backupHealth').textContent='备份状态读取失败，当前覆盖与故障状态未知，请核查服务及本地存储后重新载入页面。';
    foldState('publishFoldState','共享发布：状态未知',true);foldState('recoveryFoldState','状态未知',true);
  }
}
function renderBackupHealth(r) {
  const b=r.automatic_backup || {},lines=[];
  const when=value=>value ? new Date(typeof value==='number' ? value*1000 : value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}) : '暂无记录';
  lines.push(b.requested==null || b.covered==null ? '主备份覆盖未知，请核查状态库' : `主备份：需要覆盖 ${b.requested} 次变更，已覆盖 ${b.covered} 次${b.requested>b.covered ? `，待补 ${b.requested-b.covered} 次` : '，无欠账'}`);
  const failures=[b.last_failure_at,b.runtime_last_failure_at].filter(v=>v && !Number.isNaN(new Date(v).getTime()));
  const latest=failures.sort((a,b)=>new Date(b)-new Date(a))[0];
  lines.push(`最近主备份成功：${when(b.last_success_at)}；最近备份失败：${when(latest)}`);
  if(b.runtime_error || b.status_error) lines.push(`状态记录失败：${b.runtime_error || b.status_error}；失败 ${b.runtime_failure_count || 0} 次；下次重试：${when(b.runtime_next_retry_at)}。请核查服务日志及本地存储。`);
  if(b.last_error && b.failure_phase==='primary') lines.push(`主备份失败：${b.last_error}；失败 ${b.failure_count || 0} 次；下次重试：${when(b.next_retry_at)}`);
  if(!b.mirror_configured) lines.push('未配置异盘：异盘覆盖有缺口，请配置独立存储。');
  else if(b.mirror_error) lines.push(`异盘复制失败：${b.mirror_error}；待补 ${b.mirror_retry_packages?.length || 0} 包；${b.failure_phase==='mirror' ? `失败 ${b.failure_count || 0} 次；下次重试：${when(b.next_retry_at)}。主备份继续执行` : '先恢复主备份，再按原退避补异盘'}，请处理异盘及容量。`);
  else lines.push(b.mirror_pending ? `异盘待补：${b.mirror_retry_packages?.length || 0} 包` : '异盘已补齐');
  const errors=b.cleanup?.errors || [];
  const cleanupLabels={primary_daily:'主盘日备份',primary_event:'主盘事件备份',primary_safety:'主盘恢复安全包',mirror_daily:'异盘日备份',mirror_event:'异盘事件备份',mirror_safety:'异盘恢复安全包',general:'备份轮换记录'};
  const classified=Object.entries(b.cleanup?.category_errors || {}).filter(([,items])=>items.length).map(([key,items])=>`${cleanupLabels[key] || '备份'}：${items.join('；')}`);
  lines.push(errors.length ? `备份清理失败：${classified.length ? classified.join('\n') : errors.join('；')}；连续检查失败 ${b.cleanup_error_count ?? b.cleanup_failure_count ?? 0} 次；删除重试 ${b.cleanup_failure_count || 0} 次；下次检查：${when(b.cleanup_next_retry_at || (b.last_cleanup_at ? b.last_cleanup_at+3600 : 0))}` : b.last_cleanup_at ? '备份清理正常' : '备份清理尚未检查');
  const versions=r.version_cleanup || {};
  if(versions.errors?.length) lines.push(`共享版本清理失败：${versions.errors.join('；')}；失败 ${versions.failure_count || 0} 次；下次重试：${when(versions.next_retry_at)}`);
  $('#backupHealth').textContent=lines.join('\n');
  const backupTrouble=b.requested==null || b.covered==null || b.requested>b.covered || b.runtime_error || b.status_error || (b.last_error && b.failure_phase==='primary') || !b.mirror_configured || b.mirror_error || b.mirror_pending || errors.length || versions.errors?.length;
  foldState('recoveryFoldState',r.needs_check ? '恢复后待接管' : backupTrouble ? '备份需处理，请展开查看' : '备份正常',Boolean(r.needs_check || backupTrouble));
}
async function publishConfirmed() {
  const r = await api("/api/publication/publish", {});
  await refreshPublication();
  if (r.shared_state !== "published") throw new Error(`本地确认已保存，共享发布失败：${r.error}。可重试发布。`);
  message("#reviewMessage", `已发布全部已确认卡（含五个单位），版本 ${r.generation}。`);
}
function visibleItems() {
  const r = localState.review; if (!r) return [];
  const query = $("#reviewQuery").value.trim();
  return r.items.filter(i => (!query || [i.sfc, i.task_no, i.material_code, i.drawing_no, i.procedure_code].join(" ").includes(query))
    && (!$("#reviewProblems").checked || !["已匹配", "本次例外"].includes(i.status)));
}
function selectable(i) { return localState.review?.state === "draft" && !["解析异常", "名称待核查"].includes(i.status); }
function renderReviewRows() {
  $("#reviewRows").innerHTML = `<table><thead><tr><th>选择</th><th>文件 / sheet</th><th>SFC / 任务</th><th>零件 / 图号 / 本批量</th><th>序号 / 工序代码</th><th>卡面名称 / 台账名称</th><th>台账部门 / 分配部门</th><th>状态 / 记录</th></tr></thead><tbody>`
    + visibleItems().map(i => `<tr class="${["已匹配", "本次例外"].includes(i.status) ? "" : "warn"}"><td><input type="checkbox" data-op="${esc(i.card_op_id)}" aria-label="选择 ${esc(i.sfc)} ${esc(i.procedure_code)}" ${localState.selected.has(i.card_op_id) ? "checked" : ""} ${selectable(i) ? "" : "disabled"}></td><td>${esc(i.display_name || basename(i.file))}<br>${esc(i.sheet)}</td><td>${esc(i.sfc)}<br>${esc(i.task_no || "")}</td><td>${esc(i.material_code || "")}<br>${esc(i.drawing_no || "")}<br>${esc(i.quantity || "")}</td><td>${i.seq}<br>${esc(i.procedure_code)}</td><td>${esc(i.name_raw)}<br>${esc(i.ledger_name)}</td><td>${esc(unitText(i.auto_unit_code))}<br><b>${esc(unitText(i.unit_code))}</b></td><td>${esc(i.status)}<br>${esc(i.assignment_actor || "")}<br>${esc(i.assignment_at || "")}<br>采用修订 ${i.ledger_revision ?? "无"} / 当前 ${i.current_ledger_revision}</td></tr>`).join("") + `</tbody></table>`;
  $("#reviewRows").querySelectorAll("[data-op]").forEach(c => c.addEventListener("change", () => {
    if (c.checked) localState.selected.add(c.dataset.op); else localState.selected.delete(c.dataset.op);
    selectionCount();
  }));
  selectionCount();
}
function selectionCount() {
  const scope = $("#assignScope").value === "selected_only" ? "仅本批，台账不变" : "同时更新台账，其他批次同代码工序需重新检查";
  $("#selectionCount").textContent = `已选 ${localState.selected.size} 道 · ${scope}`;
  $("#btnAssign").disabled = !localState.selected.size;
}
async function initLocalManagement() {
  const defaults = await api("/api/defaults");
  CncUploads.setup(defaults);
  $("#ledgerExportPath").value = defaults.out_dir.replace(/[\\/]+$/, "") + `/工序台账-${Date.now()}.xlsx`;
  const clearImportPreview=()=>{localState.preview=null;$('#ledgerPreview').hidden=true;$('#ledgerPreview').replaceChildren();};
  document.addEventListener('cnc-files-changed',event=>{if(event.detail==='ledger')clearImportPreview();});
  $('#ledgerPath').addEventListener('input',clearImportPreview);
  $("#btnPreview").addEventListener("click", () => guarded("#ledgerMessage", async () => {
    const queue=CncUploads.queues.ledger;if(queue.busy)return;
    if(!$('#ledgerPathMode').checked&&!queue.files.length)throw Error('请先选择工序信息台账');
    clearImportPreview();queue.lock(true);message('#ledgerMessage','正在生成导入预览，台账尚未改动…');
    try {
      const preview=$('#ledgerPathMode').checked?await api('/api/ledger/preview',{path:$('#ledgerPath').value.trim()}):await api('/api/uploads/ledger-preview',{batch:await queue.send()});
      queue.batch=null;queue.statuses('预览完成，待确认');renderPreview(preview);message('#ledgerMessage','预览已生成，请核对新增、相同、冲突和无效行后确认应用。');
    } catch(error){await queue.release();queue.statuses(queue.cancelled?'已取消，可重试':'预览失败，可重试');throw error;}
    finally{queue.lock(false);}
  }));
  $("#btnLedgerExport").addEventListener("click", () => guarded("#ledgerMessage", async () => {
    const path=$("#ledgerExportPath").value.trim();
    let r = await api("/api/ledger/export", { path });
    if (r.requires_confirmation) {
      if (!await CncUI.confirm(`目标文件已存在：${path}。覆盖后将替换文件全部内容。`,'确认覆盖台账')) { message('#ledgerMessage','已取消覆盖，原文件保持不变。');return; }
      r=await api('/api/ledger/export',{path,overwrite:true,expected_sha256:r.existing_sha256});
    }
    message("#ledgerMessage", `已导出全部 ${r.row_count} 行到 ${r.path}（不受筛选影响，本批例外不写入台账）。`);
  }));
  $("#btnLedgerRefresh").addEventListener("click", () => guarded("#ledgerMessage", refreshLedger));
  CncUI.search($("#ledgerQuery"),()=>guarded("#ledgerMessage",refreshLedger),()=>++ledgerRequestSequence);
  $("#btnLedgerNew").addEventListener("click", () => { ["#ledgerCode", "#ledgerName", "#ledgerNote", "#ledgerUnit"].forEach(s => $(s).value = ""); $("#ledgerCode").disabled = false; $("#ledgerCode").focus(); });
  $("#btnLedgerSave").addEventListener("click", () => guarded("#ledgerMessage", async () => {
    await api("/api/ledger/save", { procedure_code: $("#ledgerCode").value, name: $("#ledgerName").value, unit_code: $("#ledgerUnit").value, note: $("#ledgerNote").value, actor: localActor(), expected_ledger_revision: localState.revision });
    await refreshLedger(); await refreshReview(); message("#ledgerMessage", "台账已保存；核对表已刷新，请处理需重新检查的工序。");
  }));
  $("#btnDraftRefresh").addEventListener("click", () => guarded("#reviewMessage", () => refreshBatches()));
  $("#btnBatchPrev").addEventListener("click", () => guarded("#reviewMessage", () => refreshBatches(null,Math.max(0,batchOffset-batchPageSize))));
  $("#btnBatchNext").addEventListener("click", () => guarded("#reviewMessage", () => refreshBatches(null,batchOffset+batchPageSize)));
  $("#btnIsolate").addEventListener("click", () => guarded("#reviewMessage", async () => {
    if (!localState.review) throw new Error("请选择批次");
    await api("/api/drafts/isolate", { batch_id: localState.review.batch_id, actor: localActor() });
    await refreshReview(); message("#reviewMessage", "已隔离解析异常卡，不参与本次分发；只缺部门的卡仍须补齐。");
  }));
  $("#btnPublish").addEventListener("click", () => guarded("#reviewMessage", async () => {
    if ((localState.review.material_warnings || []).length && !await CncUI.confirm('同物料代码存在不同图号，请核查页面所列原卡。确认后按各卡实际图号分别保留。','已核查，确认本批')) return;
    const button=$("#btnPublish");button.disabled = true;
    let r;
    try { r = await api("/api/drafts/confirm", { batch_id: localState.review.batch_id, actor: localActor() }); }
    catch(e) { button.disabled=!localState.review?.can_publish || revokeState.needsCheck;throw e; }
    await refreshReview(); message("#reviewMessage", r.message);
    await publishConfirmed();
    if (r.conflict_cards || r.revoked_cards) message("#reviewMessage", r.message + "；其余有效卡已发布。");
  }));
  $("#btnRetryPublish").addEventListener("click", () => guarded("#reviewMessage", publishConfirmed));
  $("#btnDiscard").addEventListener("click", () => guarded("#reviewMessage", async () => {
    const r = localState.review, button = $("#btnDiscard");
    if (!r || r.state !== "draft") throw new Error("请选择未确认的批次");
    const label = $("#draftBatch").selectedOptions[0]?.textContent || r.batch_id;
    if (!await CncUI.confirm(`作废批次 ${label}？\n作废后不再出现在批次列表，也不会分发；导入记录和原件保留。已确认的卡不受影响。`, "作废此批次")) { message("#reviewMessage", "已取消作废，批次保持不变。"); return; }
    button.disabled = true;
    try {
      const result = await api("/api/drafts/discard", { batch_id: r.batch_id, actor: localActor() });
      await refreshBatches();
      message("#reviewMessage", `已作废批次（${result.card_count} 张卡），不会分发。`);
    } catch (e) { button.disabled = localState.review?.state !== "draft"; throw e; }
  }));
  $("#btnRegistryBackup").addEventListener("click", () => guarded("#recoveryMessage", async () => {
    const r = await api("/api/registry/backup", {target: $("#registryPackage").value.trim()});
    message("#recoveryMessage", `权威数据备份成功：${r.card_count} 张确认卡、${r.original_count} 份去重原件，缺原件 ${(r.missing_originals||[]).length} 张；${r.path}`);
  }));
  $("#btnRegistryRestore").addEventListener("click", () => guarded("#recoveryMessage", async () => {
    const button=$('#btnRegistryRestore'),input=$('#registryRestorePackage');button.disabled=true;input.disabled=true;
    try {
      const pkg=input.value.trim(),preview=await api('/api/registry/restore-preview',{package:pkg});
      const detail=`来源：${preview.source_instance||'尚未发布'}\n备份内最后事件：${preview.last_event_at||'无事件'}\n卡数：${preview.card_count}；代次：${preview.generation}\n缺原件：${preview.missing_originals.join('、')||'无'}\n范围：${preview.scope}`;
      $('#recoveryPreview').textContent=detail;
      if(!await CncUI.confirm(detail+'\n确认后先保存当前完整安全备份，再替换本地库。','确认恢复本地库')){message('#recoveryMessage','已取消恢复，本地数据未替换。');return;}
      const r=await api('/api/registry/restore',{package:pkg,token:preview.token});
      await refreshLedger();await refreshBatches();await refreshPublication();
      message('#recoveryMessage',`本地已恢复，须核查共享卡并接管后才能确认、撤销或发布。安全包：${r.safety_backup}`);
    } finally {button.disabled=false;input.disabled=false;}
  }));
  $('#btnTakeover').addEventListener('click',()=>guarded('#recoveryMessage',async()=>{
    const button=$('#btnTakeover'),input=$('#takeoverOriginals'),unknown=$('#takeoverUnknownSfcs'),reasonField=$('#takeoverReason');button.disabled=true;input.disabled=true;unknown.disabled=true;reasonField.disabled=true;
    try {
      const original_files=input.value.split(';').map(s=>s.trim()).filter(Boolean);
      const unknown_sfcs=unknown.value.split(';').map(s=>s.trim()).filter(Boolean),reason=reasonField.value.trim();
      reasonField.removeAttribute('aria-invalid');
      if(unknown_sfcs.length&&!reason){reasonField.disabled=false;reasonField.setAttribute('aria-invalid','true');reasonField.focus();throw Error('请填写缺原件原因及人工核对依据');}
      const actor=localActor(),p=await api('/api/publication/takeover-preview',{original_files,unknown_sfcs});
      const detail=`来源：${p.source_instance}\n共享代次：${p.generation}；发布时间：${p.published_at}\n缺原件接回：${p.missing_sfcs.join('、')||'无'}\n本地未发布卡：${p.local_only_sfcs.join('、')||'无'}\n${p.changes.map(c=>`${c.sfc}：${c.before?.status||'本地缺失'} → ${c.after.status} / 修订${c.after.revision}；分配证据差异${c.assignment_changes.length}项`).join('\n')}\n${p.business.map(c=>`${c.sfc} · 任务 ${c.task_no||'未填'} · 物料 ${c.material_code||'未填'} · 数量 ${c.quantity}\n${c.operations.map(o=>`${o.procedure_code} → ${o.unit_code}（${o.assignment_source} / 台账修订${o.ledger_revision}）`).join('；')}`).join('\n')}\n${p.scope}`;
      const fullDetail=detail+`\n原件缺失 / 文件指纹未知：${(p.unknown_hash_sfcs||[]).join('、')||'无'}${unknown_sfcs.length?'\n原因：'+reason:''}`;
      $('#recoveryPreview').textContent=fullDetail;
      if(!await CncUI.confirm(fullDetail+'\n已逐卡核对业务内容、部门和生命周期，接管并保留本次审计？','确认受控接管'))return;
      const r=await api('/api/publication/takeover',{token:p.token,original_files,actor,unknown_sfcs,reason,acknowledged:true});
      await refreshPublication();message('#recoveryMessage',`接管已保存，尚未发布；请核对后重试累计发布。安全包：${r.safety_backup}`);
    } finally {button.disabled=false;input.disabled=false;unknown.disabled=false;reasonField.disabled=false;}
  }));
  $('#btnAttachOriginal').addEventListener('click',()=>guarded('#recoveryMessage',async()=>{
    const controls=['#btnAttachOriginal','#attachSfc','#attachOriginal'].map($);
    controls.forEach(e=>{e.disabled=true;});
    try {
      const sfc=$('#attachSfc').value.trim(),path=$('#attachOriginal').value.trim(),actor=localActor();
      if(!sfc||!path)throw Error('请填写单张SFC和找回的Excel完整路径');
      const p=await api('/api/registry/attach-original-preview',{sfc,path});
      const detail=`重解析一致：${sfc}\n任务：${p.card.task_no}；物料：${p.card.material_code}；数量：${p.card.quantity}\n文件：${p.path}\n文件指纹：${p.sha256}\n仅为本卡建立原件关联，保留接回时缺失声明与本次审计。`;
      $('#recoveryPreview').textContent=detail;
      if(!await CncUI.confirm(detail,'确认本卡原件挂接'))return;
      await api('/api/registry/attach-original',{sfc,path,actor,token:p.token});
      message('#recoveryMessage',`原件已挂接：${sfc}；其他卡仍须逐卡核查确认。`);
    } finally {controls.forEach(e=>{e.disabled=false;});}
  }));
  $("#draftBatch").addEventListener("change", () => guarded("#reviewMessage", refreshReview));
  CncUI.search($("#reviewQuery"),renderReviewRows); $("#reviewProblems").addEventListener("change", renderReviewRows);
  $("#btnSelectVisible").addEventListener("click", () => { visibleItems().filter(selectable).forEach(i => localState.selected.add(i.card_op_id)); renderReviewRows(); });
  $("#btnClearSelected").addEventListener("click", () => { localState.selected.clear(); renderReviewRows(); });
  $("#assignScope").addEventListener("change", selectionCount);
  $("#btnAssign").addEventListener("click", () => guarded("#reviewMessage", async () => {
    const r = await api("/api/drafts/assign", { batch_id: localState.review.batch_id, card_op_ids: Array.from(localState.selected), unit_code: $("#assignUnit").value, scope: $("#assignScope").value, actor: localActor(), expected_ledger_revision: localState.review.ledger_revision });
    await refreshLedger(); await refreshReview(); message("#reviewMessage", `已保存 ${r.affected_count} 道工序分配。`);
  }));
  $("#btnRecheck").addEventListener("click", () => guarded("#reviewMessage", async () => {
    if (!localState.review) throw new Error("请选择批次");
    await api("/api/drafts/recheck", { batch_id: localState.review.batch_id, actor: localActor(), expected_ledger_revision: localState.review.ledger_revision });
    await refreshReview(); message("#reviewMessage", "已按当前台账重新检查，本批例外保留。解析异常请核对原件后重新解析。");
  }));
  await refreshPublication(); await refreshLedger(); await refreshBatches();
}
initLocalManagement().catch(e => message("#ledgerMessage", e.message, true));

// Read-only receipt polling: never refresh the editing table, selection or forms.
async function refreshReception() {
  const target=document.getElementById('receptionStatus');
  if(!target)return;
  try {
    const states=await api('/api/publication/reception');
    const labels={received:'已接收',waiting:'等待接收',failed:'采集失败',stale:'接收状态未更新',
      mismatch:'接收端身份不匹配',unconfigured:'尚未配置接收端',unavailable:'接收状态无法读取'};
    const units={JJ:'机加车间',HGX:'修整车间',PQ:'喷涂车间',CG:'采购部',ZL:'质量部'};
    target.textContent=['ReportPanel','PlanningPanel'].map(module=>{
      const state=states[module]||{}, details=state.units||{};
      let line=(module==='ReportPanel'?'报工端':'机加排产端')+'：'+(labels[state.state]||'状态未知');
      if(module==='PlanningPanel' && state.state==='received') {
        const counts=details.JJ?.counts||{};
        line+=`；已导入 ${counts.imported||0} 道，待补工时 ${counts.pending_hours||0} 道，待确认 ${counts.ambiguous||0} 道`;
        if(details.JJ?.issues?.length)line+=`，需核查 ${details.JJ.issues.length} 项`;
      }
      if(module==='ReportPanel' && state.state!=='received' && Object.keys(details).length)
        line+='；'+Object.entries(details).map(([unit,value])=>units[unit]+' '+(value.reception==='received'?'已接收':'待接收')).join('，');
      if(state.updated_at)line+='；状态时间 '+new Date(state.updated_at*1000).toLocaleString('zh-CN',{hour12:false});
      if(state.error)line+='；'+state.error;
      return line;
    }).join('\n');
  } catch(error) { target.textContent='接收状态读取失败，请检查共享目录及服务；已发布的任务不会因此撤回。'; }
  finally {window.setTimeout(refreshReception,10000);}
}
refreshReception();

