/**
 * Shared API utility for frontend pages.
 */

const API_BASE = '/api';

function apiFailure(detail, fallback='请求失败') {
    const error = new Error(typeof detail === 'object' && detail ? detail.message || fallback : detail || fallback);
    if (detail && typeof detail === 'object') error.code = detail.code;
    return error;
}

async function apiGet(path) {
    const resp = await fetch(API_BASE + path);
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw apiFailure(err.detail);
    }
    return resp.json();
}

async function apiPost(path, body) {
    const resp = await fetch(API_BASE + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw apiFailure(err.detail);
    }
    return resp.json();
}

async function apiPut(path, body) {
    const resp = await fetch(API_BASE + path, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw apiFailure(err.detail);
    }
    return resp.json();
}

async function apiDelete(path) {
    const resp = await fetch(API_BASE + path, { method: 'DELETE' });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw apiFailure(err.detail);
    }
    return resp.json();
}

async function apiUpload(path, file) {
    const formData = new FormData();
    formData.append('file', file);
    const resp = await fetch(API_BASE + path, {
        method: 'POST',
        body: formData,
    });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw new Error(err.detail || 'Upload failed');
    }
    return resp.json();
}

/**
 * Format minutes into a human-readable string.
 */
function formatMinutes(mins) {
    if (mins == null || isNaN(mins)) return '-';
    mins = Math.round(mins);
    if (mins < 60) return mins + 'min';
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    return m > 0 ? `${h}h ${m}m` : `${h}h`;
}

/**
 * Escape HTML to prevent XSS.
 */
function escapeHtml(str) {
    if (str == null) return '';
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}
