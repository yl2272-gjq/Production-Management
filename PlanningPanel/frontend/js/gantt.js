/**
 * Resource Gantt chart — pure SVG, zero dependencies.
 *
 * Y-axis: grouped by machine type (CNC / 铣床 / 钻床) with color-coded dividers.
 * X-axis: calendar time (Day / Week / Month view switch).
 * Each assigned op is a coloured bar inside its machine row.
 * Drag bars horizontally to reschedule, click to jump to table row.
 * Scheduling conflicts highlighted in red with summary panel.
 */

// ── Layout ────────────────────────────────────────
const ROW_HEIGHT    = 40;
const LABEL_WIDTH   = 130;
const HEADER_HEIGHT = 56;
const MONTH_ROW_H   = 24;
const TOP_OFFSET    = MONTH_ROW_H + HEADER_HEIGHT;
const BAR_CORNER    = 4;
const BAR_VPAD      = 6;
const BAR_FULL_H    = ROW_HEIGHT - 2 * BAR_VPAD;
const MIN_BAR_W     = 2;
const VIEW_PX       = { Day: 320, Week: 100, Month: 22 };
const GROUP_GAP     = 20;

const GROUP_STYLES = {
    'CNC':  { label: 'CNC 加工中心', bgColor: '#ffffff', slotBg: '#ffffff',
              labelColor: '#1e40af', dividerColor: '#bfdbfe', textColor: '#2563eb' },
    '铣床': { label: '铣床',         bgColor: '#f0faf0', slotBg: '#f6fdf6',
              labelColor: '#166534', dividerColor: '#bbf7d0', textColor: '#16a34a' },
    '钻床': { label: '钻床',         bgColor: '#fff8f0', slotBg: '#fffaf5',
              labelColor: '#9a3412', dividerColor: '#fed7aa', textColor: '#ea580c' },
};

let ganttCurrentView = 'Day';
let ganttDayPx = VIEW_PX['Day'];
let lastConflictMap = new Map();
let lastGanttSignature = null;

// Dynamic machine layout
let ALL_MACHINES = [];
let MACHINE_GROUPS = [];
let MACHINE_ROW_INDEX = {};

// ── Machine Layout ──────────────────────────────────
function initMachineLayout() {
    ALL_MACHINES = (typeof MACHINE_LIST !== 'undefined' && MACHINE_LIST.length) ? MACHINE_LIST : [];
    if (!ALL_MACHINES.length) {
        ALL_MACHINES = Array.from({length: 36}, (_, i) => ({
            machine_no: `CNC-${String(i+1).padStart(2, '0')}`,
            machine_type: 'CNC',
            display_order: i+1,
        }));
    }

    MACHINE_GROUPS = [];
    const groupMap = {};
    for (const m of ALL_MACHINES) {
        if (!groupMap[m.machine_type]) groupMap[m.machine_type] = [];
        groupMap[m.machine_type].push(m);
    }
    const typeOrder = ['CNC', '铣床', '钻床'];
    for (const type of typeOrder) {
        if (groupMap[type] && groupMap[type].length) {
            MACHINE_GROUPS.push({
                type: type,
                label: (GROUP_STYLES[type] || GROUP_STYLES['CNC']).label,
                bgColor: (GROUP_STYLES[type] || GROUP_STYLES['CNC']).bgColor,
                slotBg: (GROUP_STYLES[type] || GROUP_STYLES['CNC']).slotBg,
                machines: groupMap[type],
            });
        }
    }

    MACHINE_ROW_INDEX = {};
    let row = 0;
    for (const group of MACHINE_GROUPS) {
        row++; // divider row
        for (const m of group.machines) {
            MACHINE_ROW_INDEX[m.machine_no] = row;
            row++;
        }
    }
}

function getTotalMachineRows() {
    let total = 0;
    for (const g of MACHINE_GROUPS) {
        total += 1 + g.machines.length;
    }
    return total;
}

function machineRowIndex(machineNo) {
    const idx = MACHINE_ROW_INDEX[machineNo];
    return (idx !== undefined) ? idx : -1;
}

// ── Date helpers ───────────────────────────────────
function toEpochMinutes(dtStr) {
    if (!dtStr || typeof dtStr !== 'string') return null;
    const m = dtStr.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
    if (!m) return null;
    const d = new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]);
    return isNaN(d.getTime()) ? null : Math.floor(d.getTime() / 60000);
}

function parseDate(str) {
    const m = str.match(/^(\d{4})-(\d{2})-(\d{2})/);
    return m ? new Date(+m[1], +m[2] - 1, +m[3]) : null;
}

function parseDateTime(str) {
    if (!str || typeof str !== 'string') return null;
    const m = str.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
    if (!m) return null;
    const d = new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]);
    return isNaN(d.getTime()) ? null : d;
}

function addDays(d, n) { const r = new Date(d); r.setDate(r.getDate() + n); return r; }
function daysBetween(a, b) { return Math.round((b - a) / 86400000); }
function getX(date, origin) { return (date - origin) / 86400000 * ganttDayPx; }

// ── Color ──────────────────────────────────────────
const BASE_PALETTE = [
    '#2563eb','#dc2626','#16a34a','#ca8a04','#9333ea',
    '#0891b2','#db2777','#65a30d','#ea580c','#4f46e5',
    '#059669','#c026d3','#0284c7','#a21caf','#b45309',
    '#0d9488','#be123c','#6366f1','#15803d','#b91c1c',
    '#7c3aed','#0369a1','#9a3412','#4d7c0f',
];

const _colorMap = {};
let _colorNext = 0;

function getPartColor(taskNo, drawingNo) {
    const key = (taskNo || '?') + '||' + (drawingNo || '?');
    if (_colorMap[key]) return _colorMap[key];
    let color;
    if (_colorNext < BASE_PALETTE.length) {
        color = BASE_PALETTE[_colorNext];
    } else {
        const hue = ((_colorNext - BASE_PALETTE.length) * 137.508) % 360;
        color = `hsl(${hue.toFixed(1)}, 58%, 46%)`;
    }
    _colorMap[key] = color;
    _colorNext++;
    return color;
}

// ── Conflict detection ─────────────────────────────
function detectConflicts(ops) {
    const conflicts = new Map();
    const assigned = ops.filter(o => (!o.lifecycle_state || o.lifecycle_state === 'current') && o.plan_status !== 'hold' && o.machine_no && o.start_time && o.end_time);
    if (assigned.length < 2) return conflicts;

    const em = {};
    for (const o of assigned) {
        const s = toEpochMinutes(o.start_time), e = toEpochMinutes(o.end_time);
        if (s !== null && e !== null) em[o.id] = { start: s, end: e };
    }

    // Machine overlap (all types)
    const byMachine = {};
    for (const o of assigned) {
        (byMachine[o.machine_no] = byMachine[o.machine_no] || []).push(o);
    }
    for (const [, machineOps] of Object.entries(byMachine)) {
        for (let i = 0; i < machineOps.length; i++) {
            const a = machineOps[i], ta = em[a.id]; if (!ta) continue;
            for (let j = i + 1; j < machineOps.length; j++) {
                const b = machineOps[j], tb = em[b.id]; if (!tb) continue;
                if (ta.start < tb.end && tb.start < ta.end) {
                    if (!conflicts.has(a.id)) {
                        conflicts.set(a.id, {
                            type: 'machine_overlap',
                            machineNo: a.machine_no,
                            self:  `${(a.part_name || a.drawing_no)}-工序${a.op_no}`,
                            other: `${(b.part_name || b.drawing_no)}-工序${b.op_no}`,
                            selfTime:  `${a.start_time}~${a.end_time}`,
                            otherTime: `${b.start_time}~${b.end_time}`,
                        });
                    }
                    if (!conflicts.has(b.id)) {
                        conflicts.set(b.id, {
                            type: 'machine_overlap',
                            machineNo: b.machine_no,
                            self:  `${(b.part_name || b.drawing_no)}-工序${b.op_no}`,
                            other: `${(a.part_name || a.drawing_no)}-工序${a.op_no}`,
                            selfTime:  `${b.start_time}~${b.end_time}`,
                            otherTime: `${a.start_time}~${a.end_time}`,
                        });
                    }
                }
            }
        }
    }

    // Card route order also applies to milling/drilling; legacy keeps its old CNC rule.
    const cncOps = assigned.filter(o => o.source_kind === 'card' || o.work_type === 'CNC');
    const byTask = {};
    for (const o of cncOps) {
        (byTask[o.task_id] = byTask[o.task_id] || []).push(o);
    }
    for (const [, seq] of Object.entries(byTask)) {
        seq.sort((a, b) => (parseInt(a.op_no) || 0) - (parseInt(b.op_no) || 0));
        let prev = null, prevNo = null;
        for (const o of seq) {
            if (prev && o.op_no !== prevNo) {
                const pe = em[prev.id], cs = em[o.id];
                if (pe && cs && cs.start < pe.end && !conflicts.has(o.id)) {
                    const pc = (prev.op_content || '').length > 12
                        ? (prev.op_content || '').substring(0, 10) + '…' : (prev.op_content || '');
                    conflicts.set(o.id, {
                        type: 'dep_violation',
                        detail: `前序 ${prev.part_name || prev.drawing_no}-工序${prev.op_no}${pc ? ' ' + pc : ''} ` +
                                `结束于 ${prev.end_time}，` +
                                `本工序开始于 ${o.start_time}`
                    });
                }
            }
            if (o.op_no !== prevNo || (em[o.id] && em[prev.id] && em[o.id].end > em[prev.id].end)) { prev = o; prevNo = o.op_no; }
        }
    }
    return conflicts;
}

// ── Data prep ──────────────────────────────────────
function prepareOps(ops) {
    const assigned = [];
    for (const o of ops) {
        if (o.plan_status === 'hold' || !o.machine_no || !o.start_time || !o.end_time) continue;
        const sd = parseDateTime(o.start_time), ed = parseDateTime(o.end_time);
        if (!sd || !ed) continue;
        assigned.push({ ...o, _sd: sd, _ed: ed, _timeInverted: ed <= sd });
    }
    // Sort: by work_type group priority, then machine_no, then start_time
    const typeOrder = {'CNC': 1, '铣床': 2, '钻床': 3};
    assigned.sort((a, b) => {
        const ta = typeOrder[a.work_type] || 9;
        const tb = typeOrder[b.work_type] || 9;
        if (ta !== tb) return ta - tb;
        const ma = a.machine_no || '', mb = b.machine_no || '';
        if (ma !== mb) return ma.localeCompare(mb);
        return a._sd - b._sd;
    });
    return assigned;
}

function computeTimeRange(assigned) {
    if (!assigned.length) return { origin: new Date(), totalDays: 7 };
    let minD = assigned[0]._sd, maxD = assigned[0]._ed;
    for (const o of assigned) {
        if (o._sd < minD) minD = o._sd;
        if (o._ed > maxD) maxD = o._ed;
    }
    const origin = addDays(minD, -1);
    return { origin, totalDays: Math.max(14, daysBetween(origin, maxD) + 3) };
}

function buildPredecessorMap(assigned) {
    // Only CNC ops have predecessor dependencies
    const cncOps = assigned.filter(o => o.work_type === 'CNC');
    const byTask = {};
    for (const o of cncOps) (byTask[o.task_id] = byTask[o.task_id] || []).push(o);
    const predMap = {};
    for (const [, seq] of Object.entries(byTask)) {
        seq.sort((a, b) => (parseInt(a.op_no) || 0) - (parseInt(b.op_no) || 0));
        let prev = null, prevNo = null;
        for (const o of seq) {
            if (prev && o.op_no !== prevNo) predMap[o.id] = prev.id;
            if (o.op_no !== prevNo) { prev = o; prevNo = o.op_no; }
        }
    }
    return predMap;
}

// ── SVG Render (4-pane frozen grid) ────────────────
function renderCustomGantt(ops, searchTerm) {
    initMachineLayout();

    const cornerEl  = document.getElementById('ganttCorner');
    const headerWrap = document.getElementById('ganttHeaderWrap');
    const labelsWrap = document.getElementById('ganttLabelsWrap');
    const bodyEl    = document.getElementById('ganttBody');
    if (!cornerEl || !headerWrap || !labelsWrap || !bodyEl) return;

    cornerEl.innerHTML = '';
    headerWrap.innerHTML = '';
    labelsWrap.innerHTML = '';
    bodyEl.innerHTML = '';

    const assigned = prepareOps(ops);
    if (!assigned.length) return;

    const predMap = buildPredecessorMap(assigned);
    const { origin, totalDays } = computeTimeRange(assigned);
    const originDay = new Date(origin); originDay.setHours(0, 0, 0, 0);

    // Build rest day lookup from global restDayData
    var restDayLookup = {};
    if (typeof restDayData !== 'undefined') {
        var dates = Object.keys(restDayData);
        for (var i = 0; i < dates.length; i++) {
            restDayLookup[dates[i]] = true;
        }
    }

    const totalRows = getTotalMachineRows();
    const gridW = totalDays * ganttDayPx;
    const bodyH = totalRows * ROW_HEIGHT + 12;
    const fullW = LABEL_WIDTH + gridW + 20;
    const fullH = TOP_OFFSET + bodyH;

    const NS = 'http://www.w3.org/2000/svg';

    function makeSvg(w, h) {
        const svg = document.createElementNS(NS, 'svg');
        svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
        svg.setAttribute('width', w);
        svg.setAttribute('height', h);
        return svg;
    }

    function el(tag, attrs, text) {
        const e = document.createElementNS(NS, tag);
        for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, String(v));
        if (text != null) e.textContent = text;
        return e;
    }

    function addArrowMarker(svg) {
        const defs = document.createElementNS(NS, 'defs');
        const marker = document.createElementNS(NS, 'marker');
        marker.id = 'arrowhead';
        marker.setAttribute('markerWidth', '8'); marker.setAttribute('markerHeight', '6');
        marker.setAttribute('refX', '8'); marker.setAttribute('refY', '3');
        marker.setAttribute('orient', 'auto');
        const poly = document.createElementNS(NS, 'polygon');
        poly.setAttribute('points', '0 0, 8 3, 0 6');
        poly.setAttribute('fill', '#666');
        marker.appendChild(poly);
        defs.appendChild(marker);
        svg.appendChild(defs);
    }

    // ═══ 1. Corner SVG ═══
    const cornerSvg = makeSvg(LABEL_WIDTH, TOP_OFFSET);
    const cg = document.createElementNS(NS, 'g');
    cg.appendChild(el('rect', { x: 0, y: 0, width: LABEL_WIDTH, height: TOP_OFFSET, fill: '#e8ecf1' }));
    cg.appendChild(el('line', { x1: LABEL_WIDTH, x2: LABEL_WIDTH, y1: 0, y2: TOP_OFFSET, stroke: '#c0c7cf', 'stroke-width': '1' }));
    cg.appendChild(el('line', { x1: 0, x2: LABEL_WIDTH, y1: TOP_OFFSET, y2: TOP_OFFSET, stroke: '#c0c7cf', 'stroke-width': '2' }));
    cornerSvg.appendChild(cg);
    cornerEl.appendChild(cornerSvg);

    // ═══ 2. Header SVG (month + day rows, full width for scroll sync) ═══
    const headerSvg = makeSvg(fullW, TOP_OFFSET);
    const hg = document.createElementNS(NS, 'g');
    hg.appendChild(el('rect', { x: 0, y: 0, width: fullW, height: TOP_OFFSET, fill: '#f0f2f5' }));
    hg.appendChild(el('rect', { x: LABEL_WIDTH, y: 0, width: gridW, height: MONTH_ROW_H, fill: '#eaecf0' }));
    hg.appendChild(el('rect', { x: LABEL_WIDTH, y: MONTH_ROW_H, width: gridW, height: HEADER_HEIGHT, fill: '#f6f8fa' }));
    hg.appendChild(el('line', { x1: LABEL_WIDTH, x2: LABEL_WIDTH, y1: 0, y2: TOP_OFFSET, stroke: '#c0c7cf', 'stroke-width': '1' }));

    let curMonth = -1;
    for (let d = 0; d <= totalDays; d++) {
        const x = LABEL_WIDTH + d * ganttDayPx;
        const dayDate = addDays(originDay, d);
        const isSun = dayDate.getDay() === 0;

        const m = dayDate.getMonth();
        if (m !== curMonth) {
            curMonth = m;
            hg.appendChild(el('text', { x: x + 4, y: 15, fill: '#586069', 'font-size': '12', 'font-weight': '600' },
                `${dayDate.getFullYear()}-${String(m + 1).padStart(2, '0')}`));
        }
        if (d < totalDays) {
            var dateStr = dayDate.getFullYear() + '-' +
                String(dayDate.getMonth() + 1).padStart(2, '0') + '-' +
                String(dayDate.getDate()).padStart(2, '0');
            var isRest = restDayLookup[dateStr] === true;

            hg.appendChild(el('text', {
                x: x + ganttDayPx / 2, y: MONTH_ROW_H + 18,
                fill: (isSun || isRest) ? '#d73a49' : '#24292e',
                'font-size': '11', 'text-anchor': 'middle'
            }, String(dayDate.getDate())));
            hg.appendChild(el('text', {
                x: x + ganttDayPx / 2, y: MONTH_ROW_H + 34,
                fill: '#8b949e', 'font-size': '10', 'text-anchor': 'middle'
            }, ['日', '一', '二', '三', '四', '五', '六'][dayDate.getDay()]));
        }
    }
    headerSvg.appendChild(hg);
    headerWrap.appendChild(headerSvg);

    // ═══ 3. Labels SVG (grouped with dividers, full height for scroll sync) ═══
    const labelsSvg = makeSvg(LABEL_WIDTH, fullH);
    const lg = document.createElementNS(NS, 'g');
    lg.appendChild(el('rect', { x: 0, y: 0, width: LABEL_WIDTH, height: fullH, fill: '#f6f8fa' }));
    lg.appendChild(el('line', { x1: LABEL_WIDTH, x2: LABEL_WIDTH, y1: 0, y2: fullH, stroke: '#c0c7cf', 'stroke-width': '1' }));

    let currentY = TOP_OFFSET;
    for (const group of MACHINE_GROUPS) {
        const style = GROUP_STYLES[group.type] || GROUP_STYLES['CNC'];

        // Divider label
        lg.appendChild(el('rect', {
            x: 0, y: currentY, width: LABEL_WIDTH, height: GROUP_GAP, fill: style.dividerColor
        }));
        lg.appendChild(el('text', {
            x: 4, y: currentY + GROUP_GAP / 2 + 5,
            fill: style.labelColor, 'font-size': '13', 'font-weight': '700'
        }, group.label));
        currentY += GROUP_GAP;

        // Machine labels
        for (const m of group.machines) {
            const hasOps = assigned.some(o => o.machine_no === m.machine_no);
            lg.appendChild(el('rect', {
                x: 0, y: currentY, width: LABEL_WIDTH, height: ROW_HEIGHT,
                fill: style.bgColor
            }));
            lg.appendChild(el('line', {
                x1: 0, x2: LABEL_WIDTH, y1: currentY, y2: currentY,
                stroke: '#e8eaed', 'stroke-width': '0.5'
            }));
            lg.appendChild(el('text', {
                x: LABEL_WIDTH - 10, y: currentY + ROW_HEIGHT / 2 + 5,
                fill: hasOps ? style.textColor : '#c0c0c0',
                'font-size': '13', 'font-weight': '600', 'text-anchor': 'end'
            }, m.machine_no));
            currentY += ROW_HEIGHT;
        }
    }
    labelsSvg.appendChild(lg);
    labelsWrap.appendChild(labelsSvg);

    // ═══ 4. Body SVG (grid lines + bars + arrows + today) ═══
    const bodySvg = makeSvg(fullW, fullH);
    addArrowMarker(bodySvg);

    // 4a. Grid background — grouped with dividers
    const gridG = document.createElementNS(NS, 'g');
    let gy = TOP_OFFSET;

    for (const group of MACHINE_GROUPS) {
        const style = GROUP_STYLES[group.type] || GROUP_STYLES['CNC'];

        // Group divider row
        gridG.appendChild(el('rect', {
            x: LABEL_WIDTH, y: gy, width: gridW + 20, height: GROUP_GAP,
            fill: style.dividerColor
        }));
        gy += GROUP_GAP;

        // Machine rows
        for (const m of group.machines) {
            gridG.appendChild(el('rect', {
                x: LABEL_WIDTH, y: gy, width: gridW + 20, height: ROW_HEIGHT,
                fill: style.slotBg
            }));
            gridG.appendChild(el('line', {
                x1: LABEL_WIDTH, x2: LABEL_WIDTH + gridW,
                y1: gy, y2: gy,
                stroke: '#e8eaed', 'stroke-width': '0.5'
            }));
            gy += ROW_HEIGHT;
        }
    }
    // Vertical day lines
    for (let d = 0; d <= totalDays; d++) {
        const x = LABEL_WIDTH + d * ganttDayPx;
        gridG.appendChild(el('line', {
            x1: x, x2: x, y1: TOP_OFFSET, y2: gy,
            stroke: d % 7 === 0 ? '#d0d7de' : '#e8eaed',
            'stroke-width': d % 7 === 0 ? '1.5' : '0.5'
        }));
    }
    // Rest day column shading
    for (var d = 0; d < totalDays; d++) {
        var dayDate = addDays(originDay, d);
        var dateStr = dayDate.getFullYear() + '-' +
            String(dayDate.getMonth() + 1).padStart(2, '0') + '-' +
            String(dayDate.getDate()).padStart(2, '0');
        if (restDayLookup[dateStr]) {
            var rx = LABEL_WIDTH + d * ganttDayPx;
            // Semi-transparent red column
            gridG.appendChild(el('rect', {
                x: rx, y: TOP_OFFSET,
                width: ganttDayPx, height: totalRows * ROW_HEIGHT,
                fill: '#ffeef0', opacity: '0.5'
            }));
            // "休" label at top of column
            gridG.appendChild(el('text', {
                x: rx + ganttDayPx / 2, y: TOP_OFFSET - 6,
                fill: '#86181d', 'font-size': '9', 'text-anchor': 'middle'
            }, '休'));
        }
    }

    // Bottom border
    gridG.appendChild(el('line', {
        x1: LABEL_WIDTH, x2: LABEL_WIDTH + gridW,
        y1: gy, y2: gy, stroke: '#d0d7de', 'stroke-width': '1'
    }));
    bodySvg.appendChild(gridG);

    // 4b. Bars
    const barG = document.createElementNS(NS, 'g');
    barG.id = 'barGroup';
    const byRow = {};
    for (const o of assigned) {
        const i = machineRowIndex(o.machine_no); if (i < 0) continue;
        (byRow[i] = byRow[i] || []).push(o);
    }
    for (const [rowIdx, rowOps] of Object.entries(byRow)) {
        const y = TOP_OFFSET + +rowIdx * ROW_HEIGHT + BAR_VPAD;
        for (const op of rowOps) {
            const x1 = LABEL_WIDTH + getX(op._sd, originDay);
            const x2 = LABEL_WIDTH + getX(op._ed, originDay);
            const barW = op._timeInverted ? 4 : Math.max(MIN_BAR_W, x2 - x1);

            const isFrozen = op.frozen === 1;
            const isConflict = lastConflictMap.has(op.id);
            const fill = op._timeInverted ? 'var(--ui-danger, #ad3434)' : isFrozen ? '#c0c0c0' : isConflict ? '#d73a49' : getPartColor(op.task_no, op.drawing_no);

            const s = (searchTerm || '').toLowerCase();
            const isSearchMatch = s && (
                (op.drawing_no || '').toLowerCase().includes(s) ||
                (op.task_no || '').toLowerCase().includes(s)
            );

            const rect = el('rect', {
                x: x1, y: y, width: barW, height: BAR_FULL_H,
                rx: BAR_CORNER, ry: BAR_CORNER, fill: fill,
                stroke: isSearchMatch ? '#ffc107' : (isConflict ? '#86181d' : (isFrozen ? '#999' : 'rgba(0,0,0,0.15)')),
                'stroke-width': isSearchMatch ? '3' : (isConflict ? '2' : '1'),
                'stroke-dasharray': isFrozen ? '4 2' : 'none',
                'class': isSearchMatch ? 'gantt-search-highlight' : ''
            });
            rect.style.cursor = isFrozen ? 'default' : 'grab';
            rect.dataset.opId = op.id;
            rect.dataset.machineNo = op.machine_no;
            rect.dataset.startTime = op.start_time;
            rect.dataset.frozen = String(op.frozen);
            if (op._timeInverted) {
                rect.classList.add('gantt-time-inverted');
                rect.appendChild(el('title', {}, '时间倒挂，发布会失败'));
            }

            if (barW > 40 || op.jj_satisfied) {
                const total = typeof formatMinutes === 'function'
                    ? formatMinutes(op.total_time) : (Math.round(op.total_time || 0) + 'min');
                const labelText = barW<=40 ? '已满足投产数' : `${op.jj_satisfied ? '已满足投产数 · ' : ''}${op.requires_source_action ? '流程卡已在 A 端撤销 · ' : ''}${op.drawing_no || ''} 工${op.op_no} ${op.op_content || ''} [${total}]`;
                const txt = el('text', {
                    x: x1 + (barW<=40 ? barW+6 : 6), y: y + BAR_FULL_H / 2 + 5,
                    fill: barW<=40 && op.jj_satisfied ? '#18583b' : op.jj_satisfied ? '#d5ffed' : isFrozen ? '#666' : '#fff',
                    'font-size': '12', 'font-weight': '500'
                }, labelText);
                txt.style.pointerEvents = 'none';
                txt.style.userSelect = 'none';
                barG.appendChild(txt);
            }
            barG.appendChild(rect);
        }
    }
    bodySvg.appendChild(barG);

    // 4c. Dependency arrows (CNC only)
    const arrowG = document.createElementNS(NS, 'g');
    for (const [opId, prevId] of Object.entries(predMap)) {
        const cur = assigned.find(o => o.id === +opId);
        const prv = assigned.find(o => o.id === prevId);
        if (!cur || !prv) continue;
        const ci = machineRowIndex(cur.machine_no), pi = machineRowIndex(prv.machine_no);
        if (ci < 0 || pi < 0) continue;
        const pex = LABEL_WIDTH + getX(prv._ed, originDay);
        const csx = LABEL_WIDTH + getX(cur._sd, originDay);
        const pmy = TOP_OFFSET + pi * ROW_HEIGHT + ROW_HEIGHT / 2;
        const cmy = TOP_OFFSET + ci * ROW_HEIGHT + ROW_HEIGHT / 2;
        const gap = 10, mx = Math.min(pex, csx) - gap;
        const d = `M${pex},${pmy} L${pex + gap},${pmy} L${mx},${pmy} L${mx},${cmy} L${csx - gap},${cmy} L${csx},${cmy}`;
        arrowG.appendChild(el('path', {
            d: d, fill: 'none', stroke: '#666', 'stroke-width': '1.2',
            'marker-end': 'url(#arrowhead)', opacity: '0.5'
        }));
    }
    bodySvg.appendChild(arrowG);

    // 4d. Today line
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const todayX = getX(today, originDay);
    if (todayX >= 0 && todayX <= gridW) {
        bodySvg.appendChild(el('line', {
            x1: LABEL_WIDTH + todayX, x2: LABEL_WIDTH + todayX,
            y1: TOP_OFFSET, y2: TOP_OFFSET + totalRows * ROW_HEIGHT,
            stroke: '#e36209', 'stroke-dasharray': '6 3', 'stroke-width': '2', opacity: '0.6'
        }));
        bodySvg.appendChild(el('text', {
            x: LABEL_WIDTH + todayX + 4, y: TOP_OFFSET - 4,
            fill: '#e36209', 'font-size': '10'
        }, '今天'));
    }

    bodyEl.appendChild(bodySvg);

    // ═══ Scroll sync: header ↔ body (H), labels ↔ body (V) ═══
    bodyEl.onscroll = function () {
        headerWrap.scrollLeft = bodyEl.scrollLeft;
        labelsWrap.scrollTop = bodyEl.scrollTop;
    };

    // Auto-scroll to today column (centre it horizontally)
    const todayD = new Date(); todayD.setHours(0, 0, 0, 0);
    const todayPx = LABEL_WIDTH + getX(todayD, originDay);
    const bodyWidth = bodyEl.clientWidth;
    if (todayPx > LABEL_WIDTH && bodyWidth > 0) {
        bodyEl.scrollLeft = Math.max(0, todayPx - bodyWidth / 2);
    }

    // ═══ Tooltip ═══
    let tooltip = document.getElementById('ganttTooltip');
    if (!tooltip) {
        tooltip = document.createElement('div');
        tooltip.id = 'ganttTooltip';
        tooltip.className = 'gantt-tooltip';
        document.body.appendChild(tooltip);
    }

    // ═══ Mouse handlers (on body SVG) ═══
    let dragOpId = null, dragMachineNo = null, dragOrigX = 0, dragStartTime = '', dragMoved = false;

    bodySvg.onmousedown = function (e) {
        const rect = e.target.closest('rect');
        if (!rect || !rect.dataset.opId || rect.dataset.frozen === '1') return;
        if (assigned.find(o=>o.id===+rect.dataset.opId)?.requires_source_action) return;
        dragOpId = +rect.dataset.opId;
        dragMachineNo = rect.dataset.machineNo;
        dragStartTime = rect.dataset.startTime;
        dragOrigX = e.clientX;
        dragMoved = false;
        rect.style.cursor = 'grabbing';
        e.preventDefault();
    };

    bodySvg.onmousemove = function (e) {
        const target = e.target.closest('rect');
        if (target && target.dataset.opId) {
            const op = assigned.find(o => o.id === +target.dataset.opId);
            if (op) {
                const total = typeof formatMinutes === 'function'
                    ? formatMinutes(op.total_time) : (op.total_time + 'min');
                const cf = lastConflictMap.has(op.id) ? ' ⚠冲突' : '';
                const wt = op.work_type || 'CNC';
                tooltip.innerHTML =
                    `<strong>${op.machine_no}</strong> <span style="font-size:11px;">(${wt})</span> ${op.part_name || op.drawing_no}<br>` +
                    `${op.drawing_no}-工序${op.op_no} ${op.op_content || ''}${cf}<br>` +
                    `${op.start_time} → ${op.end_time} (${total})${op.jj_satisfied ? '<br>已满足投产数' : ''}${op._timeInverted ? '<br><strong>时间倒挂，发布会失败</strong>' : ''}${op.requires_source_action ? '<br>流程卡已在 A 端撤销：原安排仍占位，需人工处理' : ''}`;
                tooltip.style.display = 'block';
                tooltip.style.left = (e.clientX + 16) + 'px';
                tooltip.style.top = (e.clientY - 10) + 'px';
            }
        } else {
            tooltip.style.display = 'none';
        }

        if (dragOpId === null) return;
        if (Math.abs(e.clientX - dragOrigX) < 3) return;
        dragMoved = true;
    };

    bodySvg.onmouseup = function (e) {
        if (dragOpId === null) return;
        const rect = document.querySelector(`#barGroup rect[data-op-id="${dragOpId}"]`);
        if (rect) rect.style.cursor = 'grab';

        if (dragMoved) {
            const dayShift = Math.round((e.clientX - dragOrigX) / ganttDayPx);
            if (dayShift !== 0) applyGanttDrag(dragOpId, dragMachineNo, dragStartTime, dayShift);
        } else {
            document.querySelectorAll('tr.highlight-flash').forEach(r => r.classList.remove('highlight-flash'));
            const row = document.querySelector(`tr[data-op-id="${dragOpId}"]`);
            if (row) {
                if (row.hidden && typeof setOpGroupOpen === 'function') setOpGroupOpen(row.dataset.group, true);
                row.classList.add('highlight-flash');
                row.scrollIntoView({ behavior: 'smooth', block: 'center' });
                setTimeout(() => row.classList.remove('highlight-flash'), 1800);
            }
        }
        dragOpId = null; dragMachineNo = null; dragMoved = false;
    };

    bodySvg.onmouseleave = function () {
        tooltip.style.display = 'none';
        dragOpId = null; dragMachineNo = null; dragMoved = false;
    };
}

// ── Drag → API ─────────────────────────────────────
async function applyGanttDrag(opId, machineNo, origStartTime, dayShift) {
    const m = origStartTime.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
    if (!m) return;
    const d = new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]);
    d.setDate(d.getDate() + dayShift);
    const pad = (n, w) => String(n).padStart(w, '0');
    const newStart = `${d.getFullYear()}-${pad(d.getMonth()+1,2)}-${pad(d.getDate(),2)} ${pad(d.getHours(),2)}:${pad(d.getMinutes(),2)}`;

    try {
        await apiPut(`/tasks/operations/${opId}/assign`, { machine_no: machineNo, start_time: newStart });
        if (typeof showMessage === 'function') showMessage('success', `工序已调整到 ${newStart}`);
    } catch (err) {
        if (typeof showMessage === 'function') showMessage('error', '调整失败: ' + err.message);
    }
    if (typeof loadOperations === 'function') await loadOperations();
}

// ── Public API ─────────────────────────────────────
function buildGanttSignature(assigned, searchTerm) {
    const restKeys = (typeof restDayData !== 'undefined') ? Object.keys(restDayData).sort().join(',') : '';
    const machineSig = (typeof MACHINE_LIST !== 'undefined')
        ? MACHINE_LIST.map(m => m.machine_no + ':' + m.machine_type).join(',')
        : '';
    return JSON.stringify([
        ganttCurrentView,
        searchTerm || '',
        restKeys,
        machineSig,
        assigned.map(o => [o.id, o.task_id, o.op_no, o.machine_no, o.start_time, o.end_time,
            o.work_type, o.frozen, o.task_no, o.drawing_no, o.part_name,
            o.op_content, o.total_time, o.quantity,o.requires_source_action,o.jj_satisfied]),
    ]);
}

function refreshGantt(searchTerm) {
    const ops = (typeof currentOps !== 'undefined') ? currentOps : [];
    const assigned = ops.filter(o => (!o.lifecycle_state || o.lifecycle_state === 'current') && o.machine_no && o.start_time && o.end_time);

    const toolbar = document.getElementById('ganttToolbar');
    const container = document.getElementById('ganttContainer');
    const emptyEl = document.getElementById('ganttEmpty');

    if (!assigned.length) {
        lastGanttSignature = null;
        if (emptyEl) emptyEl.style.display = 'block';
        if (toolbar) toolbar.style.display = 'none';
        if (container) container.style.display = 'none';
        if (document.getElementById('conflictSummary')) document.getElementById('conflictSummary').style.display = 'none';
        return;
    }

    // 数据未变化时跳过整图重建（视图、搜索词、休息日或设备表变化除外）
    const sig = buildGanttSignature(assigned, searchTerm);
    if (sig === lastGanttSignature) return;
    lastGanttSignature = sig;

    if (emptyEl) emptyEl.style.display = 'none';
    if (toolbar) toolbar.style.display = 'flex';
    if (container) container.style.display = 'block';

    lastConflictMap = detectConflicts(ops);
    updateGanttStats(assigned);
    renderCustomGantt(ops, searchTerm || '');
}

function switchGanttView(mode) {
    ganttCurrentView = mode;
    ganttDayPx = VIEW_PX[mode] || VIEW_PX['Week'];
    document.querySelectorAll('.gantt-view-btn').forEach(b => b.classList.toggle('active', b.dataset.view === mode));
    const searchTerm = (typeof currentSearchTerm !== 'undefined') ? currentSearchTerm : '';
    refreshGantt(searchTerm);
}

function updateGanttStats(assigned) {
    const byType = {};
    for (const o of assigned) {
        byType[o.work_type] = (byType[o.work_type] || 0) + 1;
    }
    const byMachine = new Set(assigned.map(o => o.machine_no));
    let html = `${assigned.length} 道工序已排产 / ${byMachine.size} 台设备`;
    const parts = [];
    if (byType['CNC']) parts.push(`${byType['CNC']} CNC`);
    if (byType['铣床']) parts.push(`${byType['铣床']} 铣床`);
    if (byType['钻床']) parts.push(`${byType['钻床']} 钻床`);
    if (parts.length) html += ` (${parts.join(', ')})`;
    if (lastConflictMap.size) {
        html += ` &nbsp;|&nbsp; <span style="color:#d73a49;font-weight:600;">⚠ ${lastConflictMap.size} 处冲突</span>`;
    }
    const el = document.getElementById('ganttStats'); if (el) el.innerHTML = html;

    const sumEl = document.getElementById('conflictSummary');
    if (!sumEl) return;
    if (!lastConflictMap.size) { sumEl.style.display = 'none'; return; }
    sumEl.style.display = 'block';
    const ov = [], dv = [];
    for (const [, c] of lastConflictMap.entries()) {
        if (c.type === 'machine_overlap') ov.push(c);
        else dv.push(c);
    }
    let sh = '';
    if (ov.length) {
        sh += `<div class="conflict-summary-item"><strong>🔄 同设备时间重叠 (${ov.length})</strong><ul>`;
        for (const c of ov) {
            sh += `<li><b>${escapeHtml(c.self)}</b> ↔ <b>${escapeHtml(c.other)}</b> ` +
                  `<span style="color:#586069;">在 ${escapeHtml(c.machineNo)} 上重叠</span><br>` +
                  `<span style="font-size:11px;">${escapeHtml(c.selfTime)} vs ${escapeHtml(c.otherTime)}</span></li>`;
        }
        sh += '</ul></div>';
    }
    if (dv.length) {
        sh += `<div class="conflict-summary-item"><strong>🔗 工序依赖违反 (${dv.length})</strong><ul>`;
        for (const c of dv) {
            sh += `<li>${escapeHtml(c.detail)}</li>`;
        }
        sh += '</ul></div>';
    }
    sumEl.innerHTML = sh;
}

function escapeHtml(str) {
    if (str == null) return '';
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}
