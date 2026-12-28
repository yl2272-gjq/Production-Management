/**
 * Work hours management page — CRUD, search, pagination, inline edit.
 */

let currentPage = 1;
let totalPages = 1;
let searchTimer = null;
let workhoursRequestSequence = 0;
let editingId = null;  // non-null when editing existing record
let importPreview = null;
let importBusy = false;
let importMode = 'append';

// ── Page Init ──────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
    CncUI.search(document.getElementById('searchInput'),()=>{currentPage=1;loadWorkHours();},()=>++workhoursRequestSequence);
    loadWorkHours();
});

// ── Load Work Hours ────────────────────────────────
async function loadWorkHours() {
    const sequence=++workhoursRequestSequence;
    const search = document.getElementById('searchInput').value.trim();
    const params = new URLSearchParams({
        page: currentPage,
        page_size: 50,
    });
    if (search) params.set('search', search);

    try {
        const data = await apiGet('/workhours/?' + params.toString());
        if(sequence!==workhoursRequestSequence)return;
        renderTable(data.items);
        renderPagination(data);
    } catch (err) {
        if(sequence!==workhoursRequestSequence)return;
        showMessage('error', '读取失败：' + err.message);
    }
}

function debounceSearch() {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
        currentPage = 1;
        loadWorkHours();
    }, 300);
}

// ── Render Table ───────────────────────────────────
function renderTable(items) {
    const tbody = document.getElementById('whTableBody');

    if (!items || items.length === 0) {
        tbody.innerHTML = `<tr><td colspan="12">
            <div class="empty-state">
                <p>${document.getElementById('searchInput').value.trim() ? '没找到，换个关键词或清空搜索' : '台账是空的，可以从 Excel 导入，或者点“新增”'}</p>
            </div>
        </td></tr>`;
        return;
    }

    tbody.innerHTML = items.map(wh => {
        const badge = {
            'CNC': '<span class="worktype-badge worktype-cnc">CNC</span>',
            '铣床': '<span class="worktype-badge worktype-mill">铣床</span>',
            '钻床': '<span class="worktype-badge worktype-drill">钻床</span>',
        }[wh.work_type] || '';

        return `<tr>
            <td>${wh.id}</td>
            <td>${escapeHtml(wh.product_no || '')}</td>
            <td><strong>${escapeHtml(wh.part_no)}</strong></td>
            <td>${escapeHtml(wh.part_name || '')}</td>
            <td class="num">${wh.op_no}</td>
            <td>${badge}</td>
            <td>${escapeHtml(wh.op_content || '')}</td>
            <td class="num editable" ondblclick="startInlineEdit(${wh.id}, 'prep_time', ${wh.prep_time}, this)">
                ${wh.prep_time}
            </td>
            <td class="num editable" ondblclick="startInlineEdit(${wh.id}, 'process_time', ${wh.process_time}, this)">
                ${wh.process_time}
            </td>
            <td class="num editable" ondblclick="startInlineEdit(${wh.id}, 'setup_time', ${wh.setup_time}, this)">
                ${wh.setup_time}
            </td>
            <td class="num">${wh.parts_per_fixture || 1}</td>
            <td style="white-space:nowrap">
                <button class="btn btn-sm" onclick="showEditDialog(${wh.id})" title="编辑">修改</button>
                <button class="btn btn-sm btn-danger" onclick="deleteWorkHour(${wh.id})" title="删除">删除</button>
            </td>
        </tr>`;
    }).join('');
}

// ── Pagination ─────────────────────────────────────
function renderPagination(data) {
    const total = data.total;
    const pageSize = data.page_size;
    totalPages = Math.ceil(total / pageSize) || 1;

    const div = document.getElementById('pagination');
    div.innerHTML = `
        <button class="btn btn-sm" ${currentPage <= 1 ? 'disabled' : ''}
                onclick="goToPage(${currentPage - 1})">◀ 上一页</button>
        <span>第 ${currentPage} / ${totalPages} 页，共 ${total} 条</span>
        <button class="btn btn-sm" ${currentPage >= totalPages ? 'disabled' : ''}
                onclick="goToPage(${currentPage + 1})">下一页 ▶</button>
    `;
}

function goToPage(page) {
    if (page < 1 || page > totalPages) return;
    currentPage = page;
    loadWorkHours();
}

// ── Inline Edit ────────────────────────────────────
function startInlineEdit(id, field, currentValue, cell) {
    // Don't stack editors
    if (cell.querySelector('input')) return;

    const originalText = cell.textContent;
    cell.innerHTML = `<input type="number" step="0.1" value="${currentValue}"
        onblur="finishInlineEdit(${id}, '${field}', this, '${originalText}')"
        onkeydown="if(event.key==='Enter') this.blur(); if(event.key==='Escape') { this.value='${currentValue}'; this.blur(); }">`;
    const input = cell.querySelector('input');
    input.focus();
    input.select();
}

async function finishInlineEdit(id, field, input, fallback) {
    const value = parseFloat(input.value);
    if (isNaN(value)) {
        input.value = fallback;
        return;
    }

    try {
        await apiPut(`/workhours/${id}`, { [field]: value });
        showMessage('success', '已保存');
        loadWorkHours();
    } catch (err) {
        showMessage('error', '保存失败：' + err.message);
        loadWorkHours();
    }
}

// ── Add / Edit Dialog ──────────────────────────────
function showAddDialog() {
    document.getElementById('workHourFormError').hidden=true;
    document.getElementById('workHourFormError').textContent='';
    editingId = null;
    document.getElementById('editDialogTitle').textContent = '新增工时';
    document.getElementById('editProductNo').value = '';
    document.getElementById('editPartNo').value = '';
    document.getElementById('editPartName').value = '';
    document.getElementById('editOpNo').value = '';
    document.getElementById('editOpContent').value = '';
    document.getElementById('editPrepTime').value = '0';
    document.getElementById('editProcessTime').value = '0';
    document.getElementById('editSetupTime').value = '0';
    document.getElementById('editPartsPerFixture').value = '1';
    document.getElementById('editWorkType').value = 'CNC';
    document.getElementById('editSaveBtn').textContent = '新增';
    document.getElementById('editDialog').style.display = 'flex';
}

async function showEditDialog(id) {
    document.getElementById('workHourFormError').hidden=true;
    document.getElementById('workHourFormError').textContent='';
    // Load current data — fetch all work hours and find by id
    try {
        const wh = await apiGet(`/workhours/${id}`);
        if (!wh) {
            showMessage('error', '这条记录已经不在了，请刷新');
            return;
        }
        editingId = id;
        document.getElementById('editDialogTitle').textContent = '修改工时';
        document.getElementById('editProductNo').value = wh.product_no || '';
        document.getElementById('editPartNo').value = wh.part_no || '';
        document.getElementById('editPartName').value = wh.part_name || '';
        document.getElementById('editOpNo').value = wh.op_no;
        document.getElementById('editOpContent').value = wh.op_content || '';
        document.getElementById('editPrepTime').value = wh.prep_time;
        document.getElementById('editProcessTime').value = wh.process_time;
        document.getElementById('editSetupTime').value = wh.setup_time;
        document.getElementById('editPartsPerFixture').value = wh.parts_per_fixture || 1;
        document.getElementById('editWorkType').value = wh.work_type || 'CNC';
        document.getElementById('editSaveBtn').textContent = '保存';
        document.getElementById('editDialog').style.display = 'flex';
    } catch (err) {
        showMessage('error', '读取失败：' + err.message);
    }
}

function closeEditDialog() {
    document.getElementById('editDialog').style.display = 'none';
    editingId = null;
}

async function saveWorkHour() {
    const error=document.getElementById('workHourFormError');error.hidden=true;error.textContent='';
    const partNo = document.getElementById('editPartNo').value.trim();
    const opNo = document.getElementById('editOpNo').value.trim();

    if (!partNo || !opNo) {
        error.textContent=[!partNo?'零件号不能为空':'',!opNo?'工序号不能为空':''].filter(Boolean).join('、');error.hidden=false;
        return;
    }

    const data = {
        product_no: document.getElementById('editProductNo').value.trim() || null,
        part_no: partNo,
        part_name: document.getElementById('editPartName').value.trim() || null,
        op_no: opNo,
        op_content: document.getElementById('editOpContent').value.trim() || null,
        prep_time: parseFloat(document.getElementById('editPrepTime').value) || 0,
        process_time: parseFloat(document.getElementById('editProcessTime').value) || 0,
        setup_time: parseFloat(document.getElementById('editSetupTime').value) || 0,
        parts_per_fixture: parseInt(document.getElementById('editPartsPerFixture').value) || 1,
        work_type: document.getElementById('editWorkType').value || 'CNC',
    };

    try {
        if (editingId) {
            await apiPut(`/workhours/${editingId}`, data);
            showMessage('success', '已保存，已经排进计划的工序不受影响');
        } else {
            await apiPost('/workhours/', data);
            showMessage('success', '已新增');
        }
        closeEditDialog();
        loadWorkHours();
    } catch (err) {
        error.textContent=err.message;error.hidden=false;
        showMessage('error', '保存失败：' + err.message);
    }
}

// ── Delete ─────────────────────────────────────────
function deleteWorkHour(id) {
    showConfirm(
        '确认删除',
        '删除这条工时？已经排进计划的工序不受影响。',
        async () => {
            try {
                await apiDelete(`/workhours/${id}`);
                showMessage('success', '已删除，已经排进计划的工序不受影响');
                loadWorkHours();
            } catch (err) {
                showMessage('error', '删除失败：' + err.message);
            }
        }
    );
}

async function downloadWorkHoursXlsx(endpoint, filename, fallbackError) {
    const response = await fetch(endpoint);
    if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(error.detail || response.statusText || fallbackError);
    }
    const disposition = response.headers.get('Content-Disposition') || '';
    const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i);
    const link = document.createElement('a');
    link.download = encodedName ? decodeURIComponent(encodedName[1]) : filename;
    link.href = URL.createObjectURL(await response.blob());
    document.body.append(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(link.href);
}

async function exportWorkHours() {
    const button = document.getElementById('exportWorkHoursButton');
    if (button.disabled) return;
    const label = button.textContent;
    button.disabled = true;
    button.textContent = '正在导出…';
    try {
        await downloadWorkHoursXlsx('/api/workhours/export/xlsx', '工时台账.xlsx', '导出失败');
    } catch (error) {
        showMessage('error', error.message);
    } finally {
        button.textContent = label;
        button.disabled = false;
    }
}

function addReconcileDownload(status, previewId) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn';
    button.textContent = '下载核对结果';
    const feedback = document.createElement('div');
    feedback.className = 'alert alert-error';
    feedback.setAttribute('role', 'alert');
    feedback.hidden = true;
    button.onclick = async () => {
        button.disabled = true;
        feedback.hidden = true;
        try {
            await downloadWorkHoursXlsx(`/api/workhours/import/${encodeURIComponent(previewId)}/reconcile`,
                '台账核对.xlsx', '下载核对结果失败');
        } catch (error) {
            feedback.textContent = error.message;
            feedback.hidden = false;
        } finally {
            button.disabled = false;
        }
    };
    status.prepend(button, feedback);
}

// ── Import (append) ────────────────────────────────
function showImportDialog(mode = 'append') {
    if (importBusy) return;
    importMode = mode;
    document.getElementById('importDialogTitle').textContent = mode === 'initialize' ? '用 Excel 重建台账' : '从 Excel 追加工时';
    importPreview = null;
    document.getElementById('importStatus').innerHTML = '';
    document.getElementById('importFileInput').value = '';
    document.getElementById('importDialog').style.display = 'flex';
}

function closeImportDialog() {
    if (importBusy) return;
    importPreview = null;
    document.getElementById('importDialog').style.display = 'none';
}

function handleImportDrop(event) {
    event.preventDefault();
    event.target.classList.remove('dragover');
    const file = event.dataTransfer.files[0];
    if (file) doImport(file);
}

function handleImportSelected(input) {
    const file = input.files[0];
    if (file) doImport(file);
}

function formatDiagnosticRows(rows) {
    const sorted = [...new Set(rows)].sort((a, b) => a - b);
    const ranges = [];
    for (let start = 0; start < sorted.length;) {
        let end = start;
        while (sorted[end + 1] === sorted[end] + 1) end++;
        ranges.push(end - start >= 2
            ? `${sorted[start]}—${sorted[end]}`
            : sorted.slice(start, end + 1).join(','));
        start = end + 1;
    }
    return ranges.join(',');
}

function diagnosticSummary(d) {
    const operationConflict = d.code === 'operation_name_conflict';
    const nameField = operationConflict ? 'op_content' : d.code === 'part_name_conflict' ? 'part_name' : null;
    const groups = new Map();
    for (const source of d.sources.length ? d.sources : [d]) {
        if (!source.sheet) continue;
        if (!groups.has(source.sheet)) groups.set(source.sheet, new Map());
        const names = groups.get(source.sheet);
        const name = nameField ? source.row?.[nameField] ?? '' : '';
        if (!names.has(name)) names.set(name, []);
        for (const row of source.rows) names.get(name).push(row);
    }
    if (!groups.size) return d.message;

    const knownSheets = ['CNC工时', '铣床工时', '钻床工时'];
    const sheets = [...knownSheets.filter(sheet => groups.has(sheet)),
        ...[...groups.keys()].filter(sheet => !knownSheets.includes(sheet))];
    const details = sheets.map(sheet => {
        const names = [...groups.get(sheet)].sort((a, b) => Math.min(...a[1]) - Math.min(...b[1]));
        return names.map(([name, rows], index) =>
            `${index === 0 ? sheet + ' ' : ''}行 ${formatDiagnosticRows(rows)}${nameField ? `“${name}”` : ''}`
        ).join('；');
    }).join('；');
    const identity = nameField ? `${d.part_no}${operationConflict ? ` 工序 ${d.op_no}` : ''}：` : '';
    return `${d.message} · ${identity}${details}`;
}

async function doImport(file) {
    if (importBusy) return;
    if (!file.name.endsWith('.xlsx')) {
        document.getElementById('importStatus').innerHTML =
            '<div class="alert alert-error">请选择 .xlsx 文件</div>';
        return;
    }

    const status = document.getElementById('importStatus');
    importBusy = true; importPreview = null;
    status.innerHTML = '<div class="spinner"></div> 正在预览，请稍候...';

    try {
        const formData = new FormData();
        formData.append('file', file);
        const resp = await fetch('/api/workhours/import?mode=' + importMode, {
            method: 'POST',
            body: formData,
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({ detail: resp.statusText }));
            throw new Error(err.detail || '导入失败');
        }
        const result = await resp.json();
        importPreview = result;
        let html = `<p>新增 ${result.new.length} 条，相同 ${result.same.length} 条静默跳过，文件内完全相同 ${result.duplicate_rows} 行合并，参数冲突 ${result.conflicts.length} 条。默认不覆盖；请维护Excel。本批计划工时保持不动，取消不写入。</p>`;
        html += '<div class="table-scroll"><table><thead><tr><th>覆盖</th><th>零件 / 工序 / 类型</th><th>本地工时</th><th>Excel工时</th></tr></thead><tbody>';
        const times = row => `准备 ${row.prep_time} / 加工 ${row.process_time} / 装夹 ${row.setup_time} / 一板 ${row.parts_per_fixture}`;
        const labels={product_no:'产品号',part_no:'零件号',part_name:'零件名称',op_no:'工序号',op_content:'工序内容',prep_time:'准备工时',process_time:'加工工时',setup_time:'装夹工时',parts_per_fixture:'一板几件',work_type:'工种'};
        const changes=e=>Object.entries(labels).filter(([key])=>e.local[key]!==e.row[key]).map(([key,label])=>`${label}：${e.local[key] ?? '空'} → ${e.row[key] ?? '空'}`).join('\n');
        html += result.conflicts.map(e=>`<tr><td><input type="checkbox" data-overwrite-id="${e.local.id}" aria-label="覆盖工时记录 ${e.local.id}"></td><td>${escapeHtml(e.row.part_no)} / ${escapeHtml(e.row.op_no)} / ${escapeHtml(e.row.work_type)}</td><td>${escapeHtml(times(e.local))}</td><td>${escapeHtml(times(e.row))}<pre>${escapeHtml(changes(e))}</pre></td></tr>`).join('');
        html += result.new.map(e=>`<tr><td>新增</td><td>${escapeHtml(e.row.part_no)} / ${escapeHtml(e.row.op_no)} / ${escapeHtml(e.row.work_type)}</td><td>无</td><td>${escapeHtml(times(e.row))}</td></tr>`).join('')+'</tbody></table></div>';
        for (const group of result.input_conflicts) {
            html += `<p>${escapeHtml(group.message)}</p><select data-choice-id="${group.choice_id}" aria-label="选择Excel整组工时"><option value="">暂不选择，保留旧值</option>`;
            html += group.options.map(o=>`<option value="${o.option_id}">${escapeHtml(o.sheet)} 行 ${o.rows.join(',')} · ${escapeHtml(o.row.part_no)} / ${escapeHtml(o.row.part_name)} / ${escapeHtml(o.row.op_no)} / ${escapeHtml(o.row.op_content)} / ${escapeHtml(o.row.work_type)} · ${escapeHtml(times(o.row))}</option>`).join('')+'</select>';
            html += '<pre>'+group.differences.map(f=>escapeHtml(labels[f])+': '+group.options.map(o=>escapeHtml(String(o.row[f]))).join(' / ')).join('\n')+'</pre>';
            html += group.options.filter(o=>o.local).map(o=>`<label><input type="checkbox" data-overwrite-id="${o.local.id}">同时确认覆盖本地 #${o.local.id}：${escapeHtml(times(o.local))}</label>`).slice(0,1).join('');
        }
        html += '<p>'+result.sheets.map(s=>escapeHtml(`${s.sheet}：${({read:'读取',missing:'缺少，跳过',unknown:'未知，跳过',invalid:'缺少必需列，不读取'})[s.status]} ${s.count}条`)).join('；')+'</p>';
        html += result.sheets.filter(s=>s.optional_columns?.length).map(s=>'<p>'+escapeHtml(s.sheet+'：另读取 '+s.optional_columns.join('、'))+'</p>').join('');
        const contents=row=>Object.entries(labels).map(([f,label])=>`${label}：${row?.[f] ?? '空'}`).join('；');
        if (result.diagnostics.length) html += '<div class="alert alert-error">'+result.diagnostics.map(d=>`<details><summary>${escapeHtml(diagnosticSummary(d))}${d.local_ids ? ' · 本地ID '+d.local_ids.join(',') : ''}</summary><pre>${escapeHtml(d.sources.map(s=>`${s.sheet} 行 ${s.rows.join(',')}：${contents(s.row)}`).join('\n'))}${d.local_rows ? '\n'+escapeHtml(d.local_rows.map(r=>`本地 #${r.id}：${contents(r)}`).join('\n')) : ''}</pre></details>`).join('')+'</div>';
        if (result.absent.length) html += `<details><summary>旧台账有 ${result.absent.length} 条在本次文件未出现；追加时保留，请核查或初始化</summary><pre>${escapeHtml(result.absent.map(r=>`${r.part_no} / ${r.part_name} / ${r.op_no} / ${r.op_content} / ${r.work_type} / #${r.id}`).join('\n'))}</pre></details>`;
        if (importMode === 'initialize') html += `<p>整体替换 ${result.impact.old_count} 条旧台账，重建约 ${result.impact.replacement_count} 条。旧类型：${escapeHtml(JSON.stringify(result.impact.old_types))}；文件缺少旧类型：${escapeHtml(result.impact.missing_types.join('、') || '无')}。历史来源归档，已排产快照保持不动。</p>`;
        if(result.zero_hours_warning?.length)html+='<div class="alert alert-warning">'+result.zero_hours_warning.map(w=>escapeHtml(w.message)).join('<br>')+'</div><label><input type="checkbox" id="acknowledgeZeroHours">我已确认</label>';
        status.innerHTML = html;
        if (result.mode === 'append') addReconcileDownload(status, result.preview_id);
        if (result.new.length || result.conflicts.length || result.input_conflicts.length || importMode==='initialize' && result.same.length) {
            const button=document.createElement('button');button.type='button';button.className='btn btn-primary';button.textContent=importMode === 'initialize' ? '备份并确认初始化' : '应用新增及勾选覆盖';
            const validationBlocked=importMode==='initialize'&&!result.can_initialize;
            const acknowledgement=document.getElementById('acknowledgeZeroHours');
            button.disabled=validationBlocked||Boolean(acknowledgement&&!acknowledgement.checked);
            if(acknowledgement)acknowledgement.addEventListener('change',()=>button.disabled=validationBlocked||!acknowledgement.checked);
            button.onclick=applyImportPreview;status.append(button);
        }
    } catch (err) {
        status.innerHTML = '<div class="alert alert-error">导入失败: ' + escapeHtml(err.message) + '</div>';
    } finally { importBusy = false; }
}

async function applyImportPreview() {
    if (importBusy || !importPreview) return;
    const status=document.getElementById('importStatus');
    const ids=Array.from(status.querySelectorAll('[data-overwrite-id]:checked'),e=>Number(e.dataset.overwriteId));
    const choices=Object.fromEntries(Array.from(status.querySelectorAll('[data-choice-id]')).filter(e=>e.value).map(e=>[e.dataset.choiceId,e.value]));
    const initialize=importPreview.mode==='initialize';
    if (initialize && Object.keys(choices).length!==importPreview.input_conflicts.length) {showMessage('error','请先选择全部参数冲突并维护Excel，再初始化');return;}
    const acknowledgeZeroHours=Boolean(document.getElementById('acknowledgeZeroHours')?.checked);
    if(importPreview.zero_hours_warning?.length&&!acknowledgeZeroHours){showMessage('error','请先勾选“我已确认”');return;}
    importBusy=true;
    const buttons=Array.from(status.querySelectorAll('button'));buttons.forEach(b=>b.disabled=true);
    try {
        if (initialize) {
            const ready=await apiPost('/workhours/seed?prepare_only=true',{preview_id:importPreview.preview_id,overwrite_ids:ids,choices,acknowledge_missing_types:true,acknowledge_zero_hours:acknowledgeZeroHours});
            if (!await CncUI.confirm(`可恢复备份已完成：${ready.backup_path}。将整体替换 ${importPreview.impact.old_count} 条工时台账。文件缺少旧类型：${importPreview.impact.missing_types.join('、') || '无'}。已排产快照与历史来源保持。本次选择已全部核查，确认初始化？`,'确认应用工时')) return;
        } else if (ids.length && !await CncUI.confirm(`将覆盖勾选的 ${ids.length} 条本地工时，新增 ${importPreview.new.length} 条。请维护Excel，本批计划工时保持不动。`,'确认应用工时')) return;
        const result=await apiPost(initialize ? '/workhours/seed' : '/workhours/import/apply',{preview_id:importPreview.preview_id,overwrite_ids:ids,choices,confirm_initialize:initialize,acknowledge_missing_types:initialize,acknowledge_zero_hours:acknowledgeZeroHours});
        importPreview=null;status.textContent=`已导入：新增 ${result.imported} 条，覆盖 ${result.updated} 条，相同跳过 ${result.same_count} 条，保留 ${result.kept_conflicts} 个本地冲突值，未选择 ${result.unresolved_choices} 组。本批计划工时保持不动。`+(result.backup_path ? ' 备份：'+result.backup_path : '');
        currentPage=1;await loadWorkHours();
    } catch (err) { showMessage('error','导入未成功：'+err.message+'；请核查后重新预览。'); }
    finally { importBusy=false;buttons.forEach(b=>b.disabled=false); }
}

// ── Seed ──────────────────────────────────────────
async function seedFromDefault() {
    showImportDialog('initialize');
}

// ── Messages ───────────────────────────────────────
function showMessage(type, text) {
    const area = document.getElementById('msgArea');
    const cls = type === 'error' ? 'alert-error' : type === 'success' ? 'alert-success' : 'alert-info';
    area.innerHTML = `<div class="alert ${cls}">${escapeHtml(text)}</div>`;
    setTimeout(() => { area.innerHTML = ''; }, 5000);
}

// ── Confirm Dialog ─────────────────────────────────
let confirmCallback = null;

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
