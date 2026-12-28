/**
 * Main page — operations list, import, search.
 */

let currentOps = [];
const HOURS_SOURCE_LABELS = {ledger: '台账工时', estimate: '本批填写', manual: '本批手动'};
let opsRequestSequence = 0;
let opsOffset=0,cardOffset=0,cardRequestSequence=0,deliveryRows=[];
let confirmCallback = null;
let MACHINE_LIST = [];    // [{machine_no, machine_type, display_order}, ...]
let MACHINE_OPTIONS = []; // flat array of machine_no strings
const machineSelectCache = new Map(); // selectedValue -> options HTML

let contextMenuOpId = null;
let splitOpId = null;
let extraTimeOpId = null;
let extraTimeBusy = false;
let batchDeadlineTaskIds = [];
let currentSearchTerm = '';
let cardTasks = [];
let batchHoursItem = null;
let planHoursOp = null;

async function refreshAutomaticTaskStatus() {
    const element=document.getElementById('automaticTaskStatus');
    if(!element)return;
    try {
        const state=await apiGet('/tasks/cards/automatic-status');
        const counts=state.units?.JJ?.counts||{};
        element.textContent=state.enabled ? `自动接收已开 · 已生成计划 ${counts.imported||0} 道 · 缺工时 ${counts.pending_hours||0} 道 · 台账有多条 ${counts.ambiguous||0} 道。收到新流程卡后，点“刷新列表”查看。`+
            (state.units?.JJ?.issues?.length ? ' 要核对：'+state.units.JJ.issues.join('；') : '')+
            (state.error ? ' 接收失败：'+state.error : '')+
            (state.receipt_error ? ' 接收状态没写上：'+state.receipt_error : '') : '自动接收没开，可以点“导入流程卡”手动导入。';
    } catch(error) {element.textContent='读不到自动接收状态，页面上的计划不受影响。';}
    finally {window.setTimeout(refreshAutomaticTaskStatus,10000);}
}
window.addEventListener('DOMContentLoaded',refreshAutomaticTaskStatus);

let publicationTimer = null, publicationRequest = 0, manualPublicationInProgress = false;

function renderPlanPublication(result) {
    const busy = manualPublicationInProgress || result.auto_publish_in_progress;
    const published = result.shared_state === 'published';
    const reviewPaused = result.recovery_review_active;
    const guardPaused = result.publish_guard;
    const paused = reviewPaused || guardPaused;
    const message = busy ? '正在发布…' : reviewPaused ? '正在恢复核查，自动发布已暂停' :
        guardPaused ? '自动发布已暂停：' + (result.error || '防覆盖保护') + '，请人工核查后点‘发布计划’' : published ? '共享计划已发布' :
        '计划未发布到看板：' + (result.error || '本地计划有未发布的改动');
    const banner = document.getElementById('planPublicationBanner');
    if (banner) { banner.textContent = message; banner.hidden = published && !busy && !paused; }
    document.getElementById('planPublicationStatus').textContent =
        (busy ? '正在发布…' : paused ? '自动发布已暂停' : published ? '共享计划已发布' : result.error ? '计划待发布（发布失败）' : '计划待发布') +
        (result.generation ? ` · 版本 ${result.generation}` : '');
    return {message, delay: busy || paused || !published ? 5000 : 30000};
}

async function loadPlanPublication() {
    const request = ++publicationRequest;
    if (publicationTimer !== null) window.clearTimeout(publicationTimer);
    let delay = 5000;
    try {
        const result = await apiGet('/tasks/publication/status');
        if (request !== publicationRequest) return;
        delay = renderPlanPublication(result).delay;
    } catch (err) {
        if (request !== publicationRequest) return;
        renderPlanPublication({shared_state:'failed',error:'发布状态读取失败：' + err.message});
    } finally {
        if (request === publicationRequest) publicationTimer = window.setTimeout(loadPlanPublication, delay);
    }
}

async function publishPlanNow() {
    const button = document.getElementById('publishPlanButton'); button.disabled = true;
    manualPublicationInProgress = true;
    ++publicationRequest;
    if (publicationTimer !== null) window.clearTimeout(publicationTimer);
    publicationTimer = window.setTimeout(loadPlanPublication, 5000);
    renderPlanPublication({shared_state:'pending'});
    try {
        const result = await apiPost('/tasks/publication/publish', {});
        manualPublicationInProgress = false;
        ++publicationRequest;
        if (publicationTimer !== null) window.clearTimeout(publicationTimer);
        showMessage(result.shared_state === 'published' ? 'success' : 'error', renderPlanPublication(result).message);
        await loadPlanPublication();
    } catch (err) {
        manualPublicationInProgress = false;
        ++publicationRequest;
        if (publicationTimer !== null) window.clearTimeout(publicationTimer);
        showMessage('error', renderPlanPublication({shared_state:'failed',error:err.message}).message);
        if (publicationTimer !== null) window.clearTimeout(publicationTimer);
        publicationTimer = window.setTimeout(loadPlanPublication, 5000);
    } finally { manualPublicationInProgress = false; button.disabled = false; }
}

function changePlanState(opId, action) {
    const op = currentOps.find(o => o.id === opId); if (!op) return;
    const label = {hold:'暂不排产',restore:'恢复到待排产',cancel_assignment:'取消安排'}[action];
    showConfirm(label, action === 'hold' ? `所选 ${op.quantity} 件将暂不排产。现有设备和计划时间将撤下，数量和工时保留，必须人工恢复。` : `仅对所选 ${op.quantity} 件执行${label}，其他子项保持不动。`, async () => {
        try { await apiPost(`/tasks/plans/${op.plan_item_id}/state`, {action}); showMessage('success',label+'已保存'); await loadOperations(); }
        catch (err) { showMessage('error',err.message); await loadOperations(); }
    }, '确认' + label);
}

function showPlanHours(opId) {
    planHoursOp = currentOps.find(o => o.id === opId); if (!planHoursOp || planHoursOp.frozen) return;
    document.getElementById('planHoursInfo').textContent = `${planHoursOp.drawing_no} / 工序${planHoursOp.op_no} / 完整子项数量${planHoursOp.quantity}件`;
    for (const [id,key] of [['planPrep','prep_time'],['planProcess','process_time'],['planSetup','setup_time'],['planFixture','parts_per_fixture'],['planExtra','extra_time']]) document.getElementById(id).value=planHoursOp[key];
    document.getElementById('planHoursPreview').textContent='';
    document.getElementById('planHoursDialog').style.display='flex';
}

function closePlanHours() { document.getElementById('planHoursDialog').style.display='none'; planHoursOp=null; }

function planHoursPayload() {
    const hours={};
    for (const [id,key] of [['planPrep','prep_time'],['planProcess','process_time'],['planSetup','setup_time'],['planFixture','parts_per_fixture'],['planExtra','extra_time']]) {
        const raw=document.getElementById(id).value; const value=Number(raw);
        if (raw==='' || !Number.isFinite(value) || value<0 || (key==='parts_per_fixture' && (!Number.isInteger(value) || value<1))) throw new Error('请输入非负有限工时和正整数一板几件');
        hours[key]=value;
    }
    return hours;
}

function hoursChangeText(result) {
    return `总工时：${formatMinutes(result.before.total_time)} → ${formatMinutes(result.after.total_time)}\n结束时间：${result.before.end_time || '待排产'} → ${result.after.end_time || '待排产'}\n后续安排保持不动。` + (result.conflicts.length ? '\n冲突：\n' + result.conflicts.map(c=>c.message+' · '+c.plan_item_id).join('\n') : '\n无设备或工序顺序冲突。');
}

async function previewPlanHours() {
    try {
        const result=await apiPost(`/tasks/plans/${planHoursOp.plan_item_id}/hours`,{hours:planHoursPayload(),preview:true});
        document.getElementById('planHoursPreview').textContent=hoursChangeText(result); return result;
    } catch (err) { document.getElementById('planHoursPreview').textContent=err.message; return null; }
}

async function savePlanHours() {
    const result=await previewPlanHours(); if (!result) return;
    const identifier=planHoursOp.plan_item_id, hours=planHoursPayload();
    const save=async (override) => {
        try {
            const saved=await apiPost(`/tasks/plans/${identifier}/hours`,{hours,override_conflicts:override});
            if (!saved.applied) { document.getElementById('planHoursPreview').textContent=hoursChangeText(saved)+'\n计划已变化，请重新确认冲突。'; return; }
            showMessage('success','本批工时已保存，后续安排保持不动'); closePlanHours(); await loadOperations();
        } catch (err) { showMessage('error',err.message); }
    };
    showConfirm(result.conflicts.length ? '明确覆盖计划冲突' : '确认工时变化', hoursChangeText(result),()=>save(result.conflicts.length>0),result.conflicts.length ? '仍按此工时保存' : '确认保存');
}

var restDayData = {};            // { "2026-10-01": "国庆节", ... }
var restDayCurrentMonth = null;  // Date object tracking calendar view month
var restDaySelectedDate = null;

// ── Page Init ──────────────────────────────────────
document.addEventListener('DOMContentLoaded', async () => {
    CncUI.search(document.getElementById('searchInput'), () => {
        opsOffset = 0;
        cardOffset = 0;
        loadOperations(0, false);
        loadCardTasks(0);
    }, () => {
        opsOffset = 0;
        cardOffset = 0;
        ++opsRequestSequence;
        ++cardRequestSequence;
    });
    await loadMachines();

    // Populate batch machine select
    const batchSelect = document.getElementById('batchMachineSelect');
    if (batchSelect) {
        batchSelect.innerHTML = '<option value="">选择设备...</option>' + buildMachineSelect('');
    }
    loadOperations();
    loadRestDays();
});

// ── Load Operations ────────────────────────────────
async function loadOperations(offset=opsOffset, refreshCards=true) {
    const sequence=++opsRequestSequence;
    const search = document.getElementById('searchInput').value.trim();
    currentSearchTerm = search;
    let query = '';
    const params = [];
    params.push('paged=true','limit=50','offset='+offset);
    params.push('state=' + encodeURIComponent(document.getElementById('planStateFilter').value));
    if (search) {
        // Search across task_no, drawing_no, AND part_name
        params.push(`search=${encodeURIComponent(search)}`);
    }
    query = params.length ? '?' + params.join('&') : '';
    document.getElementById('opsPrev').disabled=document.getElementById('opsNext').disabled=true;

    try {
        const data = await apiGet('/tasks/operations' + query),ops=data.items;
        if(sequence!==opsRequestSequence)return;
        opsOffset=data.offset;deliveryRows=data.delivery_rows;
        clearBatchSelection();
        pageInfo('ops',data);
        currentOps = ops;
        renderTable(ops);
        updateStats(ops);
        if (refreshCards) await loadCardTasks();
        await loadPlanPublication();
        if(sequence!==opsRequestSequence)return;
        if (typeof refreshGantt === 'function') refreshGantt(search);
    } catch (err) {
        if(sequence!==opsRequestSequence)return;
        showMessage('error', '加载失败: ' + err.message);
    } finally {if(sequence===opsRequestSequence){document.getElementById('opsPrev').disabled=opsOffset===0;document.getElementById('opsNext').disabled=opsOffset+50>=Number(document.getElementById('opsPageInfo').dataset.total||0);}}
}

// ── Machine List ───────────────────────────────────
async function loadMachines() {
    try {
        MACHINE_LIST = await apiGet('/machines/');
        MACHINE_OPTIONS = MACHINE_LIST.map(m => m.machine_no);
        machineSelectCache.clear();
    } catch (err) {
        console.error('Failed to load machines:', err);
        MACHINE_OPTIONS = Array.from({length: 36}, (_, i) => `CNC-${String(i+1).padStart(2, '0')}`);
    }
}

function buildMachineSelect(selectedValue) {
    const key = selectedValue || '';
    if (machineSelectCache.has(key)) return machineSelectCache.get(key);

    const groups = {};
    for (const m of MACHINE_LIST) {
        (groups[m.machine_type] = groups[m.machine_type] || []).push(m);
    }
    const typeLabels = [['CNC', 'CNC 加工中心'], ['铣床', '铣床'], ['钻床', '钻床']];
    let html = '';
    for (const [type, label] of typeLabels) {
        if (!groups[type]) continue;
        html += `<optgroup label="${label}">`;
        for (const m of groups[type]) {
            const sel = m.machine_no === key ? ' selected' : '';
            html += `<option value="${m.machine_no}"${sel}>${m.machine_no}</option>`;
        }
        html += '</optgroup>';
    }
    machineSelectCache.set(key, html);
    return html;
}

// ── Render Table ───────────────────────────────────
function renderTable(ops) {
    const tbody = document.getElementById('opsTableBody');

    if (!ops || ops.length === 0) {
        tbody.innerHTML = `<tr><td colspan="17">
            <div class="empty-state">
                <p>${currentSearchTerm ? '没有匹配的工序，请调整或清空搜索条件' : '当前计划列表暂无工序，请导入流程卡任务或切换计划列表'}</p>
            </div>
        </td></tr>`;
        return;
    }

    // ── Delivery status per drawing_no ──
    const deliveryMap = computeDeliveryStatus(deliveryRows);

    // Display-only grouping: card ops by SFC, legacy ops by task_no + drawing_no.
    const groups = groupOpsForTable(ops);
    const orderedOps = groups.flatMap(g => g.ops);
    const groupOf = new Map();
    groups.forEach(g => g.ops.forEach(op => groupOf.set(op.id, g.id)));

    const rowHtml = op => {
        const start = parseDateTime(op.start_time), end = parseDateTime(op.end_time);
        const timeInverted = start && end && end <= start;
        const isFrozen = op.frozen === 1;
        const frozenCls = isFrozen ? ' frozen' : '';
        const frozenBadge = isFrozen ? '<span class="frozen-badge" style="white-space:nowrap">冻结</span>' : '';
        const disabledAttr = isFrozen || op.plan_status === 'hold' || op.lifecycle_state && op.lifecycle_state !== 'current' || op.requires_source_action ? ' disabled' : '';

        const workTypeBadge = {
            'CNC': '<span class="worktype-badge worktype-cnc">CNC</span>',
            '铣床': '<span class="worktype-badge worktype-mill">铣床</span>',
            '钻床': '<span class="worktype-badge worktype-drill">钻床</span>',
        }[op.work_type] || '';

        const machineSelect = `<select class="row-cnc-select"${disabledAttr}
            onchange="assignOp(${op.id}, this.value)"
            data-op-id="${op.id}">
            <option value="">未分配</option>
            ${buildMachineSelect(op.machine_no)}
        </select>`;

        let dateVal = '', timeVal = '';
        if (op.start_time) {
            const parts = op.start_time.split(' ');
            dateVal = parts[0] || '';
            timeVal = parts[1] || '';
        }

        const timeInputs = `<div class="row-time-group">
            <input type="date" class="row-date-input"${disabledAttr}
                value="${escapeHtml(dateVal)}"
                data-op-id="${op.id}"
                onchange="updateStartTime(${op.id})">
            <input type="time" class="row-time-input"${disabledAttr}
                value="${escapeHtml(timeVal)}"
                data-op-id="${op.id}"
                onchange="updateStartTime(${op.id})">
        </div>`;

        const menuBtn = `<button class="action-menu-btn" onclick="showContextMenu(event, ${op.id})" title="更多操作">⋮</button>`;

        // Delivery status badge for this part
        const dStatus = deliveryMap[op.drawing_no] || '';
        // Only show badge on first row of each drawing_no group
        const isFirstOfDrawing = !orderedOps.find((o, i) =>
            i < orderedOps.indexOf(op) && o.drawing_no === op.drawing_no
        );
        const deliveryCell = isFirstOfDrawing ? dStatus : '';

        // Deadline cell: show date + days remaining on first row of each drawing
        let deadlineCell = '';
        if (isFirstOfDrawing && op.deadline) {
            const deadlineDate = new Date(op.deadline);
            const today = new Date(); today.setHours(0, 0, 0, 0);
            const daysLeft = Math.round((deadlineDate - today) / 86400000);
            let dayStr, dayColor;
            if (daysLeft > 0) {
                dayStr = `余${daysLeft}天`;
                dayColor = daysLeft <= 3 ? '#ca8a04' : '#16a34a';
            } else if (daysLeft === 0) {
                dayStr = '到期';
                dayColor = '#d73a49';
            } else {
                dayStr = `超${Math.abs(daysLeft)}天`;
                dayColor = '#d73a49';
            }
            deadlineCell = `<span style="white-space:nowrap;font-weight:600;">${escapeHtml(op.deadline)}</span> <span style="font-size:11px;color:${dayColor};white-space:nowrap;">${dayStr}</span>`;
        } else if (isFirstOfDrawing && !op.deadline) {
            deadlineCell = '<span style="color:var(--text-secondary);">—</span>';
        }

        // Search highlight class
        const searchTerm = currentSearchTerm.toLowerCase();
        const matchHighlight = searchTerm && (
            (op.drawing_no || '').toLowerCase().includes(searchTerm) ||
            (op.task_no || '').toLowerCase().includes(searchTerm)
        ) ? ' search-match' : '';

        return `<tr class="op-row${frozenCls}${matchHighlight}${timeInverted ? ' time-inverted' : ''}" data-op-id="${op.id}" data-group="${groupOf.get(op.id)}">
            <td>${frozenBadge}<input type="checkbox" class="row-check" value="${op.id}" onchange="updateBatchBar()"></td>
            <td><strong>${escapeHtml(op.drawing_no)}</strong></td>
            <td>${escapeHtml(op.part_name)}</td>
            <td class="num">${op.quantity}</td>
            <td>${escapeHtml(op.task_no || '')}</td>
            <td style="text-align:center">${deadlineCell}</td>
            <td>${deliveryCell}</td>
            <td class="num">${escapeHtml(String(op.op_no))}</td>
            <td>${workTypeBadge}</td>
            <td>${escapeHtml(op.op_content || '')}${op.jj_satisfied ? '<span class="jj-satisfied">已满足投产数</span>' : ''}<br><small>${op.source_kind === 'card' ? escapeHtml(HOURS_SOURCE_LABELS[op.hours_source] || '已导入') : '旧记录'}</small>${op.requires_source_action ? '<br><strong>流程卡已在 A 端撤销：原安排仍占位，需人工处理</strong>' : ''}</td>
            <td class="num">${op.prep_time}</td>
            <td class="num">${op.process_time}</td>
            <td class="num">${op.setup_time}</td>
            <td class="num"><strong>${formatMinutes(op.total_time)}</strong><br><small>${({pending:'待排产',assigned:'已安排',hold:'暂不排产',completed:'人工完工',deleted:'已删除'}[op.state] || '')}<br>${escapeHtml(op.end_time || '')}${timeInverted ? ' <span class="time-inverted-warning" style="white-space:nowrap" title="时间倒挂，发布会失败" aria-label="时间倒挂，发布会失败">时间倒挂</span>' : ''}</small></td>
            <td>${machineSelect}</td>
            <td>${timeInputs}</td>
            <td>${menuBtn}</td>
        </tr>`;
    };
    tbody.innerHTML = groups.map(g => opGroupHeader(g) + g.ops.map(rowHtml).join('')).join('');
    // Keep groups the user collapsed across data reloads (assign, time edit, paging); F5 resets.
    groups.forEach(g => { if (collapsedOpGroups.has(g.key)) setOpGroupOpen(g.id, false); });
    syncOpGroupChecks();

    // Select-all
    const selectAll = document.getElementById('selectAll');
    if (selectAll) {
        selectAll.onclick = () => {
            const checks = tbody.querySelectorAll('.row-check:not([disabled])');
            checks.forEach(cb => cb.checked = selectAll.checked);
            updateBatchBar();
        };
    }

    // Auto-scroll to first search match
    if (currentSearchTerm) {
        setTimeout(() => {
            const firstMatch = tbody.querySelector('tr.search-match');
            if (firstMatch) {
                firstMatch.scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
        }, 100);
    }
}

// ── SFC grouping (display only) ────────────────────
// Collapsed group keys live only for this page session.
const collapsedOpGroups = new Set();

function groupOpsForTable(ops) {
    const groups = new Map();
    for (const op of ops) {
        const key = op.sfc ? 'sfc:' + op.sfc : 'task:' + (op.task_no || '') + '|' + (op.drawing_no || '');
        if (!groups.has(key)) groups.set(key, {id: 'g' + groups.size, key, sfc: op.sfc, first: op, ops: []});
        groups.get(key).ops.push(op);
    }
    return [...groups.values()];
}

function opGroupHeader(g) {
    const op = g.first, n = g.ops.length;
    // Split leaves share an op_no; the largest per-op total is the card/task quantity.
    const perOp = {};
    g.ops.forEach(o => perOp[o.op_no] = (perOp[o.op_no] || 0) + Number(o.quantity || 0));
    const quantity = Math.max(...Object.values(perOp));
    const assigned = g.ops.filter(o => o.state === 'assigned').length;
    const total = g.ops.reduce((sum, o) => sum + Number(o.total_time || 0), 0);
    const label = g.sfc ? escapeHtml(g.sfc) : '旧任务 ' + escapeHtml(op.task_no || '');
    const title = g.sfc ? label : `旧任务 <b>${escapeHtml(op.task_no || '')}</b>`;
    const meta = [`<b>${escapeHtml(op.drawing_no || '')}</b> <b>${escapeHtml(op.part_name || '')}</b>`, `数量 <b>${quantity}</b>`,
        g.sfc && op.task_no ? `任务号 <b>${escapeHtml(op.task_no)}</b>` : '', `${n} 道工序`, `已安排 ${assigned}/${n}`,
        `共 ${formatMinutes(total)}`].filter(Boolean).join(' · ');
    return `<tr class="op-group" data-group="${g.id}">
        <td><input type="checkbox" class="group-check" data-group="${g.id}" aria-label="勾选 ${label} 本页工序"></td>
        <td colspan="16"><button type="button" class="group-toggle" data-group="${g.id}" data-key="${escapeHtml(g.key)}" aria-expanded="true">
            <span class="group-caret" aria-hidden="true"></span><span class="group-title">${title}</span>
            <span class="group-meta">${meta}</span><span class="group-picked"></span></button></td>
    </tr>`;
}

function setOpGroupOpen(groupId, open) {
    const tbody = document.getElementById('opsTableBody');
    const toggle = tbody.querySelector(`.group-toggle[data-group="${groupId}"]`);
    if (!toggle) return;
    if (open) collapsedOpGroups.delete(toggle.dataset.key); else collapsedOpGroups.add(toggle.dataset.key);
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    tbody.querySelectorAll(`tr.op-row[data-group="${groupId}"]`).forEach(r => r.hidden = !open);
}

function setAllOpGroupsOpen(open) {
    document.querySelectorAll('#opsTableBody .group-toggle').forEach(t => setOpGroupOpen(t.dataset.group, open));
}

// Header checkbox mirrors the operation checkboxes; batch actions still read .row-check only.
function syncOpGroupChecks() {
    const tbody = document.getElementById('opsTableBody');
    tbody.querySelectorAll('.group-check').forEach(box => {
        const checks = [...tbody.querySelectorAll(`tr.op-row[data-group="${box.dataset.group}"] .row-check:not([disabled])`)];
        const picked = checks.filter(c => c.checked).length;
        box.disabled = !checks.length;
        box.checked = checks.length > 0 && picked === checks.length;
        box.indeterminate = picked > 0 && picked < checks.length;
        const label = tbody.querySelector(`.group-toggle[data-group="${box.dataset.group}"] .group-picked`);
        if (label) label.textContent = picked ? `已选 ${picked} 道` : '';
    });
}

document.addEventListener('DOMContentLoaded', () => {
    const tbody = document.getElementById('opsTableBody');
    tbody.addEventListener('click', e => {
        const toggle = e.target.closest('.group-toggle');
        if (toggle) setOpGroupOpen(toggle.dataset.group, toggle.getAttribute('aria-expanded') !== 'true');
    });
    tbody.addEventListener('change', e => {
        if (!e.target.classList.contains('group-check')) return;
        tbody.querySelectorAll(`tr.op-row[data-group="${e.target.dataset.group}"] .row-check:not([disabled])`)
            .forEach(c => c.checked = e.target.checked);
        updateBatchBar();
    });
    document.getElementById('opsExpandAll').addEventListener('click', () => setAllOpGroupsOpen(true));
    document.getElementById('opsCollapseAll').addEventListener('click', () => setAllOpGroupsOpen(false));
});

// ── Context Menu ────────────────────────────────────
function showContextMenu(event, opId) {
    event.stopPropagation();
    contextMenuOpId = opId;

    const op = currentOps.find(o => o.id === opId);
    if (!op) return;

    const isFrozen = op.frozen === 1;
    const menu = document.getElementById('contextMenu');

    let html = '';
    if(op.lifecycle_state && op.lifecycle_state!=='current') {
        const button=document.createElement('button');button.className='context-menu-item';button.textContent='历史 / 主动恢复';
        button.disabled=!planActionGate;button.addEventListener('click',()=>{hideContextMenu();managePlanRows([op],'restore');});
        menu.replaceChildren(button);menu.style.display='block';menu.style.left=Math.min(event.clientX,window.innerWidth-180)+'px';menu.style.top=Math.min(event.clientY,window.innerHeight-100)+'px';return;
    }
    if (isFrozen) {
        html += `<button class="context-menu-item" onclick="freezeOp(${opId}, 0); hideContextMenu();">解冻</button>`;
        html += `<div class="context-menu-divider"></div>`;
        html += `<button class="context-menu-item disabled">修改工时 / 取消安排 / 暂不排产（已冻结）</button>`;
        html += `<button class="context-menu-item disabled">拆分（已冻结）</button>`;
        html += `<button class="context-menu-item disabled">追加工时（已冻结）</button>`;
        html += `<div class="context-menu-divider"></div>`;
        html += `<button class="context-menu-item disabled">删除工序（已冻结）</button>`;
        html += `<button class="context-menu-item disabled">删除该零件（已冻结）</button>`;
        html += `<button class="context-menu-item disabled">删除此任务号（已冻结）</button>`;
    } else {
        if (op.plan_status === 'hold') {
            html += `<button class="context-menu-item" onclick="changePlanState(${opId}, 'restore'); hideContextMenu();">恢复到待排产</button>`;
            html += `<button class="context-menu-item" onclick="freezeOp(${opId}, 1); hideContextMenu();">冻结</button>`;
            menu.innerHTML = html;
            menu.style.display = 'block';
            menu.style.left = Math.min(event.clientX, window.innerWidth - 180) + 'px';
            menu.style.top = Math.min(event.clientY, window.innerHeight - 100) + 'px';
            return;
        }
        html += `<button class="context-menu-item" onclick="showPlanHours(${opId}); hideContextMenu();">修改计划工时</button>`;
        html += `<button class="context-menu-item" onclick="changePlanState(${opId}, 'cancel_assignment'); hideContextMenu();">取消安排 / 退待排产</button>`;
        html += `<button class="context-menu-item" onclick="changePlanState(${opId}, 'hold'); hideContextMenu();">暂不排产</button>`;
        html += `<button class="context-menu-item" onclick="showSplitDialog(${opId}); hideContextMenu();">拆分</button>`;
        html += `<button class="context-menu-item" onclick="showExtraTimeDialog(${opId}); hideContextMenu();">追加工时</button>`;
        html += `<button class="context-menu-item" onclick="freezeOp(${opId}, 1); hideContextMenu();">冻结</button>`;
        html += `<div class="context-menu-divider"></div>`;
        if (op.source_kind !== 'card') {
            html += `<button class="context-menu-item danger" onclick="hideContextMenu(); deleteOperation(${opId});">删除工序</button>`;
            html += `<button class="context-menu-item danger" onclick="hideContextMenu(); deletePartByOp(${opId});">删除该零件</button>`;
            html += `<button class="context-menu-item danger" onclick="hideContextMenu(); deleteTaskNoByOp(${opId});">删除此任务号</button>`;
        }
    }

    menu.innerHTML = html;
    menu.querySelectorAll('button.danger').forEach(button=>{button.disabled=!planActionGate;});
    const manage=document.createElement('button');manage.className='context-menu-item';manage.textContent='人工完工 / 删除 / 历史';manage.disabled=!planActionGate;
    manage.addEventListener('click',()=>{hideContextMenu();managePlanRows([op],'complete');});menu.append(manage);
    menu.style.display = 'block';

    // Position near click
    const x = Math.min(event.clientX, window.innerWidth - 160);
    const y = Math.min(event.clientY, window.innerHeight - 200);
    menu.style.left = x + 'px';
    menu.style.top = y + 'px';
}

function hideContextMenu() {
    document.getElementById('contextMenu').style.display = 'none';
    contextMenuOpId = null;
}

// Close context menu on outside click
document.addEventListener('click', (e) => {
    const menu = document.getElementById('contextMenu');
    if (menu && !menu.contains(e.target) && !e.target.classList.contains('action-menu-btn')) {
        hideContextMenu();
    }
});

// ── Delivery Status ────────────────────────────────
function computeDeliveryStatus(ops) {
    const map = {};
    // Group by drawing_no
    const groups = {};
    for (const op of ops) {
        (groups[op.drawing_no] = groups[op.drawing_no] || []).push(op);
    }
    for (const [drawing, group] of Object.entries(groups)) {
        // Find the last operation (max sort_order, covers all work types)
        let lastOp = group[0];
        for (const op of group) {
            if ((op.sort_order || 0) > (lastOp.sort_order || 0)) lastOp = op;
        }
        const deadline = lastOp.deadline;
        const endTime = lastOp.end_time;

        if (!deadline) {
            map[drawing] = '<span class="delivery-badge delivery-unknown" title="无截止日期">—</span>';
        } else if (!endTime) {
            map[drawing] = '<span class="delivery-badge delivery-pending" title="尚未排产">待排</span>';
        } else {
            // Compare dates (just date part)
            const endDate = endTime.split(' ')[0];
            const deadlineDate = deadline.split(' ')[0];
            if (endDate <= deadlineDate) {
                map[drawing] = '<span class="delivery-badge delivery-ok" title="满足交付">按期</span>';
            } else {
                // Calculate delay days
                const e = new Date(endDate);
                const d = new Date(deadlineDate);
                const delayDays = Math.round((e - d) / 86400000);
                map[drawing] = `<span class="delivery-badge delivery-late" title="超期">延迟${delayDays}天</span>`;
            }
        }
    }
    return map;
}

function updateStats(ops) {
    const area = document.getElementById('statsArea');
    if (!ops.length) {
        area.textContent = '';
        return;
    }
    const totalMins = ops.reduce((s, o) => s + (o.total_time || 0), 0);
    const taskNos = new Set(ops.map(o => o.task_no));
    const drawings = new Set(ops.map(o => o.drawing_no));
    const cncCnt = ops.filter(o => o.work_type === 'CNC').length;
    const millCnt = ops.filter(o => o.work_type === '铣床').length;
    const drillCnt = ops.filter(o => o.work_type === '钻床').length;
    let typeStr = '';
    if (cncCnt) typeStr += `${cncCnt} CNC`;
    if (millCnt) typeStr += (typeStr ? ' · ' : '') + `${millCnt} 铣床`;
    if (drillCnt) typeStr += (typeStr ? ' · ' : '') + `${drillCnt} 钻床`;
    area.textContent = `当前页 · ${taskNos.size} 个任务 · ${drawings.size} 种零件 · ${ops.length} 道工序(${typeStr}) · 总工时 ${formatMinutes(totalMins)}`;
}

// Explicit collection; status reads never access the shared publication.
async function loadCardTasks(offset=cardOffset) {
    const sequence=++cardRequestSequence;
    document.getElementById('cardPrev').disabled=document.getElementById('cardNext').disabled=true;
    try {
        const status=document.getElementById('cardStatusFilter').value;
        const search = document.getElementById('searchInput').value.trim();
        const query = new URLSearchParams({ limit: 50, offset, status });
        if (search) query.set('search', search);
        const data = await apiGet(`/tasks/cards?${query}`);
        if(sequence!==cardRequestSequence)return;
        cardOffset=data.offset;pageInfo('card',data);
        cardTasks = data.items;
        const labels = {
            ok: '已导入',
            never_connected: '还没有导入流程卡',
            refresh_failed: '导入失败，仍用上次导入的版本',
            unsupported: '流程卡格式太新，本程序读不了，仍用上次导入的版本',
        };
        const label = labels[data.state] || data.state;
        const v = data.version;
        document.getElementById('cardSourceStatus').textContent = label +
            (v ? ` · 第 ${v.generation} 版，${v.published_at}发布（发布号 ${v.publication_id}）` : '') +
            (data.error ? ' · ' + data.error : '') + ` · 当前筛选 ${data.total} 道工序`;
        const countLabel = search ? '搜索到' : (status ? '当前筛选' : '共');
        document.getElementById('cardSummary').textContent = `${label} · ${countLabel} ${data.total} 道`;
        renderCardTasks();
    } catch (err) {
        if(sequence===cardRequestSequence){document.getElementById('cardSourceStatus').textContent = '读取流程卡列表失败，仍显示上一页：' + err.message;document.getElementById('cardSummary').textContent = '读取失败，展开查看';}
    } finally {if(sequence===cardRequestSequence){document.getElementById('cardPrev').disabled=cardOffset===0;document.getElementById('cardNext').disabled=cardOffset+50>=Number(document.getElementById('cardPageInfo').dataset.total||0);}}
}

function pageInfo(prefix,data){
 const info=document.getElementById(prefix+'PageInfo');info.dataset.total=data.total;
 info.textContent=data.total?`${data.offset+1}–${data.offset+data.items.length} / 共 ${data.total} 项`:'共 0 项';
 document.getElementById(prefix+'Prev').disabled=data.offset===0;document.getElementById(prefix+'Next').disabled=data.offset+data.limit>=data.total;
}

async function allFilteredOperations(){
 let items=[],revision=null;
 const state=document.getElementById('planStateFilter').value,search=document.getElementById('searchInput').value.trim();
 for(let offset=0;;offset+=100){
  const p=await apiGet('/tasks/operations?paged=true&limit=100&offset='+offset+'&state='+encodeURIComponent(state)+'&search='+encodeURIComponent(search));
  if(revision && JSON.stringify(p.revision)!==revision)throw Error('计划在导出期间变化，请重试');
  revision=JSON.stringify(p.revision);items.push(...p.items);if(offset+100>=p.total)return items;
 }
}

function renderCardTasks() {
    const filter = document.getElementById('cardStatusFilter').value;
    const statuses = {pending_hours:'缺工时',ambiguous:'台账有多条，待选',imported:'已生成计划',blocked_quantity:'数量不是整数'};
    // Display-only grouping by SFC; the list is already ordered card by card.
    const groups = new Map();
    cardTasks.forEach((item, index) => {
        if (filter && item.status !== filter) return;
        const key = 'sfc:' + item.sfc;
        if (!groups.has(key)) groups.set(key, {id: 'c' + groups.size, key, first: item, rows: []});
        groups.get(key).rows.push({item, index});
    });
    const body = document.getElementById('cardTasksBody');
    body.innerHTML = [...groups.values()].map(g => cardGroupHeader(g) + g.rows.map(({item,index}) => {
            const imported = item.status === 'imported';
            const action = imported ? (item.plan_items.length ? '已生成计划' : '计划已不在，请核对') :
                item.status === 'blocked_quantity' ? '请核对卡上数量' : `<button class="btn btn-sm" onclick="showBatchHoursDialog(${index})">填写工时</button>`;
            const source = HOURS_SOURCE_LABELS[item.hours_source];
            return `<tr class="card-row" data-group="${g.id}"><td>${escapeHtml(item.sfc)}<br>${escapeHtml(item.task_no)}</td>
                <td>${escapeHtml(item.material_name || '—')}<br>${escapeHtml(item.drawing_no)}</td>
                <td>${item.seq} · ${escapeHtml(item.name)}</td>
                <td>${escapeHtml(item.quantity)}</td><td>${statuses[item.status]}${source ? '<br>'+source : ''}</td>
                <td>${escapeHtml(item.hours?.work_type || '—')}</td><td>${action}</td></tr>`;
        }).join('')).join('') || `<tr><td colspan="7">${filter ? '没有这类工序' : '还没有导入流程卡'}</td></tr>`;
    groups.forEach(g => { if (collapsedCardGroups.has(g.key)) setCardGroupOpen(g.id, false); });
}

// Card groups follow the same collapse rules as the operations table (kept for this page session).
const collapsedCardGroups = new Set();

function cardGroupHeader(g) {
    const item = g.first, n = g.rows.length;
    const count = status => g.rows.filter(r => r.item.status === status).length;
    const meta = [`<b>${escapeHtml(item.drawing_no || '')}</b> <b>${escapeHtml(item.material_name || '')}</b>`,
        `数量 <b>${escapeHtml(item.quantity)}</b>`, item.task_no ? `任务号 <b>${escapeHtml(item.task_no)}</b>` : '',
        `${n} 道工序`, `已生成计划 ${count('imported')}/${n}`,
        count('pending_hours') ? `缺工时 ${count('pending_hours')}` : '', count('ambiguous') ? `台账有多条 ${count('ambiguous')}` : '',
        count('blocked_quantity') ? `数量不是整数 ${count('blocked_quantity')}` : ''].filter(Boolean).join(' · ');
    return `<tr class="op-group" data-group="${g.id}"><td colspan="7">
        <button type="button" class="group-toggle" data-group="${g.id}" data-key="${escapeHtml(g.key)}" aria-expanded="true">
        <span class="group-caret" aria-hidden="true"></span><span class="group-title">${escapeHtml(item.sfc)}</span>
        <span class="group-meta">${meta}</span></button></td></tr>`;
}

function setCardGroupOpen(groupId, open) {
    const body = document.getElementById('cardTasksBody');
    const toggle = body.querySelector(`.group-toggle[data-group="${groupId}"]`);
    if (!toggle) return;
    if (open) collapsedCardGroups.delete(toggle.dataset.key); else collapsedCardGroups.add(toggle.dataset.key);
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    body.querySelectorAll(`tr.card-row[data-group="${groupId}"]`).forEach(r => r.hidden = !open);
}

document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('cardTasksBody').addEventListener('click', e => {
        const toggle = e.target.closest('.group-toggle');
        if (toggle) setCardGroupOpen(toggle.dataset.group, toggle.getAttribute('aria-expanded') !== 'true');
    });
    const all = open => document.querySelectorAll('#cardTasksBody .group-toggle').forEach(t => setCardGroupOpen(t.dataset.group, open));
    document.getElementById('cardExpandAll').addEventListener('click', () => all(true));
    document.getElementById('cardCollapseAll').addEventListener('click', () => all(false));
});

async function collectCardTasks() {
    const button = document.getElementById('collectCardButton');
    button.disabled = true;
    try {
        const result = await apiPost('/tasks/cards/import',{});
        await loadOperations();
        showMessage(result.state === 'ok' ? 'success' : 'error',
            `新生成计划 ${result.imported} 道；原来已有 ${result.already_imported} 道；缺工时 ${result.pending_hours} 道；台账有多条 ${result.ambiguous} 道` +
            (result.errors.length ? '；' + result.errors.join('；') : ''));
    } catch (err) {
        showMessage('error','导入流程卡失败：'+err.message);
    } finally { button.disabled = false; }
}

// Card section starts collapsed; open state is only a per-terminal display preference.
document.addEventListener('DOMContentLoaded', () => {
    const section = document.getElementById('cardSection');
    try { section.open = localStorage.getItem('pp.cardSection.open') === '1'; } catch (e) {}
    section.addEventListener('toggle', () => { try { localStorage.setItem('pp.cardSection.open', section.open ? '1' : '0'); } catch (e) {} });
});

function candidateLabel(candidate, seq) {
    const where = String(candidate.op_no) === String(seq)
        ? `台账第 ${candidate.op_no} 道，和卡上一致`
        : `台账第 ${candidate.op_no} 道，卡上是第 ${seq} 道`;
    return `${candidate.work_type || '类型缺失'} · 准备 ${candidate.prep_time} · 工序 ${candidate.process_time} · 装夹 ${candidate.setup_time} · 一板 ${candidate.parts_per_fixture} 件（${where} · 记录号 ${candidate.id}）`;
}

function showBatchHoursDialog(index) {
    batchHoursItem = cardTasks[index];
    const item = batchHoursItem;
    const count = item.candidates.length;
    document.getElementById('batchHoursTitle').textContent = `${item.drawing_no} ${item.material_name || ''} · 第 ${item.seq} 道 ${item.name} · ${item.quantity} 件 · 卡号 ${item.sfc}`;
    document.getElementById('batchHoursIntro').textContent = count
        ? `工时台账里有 ${count} 条对得上，选一条用，或者填写本批工时。`
        : '工时台账里没有这道工序。';
    document.getElementById('batchHoursCandidate').innerHTML = '<option value="">填写本批工时</option>' +
        item.candidates.map(candidate => `<option value="${candidate.id}">${escapeHtml(candidateLabel(candidate, item.seq))}</option>`).join('');
    const box = document.getElementById('batchSaveToLedger');
    box.checked = false;
    box.disabled = count > 0;
    document.getElementById('batchSaveToLedgerNote').hidden = count === 0;
    document.getElementById('batchHoursType').value = '';
    document.getElementById('batchPrep').value = 0;
    document.getElementById('batchProcess').value = 0;
    document.getElementById('batchSetup').value = 0;
    document.getElementById('batchFixture').value = 1;
    document.getElementById('batchHoursError').textContent = '';
    chooseHoursCandidate();
    document.getElementById('batchHoursDialog').style.display = 'flex';
}

function closeBatchHoursDialog() {
    document.getElementById('batchHoursDialog').style.display = 'none';
    batchHoursItem = null;
}

function chooseHoursCandidate() {
    const id = Number(document.getElementById('batchHoursCandidate').value);
    const candidate = batchHoursItem.candidates.find(c => c.id === id);
    const fields = ['batchHoursType','batchPrep','batchProcess','batchSetup','batchFixture'];
    fields.forEach(name => document.getElementById(name).disabled = !!candidate);
    document.getElementById('batchSaveToLedger').closest('.form-group').hidden = !!candidate;
    if (candidate) {
        document.getElementById('batchHoursType').value = candidate.work_type;
        document.getElementById('batchPrep').value = candidate.prep_time;
        document.getElementById('batchProcess').value = candidate.process_time;
        document.getElementById('batchSetup').value = candidate.setup_time;
        document.getElementById('batchFixture').value = candidate.parts_per_fixture;
    }
}

async function saveBatchHours() {
    if (!batchHoursItem) return;
    const button = document.getElementById('saveBatchHoursButton');
    button.disabled = true;
    try {
        const ledgerId = Number(document.getElementById('batchHoursCandidate').value);
        const hours = ledgerId ? {ledger_id:ledgerId,candidate_digest:batchHoursItem.candidates.find(c=>c.id===ledgerId).candidate_digest} : {
            prep_time:Number(document.getElementById('batchPrep').value),
            process_time:Number(document.getElementById('batchProcess').value),
            setup_time:Number(document.getElementById('batchSetup').value),
            parts_per_fixture:Number(document.getElementById('batchFixture').value),
        };
        const box = document.getElementById('batchSaveToLedger');
        const save = !ledgerId && box.checked && !box.disabled;
        if (save && !(hours.process_time > 0)) {
            document.getElementById('batchHoursError').textContent = '存进台账的工序工时不能为 0';
            return;
        }
        const result = await apiPost(`/tasks/cards/${encodeURIComponent(batchHoursItem.card_op_id)}/hours`,{
            hours,work_type:document.getElementById('batchHoursType').value,
            source: ledgerId ? 'ledger' : 'estimate',
            save_to_ledger: save,
        });
        closeBatchHoursDialog();
        await loadOperations();
        await loadCardTasks();
        showMessage('success', result.saved_to_ledger
            ? '已保存，并存进了工时台账。' + (result.also_applied > 0 ? `另有 ${result.also_applied} 道相同工序也用上了这条工时。` : '')
            : '已保存，可以排产了。');
    } catch (err) { document.getElementById('batchHoursError').textContent = err.message; }
    finally { button.disabled = false; }
}

// ── Import ─────────────────────────────────────────
function showImportDialog() {
    document.getElementById('importDialog').style.display = 'flex';
    document.getElementById('importStatus').innerHTML = '';
    document.getElementById('fileInput').value = '';
}

function closeImportDialog() {
    document.getElementById('importDialog').style.display = 'none';
}

function handleFileDrop(event) {
    event.preventDefault();
    event.target.classList.remove('dragover');
    const file = event.dataTransfer.files[0];
    if (file) uploadFile(file);
}

function handleFileSelected(input) {
    const file = input.files[0];
    if (file) uploadFile(file);
}

async function uploadFile(file) {
    if (!file.name.endsWith('.xlsx')) {
        document.getElementById('importStatus').innerHTML =
            '<div class="alert alert-error">请选择 .xlsx 文件</div>';
        return;
    }

    const status = document.getElementById('importStatus');
    status.innerHTML = '<div class="spinner"></div> 正在导入，请稍候...';

    try {
        const result = await apiUpload('/tasks/import', file);
        let html = `<div class="alert alert-success">
            导入完成：${result.tasks_imported} 个任务，${result.operations_created} 道工序
        </div>`;
        if (result.errors && result.errors.length > 0) {
            html += `<div class="alert alert-error">
                ${result.errors.map(e => escapeHtml(e)).join('<br>')}
            </div>`;
        }
        status.innerHTML = html;
        loadOperations();
    } catch (err) {
        status.innerHTML = `<div class="alert alert-error">导入失败: ${escapeHtml(err.message)}</div>`;
    }
}

// ── Delete Operations ──────────────────────────────
function deleteOperation(opId) {
    const op=currentOps.find(r=>r.id===opId);if(op)managePlanRows([op],'delete');
}
function deletePartByOp(opId) {
    const op=currentOps.find(r=>r.id===opId);if(!op)return;
    openPlanManager();document.getElementById('planTargetSource').value='legacy';
    document.getElementById('planTargetField').value='drawing_no';document.getElementById('planTargetQuery').value=op.drawing_no;
    document.getElementById('planActionKind').value='delete';loadPlanTargets();
}
function deleteTaskNoByOp(opId) {
    const op=currentOps.find(r=>r.id===opId);if(!op)return;
    openPlanManager();document.getElementById('planTargetSource').value='legacy';
    document.getElementById('planTargetField').value='task_no';document.getElementById('planTargetQuery').value=op.task_no;
    document.getElementById('planActionKind').value='delete';loadPlanTargets();
}

// ── Messages ───────────────────────────────────────
let messageTimer = null;
function showMessage(type, text) {
    const area = document.getElementById('msgArea');
    const cls = type === 'error' ? 'alert-error' : type === 'success' ? 'alert-success' : 'alert-info';
    area.innerHTML = `<div class="alert ${cls}">${escapeHtml(text)}</div>`;
    // A newer message restarts the 4s window instead of being cleared by an older timer.
    clearTimeout(messageTimer);
    messageTimer = setTimeout(() => { area.innerHTML = ''; }, 4000);
}

// ── Confirm Dialog ─────────────────────────────────
function showConfirm(title, message, cb, btnText) {
    document.getElementById('confirmTitle').textContent = title;
    document.getElementById('confirmMessage').textContent = message;
    document.getElementById('confirmBtn').textContent = btnText || '确认删除';
    document.getElementById('confirmDialog').style.display = 'flex';
    confirmCallback = cb;
    document.getElementById('confirmBtn').onclick = () => {
        const cb = confirmCallback;
        closeConfirmDialog();
        if (cb) cb();
    };
}

function closeConfirmDialog() {
    document.getElementById('confirmDialog').style.display = 'none';
    confirmCallback = null;
}

// ── CNC Assignment ──────────────────────────────────

async function assignOp(opId, machineNo) {
    if (!machineNo) { changePlanState(opId, 'cancel_assignment'); return; }

    // Read any user-filled date/time inputs from this row
    const row = document.querySelector(`tr[data-op-id="${opId}"]`);
    let start_time = null;
    if (row) {
        const dateInput = row.querySelector('.row-date-input');
        const timeInput = row.querySelector('.row-time-input');
        const dateVal = dateInput ? dateInput.value : '';
        const timeVal = timeInput ? timeInput.value : '';
        if (dateVal && timeVal) {
            start_time = `${dateVal} ${timeVal}`;
        }
    }

    try {
        const result = await apiPut(`/tasks/operations/${opId}/assign`, {
            machine_no: machineNo,
            start_time: start_time,
        });
        showMessage('success', `已分配到 ${machineNo}`);
        loadOperations();
    } catch (err) {
        showMessage('error', '分配失败: ' + err.message);
        loadOperations();  // Refresh to restore previous selection
    }
}

async function updateStartTime(opId) {
    const row = document.querySelector(`tr[data-op-id="${opId}"]`);
    if (!row) return;
    const dateInput = row.querySelector('.row-date-input');
    const timeInput = row.querySelector('.row-time-input');
    const machineSelectEl = row.querySelector('.row-cnc-select');

    const dateVal = dateInput ? dateInput.value : '';
    const timeVal = timeInput ? timeInput.value : '';

    if (!dateVal || !timeVal) return; // Both needed

    const startTime = `${dateVal} ${timeVal}`;
    const machineNo = machineSelectEl ? machineSelectEl.value : '';

    if (!machineNo) {
        showMessage('error', '请先选择设备');
        return;
    }

    try {
        await apiPut(`/tasks/operations/${opId}/assign`, {
            machine_no: machineNo,
            start_time: startTime,
        });
        showMessage('success', '开始时间已更新');
        loadOperations();
    } catch (err) {
        showMessage('error', '更新失败: ' + err.message);
        loadOperations();
    }
}

// ── Batch Operations ────────────────────────────────

function updateBatchBar() {
    const checks = document.querySelectorAll('#opsTableBody .row-check:checked');
    const count = checks.length;
    const bar = document.getElementById('batchBar');
    const countEl = document.getElementById('batchCount');

    if (count > 0) {
        bar.style.display = 'flex';
        countEl.textContent = `已选 ${count} 项`;
    } else {
        bar.style.display = 'none';
    }
    document.getElementById('batchMerge').disabled = count < 2;
    syncOpGroupChecks();
}

function clearBatchSelection() {
    document.querySelectorAll('#opsTableBody .row-check').forEach(cb => cb.checked = false);
    updateBatchBar();
}

async function applyBatchAssign() {
    const machineNo = document.getElementById('batchMachineSelect').value;
    if (!machineNo) {
        showMessage('error', '请选择目标设备');
        return;
    }

    const checked = document.querySelectorAll('#opsTableBody .row-check:checked');
    const opIds = Array.from(checked).map(cb => parseInt(cb.value));

    if (opIds.length === 0) {
        showMessage('error', '未选择任何工序');
        return;
    }

    try {
        const result = await apiPost('/tasks/operations/batch-assign', {
            op_ids: opIds,
            machine_no: machineNo,
        });
        showMessage('success', `已批量分配 ${result.updated} 道工序到 ${machineNo}`);
        clearBatchSelection();
        loadOperations();
    } catch (err) {
        showMessage('error', '批量分配失败: ' + err.message);
    }
}

// ── Split ────────────────────────────────────────────

function showSplitDialog(opId) {
    splitOpId = opId;
    const op = currentOps.find(o => o.id === opId);
    if (!op) return;

    document.getElementById('splitInfo').innerHTML = `
        <strong>图号:</strong> ${escapeHtml(op.drawing_no)} &nbsp;
        <strong>工序:</strong> ${escapeHtml(String(op.op_no))} &nbsp;
        <strong>当前数量:</strong> ${op.quantity || 0} 件
    `;

    document.getElementById('splitNumParts').value = 2;
    document.getElementById('splitQuantities').value = '';
    document.getElementById('splitDialog').style.display = 'flex';
    updateSplitPreview();
}

function updateSplitPreview() {
    const op = currentOps.find(o => o.id === splitOpId);
    if (!op) return;

    const numParts = parseInt(document.getElementById('splitNumParts').value) || 2;
    const qty = op.quantity || 0;
    const custom = document.getElementById('splitQuantities').value.trim();
    if (custom) {
        const parts = custom.split(/[,，\s]+/).map(Number);
        document.getElementById('splitPreview').textContent = `预览: ${parts.join('件 + ')}件 = ${parts.reduce((a,b)=>a+b,0)}件；拆分后所选项安排将撤下，其他子项不动。`;
        return;
    }

    if (numParts > qty) {
        document.getElementById('splitPreview').innerHTML =
            `<span style="color:var(--danger)">无法拆分：数量 ${qty} 小于拆分份数 ${numParts}</span>`;
        return;
    }

    // Client-side preview of the split (using same ceil algorithm)
    const parts = [];
    let remaining = qty;
    for (let i = 0; i < numParts; i++) {
        const part = Math.ceil(remaining / (numParts - i));
        parts.push(part);
        remaining -= part;
    }

    document.getElementById('splitPreview').innerHTML =
        `<strong>预览:</strong> ${parts.join('件 + ')}件 = <strong>${parts.reduce((a,b)=>a+b,0)}件</strong>`;
}

function closeSplitDialog() {
    document.getElementById('splitDialog').style.display = 'none';
    splitOpId = null;
}

async function confirmSplit() {
    const numParts = parseInt(document.getElementById('splitNumParts').value);
    if (!numParts || numParts < 2) {
        showMessage('error', '拆分份数至少为 2');
        return;
    }

    try {
        const custom = document.getElementById('splitQuantities').value.trim();
        const op = currentOps.find(o => o.id === splitOpId);
        const result = custom ? await apiPost(`/tasks/plans/${op.plan_item_id}/split`, {quantities:custom.split(/[,，\s]+/)}) : await apiPost(`/tasks/operations/${splitOpId}/split`, { num_parts: numParts });
        showMessage('success', `已拆分为 ${result.created.length} 组`);
        closeSplitDialog();
        loadOperations();
    } catch (err) {
        showMessage('error', '拆分失败: ' + err.message);
    }
}

// ── Freeze / Unfreeze ────────────────────────────────

async function freezeOp(opId, frozen) {
    const action = frozen ? '冻结' : '解冻';
    showConfirm(
        `确认${action}`,
        frozen
            ? '冻结后此工序将被锁定，其他工序排产会自动绕开。'
            : '解冻后此工序可重新编辑。',
        async () => {
            try {
                await apiPut(`/tasks/operations/${opId}/freeze`, { frozen: frozen });
                showMessage('success', `工序已${action}`);
                loadOperations();
            } catch (err) {
                showMessage('error', `${action}失败: ` + err.message);
            }
        },
        `确认${action}`
    );
}

// ── Batch Freeze ─────────────────────────────────────────

async function batchFreezeOps(frozen) {
    const checked = document.querySelectorAll('#opsTableBody .row-check:checked');
    const opIds = Array.from(checked).map(cb => parseInt(cb.value));

    if (opIds.length === 0) {
        showMessage('error', '请先勾选要操作的工序');
        return;
    }

    const action = frozen ? '冻结' : '解冻';
    showConfirm(
        `确认批量${action}`,
        `将对已选的 ${opIds.length} 道工序执行${action}操作。`,
        async () => {
            try {
                const result = await apiPost('/tasks/operations/batch-freeze', { op_ids: opIds, frozen: frozen });
                showMessage('success', `已${action} ${result.updated} 道工序`);
                clearBatchSelection();
                loadOperations();
            } catch (err) {
                showMessage('error', `批量${action}失败: ` + err.message);
            }
        },
        `确认${action}`
    );
}

// ── Batch Clear Time ──────────────────────────────────────

async function batchClearTime() {
    const checked = document.querySelectorAll('#opsTableBody .row-check:checked');
    const opIds = Array.from(checked).map(cb => parseInt(cb.value));

    if (opIds.length === 0) {
        showMessage('error', '请先勾选要清除的工序');
        return;
    }

    showConfirm(
        '确认清除排产时间',
        `将清除已选的 ${opIds.length} 道工序的设备分配和开始/结束时间。`,
        async () => {
            try {
                const result = await apiPost('/tasks/operations/clear-time', { op_ids: opIds });
                showMessage('success', `已清除 ${result.cleared} 道工序的排产时间`);
                clearBatchSelection();
                loadOperations();
            } catch (err) {
                showMessage('error', '清除失败: ' + err.message);
            }
        },
        '确认清除'
    );
}

// ── Batch Merge (inverse of split) ─────────────────────────
// The server enforces every rule; this pre-check only gives an earlier, clearer message.
async function batchMergeOps() {
    const ids = new Set(Array.from(document.querySelectorAll('#opsTableBody .row-check:checked')).map(c => Number(c.value)));
    const rows = currentOps.filter(r => ids.has(r.id));
    if (rows.length < 2) { showMessage('error', '请勾选至少两项由同一道工序拆分出的计划项'); return; }
    const first = rows[0];
    const sameSource = rows.every(r => first.card_op_id ? r.card_op_id === first.card_op_id :
        !r.card_op_id && r.task_id === first.task_id && String(r.op_no) === String(first.op_no) && r.split_group != null && r.split_group === first.split_group);
    if (!sameSource) { showMessage('error', '只能合并由同一道工序拆分出的计划项'); return; }
    const scheduled = rows.find(r => r.machine_no || r.start_time);
    if (scheduled) { showMessage('error', `工序${scheduled.op_no} 数量${scheduled.quantity}已排产，请先取消安排`); return; }
    const quantity = rows.reduce((sum, r) => sum + Number(r.quantity || 0), 0);
    const label = `${first.sfc || first.task_no || ''} 工序${first.op_no}`;
    if (!await CncUI.confirm(`将 ${label} 的 ${rows.length} 个拆分项（数量 ${rows.map(r => r.quantity).join(' + ')}）合并为 1 项，数量 ${quantity}。准备时间只计一次，合并后需重新安排设备和时间，并重新发布计划。`, '确认合并')) return;
    const button = document.getElementById('batchMerge');
    button.disabled = true;
    try {
        const result = await apiPost('/tasks/plans/merge', {plan_item_ids: rows.map(r => r.plan_item_id)});
        showMessage('success', `已合并 ${result.merged.length} 项，数量 ${result.created.quantity}，总工时 ${formatMinutes(result.created.total_time)}`);
        clearBatchSelection();
        await loadOperations();
    } catch (err) {
        showMessage('error', '合并失败：' + err.message);
        updateBatchBar();
    }
}

// ── Batch Delete Tasks ────────────────────────────────────

async function batchDeleteTasks() {
    const ids=new Set(Array.from(document.querySelectorAll('#opsTableBody .row-check:checked')).map(c=>Number(c.value)));
    const rows=currentOps.filter(r=>ids.has(r.id));if(!rows.length){showMessage('error','请勾选计划项');return;}
    managePlanRows(rows,'delete');
}

// ── Batch Deadline ─────────────────────────────────────

function showBatchDeadlineDialog() {
    const checked = document.querySelectorAll('#opsTableBody .row-check:checked');
    const opIds = Array.from(checked).map(cb => parseInt(cb.value));

    if (opIds.length === 0) {
        showMessage('error', '请先勾选要修改的工序');
        return;
    }

    // Collect unique task_ids from selected ops
    const taskIds = [...new Set(
        currentOps.filter(o => opIds.includes(o.id)).map(o => o.task_id)
    )];

    if (taskIds.length === 0) {
        showMessage('error', '未找到关联任务');
        return;
    }

    batchDeadlineTaskIds = taskIds;

    // Collect deadlines of all selected tasks and check consistency
    const deadlines = [...new Set(
        currentOps.filter(o => taskIds.includes(o.task_id)).map(o => o.deadline || '')
    )];

    const consistent = deadlines.length <= 1;
    const currentDeadline = consistent ? deadlines[0] || '' : '';

    let infoHtml = `<strong>已选 ${opIds.length} 道工序</strong>，涉及 <strong>${taskIds.length} 个任务</strong>`;
    if (!consistent) {
        infoHtml += `<br><span style="color:#d73a49;font-weight:600;">这些任务的完成时间不一致，请手动设置</span>`;
    }

    document.getElementById('deadlineInfo').innerHTML = infoHtml;
    document.getElementById('deadlineDateInput').value = currentDeadline;
    document.getElementById('deadlineDialog').style.display = 'flex';
}

function closeDeadlineDialog() {
    document.getElementById('deadlineDialog').style.display = 'none';
    batchDeadlineTaskIds = [];
}

async function confirmBatchDeadline() {
    const dateVal = document.getElementById('deadlineDateInput').value.trim();

    try {
        const result = await apiPost('/tasks/batch-deadline', {
            task_ids: batchDeadlineTaskIds,
            deadline: dateVal || null,
        });
        showMessage('success', result.message);
        closeDeadlineDialog();
        clearBatchSelection();
        loadOperations();
    } catch (err) {
        showMessage('error', '修改完成时间失败: ' + err.message);
    }
}

// ── Extra Time ───────────────────────────────────────────

function showExtraTimeDialog(opId) {
    extraTimeOpId = opId;
    const op = currentOps.find(o => o.id === opId);
    if (!op) return;

    document.getElementById('extraTimeInfo').innerHTML = `
        <strong>图号:</strong> ${escapeHtml(op.drawing_no)} &nbsp;
        <strong>工序:</strong> ${escapeHtml(String(op.op_no))} &nbsp;
        <strong>当前总工时:</strong> ${formatMinutes(op.total_time)} &nbsp;
        <strong>已追加:</strong> ${formatMinutes(op.extra_time || 0)}
    `;

    document.getElementById('extraTimeMinutes').value = 30;
    document.getElementById('extraTimeDialog').style.display = 'flex';
    updateExtraTimePreview();
}

function updateExtraTimePreview() {
    const op = currentOps.find(o => o.id === extraTimeOpId);
    if (!op) return;

    const extraMin = parseInt(document.getElementById('extraTimeMinutes').value) || 0;
    const newTotal = (op.total_time || 0) + extraMin;

    document.getElementById('extraTimePreview').innerHTML =
        `<strong>预览:</strong> 追加工时后总工时为 <strong>${formatMinutes(newTotal)}</strong>` +
        (extraMin > 0 ? `（追加 ${formatMinutes(extraMin)}）` : '');
}

function closeExtraTimeDialog() {
    document.getElementById('extraTimeDialog').style.display = 'none';
    extraTimeOpId = null;
}

// ── Export to self-contained HTML ──────────────────────
async function exportHTML() {
    let ops;
    try { ops = await allFilteredOperations(); }
    catch (err) { showMessage('error', '导出失败：' + err.message + '；请重试。'); return; }
    if (!ops || ops.length === 0) {
        showMessage('error', '无数据可导出，请先导入任务书');
        return;
    }

    const dataJson = JSON.stringify(ops);
    const exportTime = new Date().toLocaleString('zh-CN');

    const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>机加车间排产结果 — ${exportTime}</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#f5f6fa;--surface:#fff;--border:#e1e4e8;--text:#24292e;--text-secondary:#586069;--primary:#0366d6;--radius:6px;--shadow:0 1px 3px rgba(0,0,0,.08)}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;background:var(--bg);color:var(--text);line-height:1.5;min-height:100vh}
.app-header{background:var(--surface);border-bottom:1px solid var(--border);padding:12px 24px;display:flex;align-items:center;justify-content:space-between;box-shadow:var(--shadow);position:sticky;top:0;z-index:100}
.app-header h1{font-size:18px;font-weight:600}
.container{max-width:1400px;margin:0 auto;padding:20px 24px}
.table-container{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);overflow-x:auto;box-shadow:var(--shadow);margin-bottom:20px}
table{width:100%;border-collapse:collapse;font-size:13px}
thead{background:#f6f8fa;position:sticky;top:0}
th{padding:10px 12px;text-align:left;font-weight:600;color:var(--text-secondary);border-bottom:2px solid var(--border);white-space:nowrap;user-select:none}
td{padding:8px 12px;border-bottom:1px solid var(--border);vertical-align:middle}
tr:hover{background:#f6f8fa}
.num{text-align:right;font-variant-numeric:tabular-nums}
.empty-state{text-align:center;padding:48px 24px;color:var(--text-secondary)}
.empty-state p{margin-top:8px;font-size:14px}
.delivery-badge{display:inline-block;padding:1px 6px;border-radius:3px;font-size:11px;font-weight:600;white-space:nowrap}
.delivery-ok{background:#dcffe4;color:#165c26}
.delivery-late{background:#ffdce0;color:#86181d;animation:latePulse 1.5s ease-in-out infinite alternate}
.delivery-pending{background:#fff3cd;color:#856404}
.delivery-unknown{color:var(--text-secondary)}
@keyframes latePulse{from{opacity:1}to{opacity:.65}}
.frozen-badge{display:inline-block;padding:1px 6px;border-radius:3px;font-size:10px;font-weight:600;background:#e1e4e8;color:var(--text-secondary);margin-right:4px;white-space:nowrap}
tr.frozen{background:#f8f8f8}
tr.frozen td{color:var(--text-secondary)}
tr.time-inverted td{background:#fff0f0;color:#ad3434}
.gantt-toolbar{display:flex;align-items:center;gap:12px;padding:12px 0 8px;margin-top:20px;border-top:2px solid var(--border)}
.gantt-toolbar-title{font-weight:600;font-size:14px}
.gantt-view-btns{display:flex;gap:4px}
.btn-sm{padding:4px 10px;font-size:12px;border:1px solid var(--border);border-radius:var(--radius);background:var(--surface);color:var(--text);cursor:pointer}
.btn-sm.active{background:var(--primary);color:#fff;border-color:var(--primary)}
.gantt-stats{font-size:12px;color:var(--text-secondary);margin-left:auto}
.gantt-container{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow);overflow-x:auto;overflow-y:auto;max-height:70vh}
.gantt-container svg{display:block}
.export-footer{text-align:center;padding:16px;font-size:12px;color:var(--text-secondary)}
</style>
</head>
<body>
<header class="app-header">
  <h1>机加车间排产结果</h1>
  <span style="font-size:12px;color:var(--text-secondary)">导出时间: ${exportTime}</span>
</header>
<div class="container">
  <div id="tableRoot"><table id="opsBody"></table></div>
  <div id="ganttToolbar" class="gantt-toolbar" style="display:none">
    <span class="gantt-toolbar-title">甘特图</span>
    <div class="gantt-view-btns">
      <button class="btn-sm active" data-view="Day" onclick="switchView('Day')">日</button>
      <button class="btn-sm" data-view="Week" onclick="switchView('Week')">周</button>
      <button class="btn-sm" data-view="Month" onclick="switchView('Month')">月</button>
    </div>
    <span class="gantt-stats" id="ganttStats"></span>
  </div>
  <div class="gantt-container" id="ganttContainer" style="display:none">
    <div id="gantt"></div>
  </div>
  <div class="export-footer">机加车间排产工具 V1 — 导出文件</div>
</div>
<script>
// ── Data ──────────────────────────────────
const DATA = ${dataJson};
const ALL_CNC=[];(function(){var s={};for(var i=0;i<DATA.length;i++){var mn=DATA[i].machine_no;if(mn&&!s[mn]){s[mn]=true;ALL_CNC.push(mn)}}ALL_CNC.sort()})();const CNC_COUNT=ALL_CNC.length||1;
const ROW_HEIGHT=40,LABEL_WIDTH=130,HEADER_HEIGHT=56,MONTH_ROW_H=24;
const TOP_OFFSET=MONTH_ROW_H+HEADER_HEIGHT;
const BAR_CORNER=4,BAR_VPAD=6,BAR_FULL_H=ROW_HEIGHT-2*BAR_VPAD,MIN_BAR_W=2;
const VIEW_PX={Day:320,Week:100,Month:22};
let ganttDayPx=VIEW_PX.Day;

const BASE_COLORS=['#2563eb','#dc2626','#16a34a','#ca8a04','#9333ea','#0891b2','#db2777','#65a30d','#ea580c','#4f46e5','#059669','#c026d3','#0284c7','#a21caf','#b45309','#0d9488','#be123c','#6366f1','#15803d','#b91c1c','#7c3aed','#0369a1','#9a3412','#4d7c0f'];
const colorMap={};let colorNext=0;
function getColor(tn,dn){const k=(tn||'?')+'||'+(dn||'?');if(colorMap[k])return colorMap[k];let c;if(colorNext<BASE_COLORS.length)c=BASE_COLORS[colorNext];else{const h=((colorNext-BASE_COLORS.length)*137.508)%360;c='hsl('+h.toFixed(1)+',58%,46%)'}colorMap[k]=c;colorNext++;return c}

// ── Helpers ────────────────────────────────
function fm(m){if(m==null||isNaN(m))return'-';m=Math.round(m);if(m<60)return m+'min';var h=Math.floor(m/60),r=m%60;return r>0?h+'h '+r+'m':h+'h'}
function esc(s){if(s==null)return'';var d=document.createElement('div');d.textContent=s;return d.innerHTML}
function pd(s){if(!s||typeof s!=='string')return null;var m=s.match(/^(\\d{4})-(\\d{2})-(\\d{2})[ T](\\d{2}):(\\d{2})/);if(!m)return null;var d=new Date(+m[1],+m[2]-1,+m[3],+m[4],+m[5]);return isNaN(d.getTime())?null:d}
function ad(d,n){var r=new Date(d);r.setDate(r.getDate()+n);return r}
function db(a,b){return Math.round((b-a)/86400000)}
function gx(d,o){return(d-o)/86400000*ganttDayPx}
function ci(c){return ALL_CNC.indexOf(c)}

// ── Delivery ───────────────────────────────
function deliveryMap(ops){var m={},g={};for(var i=0;i<ops.length;i++){(g[ops[i].drawing_no]=g[ops[i].drawing_no]||[]).push(ops[i])}
for(var d in g){var gr=g[d],last=gr[0];for(var j=0;j<gr.length;j++){if(gr[j].op_no>last.op_no)last=gr[j]}
var dl=last.deadline,et=last.end_time;
if(!dl)m[d]='<span class="delivery-badge delivery-unknown">—</span>';
else if(!et)m[d]='<span class="delivery-badge delivery-pending">待排</span>';
else{var ed=et.split(' ')[0],dd=dl.split(' ')[0];if(ed<=dd)m[d]='<span class="delivery-badge delivery-ok">按期</span>';
else{var e=new Date(ed),da=new Date(dd),delay=Math.round((e-da)/86400000);m[d]='<span class="delivery-badge delivery-late">延迟'+delay+'天</span>'}}}
return m}

// ── Render Table ───────────────────────────
function renderTable(){var dm=deliveryMap(DATA),tbody=document.getElementById('opsBody'),rows='';
for(var i=0;i<DATA.length;i++){var op=DATA[i],isF=op.frozen===1,fc=isF?' frozen':'',fb=isF?'<span class="frozen-badge">冻结</span>':'';
var sd=pd(op.start_time),ed=pd(op.end_time),bad=sd&&ed&&ed<=sd;if(bad)fc+=' time-inverted';
var cn=op.machine_no||'未分配';var st=op.start_time||'-';
var isFirst=true;for(var j=0;j<i;j++){if(DATA[j].drawing_no===op.drawing_no){isFirst=false;break}}
var dc=isFirst?(dm[op.drawing_no]||''):'';
rows+='<tr class="'+fc+'"><td>'+fb+'</td><td><strong>'+esc(op.drawing_no)+'</strong></td><td>'+esc(op.part_name)+'</td><td class="num">'+(op.quantity||'')+'</td><td>'+esc(op.task_no||'')+'</td><td>'+dc+'</td><td class="num">'+esc(String(op.op_no))+'</td><td>'+esc(op.op_content||'')+'</td><td class="num">'+(op.prep_time||0)+'</td><td class="num">'+(op.process_time||0)+'</td><td class="num">'+(op.setup_time||0)+'</td><td class="num"><strong>'+fm(op.total_time)+'</strong></td><td class="num">'+cn+'</td><td>'+st+(op.end_time?'<br>'+op.end_time:'')+(bad?' <span style="white-space:nowrap" title="时间倒挂，发布会失败" aria-label="时间倒挂，发布会失败">时间倒挂</span>':'')+'</td></tr>'}
if(!rows)rows='<tr><td colspan="15"><div class="empty-state"><p>无数据</p></div></td></tr>';
var th='<thead><tr><th></th><th>图号</th><th>零件名</th><th>数量</th><th>任务号</th><th>交付</th><th>工序号</th><th>工序内容</th><th>准备时间</th><th>工序工时</th><th>装夹工时</th><th>总加工时间</th><th>设备</th><th>开始时间</th></tr></thead>';
if(tbody)tbody.innerHTML=th+'<tbody>'+rows+'</tbody>'}

// ── Gantt helpers ──────────────────────────
function prepOps(){var a=[];for(var i=0;i<DATA.length;i++){var o=DATA[i];if(!o.machine_no||!o.start_time||!o.end_time)continue;var sd=pd(o.start_time),ed=pd(o.end_time);if(!sd||!ed)continue;a.push({id:o.id,task_id:o.task_id,op_no:o.op_no,machine_no:o.machine_no,task_no:o.task_no,drawing_no:o.drawing_no,part_name:o.part_name,op_content:o.op_content,total_time:o.total_time,frozen:o.frozen,start_time:o.start_time,end_time:o.end_time,_sd:sd,_ed:ed,_timeInverted:ed<=sd})}
a.sort(function(x,y){var na=ci(x.machine_no),nb=ci(y.machine_no);return na!==nb?na-nb:x._sd-y._sd});return a}
function range(a){if(!a.length)return{origin:new Date(),totalDays:7};var min=a[0]._sd,max=a[0]._ed;for(var i=0;i<a.length;i++){if(a[i]._sd<min)min=a[i]._sd;if(a[i]._ed>max)max=a[i]._ed}return{origin:ad(min,-1),totalDays:Math.max(14,db(ad(min,-1),max)+3)}}
function predMap(a){var bt={};for(var i=0;i<a.length;i++){(bt[a[i].task_id]=bt[a[i].task_id]||[]).push(a[i])}var pm={};for(var k in bt){var s=bt[k];s.sort(function(x,y){return(x.op_no||0)-(y.op_no||0)});var p=null,pn=null;for(var j=0;j<s.length;j++){if(p&&s[j].op_no!==pn)pm[s[j].id]=p.id;if(s[j].op_no!==pn){p=s[j];pn=s[j].op_no}}}return pm}

// ── Render Gantt ───────────────────────────
function renderGantt(){var c=document.getElementById('gantt');if(!c)return;c.innerHTML='';var a=prepOps();if(!a.length){document.getElementById('ganttToolbar').style.display='none';document.getElementById('ganttContainer').style.display='none';return}
document.getElementById('ganttToolbar').style.display='flex';document.getElementById('ganttContainer').style.display='block';
var pm=predMap(a),rng=range(a),origin=rng.origin,totalDays=rng.totalDays;
var od=new Date(origin);od.setHours(0,0,0,0);
var gridW=totalDays*ganttDayPx,svgW=LABEL_WIDTH+gridW+20,svgH=TOP_OFFSET+CNC_COUNT*ROW_HEIGHT+10;
var NS='http://www.w3.org/2000/svg';
var svg=document.createElementNS(NS,'svg');
svg.setAttribute('viewBox','0 0 '+svgW+' '+svgH);svg.setAttribute('width',svgW);svg.setAttribute('height',svgH);
svg.style.minWidth=svgW+'px';c.appendChild(svg);

function el(tag,attrs,txt){var e=document.createElementNS(NS,tag);for(var k in attrs)e.setAttribute(k,String(attrs[k]));if(txt!=null)e.textContent=txt;return e}

// Defs
var defs=document.createElementNS(NS,'defs');
var mk=document.createElementNS(NS,'marker');mk.id='arrowhead';mk.setAttribute('markerWidth','8');mk.setAttribute('markerHeight','6');mk.setAttribute('refX','8');mk.setAttribute('refY','3');mk.setAttribute('orient','auto');
var pl=document.createElementNS(NS,'polygon');pl.setAttribute('points','0 0, 8 3, 0 6');pl.setAttribute('fill','#666');mk.appendChild(pl);defs.appendChild(mk);svg.appendChild(defs);

// Grid
var g=document.createElementNS(NS,'g');
g.appendChild(el('rect',{x:LABEL_WIDTH,y:0,width:gridW,height:MONTH_ROW_H,fill:'#f0f2f5'}));
g.appendChild(el('rect',{x:LABEL_WIDTH,y:MONTH_ROW_H,width:gridW,height:HEADER_HEIGHT,fill:'#f6f8fa'}));
g.appendChild(el('rect',{x:0,y:0,width:LABEL_WIDTH,height:svgH,fill:'#f6f8fa'}));
var cm=-1;
for(var d=0;d<=totalDays;d++){var x=LABEL_WIDTH+d*ganttDayPx,dd=ad(od,d);
g.appendChild(el('line',{x1:x,x2:x,y1:TOP_OFFSET,y2:svgH,stroke:d%7===0?'#d0d7de':'#e8eaed','stroke-width':d%7===0?'1.5':'0.5'}));
var m=dd.getMonth();if(m!==cm){cm=m;g.appendChild(el('text',{x:x+4,y:16,fill:'#586069','font-size':'12','font-weight':'600'},dd.getFullYear()+'-'+String(m+1).padStart(2,'0')))}
if(d<totalDays){g.appendChild(el('text',{x:x+ganttDayPx/2,y:MONTH_ROW_H+18,fill:dd.getDay()===0?'#d73a49':'#24292e','font-size':'11','text-anchor':'middle'},String(dd.getDate())));
g.appendChild(el('text',{x:x+ganttDayPx/2,y:MONTH_ROW_H+34,fill:'#8b949e','font-size':'10','text-anchor':'middle'},['日','一','二','三','四','五','六'][dd.getDay()]))}}
for(var i=0;i<CNC_COUNT;i++){var y=TOP_OFFSET+i*ROW_HEIGHT;
g.appendChild(el('rect',{x:LABEL_WIDTH,y:y,width:gridW,height:ROW_HEIGHT,fill:i%2===0?'#fff':'#fafbfc'}));
g.appendChild(el('line',{x1:LABEL_WIDTH,x2:LABEL_WIDTH+gridW,y1:y,y2:y,stroke:'#e8eaed','stroke-width':'0.5'}));
var has=false;for(var j=0;j<a.length;j++){if(ci(a[j].machine_no)===i){has=true;break}}
g.appendChild(el('text',{x:LABEL_WIDTH-10,y:y+ROW_HEIGHT/2+5,fill:has?'#24292e':'#c0c0c0','font-size':'13','font-weight':'600','text-anchor':'end'},ALL_CNC[i]))}
g.appendChild(el('line',{x1:LABEL_WIDTH,x2:LABEL_WIDTH+gridW,y1:TOP_OFFSET+CNC_COUNT*ROW_HEIGHT,y2:TOP_OFFSET+CNC_COUNT*ROW_HEIGHT,stroke:'#d0d7de','stroke-width':'1'}));
svg.appendChild(g);

// Bars
var bg=document.createElementNS(NS,'g');
var byCnc={};for(var i=0;i<a.length;i++){var idx=ci(a[i].machine_no);if(idx<0)continue;(byCnc[idx]=byCnc[idx]||[]).push(a[i])}
for(var idx in byCnc){var y=TOP_OFFSET+ +idx*ROW_HEIGHT+BAR_VPAD,cncOps=byCnc[idx];
for(var j=0;j<cncOps.length;j++){var op=cncOps[j],x1=LABEL_WIDTH+gx(op._sd,od),x2=LABEL_WIDTH+gx(op._ed,od),bw=op._timeInverted?4:Math.max(MIN_BAR_W,x2-x1);
var fill=op._timeInverted?'#ad3434':op.frozen===1?'#c0c0c0':getColor(op.task_no,op.drawing_no);
var rect=el('rect',{x:x1,y:y,width:bw,height:BAR_FULL_H,rx:BAR_CORNER,ry:BAR_CORNER,fill:fill,stroke:op.frozen===1?'#999':'rgba(0,0,0,0.15)','stroke-width':'1','stroke-dasharray':op.frozen===1?'4 2':'none'});
if(op._timeInverted)rect.appendChild(el('title',{},'时间倒挂，发布会失败'));
if(bw>40){var lbl=(op.drawing_no||'')+' 工'+op.op_no+' '+(op.op_content||'')+' ['+fm(op.total_time)+']';
var txt=el('text',{x:x1+6,y:y+BAR_FULL_H/2+5,fill:op.frozen===1?'#666':'#fff','font-size':'12','font-weight':'500'},lbl);txt.style.pointerEvents='none';bg.appendChild(txt)}
bg.appendChild(rect)}}
svg.appendChild(bg);

// Dependencies
var ag=document.createElementNS(NS,'g');
for(var oid in pm){var cur=null,prv=null;for(var i=0;i<a.length;i++){if(a[i].id===+oid)cur=a[i];if(a[i].id===pm[oid])prv=a[i]}if(!cur||!prv)continue;
var cii=ci(cur.machine_no),pii=ci(prv.machine_no);if(cii<0||pii<0)continue;
var pex=LABEL_WIDTH+gx(prv._ed,od),csx=LABEL_WIDTH+gx(cur._sd,od);
var pmy=TOP_OFFSET+pii*ROW_HEIGHT+ROW_HEIGHT/2,cmy=TOP_OFFSET+cii*ROW_HEIGHT+ROW_HEIGHT/2;
var gap=10,mx=Math.min(pex,csx)-gap;
var path='M'+pex+','+pmy+' L'+(pex+gap)+','+pmy+' L'+mx+','+pmy+' L'+mx+','+cmy+' L'+(csx-gap)+','+cmy+' L'+csx+','+cmy;
ag.appendChild(el('path',{d:path,fill:'none',stroke:'#666','stroke-width':'1.2','marker-end':'url(#arrowhead)',opacity:'0.5'}))}
svg.appendChild(ag);

// Today
var now=new Date();now.setHours(0,0,0,0);var tx=gx(now,od);
if(tx>=0&&tx<=gridW){svg.appendChild(el('line',{x1:LABEL_WIDTH+tx,x2:LABEL_WIDTH+tx,y1:TOP_OFFSET,y2:TOP_OFFSET+CNC_COUNT*ROW_HEIGHT,stroke:'#e36209','stroke-dasharray':'6 3','stroke-width':'2',opacity:'0.6'}));
svg.appendChild(el('text',{x:LABEL_WIDTH+tx+4,y:TOP_OFFSET-4,fill:'#e36209','font-size':'10'},'今天'))}

// Stats
var cncs={};for(var i=0;i<a.length;i++)cncs[a[i].machine_no]=true;
document.getElementById('ganttStats').textContent=a.length+' 道工序已排产 / '+Object.keys(cncs).length+' 台设备'
}

function switchView(mode){ganttDayPx=VIEW_PX[mode]||VIEW_PX.Week;var btns=document.querySelectorAll('.gantt-view-btns .btn-sm');for(var i=0;i<btns.length;i++){btns[i].classList.toggle('active',btns[i].dataset.view===mode)}renderGantt()}

// ── Init ───────────────────────────────────
renderTable();
renderGantt();
</script>
</body>
</html>`;

    const blob = new Blob([html], { type: 'text/html;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    const ts = new Date().toISOString().replace(/[:.]/g, '-').substring(0, 19);
    a.download = `机加车间排产结果_${ts}.html`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    showMessage('success', '导出完成！HTML 文件已下载，双击即可在浏览器查看。');
}

// ── Export to Excel (.xls) ───────────────────────────
async function exportExcel() {
    let ops;
    try { ops = await allFilteredOperations(); }
    catch (err) { showMessage('error', '导出失败：' + err.message + '；请重试。'); return; }
    if (!ops || ops.length === 0) {
        showMessage('error', '无数据可导出，请先导入任务书');
        return;
    }

    // Filter: only assigned ops with machine and time
    const assigned = ops.filter(o => o.machine_no && o.start_time);
    if (assigned.length === 0) {
        showMessage('error', '没有已排产的工序，请先分配设备并设置时间');
        return;
    }

    // Build sorted rows: by work_type, machine_no, then start_time
    const typeOrder = {'CNC': 1, '铣床': 2, '钻床': 3};
    const sorted = [...assigned].sort((a, b) => {
        const ta = typeOrder[a.work_type] || 9;
        const tb = typeOrder[b.work_type] || 9;
        if (ta !== tb) return ta - tb;
        const ca = a.machine_no || '';
        const cb = b.machine_no || '';
        if (ca !== cb) return ca.localeCompare(cb);
        return (a.start_time || '').localeCompare(b.start_time || '');
    });

    const exportTime = new Date().toLocaleString('zh-CN');

    // Generate HTML table as .xls (Excel opens HTML tables natively)
    const rows = sorted.map(o => `<tr>
        <td>${escapeHtml(o.machine_no)}</td>
        <td>${escapeHtml(o.task_no || '')}</td>
        <td>${escapeHtml(o.drawing_no)}</td>
        <td>${escapeHtml(o.part_name)}</td>
        <td style="text-align:right">${o.quantity}</td>
        <td style="text-align:right">${o.op_no}</td>
        <td>${escapeHtml(o.op_content || '')}</td>
        <td style="text-align:right">${escapeHtml(o.start_time || '')}</td>
        <td style="text-align:right">${escapeHtml(o.end_time || '')}</td>
    </tr>`).join('\n');

    const html = `<html xmlns:o="urn:schemas-microsoft-com:office:office"
            xmlns:x="urn:schemas-microsoft-com:office:excel"
            xmlns="http://www.w3.org/TR/REC-html40">
    <head>
    <meta charset="UTF-8">
    <!--[if gte mso 9]><xml>
    <x:ExcelWorkbook>
    <x:ExcelWorksheets>
    <x:ExcelWorksheet>
    <x:Name>排产明细</x:Name>
    <x:WorksheetOptions>
    <x:DisplayGridlines/>
    </x:WorksheetOptions>
    </x:ExcelWorksheet>
    </x:ExcelWorksheets>
    </x:ExcelWorkbook>
    </xml><![endif]-->
    <style>
        table { border-collapse: collapse; }
        th, td { padding: 6px 10px; border: 1px solid #000; font-size: 12px; }
        th { background: #4472C4; color: #fff; font-weight: bold; }
        td { mso-number-format: "\\@"; }
        .num { mso-number-format: "0"; }
    </style>
    </head>
    <body>
    <h2>机加车间排产明细表</h2>
    <p>导出时间: ${exportTime} &nbsp;|&nbsp; 共 ${sorted.length} 条记录 &nbsp;|&nbsp;
        ${new Set(sorted.map(o=>o.machine_no)).size} 台设备 &nbsp;|&nbsp;
        ${new Set(sorted.map(o=>o.task_no)).size} 个任务</p>
    <table>
    <thead>
    <tr>
        <th>设备号</th>
        <th>任务号</th>
        <th>图号</th>
        <th>零件名</th>
        <th>数量</th>
        <th>工序号</th>
        <th>工序内容</th>
        <th>开始时间</th>
        <th>完成时间</th>
    </tr>
    </thead>
    <tbody>
    ${rows}
    </tbody>
    </table>
    </body>
    </html>`;

    const blob = new Blob(['﻿' + html], { type: 'application/vnd.ms-excel;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    const ts = new Date().toISOString().replace(/[:.]/g, '-').substring(0, 19);
    a.download = `机加车间排产明细_${ts}.xls`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    showMessage('success', `导出完成！已排产 ${sorted.length} 道工序到 Excel，可直接用 Excel/WPS 打开。`);
}

// ── Extra Time ───────────────────────────────────────────

async function confirmExtraTime(overrideConflicts = false) {
    if (extraTimeBusy) return;
    const extraMin = parseInt(document.getElementById('extraTimeMinutes').value);
    if (!extraMin || extraMin <= 0) {
        showMessage('error', '请输入有效的追加时间（>0 分钟）');
        return;
    }

    const identifier=extraTimeOpId;
    extraTimeBusy=true;
    try {
        let result = await apiPut(`/tasks/operations/${identifier}/extra-time`, { extra_minutes: extraMin, override_conflicts: overrideConflicts });
        if (result.requires_confirmation) {
            if (!await CncUI.confirm(hoursChangeText(result),'仍追加此工时')) return;
            result=await apiPut(`/tasks/operations/${identifier}/extra-time`,{extra_minutes:extraMin,override_conflicts:true});
            if (!result.applied) { showMessage('error','计划已变化，请重新核查后追加');return; }
        }
        showMessage('success', `已追加 ${formatMinutes(extraMin)}，新总工时: ${formatMinutes(result.total_time)}`);
        if (result.conflicts && result.conflicts.length) showMessage('warning','计划存在冲突，后续安排保持不动，请人工调整：'+result.conflicts.map(c=>c.message).join('；'));
        closeExtraTimeDialog();
        loadOperations();
    } catch (err) {
        showMessage('error', '追加工时失败: ' + err.message);
    } finally { extraTimeBusy=false; }
}

// ── Backup Management ─────────────────────────────────

let backupListData = [];

let mirrorRefreshTimer = null;
let mirrorRefreshBusy = false;

function startMirrorAutoRefresh() {
    stopMirrorAutoRefresh();
    mirrorRefreshTimer = setInterval(refreshMirrorStatus, 10000);
}

function stopMirrorAutoRefresh() {
    clearInterval(mirrorRefreshTimer);
    mirrorRefreshTimer = null;
}

async function showBackupDialog() {
    document.getElementById('backupDialog').style.display = 'flex';
    refreshMirrorStatus();
    startMirrorAutoRefresh();
    await loadBackupList();
}

function closeBackupDialog() {
    stopMirrorAutoRefresh();
    document.getElementById('backupDialog').style.display = 'none';
}

async function loadBackupList() {
    try {
        const statusConfig = await apiGet('/backup/config');
        renderBackupHealth(statusConfig);
        const data = await apiGet('/backup/list');
        backupListData = data.backups || [];
        const backupDir = data.backup_dir || '';
        const maxKeep = data.max_keep || 30;

        // Update directory input
        document.getElementById('backupDirInput').value = backupDir;

        // Show/hide sections based on whether backup_dir is set
        const emptyEl = document.getElementById('backupEmpty');
        const statusEl = document.getElementById('backupStatus');
        const listContainer = document.getElementById('backupListContainer');
        const actionsEl = document.getElementById('backupActions');
        const warningEl = document.getElementById('backupWarning');

        if (!backupDir) {
            emptyEl.style.display = 'block';
            statusEl.style.display = 'none';
            listContainer.style.display = 'none';
            actionsEl.style.display = 'none';
            warningEl.style.display = 'none';
            return;
        }

        emptyEl.style.display = 'none';
        statusEl.style.display = 'flex';
        listContainer.style.display = 'block';
        actionsEl.style.display = 'flex';
        warningEl.style.display = 'block';

        // Update status line
        const lastAt = statusConfig.last_backup_at || '';
        if (lastAt) {
            // Format the timestamp for display
            const displayTime = lastAt.replace('T', ' ').replace(/-/g, '/');
            document.getElementById('backupLastTime').textContent = `上次备份：${displayTime}`;
        } else {
            document.getElementById('backupLastTime').textContent = '还没有备份';
        }

        document.getElementById('backupCount').textContent =
            `共 ${backupListData.length} 份，最多留 ${maxKeep} 份`;

        // Render backup list
        renderBackupList();
    } catch (err) {
        document.getElementById('backupHealth').textContent = '备份状态读取失败，请核查服务和本地存储后重新打开备份管理。';
        showMessage('error', '加载备份列表失败: ' + err.message);
    }
}

function renderBackupHealth(status) {
    const lines=[], when=v=>v ? v.replace('T',' ') : '暂无记录';
    const stages=status.runtime_error_stages || [], cleanupPending=stages.includes('cleanup');
    if (status.runtime_error) {
        lines.push(cleanupPending
            ? `旧备份清理状态没记上：${status.runtime_error}。请检查磁盘空间和权限，处理好后重启排产程序，或者等下一次每日自动备份，会重新清理。上面的“最近成功”是以前的时间。`
            : `备份状态没记上：${status.runtime_error}。请检查磁盘空间和权限，处理好后点“立即备份”。上面的“最近成功”是以前的时间。`);
    }
    lines.push(status.backup_error ? `本机备份失败：${status.backup_error}。请检查备份目录和磁盘。` : status.runtime_error ? '本次备份状态待核查' : status.auto_backup_enabled ? '本机备份正常' : '没有设置备份目录');
    if(status.runtime_last_failure_at)lines.push(`状态写入最近失败：${when(status.runtime_last_failure_at)}`);
    lines.push(`最近成功：${when(status.last_backup_at)}；最近失败：${when(status.backup_last_failure_at)}`);
    const labels={daily_legacy:'每日备份',manual:'手动备份',safety:'恢复前自动另存的备份'};
    let hasError=cleanupPending;
    if(cleanupPending)lines.push('本次备份清理状态待核查');
    for(const [name,value] of Object.entries(status.cleanup_status || {})) {
        if(value.errors?.length){hasError=true;lines.push(`${labels[name] || '备份'}清理失败：${value.errors.join('；')}。保留未清理文件，请核查占用和权限。`);}
    }
    if(status.cleanup_runtime_error){hasError=true;lines.push(`备份清理未完成：${status.cleanup_runtime_error}`);}
    if(status.cleanup_error && !status.cleanup_status?.daily_legacy?.errors?.length){hasError=true;lines.push(`每日备份清理失败：${status.cleanup_error}`);}
    if(!hasError)lines.push(Object.values(status.cleanup_status || {}).some(v=>v.checked_at) ? '旧备份清理正常' : '旧备份还没清理过');
    document.getElementById('backupHealth').textContent=lines.join('\n');
}

function renderBackupList() {
    const listEl = document.getElementById('backupList');
    document.getElementById('backupSelectAll').checked = false;

    if (backupListData.length === 0) {
        listEl.innerHTML = `<div class="backup-list-empty">
            <p>暂无备份文件，请点击「立即备份」创建</p>
        </div>`;
        return;
    }

    listEl.innerHTML = backupListData.map((b, i) => `
        <label class="backup-list-item">
            <input type="checkbox" class="backup-check" value="${i}" onchange="updateBackupSelectAll()">
            <span class="backup-filename" title="${escapeHtml(b.path)}">${escapeHtml(b.filename)}</span>
            <span class="backup-size">${escapeHtml(b.size_display)}</span>
            <span class="backup-time">${formatBackupTime(b.created_at)}</span>
        </label>
    `).join('');
}

function formatBackupTime(isoStr) {
    if (!isoStr) return '';
    // Convert ISO 8601 to readable format
    try {
        const d = new Date(isoStr);
        if (isNaN(d.getTime())) return isoStr.replace('T', ' ');
        const pad = n => String(n).padStart(2, '0');
        return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    } catch (e) {
        return isoStr;
    }
}

function toggleAllBackups() {
    const selectAll = document.getElementById('backupSelectAll').checked;
    document.querySelectorAll('.backup-check').forEach(cb => {
        cb.checked = !cb.disabled && selectAll;
    });
}

function updateBackupSelectAll() {
    const checks = document.querySelectorAll('.backup-check');
    const allChecked = checks.length > 0 && Array.from(checks).every(cb => cb.checked);
    document.getElementById('backupSelectAll').checked = allChecked;
}

function getSelectedBackups() {
    const checks = document.querySelectorAll('.backup-check:checked');
    return Array.from(checks).map(cb => {
        const idx = parseInt(cb.value);
        return backupListData[idx];
    }).filter(Boolean);
}

async function saveBackupDir() {
    const dir = document.getElementById('backupDirInput').value.trim();
    if (!dir) {
        showMessage('error', '请输入备份目录路径');
        return;
    }

    try {
        await apiPut('/backup/config', { backup_dir: dir });
        showMessage('success', '备份目录已保存');
        await loadBackupList();
    } catch (err) {
        showMessage('error', '保存失败: ' + err.message);
    }
}

async function createBackup() {
    try {
        const result = await apiPost('/backup/create', {});
        showMessage('success', `已备份：${result.filename}（${result.size_display}）`);
        await loadBackupList();
    } catch (err) {
        showMessage('error', '备份失败: ' + err.message);
    }
}

async function restoreBackup() {
    const selected = getSelectedBackups();
    if (selected.length === 0) {
        showMessage('error', '请先选一份备份');
        return;
    }
    if (selected.length > 1) {
        showMessage('error', '一次只能恢复一份，请只选一份');
        return;
    }

    const backup = selected[0];
    showConfirm(
        '恢复数据库',
        `用「${backup.filename}」覆盖现在的全部数据。覆盖前会自动另存一份当前数据。`,
        async () => {
            try {
                const result = await apiPost('/backup/restore', { filename: backup.filename });
                showMessage('success', result.message || '恢复成功');
                closeBackupDialog();
                // Reload page to reflect restored data
                setTimeout(() => { location.reload(); }, 1500);
            } catch (err) {
                showMessage('error', '恢复失败: ' + err.message);
            }
        },
        '恢复'
    );
}

async function deleteBackups() {
    const selected = getSelectedBackups();
    if (selected.length === 0) {
        showMessage('error', '请先选要删除的备份');
        return;
    }

    const fileList = selected.map(b => b.filename).join('\n');
    showConfirm(
        '删除备份',
        `删除下面 ${selected.length} 份备份，删了不能找回：\n\n${fileList}`,
        async () => {
            let successCount = 0;
            let failCount = 0;
            for (const b of selected) {
                try {
                    await apiDelete(`/backup/${encodeURIComponent(b.filename)}`);
                    successCount++;
                } catch (err) {
                    failCount++;
                    console.error('Delete failed:', b.filename, err);
                }
            }
            if (failCount === 0) {
                showMessage('success', `已删除 ${successCount} 份`);
            } else {
                showMessage('error', `删了 ${successCount} 份，${failCount} 份没删掉`);
            }
            await loadBackupList();
        },
        '删除'
    );
}

// ── Rest Day Calendar ─────────────────────────────────

async function loadRestDays() {
    try {
        var data = await apiGet('/rest-days');
        restDayData = {};
        var list = data.rest_days || [];
        for (var i = 0; i < list.length; i++) {
            restDayData[list[i].date] = list[i].label || '';
        }
    } catch (err) {
        console.error('Failed to load rest days:', err);
    }
}

function showRestDayDialog() {
    // Re-load from API to ensure fresh data
    loadRestDays().then(function() {
        restDayCurrentMonth = new Date();
        renderRestDayCalendar();
    });
    document.getElementById('restDayDialog').style.display = 'flex';
    document.getElementById('restDayLabelInput').value = '';
}

function closeRestDayDialog() {
    document.getElementById('restDayDialog').style.display = 'none';
    // Reload operations to reflect any rescheduling changes
    loadOperations();
}

function restDayPrevMonth() {
    restDayCurrentMonth.setMonth(restDayCurrentMonth.getMonth() - 1, 1);
    renderRestDayCalendar();
}

function restDayNextMonth() {
    restDayCurrentMonth.setMonth(restDayCurrentMonth.getMonth() + 1, 1);
    renderRestDayCalendar();
}

function formatDateStr(date) {
    var y = date.getFullYear();
    var m = String(date.getMonth() + 1);
    var d = String(date.getDate());
    if (m.length < 2) m = '0' + m;
    if (d.length < 2) d = '0' + d;
    return y + '-' + m + '-' + d;
}

function renderRestDayCalendar() {
    var year = restDayCurrentMonth.getFullYear();
    var month = restDayCurrentMonth.getMonth();

    document.getElementById('restDayMonthLabel').textContent =
        year + '年 ' + (month + 1) + '月';

    var firstDay = new Date(year, month, 1);
    var lastDay = new Date(year, month + 1, 0);
    var startDayOfWeek = firstDay.getDay();

    var grid = document.getElementById('restDayGrid');
    var html = '';

    // Empty cells before first day
    for (var i = 0; i < startDayOfWeek; i++) {
        html += '<div class="restday-cell restday-cell-empty"></div>';
    }

    // Day cells
    var today = new Date();
    for (var d = 1; d <= lastDay.getDate(); d++) {
        var date = new Date(year, month, d);
        var dateStr = formatDateStr(date);
        var isRest = restDayData[dateStr] !== undefined;
        var isToday = date.toDateString() === today.toDateString();
        var label = restDayData[dateStr] || '';

        var cls = 'restday-cell';
        if (isRest) cls += ' restday-cell-rest';
        if (isToday) cls += ' restday-cell-today';

        html += '<div class="' + cls + '" data-date="' + dateStr + '" ' +
                'onclick="toggleRestDay(\'' + dateStr + '\')" ' +
                'title="' + escapeHtml(label) + '">' +
                '<span class="restday-date-num">' + d + '</span>' +
                (label ? '<span class="restday-date-label">' + escapeHtml(label) + '</span>' : '') +
                '</div>';
    }

    grid.innerHTML = html;
    renderRestDayList();
}

async function toggleRestDay(dateStr) {
    var label = document.getElementById('restDayLabelInput').value.trim();

    if (restDayData[dateStr] !== undefined) {
        // Already a rest day — remove it
        try {
            await apiDelete('/rest-days/' + encodeURIComponent(dateStr));
            delete restDayData[dateStr];
        } catch (err) {
            if (typeof showMessage === 'function') {
                showMessage('error', '取消休息日失败: ' + err.message);
            }
        }
    } else {
        // Not a rest day — mark it
        try {
            await apiPost('/rest-days', { date: dateStr, label: label });
            restDayData[dateStr] = label;
        } catch (err) {
            if (typeof showMessage === 'function') {
                showMessage('error', '标记休息日失败: ' + err.message);
            }
        }
    }

    renderRestDayCalendar();
}

function renderRestDayList() {
    var dates = [];
    for (var d in restDayData) {
        if (restDayData.hasOwnProperty(d)) dates.push(d);
    }
    dates.sort();

    var listEl = document.getElementById('restDayList');
    var countEl = document.getElementById('restDayCount');

    countEl.textContent = '共 ' + dates.length + ' 天';

    if (dates.length === 0) {
        listEl.innerHTML = '<div class="restday-list-empty">暂无标记的休息日</div>';
        return;
    }

    var html = '';
    for (var i = 0; i < dates.length; i++) {
        var d = dates[i];
        var label = restDayData[d] || '';
        html += '<div class="restday-list-item">' +
            '<span class="restday-list-date">' + d + '</span>' +
            '<span class="restday-list-label">' + escapeHtml(label) + '</span>' +
            '<button class="btn btn-sm" onclick="toggleRestDay(\'' + d + '\')">取消</button>' +
            '</div>';
    }
    listEl.innerHTML = html;
}


function renderMirrorStatus(status) {
    const host = document.getElementById('mirrorStatus');
    const warning = document.getElementById('mirrorWarning');
    const retry = status.next_retry_at ? `${new Date(status.next_retry_at * 1000).toLocaleString('zh-CN')}自动重试` : '';
    const ledgerTime = status.ledger_synced_at ? `${status.ledger_synced_at}同步` : '未同步';
    const lines = [
        `NAS 目录：${status.mirror_dir}`,
        `台账：${ledgerTime}，${status.ledger_rows || 0} 行；还有 ${status.pending_batches || 0} 批改动没传`,
        `每日数据库：${status.daily_synced_date || '未同步'}`,
    ];
    if (status.last_error) lines.push(`上次出错：${status.last_error}${retry ? `（${retry}）` : ''}`);
    host.textContent = status.enabled ? lines.join('\n') : '没有设置 NAS 备份';
    warning.hidden = !status.warning;
    if (!status.warning) {
        warning.textContent = '';
    } else if (status.error_code === 'ledger_not_exportable') {
        const first = status.ledger_issues?.[0] || {};
        const example = `${first.sheet || '台账'} / ${first.part_no || ''} / ${first.op_no || ''}：${first.reason || '请核查'}`;
        warning.textContent = `NAS 上的台账暂停更新：工时台账里有 ${status.ledger_issue_count || 0} 行不能导出（例如 ${example}）。在“工时台账”页面改好后会自动接着传。`;
    } else {
        warning.textContent = `NAS 备份没传完：${status.last_error || '待同步内容超过 1 小时'}。${retry ? `${retry}。` : ''}`;
    }
}
async function refreshMirrorStatus() {
    if (mirrorRefreshBusy) return;
    mirrorRefreshBusy = true;
    try {
        renderMirrorStatus(await apiGet('/backup/mirror-status'));
    } catch (error) {
        document.getElementById('mirrorStatus').textContent = '读取 NAS 备份状态失败：' + error.message;
    } finally {
        mirrorRefreshBusy = false;
    }
}
async function refreshJJActualsStatus(){
 const host=document.getElementById('jjActualsStatus');
 try{const s=await apiGet('/tasks/jj-actuals/status');host.textContent=s.state==='ok'?`报工数据：读取于 ${new Date(s.read_at).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false,timeZone:'Asia/Shanghai'})}（版本 ${s.version}）`:s.state==='failed'?'报工数据：读取失败：'+s.error:'报工数据：未读取';if(Array.isArray(s.satisfied_card_op_ids))updateJJMarkers(s.state==='ok'?s.satisfied_card_op_ids:[]);}
 catch(e){host.textContent='报工数据：读取失败：'+e.message;updateJJMarkers([]);}
}
function updateJJMarkers(identifiers){
 const ids=new Set(identifiers);
 function badge(cell,show){if(!cell)return;cell.querySelector('.jj-satisfied')?.remove();if(show){const tag=document.createElement('span');tag.className='jj-satisfied';tag.textContent='已满足投产数';cell.append(tag);}}
 let changed=false;
 for(const op of currentOps){const next=(!op.lifecycle_state||op.lifecycle_state==='current')&&ids.has(op.card_op_id);changed=changed||op.jj_satisfied!==next;op.jj_satisfied=next;badge(document.querySelector(`#opsTableBody tr[data-op-id="${op.id}"] td:nth-child(10)`),next);}
 if(typeof planTargets!=='undefined')planTargets.forEach((target,index)=>{target.jj_satisfied=(target.lifecycle_state||target.management_state)==='current'&&ids.has(target.card_op_id);badge(document.querySelectorAll('#planTargetBody tr')[index]?.cells[5],target.jj_satisfied);});
 if(changed&&typeof refreshGantt==='function'){const body=document.getElementById('ganttBody'),left=body?.scrollLeft;refreshGantt(currentSearchTerm);if(body)body.scrollLeft=left;}
}
document.addEventListener('DOMContentLoaded',()=>{refreshJJActualsStatus();setInterval(refreshJJActualsStatus,60000);});
