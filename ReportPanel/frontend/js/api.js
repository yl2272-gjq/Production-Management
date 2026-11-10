/**
 * API fetch 封装（扫码报工应用前端）。
 *
 * 后端契约见 backend/API.md：
 * - 业务结果一律 HTTP 200 + {"ok": bool, ...} 信封（失败带 code/message）；
 * - 唯一例外：WRONG_TEAM_MODE 返回 HTTP 403（body 仍是同一信封）；
 * - 网络层失败（断网/服务未起）抛 Error，由调用方统一提示；
 * - 非信封 JSON（404/500 的 {"detail":...} 等）按服务异常抛 Error，
 *   避免调用方拿到缺 ok 字段的对象后 toast 出 "undefined"。
 * 函数返回解析后的信封（含 403），调用方按 ok/code 分支处理。
 */
const API_BASE = '/api';

/** 校验响应体是业务信封（含 ok 布尔），否则按异常抛出。 */
function requireEnvelope(data) {
    if (data === null || typeof data !== 'object' || typeof data.ok !== 'boolean') {
        throw new Error('服务器返回异常，请重试');
    }
    return data;
}

async function apiPost(path, body, method = 'POST') {
    let resp;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
        resp = await fetch(API_BASE + path, {
            method,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {}),
            signal: controller.signal,
        });
        return requireEnvelope(await resp.json().catch(e => {
            if (e.name === 'AbortError') throw e;
            return null;
        }));
    } catch (e) {
        if (e.name === 'AbortError') throw new Error('服务器无响应，请点击“重新提交上一笔”');
        if (!resp) throw new Error('无法连接服务器，请检查网络');
        throw e;
    } finally {
        clearTimeout(timeout);
    }
}

async function apiGet(path, headers = {}) {
    let resp;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
        resp = await fetch(API_BASE + path, {headers,signal:controller.signal,cache:'no-store'});
        return requireEnvelope(await resp.json());
    } catch (e) {
        if (e.name === 'AbortError') throw new Error('读取超时，请重试');
        throw new Error('无法连接服务器，请检查网络');
    } finally {
        clearTimeout(timeout);
    }
}

/* One unresolved operation per account/scope, persisted across page reloads.
 * A lost response retains the exact request; changing its quantities is refused.
 * This is retry metadata for one online operation, never an offline submission queue. */
const mutationFlights = new Map();
function mutationKey(identity) {
    return 'scanReport.pending.v1.' + JSON.stringify([identity.username, identity.unit_code, identity.mode, identity.team_id]);
}
function apiPending(identity) {
    if (!identity) return null;
    try { return JSON.parse(sessionStorage.getItem(mutationKey(identity))) || null; }
    catch (_) { return null; }
}
function mutationUUID() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    return hex.slice(0,8)+'-'+hex.slice(8,12)+'-'+hex.slice(12,16)+'-'+hex.slice(16,20)+'-'+hex.slice(20);
}
// First-article decisions are single attempts; a lost response is resolved by scanning again.
async function apiFirstArticle(body, identity) {
    return apiPost('/first-article', {...body, request_id:mutationUUID(),
        unit_code:identity.unit_code, mode:identity.mode, team_id:identity.team_id});
}
async function apiFirstArticleVoid(body) {
    return apiPost('/first-article/void', {...body, request_id:mutationUUID()});
}
async function apiMutation(path, body, identity) {
    const scopeKeys=['unit_code','mode','team_id'];
    const validIntent=value=>value&&scopeKeys.every(k=>Object.prototype.hasOwnProperty.call(value,k))&&
        ((path==='/correct'&&value.role==='admin'&&value.unit_code===null&&value.mode===null&&typeof value.team_id==='string'&&value.team_id.length>0)||
         scopeKeys.every(k=>typeof value[k]==='string'&&value[k].length>0));
    if(!validIntent(identity)) throw new Error('登录信息不完整，请重新登录');
    const key = mutationKey(identity);
    const values = {...body}; delete values.session_id; delete values.request_id;
    let pending = apiPending(identity);
    if (pending && (pending.path !== path || JSON.stringify(pending.values) !== JSON.stringify(values))) {
        throw new Error('上一笔结果未确认，请先点击“重新提交上一笔”');
    }
    if (mutationFlights.has(key)) return mutationFlights.get(key);
    if (!pending) {
        pending = {path, values, request_id:mutationUUID(), session_id:body.session_id,
            identity:Object.fromEntries(['account_id','revision','username','role','unit_code','mode','team_id'].map(k=>[k,identity[k]]))};
        sessionStorage.setItem(key, JSON.stringify(pending));
    }
    if (pending.session_id !== body.session_id) throw new Error('原登录已结束，请点击“重新提交上一笔”核对，不会重复登记');
    if (!validIntent(pending.identity)) {
        throw new Error('上一笔提交信息不完整，请联系管理员核查（编号 '+pending.request_id+'）');
    }
    const intent=Object.fromEntries(['unit_code','mode','team_id'].map(k=>[k,pending.identity[k]]));
    const operation = apiPost(path, {...pending.values, ...intent, session_id:pending.session_id, request_id:pending.request_id})
        .then(data => {
            // A definitive authorization rejection performed no write. Unknown transport failures retain UUID.
            if (!(pending.state === 'unknown' && ['SESSION_INVALID','ACCESS_DENIED'].includes(data.code))) {
                sessionStorage.removeItem(key);
            }
            return data;
        }).catch(error => {
            pending.state = 'unknown';
            sessionStorage.setItem(key,JSON.stringify(pending));
            throw error;
        }).finally(() => mutationFlights.delete(key));
    mutationFlights.set(key, operation);
    return operation;
}
async function apiRetryPending(identity) {
    const pending = apiPending(identity);
    if (!pending) throw new Error('没有待确认的提交');
    if (pending.session_id !== identity.session_id) {
        if (!pending.identity) throw new Error('上一笔提交信息不完整，请联系管理员核查（编号 '+pending.request_id+'）');
        const checked = await apiPost('/requests/status', {session_id:identity.session_id,
            request_id:pending.request_id,identity:pending.identity,original_session_id:pending.session_id});
        if (!checked.ok) return checked;
        if (checked.state === 'saved') {
            sessionStorage.removeItem(mutationKey(identity));
            return checked.result;
        }
        if (checked.state === 'not_saved') {
            sessionStorage.removeItem(mutationKey(identity));
            return {ok:false,code:'NOT_SAVED',message:checked.message};
        }
        if (checked.state === 'reconciled') {
            sessionStorage.removeItem(mutationKey(identity));
            return {ok:false,code:'MANUALLY_RECONCILED',message:checked.message};
        }
        throw new Error(checked.message || '仍无法确认上一笔是否已保存，请稍后重试');
    }
    return apiMutation(pending.path, {...pending.values, session_id:identity.session_id}, identity);
}
