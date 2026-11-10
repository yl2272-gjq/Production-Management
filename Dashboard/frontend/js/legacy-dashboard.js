/**
 * 机加车间排产看板 — 前端逻辑
 *
 * 兼容 Chrome 109+ / Firefox ESR 115+（Windows 7）
 * 使用 ES6 语法：const/let、箭头函数、模板字符串、fetch、classList
 * 允许 Optional Chaining (?.) 和 Nullish Coalescing (??)
 */

(function () {
    'use strict';

    // ════════════════════════════════════════════════════════
    // 浏览器兼容性检测
    // ════════════════════════════════════════════════════════

    if (typeof fetch === 'undefined') {
        var warn = document.getElementById('compatWarning');
        if (warn) warn.style.display = 'block';
        return; // 停止初始化
    }

    // ════════════════════════════════════════════════════════
    // DOM 引用
    // ════════════════════════════════════════════════════════

    var $ = function (id) { return document.getElementById(id); };

    var domSettingsPanel  = $('settingsPanel');
    var domSettingsToggle = $('settingsToggle');
    var domSettingsArrow  = $('settingsArrow');
    var domBackupSource   = $('backupSource');
    var domReportSource   = $('reportSource');   // ★新增：交检数据源
    var domQcSource       = $('qcSource');       // ★新增：检验数据源
    var domAutoPullTime   = $('autoPullTime');
    var domBtnSave        = $('btnSave');
    var domBtnPull        = $('btnPull');
    var domPullStatus     = $('pullStatus');
    var domSearchInput    = $('searchInput');
    var domStatusFilter   = $('statusFilter');
    var domOverviewBody   = $('overviewBody');
    var domEmptyState     = $('emptyState');
    var domLoadingState   = $('loadingState');
    var domErrorState     = $('errorState');
    var domErrorText      = $('errorText');
    var domLastUpdate     = $('lastUpdateLabel');

    // ════════════════════════════════════════════════════════
    // 状态
    // ════════════════════════════════════════════════════════

    var currentData     = [];    // 当前概览数据
    var expandedTaskId  = null;  // 当前展开的任务 ID（手风琴模式）
    var searchTimer     = null;  // 防抖计时器
    var currentPlanData = null;  // 上机计划缓存数据
    var legacySnapshotTime = '';
    var reportData      = null;  // ★新增：报工汇总数据（/api/report/legacy-summary）

    // ════════════════════════════════════════════════════════
    // 工具函数
    // ════════════════════════════════════════════════════════

    /**
     * 格式化时间显示（截取前 16 个字符，即 YYYY-MM-DD HH:MM）
     */
    function formatTime(timeStr) {
        if (!timeStr) return '—';
        return timeStr.length >= 16 ? timeStr.substring(0, 16) : timeStr;
    }

    /**
     * 获取状态显示文本
     */
    function statusLabel(status) {
        var map = { none: '未排产', partial: '部分排产', full: '已排产' };
        return map[status] || status;
    }

    /**
     * 设置界面状态：加载 / 错误 / 正常 / 空
     */
    function setUIState(state) {
        domOverviewBody.innerHTML = '';
        domEmptyState.classList.remove('visible');
        domLoadingState.classList.remove('visible');
        domErrorState.classList.remove('visible');

        switch (state) {
            case 'loading':
                domLoadingState.classList.add('visible');
                break;
            case 'error':
                domErrorState.classList.add('visible');
                break;
            case 'empty':
                domEmptyState.classList.add('visible');
                break;
            // 'normal' — 由渲染逻辑接管
        }
    }

    // ════════════════════════════════════════════════════════
    // API 调用
    // ════════════════════════════════════════════════════════

    function apiGetConfig() {
        return fetch('/api/config').then(function (r) {
            if (!r.ok) throw new Error('获取配置失败 (' + r.status + ')');
            return r.json();
        });
    }

    function apiSaveConfig(backupSource, autoPullTime) {
        return fetch('/api/config', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                backup_source: backupSource,
                auto_pull_time: autoPullTime
            })
        }).then(function (r) {
            if (!r.ok) {
                return r.json().then(function (err) {
                    throw new Error(err.detail || '保存配置失败 (' + r.status + ')');
                });
            }
            return r.json();
        });
    }

    function apiPullLatest() {
        return fetch('/api/config/pull', { method: 'POST' }).then(function (r) {
            if (!r.ok) {
                return r.json().then(function (err) {
                    throw new Error(err.detail || '拉取失败 (' + r.status + ')');
                });
            }
            return r.json();
        });
    }

    // ── ★新增：报工相关 API（交检/检验数据源配置、拉取、汇总） ──

    function apiReportConfig() {
        return fetch('/api/report/config').then(function (r) {
            if (!r.ok) throw new Error('获取报工配置失败 (' + r.status + ')');
            return r.json();
        });
    }

    function apiSaveReportConfig(reportSource, qcSource) {
        return fetch('/api/report/config', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                report_source: reportSource,
                qc_source: qcSource
            })
        }).then(function (r) {
            if (!r.ok) {
                return r.json().then(function (err) {
                    throw new Error(err.detail || '保存报工配置失败 (' + r.status + ')');
                });
            }
            return r.json();
        });
    }

    function apiPullReport() {
        return fetch('/api/report/pull', { method: 'POST' }).then(function (r) {
            if (!r.ok) {
                return r.json().then(function (err) {
                    throw new Error(err.detail || '拉取报工数据失败 (' + r.status + ')');
                });
            }
            return r.json();
        });
    }

    function apiReportSummary() {
        return fetch('/api/report/legacy-summary').then(function (r) {
            if (!r.ok) throw new Error('获取报工汇总失败 (' + r.status + ')');
            return r.json();
        });
    }

    function apiGetOverview(search, status) {
        var params = new URLSearchParams();
        if (search) params.set('search', search);
        if (status) params.set('status', status);
        var qs = params.toString();
        var url = '/api/dashboard/overview' + (qs ? '?' + qs : '');
        return fetch(url).then(function (r) {
            if (!r.ok) throw new Error('获取概览失败 (' + r.status + ')');
            return r.json();
        });
    }

    function apiGetTaskDetail(taskId) {
        return fetch('/api/dashboard/task/' + taskId).then(function (r) {
            if (!r.ok) throw new Error('获取工序明细失败 (' + r.status + ')');
            return r.json();
        });
    }

    function apiGetMachinePlan() {
        return fetch('/api/dashboard/machine-plan').then(function (r) {
            if (!r.ok) throw new Error('获取上机计划失败 (' + r.status + ')');
            return r.json();
        });
    }

    // ════════════════════════════════════════════════════════
    // 初始化：加载配置 & 概览
    // ════════════════════════════════════════════════════════

    function init() {
        // 加载配置
        if (domSettingsPanel) apiGetConfig().then(function (config) {
            domBackupSource.value = config.backup_source || '';
            domAutoPullTime.value = config.auto_pull_time || '08:00';
            legacySnapshotTime = config.last_pull_at || '';
            if (config.last_pull_at) {
                domLastUpdate.textContent = '上次更新: ' + config.last_pull_at;
            }
        }).catch(function (err) {
            console.error('加载配置失败:', err);
        });

        // 默认加载排产看板（Tab 1）
        loadOverview();
        // 同时预加载上机计划数据
        loadMachinePlan();
    }

    // ════════════════════════════════════════════════════════
    // 加载概览数据
    // ════════════════════════════════════════════════════════

    function loadOverview(silent) {
        // 静默刷新时保存滚动位置和展开状态
        var savedScrollY = silent ? window.scrollY : 0;
        var savedExpanded = silent ? expandedTaskId : null;

        if (!silent) {
            setUIState('loading');
        }

        var search = domSearchInput.value.trim();
        var status = domStatusFilter.value;

        apiGetOverview(search || null, status || null).then(function (data) {
            currentData = data;

            if (!data || data.length === 0) {
                if (!silent) setUIState('empty');
                return;
            }

            renderOverview(data);
            updateLastUpdateTime();

            // 静默刷新后恢复展开行
            if (silent && savedExpanded !== null) {
                var expandRow = document.getElementById('expand-' + savedExpanded);
                if (expandRow) {
                    expandRow.classList.add('open');
                    expandedTaskId = savedExpanded;
                    loadTaskDetail(savedExpanded);
                }
            }

            // 静默刷新后恢复滚动位置
            if (silent) {
                window.scrollTo(0, savedScrollY);
            }
        }).catch(function (err) {
            console.error('加载概览失败:', err);
            if (!silent) {
                domErrorText.textContent = err.message || '网络错误，请检查后端服务是否正常运行';
                setUIState('error');
            }
        });
    }

    // ════════════════════════════════════════════════════════
    // 渲染概览表格
    // ════════════════════════════════════════════════════════

    function renderOverview(data) {
        var html = '';

        for (var i = 0; i < data.length; i++) {
            var t = data[i];
            var statusClass = 'row-' + t.status;
            var completionDisplay = t.completion_time
                ? formatTime(t.completion_time)
                : '未排产';

            // 工序进度：scheduled_ops / total_ops
            var progressHtml = t.scheduled_ops + ' / ' + t.total_ops;

            // ── 生产进度（★新增列）：已完工工序数/工序总数+进度条。
            // 完工判定 = 该工序合格数 ≥ 工序数量；全部完工 → 整行变绿 🎉；
            // 未拉取（交检库从未成功拉取）优先显示「未拉取」；无流程卡 → 灰字「— 无流程卡」 ──
            var reportCell = buildReportProgressCell(t);
            var rowDoneClass = reportCell.done ? ' row-done' : '';

            // 今日状态
            var todayStatusHtml = '';
            if (t.today_start_ops && t.today_start_ops.length) {
                todayStatusHtml += '<span class="tag tag-start">上机:' + escHtml(t.today_start_ops.join('、')) + '</span> ';
            }
            if (t.today_processing_ops && t.today_processing_ops.length) {
                todayStatusHtml += '<span class="tag tag-processing">加工:' + escHtml(t.today_processing_ops.join('、')) + '</span> ';
            }
            if (t.today_end_ops && t.today_end_ops.length) {
                todayStatusHtml += '<span class="tag tag-end">下机:' + escHtml(t.today_end_ops.join('、')) + '</span> ';
            }
            if (!todayStatusHtml) {
                todayStatusHtml = '<span style="color:#ccc;">&mdash;</span>';
            }

            // 目标完成时间 + 剩余天数
            var deadlineHtml = '';
            if (t.deadline) {
                var deadlineDate = new Date(t.deadline);
                var today = new Date();
                today.setHours(0, 0, 0, 0);
                var daysLeft = Math.round((deadlineDate - today) / 86400000);
                var dayStr, dayColor;
                if (daysLeft > 0) {
                    dayStr = '余' + daysLeft + '天';
                    dayColor = daysLeft <= 3 ? '#ca8a04' : '#16a34a';
                } else if (daysLeft === 0) {
                    dayStr = '到期';
                    dayColor = '#d73a49';
                } else {
                    dayStr = '超' + Math.abs(daysLeft) + '天';
                    dayColor = '#d73a49';
                }
                deadlineHtml = '<span style="font-weight:600;">' + escHtml(t.deadline) + '</span> <span style="font-size:0.78rem;color:' + dayColor + ';">' + dayStr + '</span>';
            } else {
                deadlineHtml = '<span style="color:#ccc;">&mdash;</span>';
            }

            html +=
                '<tr class="overview-row ' + statusClass + rowDoneClass + '" data-task-id="' + t.task_id + '">' +
                '<td>' + escHtml(t.task_no) + '</td>' +
                '<td>' + escHtml(t.drawing_no || '') + '</td>' +
                '<td>' + escHtml(t.part_name) + '</td>' +
                '<td>' + t.quantity + '</td>' +
                '<td>' + reportCell.html + '</td>' +
                '<td class="cell-progress">' + progressHtml + '</td>' +
                '<td>' + todayStatusHtml + '</td>' +
                '<td>' + deadlineHtml + '</td>' +
                '<td class="cell-completion">' + completionDisplay + '</td>' +
                '</tr>' +
                '<tr class="expand-row" id="expand-' + t.task_id + '">' +
                '<td colspan="9">' +
                '<div class="expand-cell" id="expandCell-' + t.task_id + '">' +
                '<span style="color:#999;">加载中...</span>' +
                '</div>' +
                '</td>' +
                '</tr>';
        }

        domOverviewBody.innerHTML = html;
        domLoadingState.classList.remove('visible');
        domEmptyState.classList.remove('visible');
        domErrorState.classList.remove('visible');

        // 绑定行点击事件
        bindRowClicks();
    }

    // ════════════════════════════════════════════════════════
    // 行点击：展开 / 收起
    // ════════════════════════════════════════════════════════

    function bindRowClicks() {
        var rows = domOverviewBody.querySelectorAll('.overview-row');
        for (var i = 0; i < rows.length; i++) {
            rows[i].addEventListener('click', function () {
                var taskId = parseInt(this.getAttribute('data-task-id'), 10);
                toggleExpand(taskId);
            });
        }
    }

    function toggleExpand(taskId) {
        var expandRow = $('expand-' + taskId);

        // 如果点击的是当前已展开的行 → 收起
        if (expandedTaskId === taskId) {
            collapseRow(taskId);
            return;
        }

        // 先收起之前展开的行
        if (expandedTaskId !== null) {
            collapseRow(expandedTaskId);
        }

        // 展开当前行
        expandRow.classList.add('open');
        expandedTaskId = taskId;

        // 加载工序明细
        loadTaskDetail(taskId);
    }

    function collapseRow(taskId) {
        var expandRow = $('expand-' + taskId);
        if (expandRow) {
            expandRow.classList.remove('open');
        }
        if (expandedTaskId === taskId) {
            expandedTaskId = null;
        }
    }

    // ════════════════════════════════════════════════════════
    // 加载并渲染工序明细
    // ════════════════════════════════════════════════════════

    function loadTaskDetail(taskId) {
        var cell = $('expandCell-' + taskId);
        if (!cell) return;

        cell.innerHTML = '<span style="color:#999;">加载中...</span>';

        apiGetTaskDetail(taskId).then(function (detail) {
            cell.innerHTML = renderSubTable(detail.operations);
        }).catch(function (err) {
            cell.innerHTML = '<span style="color:#e74c3c;">加载失败: ' + escHtml(err.message) + '</span>';
        });
    }

    function renderSubTable(operations) {
        if (!operations || operations.length === 0) {
            return '<span style="color:#999;">无工序数据</span>';
        }

        var html = '<table class="sub-table"><thead><tr>' +
            '<th>工序号</th>' +
            '<th>工序内容</th>' +
            '<th>工种</th>' +
            '<th>设备</th>' +
            '<th>开始时间</th>' +
            '<th>结束时间</th>' +
            '<th>数量</th>' +
            '<th>交检数 （历史快照）</th>' +
            '<th>合格数 （历史快照）</th>' +
            '<th>检验状态 （历史快照）</th>' +
            '<th>状态</th>' +
            '<th>日产出</th>' +
            '</tr></thead><tbody>';

        for (var i = 0; i < operations.length; i++) {
            var op = operations[i];

            // 日产出样式
            var dailyClass = 'sub-daily-capacity';
            if (op.daily_output === '未排产') {
                dailyClass = 'sub-unscheduled';
            } else if (op.daily_output === '当天完成') {
                dailyClass = 'sub-same-day';
            } else if (op.daily_output === '次日完成') {
                dailyClass = 'sub-next-day';
            }

            // 状态
            var statusHtml = '';
            if (op.op_status && op.op_status.length) {
                for (var si = 0; si < op.op_status.length; si++) {
                    var cls = '';
                    if (op.op_status[si] === '今天上机') cls = 'tag tag-start';
                    else if (op.op_status[si] === '正在加工') cls = 'tag tag-processing';
                    else if (op.op_status[si] === '今天下机') cls = 'tag tag-end';
                    statusHtml += '<span class="' + cls + '">' + op.op_status[si] + '</span> ';
                }
            } else {
                statusHtml = '<span style="color:#ccc;">&mdash;</span>';
            }

            // ── 交检数 / 合格数 / 检验状态（★新增三列） ──
            var reportOpCells = buildReportOpCells(expandedTaskId, op);
            var submitCell = reportOpCells.submit;
            var qualCell = reportOpCells.qual;
            var inspectCell = reportOpCells.inspect;

            html += '<tr>' +
                '<td>' + escHtml(op.op_no) + '</td>' +
                '<td>' + escHtml(op.op_content || '') + '</td>' +
                '<td>' + escHtml(op.work_type || '') + '</td>' +
                '<td>' + escHtml(op.machine_no || '') + '</td>' +
                '<td>' + formatTime(op.start_time) + '</td>' +
                '<td>' + formatTime(op.end_time) + '</td>' +
                '<td>' + (op.quantity != null ? op.quantity : '') + '</td>' +
                '<td>' + submitCell + '</td>' +
                '<td>' + qualCell + '</td>' +
                '<td>' + inspectCell + '</td>' +
                '<td>' + statusHtml + '</td>' +
                '<td class="' + dailyClass + '">' + escHtml(op.daily_output || '') + '</td>' +
                '</tr>';
        }

        html += '</tbody></table>';
        return html;
    }

    // ════════════════════════════════════════════════════════
    // 报工改造（Task 3 只做加法）：生产进度 / 交检数 / 合格数 / 检验状态
    // ════════════════════════════════════════════════════════

    /**
     * 概览表「生产进度」单元格（★新增列）
     *
     * 显示优先级（裁决 R1）：
     * 1. 交检库从未成功拉取 → 灰字「未拉取」
     * 2. task_id 不在交检库 op_mapping → 灰字「— 无流程卡」
     * 3. 已完工工序数 / 工序总数 + 绿色进度条（全部完工 → 🎉，整行变绿）
     * 完工判定 = 该工序合格数 ≥ 工序数量（与子表检验状态一致）
     */
    function buildReportProgressCell(t) {
        var task = reportData && reportData.tasks ? reportData.tasks[String(t.task_id)] : null;

        if (!reportData || !reportData.report || !reportData.report.pulled) {
            return { html: '<span class="report-none">未拉取</span>', done: false };
        }
        if (!task || !task.has_card) {
            return { html: '<span class="report-none">— 无流程卡</span>', done: false };
        }

        if (!reportData.quality || !reportData.quality.pulled) {
            return {html:'<span class="report-none">检验数据未接入 / 读取失败</span>',done:false};
        }
        var finished = task.finished_ops || 0;
        var total = task.total_ops || 0;
        var pct = total ? Math.round(finished / total * 100) : 0;
        var full = total > 0 && finished >= total;

        var html =
            '<span class="cell-report"><span class="report-bar"><span style="display:block;width:' + pct + '%"></span></span>' +
            '<span class="report-text' + (full ? ' full' : '') + '">' +
            finished + ' / ' + total + ' 工序' + (full ? ' 🎉' : '') + '</span></span>';
        return { html: html, done: full };
    }

    /**
     * 子表「交检数 / 合格数 / 检验状态」三个单元格（★新增列）
     *
     * - 无流程卡任务：三列恒显示 0/N、未开始（灰）
     * - 已拉取且工序有映射：迷你进度条 + X/N（N = 工序数量，满变绿）
     * - 已拉取但工序无映射：灰「—」
     * - 未拉取：灰「未拉取」
     * 检验状态（裁决 R2）：未开始 = 交检/检验均无有效记录；
     * 进行中 = 有任一记录且合格数 < 工序数量；已完成 = 合格数 ≥ 工序数量。
     */
    function buildReportOpCells(taskId, op) {
        var task = reportData && reportData.tasks ? reportData.tasks[String(taskId)] : null;
        var opData = task && task.ops ? task.ops[String(op.op_no)] : null;
        var qty = op.quantity != null ? op.quantity : (opData && opData.qty != null ? opData.qty : 0);

        var none = function (text) { return '<span style="color:#ccc;">' + text + '</span>'; };

        // 未拉取优先于无流程卡（裁决 R1）：交检库从未成功拉取时统一显示「未拉取」
        if (!reportData || !reportData.report || !reportData.report.pulled) {
            return { submit: none('未拉取'), qual: none('未拉取'), inspect: none('未拉取') };
        }

        // 无流程卡任务：恒 0/N、未开始（灰）
        if (!task || !task.has_card) {
            return {
                submit: none('0 / ' + qty),
                qual: none('0 / ' + qty),
                inspect: '<span class="inspect-none">未开始</span>'
            };
        }

        if (!opData || !opData.mapped) {
            return { submit: none('—'), qual: none('—'), inspect: none('—') };
        }

        // 交检数：迷你进度条 + X/N
        var rq = opData.submitted || 0;
        var rpct = qty ? Math.round(rq / qty * 100) : 0;
        var rfull = rq >= qty;
        var submitHtml =
            '<span class="sub-report"><span class="sr-bar"><span style="display:block;width:' + Math.min(100, rpct) + '%"></span></span>' +
            '<span class="sr-text' + (rfull ? ' full' : '') + '">' + rq + ' / ' + qty + '</span></span>';

        if (!reportData.quality || !reportData.quality.pulled || opData.qualified == null) {
            return {submit:submitHtml,qual:none('检验数据未接入 / 读取失败'),inspect:none('未知')};
        }
        // 合格数：同款迷你进度条 + X/N（合格满变绿）
        var qq = opData.qualified || 0;
        var qpct = qty ? Math.round(qq / qty * 100) : 0;
        var qfull = qq >= qty;
        var qualHtml =
            '<span class="sub-report"><span class="sr-bar"><span style="display:block;width:' + Math.min(100, qpct) + '%"></span></span>' +
            '<span class="sr-text' + (qfull ? ' full' : '') + '">' + qq + ' / ' + qty + '</span></span>';

        // 检验状态：未开始（灰）/ 进行中（橙）/ 已完成（绿）
        var inspected = opData.inspected || 0;
        var statusCls, statusLabel;
        if (qq >= qty) {
            statusCls = 'inspect-done';
            statusLabel = '已完成';
        } else if (rq > 0 || inspected > 0) {
            statusCls = 'inspect-progress';
            statusLabel = '进行中';
        } else {
            statusCls = 'inspect-none';
            statusLabel = '未开始';
        }

        return {
            submit: submitHtml,
            qual: qualHtml,
            inspect: '<span class="' + statusCls + '">' + statusLabel + '</span>'
        };
    }

    /**
     * ★新增：保存设置（排产两配置走既有接口 + 报工两路径走新接口）
     */
    function saveSettingsAll() {
        var source = domBackupSource.value.trim();
        var time = domAutoPullTime.value;
        var reportSource = domReportSource.value.trim();
        var qcSource = domQcSource.value.trim();

        domBtnSave.disabled = true;
        domPullStatus.textContent = '保存中...';

        Promise.all([
            apiSaveConfig(source, time),
            apiSaveReportConfig(reportSource, qcSource)
        ]).then(function (results) {
            domPullStatus.textContent = '✓ 设置已保存';
            var config = results[0];
            legacySnapshotTime = config.last_pull_at || '';
            if (config.last_pull_at) {
                domLastUpdate.textContent = '上次更新: ' + config.last_pull_at;
            }
        }).catch(function (err) {
            domPullStatus.textContent = '✗ ' + err.message;
        }).finally(function () {
            domBtnSave.disabled = false;
        });
    }

    /**
     * ★新增：手动拉取一次拉三库（排产备份 + 交检库 + 检验库）。
     * 三库各自校验、原子替换，任一失败不影响其他库（后端各自独立处理）。
     */
    function manualPullAll() {
        domBtnPull.disabled = true;
        domPullStatus.textContent = '正在拉取...';

        Promise.allSettled([apiPullLatest(), apiPullReport()]).then(function (results) {
            var sched = results[0].status === 'fulfilled' ? results[0].value : null;
            var rep = results[1].status === 'fulfilled' ? results[1].value : null;

            var okParts = [];
            var errParts = [];
            var schedErr = results[0].status === 'rejected' ? results[0].reason.message
                : (sched && sched.error);
            if (sched && sched.filename) {
                okParts.push('排产备份 ' + sched.filename);
            } else {
                errParts.push('排产备份：' + (schedErr || '拉取失败'));
            }
            if (rep && rep.report && rep.report.ok) {
                okParts.push('交检数据');
            } else {
                errParts.push('交检数据：' + ((rep && rep.report && rep.report.error) || '拉取失败'));
            }
            if (rep && rep.quality && rep.quality.ok) {
                okParts.push('检验数据');
            } else {
                errParts.push('检验数据：' + ((rep && rep.quality && rep.quality.error) || '拉取失败'));
            }

            if (!errParts.length) {
                domPullStatus.textContent = '✓ 拉取成功：' + okParts.join(' + ') + '（3 个文件）';
            } else {
                domPullStatus.textContent = '✗ ' + errParts.join('；') + (okParts.length ? '（' + okParts.join(' + ') + ' 已更新）' : '');
            }

            var pulledAt = (sched && sched.pulled_at) || (rep && rep.pulled_at);
            if (pulledAt) {
                domLastUpdate.textContent = '上次更新: ' + pulledAt;
            }

            // 刷新报工汇总与概览（把新拉到的数据填进新增列）
            apiReportSummary().then(function (summary) {
                reportData = summary;
                loadOverview();
            }).catch(function (err) {
                console.error('刷新报工汇总失败:', err);
            });
        }).finally(function () {
            domBtnPull.disabled = false;
        });
    }

    /**
     * ★新增：初始化报工配置与汇总数据。
     * 汇总到达后静默重渲染，把交检/合格数据填进新增列。
     */
    function initReportData() {
        if (domSettingsPanel) apiReportConfig().then(function (config) {
            domReportSource.value = config.report_source || '';
            domQcSource.value = config.qc_source || '';
        }).catch(function (err) {
            console.error('加载报工配置失败:', err);
        });

        apiReportSummary().then(function (summary) {
            reportData = summary;
            loadOverview(true);
        }).catch(function (err) {
            console.error('加载报工汇总失败:', err);
        });
    }

    // ════════════════════════════════════════════════════════
    // Tab 切换
    // ════════════════════════════════════════════════════════

    function switchTab(tabName) {
        // 更新按钮状态
        var buttons = document.querySelectorAll('.tab-btn');
        for (var i = 0; i < buttons.length; i++) {
            buttons[i].classList.remove('active');
            if (buttons[i].getAttribute('data-tab') === tabName) {
                buttons[i].classList.add('active');
            }
        }

        // 切换面板
        var panels = document.querySelectorAll('.tab-panel');
        for (var j = 0; j < panels.length; j++) {
            panels[j].classList.remove('active');
        }
        document.getElementById('tab-' + tabName).classList.add('active');

        // 控制设置面板和操作栏显示（Tab 1 显示，Tab 2 隐藏）
        var toolbarEls = document.querySelectorAll('.settings, .toolbar');
        for (var k = 0; k < toolbarEls.length; k++) {
            toolbarEls[k].style.display = (tabName === 'machinePlan') ? 'none' : '';
        }

        // 切换到上机计划时加载数据（如果缓存为空）
        if (tabName === 'machinePlan' && !currentPlanData) {
            loadMachinePlan();
        }
    }

    // ════════════════════════════════════════════════════════
    // 上机计划：加载
    // ════════════════════════════════════════════════════════

    function loadMachinePlan(silent) {
        var planLoading = document.getElementById('planLoadingState');
        var planEmpty = document.getElementById('planEmptyState');
        var planError = document.getElementById('planErrorState');
        var planGrid = document.getElementById('machineGrid');

        // 静默刷新时保存各列滚动位置
        var savedScrolls = {};
        if (silent) {
            var lists = planGrid.querySelectorAll('.day-card-list');
            for (var si = 0; si < lists.length; si++) {
                savedScrolls[si] = lists[si].scrollTop;
            }
        }

        // 非静默刷新才显示加载态和清空网格
        if (!silent) {
            planLoading.classList.add('visible');
            planEmpty.classList.remove('visible');
            planError.classList.remove('visible');
            planGrid.innerHTML = '';
        }

        apiGetMachinePlan().then(function (data) {
            currentPlanData = data;
            planLoading.classList.remove('visible');

            // 检查是否所有组都为空
            var hasData = false;
            var groups = data.groups;
            for (var d = 0; d < data.date_range.length; d++) {
                var date = data.date_range[d];
                if (groups[date] && groups[date].length > 0) {
                    hasData = true;
                    break;
                }
            }

            if (!hasData) {
                if (!silent) planEmpty.classList.add('visible');
                return;
            }

            renderMachinePlan(data);
            updatePlanLastUpdate();

            // 静默刷新后恢复各列滚动位置
            if (silent) {
                var newLists = planGrid.querySelectorAll('.day-card-list');
                for (var ri = 0; ri < newLists.length; ri++) {
                    if (savedScrolls[ri] !== undefined) {
                        newLists[ri].scrollTop = savedScrolls[ri];
                    }
                }
            }
        }).catch(function (err) {
            console.error('加载上机计划失败:', err);
            planLoading.classList.remove('visible');
            planGrid.innerHTML = '';
            if (!silent) {
                document.getElementById('planErrorText').textContent = err.message || '网络错误';
                planError.classList.add('visible');
            }
        });
    }

    // ════════════════════════════════════════════════════════
    // 上机计划：渲染8列日历
    // ════════════════════════════════════════════════════════

    function renderMachinePlan(data) {
        var grid = document.getElementById('machineGrid');
        var html = '';

        // 更新日期范围显示
        var dateRangeEl = document.getElementById('planDateRange');
        if (dateRangeEl) {
            var firstDate = data.date_range[0];
            var lastDate = data.date_range[data.date_range.length - 1];
            dateRangeEl.textContent = firstDate + ' ~ ' + lastDate;
        }

        for (var i = 0; i < data.date_range.length; i++) {
            var date = data.date_range[i];
            var items = data.groups[date] || [];
            var isToday = (date === data.today);
            var restLabel = (data.rest_days && data.rest_days[date]) || null;

            html += '<div class="day-column' + (isToday ? ' today' : '') + '">';
            html += renderDayHeader(date, isToday);
            html += '<div class="day-card-list">';

            if (restLabel) {
                html += '<div class="day-rest">' + escHtml(restLabel) + '</div>';
            } else if (items.length === 0) {
                html += '<div style="text-align:center;color:#ccc;padding:20px 0;font-size:0.75rem;">无计划</div>';
            } else {
                for (var j = 0; j < items.length; j++) {
                    html += renderPlanCard(items[j]);
                }
            }

            html += '</div></div>';
        }

        grid.innerHTML = html;
    }

    function renderDayHeader(dateStr, isToday) {
        // 解析日期获取星期
        var parts = dateStr.split('-');
        var d = new Date(parseInt(parts[0], 10), parseInt(parts[1], 10) - 1, parseInt(parts[2], 10));
        var weekdays = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
        var weekday = weekdays[d.getDay()];

        // 显示格式：MM/DD
        var shortDate = parseInt(parts[1], 10) + '/' + parseInt(parts[2], 10);

        var label = isToday ? '今天' : '';
        return '<div class="day-header">' +
            '<div class="day-date">' + shortDate + ' ' + label + '</div>' +
            '<div class="day-weekday">' + weekday + '</div>' +
            '</div>';
    }

    function renderPlanCard(op) {
        return '<div class="plan-card">' +
            '<div class="pc-row">' +
            '<span class="pc-task-no">' + escHtml(op.task_no) + '</span>' +
            '<span class="pc-qty">x' + op.quantity + '</span>' +
            '</div>' +
            '<div class="pc-drawing">' + escHtml(op.drawing_no || '') + '</div>' +
            '<div class="pc-part">' + escHtml(op.part_name) + '</div>' +
            '<div class="pc-op">' + escHtml(op.op_no) + '. ' + escHtml(op.op_content || '') + '</div>' +
            '<div class="pc-machine">' + escHtml(op.machine_no || '') + '</div>' +
            '</div>';
    }

    function updatePlanLastUpdate() {
        var el = document.getElementById('planLastUpdate');
        if (el) el.textContent = '历史排产快照采集时间: ' + (legacySnapshotTime || '未知，请核查备份来源');
    }

    // ════════════════════════════════════════════════════════
    // 设置操作
    // ════════════════════════════════════════════════════════

    function saveSettings() {
        var source = domBackupSource.value.trim();
        var time = domAutoPullTime.value;

        domBtnSave.disabled = true;
        domPullStatus.textContent = '保存中...';

        apiSaveConfig(source, time).then(function (config) {
            domPullStatus.textContent = '✓ 设置已保存';
            legacySnapshotTime = config.last_pull_at || '';
            if (config.last_pull_at) {
                domLastUpdate.textContent = '上次更新: ' + config.last_pull_at;
            }
        }).catch(function (err) {
            domPullStatus.textContent = '✗ ' + err.message;
        }).finally(function () {
            domBtnSave.disabled = false;
        });
    }

    function manualPull() {
        domBtnPull.disabled = true;
        domPullStatus.textContent = '正在拉取...';

        apiPullLatest().then(function (result) {
            domPullStatus.textContent = '✓ 拉取成功: ' + result.filename;
            domLastUpdate.textContent = '上次更新: ' + result.pulled_at;
            // 刷新概览数据
            loadOverview();
        }).catch(function (err) {
            domPullStatus.textContent = '✗ ' + err.message;
        }).finally(function () {
            domBtnPull.disabled = false;
        });
    }

    // ════════════════════════════════════════════════════════
    // 搜索 & 筛选（300ms 防抖）
    // ════════════════════════════════════════════════════════

    function onSearchChange() {
        if (searchTimer) clearTimeout(searchTimer);
        searchTimer = setTimeout(function () {
            expandedTaskId = null;  // 搜索后清空展开状态
            loadOverview();
        }, 300);
    }

    function onStatusFilterChange() {
        expandedTaskId = null;
        loadOverview();
    }

    // ════════════════════════════════════════════════════════
    // 设置面板折叠
    // ════════════════════════════════════════════════════════

    function toggleSettings() {
        domSettingsPanel.classList.toggle('open');
    }

    // ════════════════════════════════════════════════════════
    // 上次更新时间
    // ════════════════════════════════════════════════════════

    function updateLastUpdateTime() {
        var el = domLastUpdate;
        if (el) el.textContent = '历史排产快照采集时间: ' + (legacySnapshotTime || '未知，请核查备份来源');
    }

    // ════════════════════════════════════════════════════════
    // HTML 转义
    // ════════════════════════════════════════════════════════

    function escHtml(str) {
        if (!str) return '';
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    // ════════════════════════════════════════════════════════
    // 事件绑定
    // ════════════════════════════════════════════════════════

    if (domSettingsToggle) domSettingsToggle.addEventListener('click', toggleSettings);
    if (domBtnSave) domBtnSave.addEventListener('click', saveSettingsAll);
    if (domBtnPull) domBtnPull.addEventListener('click', manualPullAll);
    domSearchInput.addEventListener('input', onSearchChange);
    domStatusFilter.addEventListener('change', onStatusFilterChange);

    // ESC 键退出全屏
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && document.fullscreenElement) {
            // 浏览器默认行为已处理 ESC 退出全屏，此处作为兜底
            if (document.exitFullscreen) {
                document.exitFullscreen();
            } else if (document.webkitExitFullscreen) {
                document.webkitExitFullscreen();
            } else if (document.msExitFullscreen) {
                document.msExitFullscreen();
            }
        }
    });

    // 标签按钮事件
    var tabBtns = document.querySelectorAll('.tab-btn');
    for (var bi = 0; bi < tabBtns.length; bi++) {
        tabBtns[bi].addEventListener('click', function () {
            var tabName = this.getAttribute('data-tab');
            if (tabName) switchTab(tabName);
        });
    }

    // ════════════════════════════════════════════════════════
    // 启动
    // ════════════════════════════════════════════════════════

    init();
    initReportData();

})();
