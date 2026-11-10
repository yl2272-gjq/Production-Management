/**
 * 管理员设置页；GET 以 X-CNC-Admin Header、POST/PUT 的 admin_pwd 字段承载令牌。
 * 生命周期与独立读取序号丢弃过期响应；设置写入只发送一次，不自动重发。
 */
"use strict";
let adminSession='',knownTeams=[];
let settingsEpoch=0,accountsReadRevision=0,recoveryReadRevision=0;
const settingsReadRevisions={},settingsWrites=new Map();
let lastSettingsTab='setTabAccounts',recoveryPending=false,allowRecoveryAutoSelect=false;
let editorState=null,editorSwitchPending=false;
let undoPage=0,undoTotal=0,undoSignature='',undoLoading=false,correctionFocus=null;
let undoCommittedPage=0,undoCommittedSignature='';

function setMessage(tab,text,tone='info',source='operation',readKey='') {
  const host=$('setMsg-'+tab);host.textContent=text||'';host.dataset.tone=tone;host.dataset.source=source;host.dataset.readKey=readKey;
}
function settingsContext() {return {epoch:settingsEpoch,session:adminSession};}
function settingsCurrent(ticket) {
  const identity=window.App.getSession();
  return ticket.epoch===settingsEpoch && !!ticket.session && ticket.session===adminSession && identity?.session_id===ticket.session && identity.role==='admin' && !$('setMask').classList.contains('hidden');
}
function nextSettingsRead(key) {
  const revision=key==='accounts'?++accountsReadRevision:key==='reconciliation'?++recoveryReadRevision:(settingsReadRevisions[key]||0)+1;
  settingsReadRevisions[key]=revision;return {...settingsContext(),key,revision};
}
function settingsReadCurrent(ticket) {return settingsCurrent(ticket)&&settingsReadRevisions[ticket.key]===ticket.revision;}
async function readSettings(key,tab,request,apply,done=()=>{}) {
  if(settingsWrites.has('restore'))return false;
  const ticket=nextSettingsRead(key);
  try {
    const data=await request(ticket.session);
    if(!settingsReadCurrent(ticket))return false;
    if(adminDenied(data))return false;
    if(!data.ok){setMessage(tab,'读取失败：'+(data.message||data.error||'暂时无法读取'),'error','read',key);return false;}
    const msg=$('setMsg-'+tab);
    if(msg.dataset.source==='read' && msg.dataset.readKey===key)setMessage(tab,'','info');
    await apply(data,ticket);return true;
  } catch(error) {
    if(settingsReadCurrent(ticket))setMessage(tab,'读取失败：'+error.message,'error','read',key);
    return false;
  } finally {if(settingsReadCurrent(ticket))done();}
}
async function apiPut(path,body) {return apiPost(path,body,'PUT');}
function apiAdminGet(path,credential=adminSession) {return apiGet(path,{'X-CNC-Admin':credential});}
async function settingsPost(path,body,kind='general',method='POST') {
  try{return await apiPost(path,body,method);}
  catch(error){
    const uncertain=/(服务器无响应|重新提交上一笔|无法连接|网络|Failed to fetch|fetch failed|NetworkError|network|offline|AbortError)/i.test(error.message||error.name||'');
    if(kind==='restore')throw Error('恢复结果未确认，请重新登录后查看备份恢复页');
    if(uncertain)throw Error(kind==='pull'?'采集可能仍在进行，请稍后刷新状态':'结果未确认，请刷新后查看状态');
    throw error;
  }
}
function isSettingsDenied(data) {
  return !!data && (data.code==='AUTH_FAILED'||data.code==='ACCESS_DENIED'&&String(data.message||'').includes('登录已失效'));
}
function returnToSettingsLogin(credential,message) {
  const resume=()=>{
    if(window.App.getSession()?.session_id!==credential)return;
    if(typeof busy!=='undefined'&&busy){setTimeout(resume,50);return;}
    const dialog=$('correctionDialog');if(dialog.open)dialog.close();
    window.App.relogin(message);
  };
  resume();
}
function adminDenied(data) {
  if(!isSettingsDenied(data))return false;
  const credential=adminSession;closeSettings();returnToSettingsLogin(credential,'登录已失效，请重新登录');return true;
}
function beginSettingsWrite(key) {
  const ticket={...settingsContext(),key};
  if(!settingsCurrent(ticket)||settingsWrites.has(key))return null;
  settingsWrites.set(key,ticket);
  if(key==='restore')for(const name of Object.keys(settingsReadRevisions))settingsReadRevisions[name]++;
  return ticket;
}
function finishSettingsWrite(ticket) {if(settingsWrites.get(ticket.key)===ticket)settingsWrites.delete(ticket.key);}
async function runSettingsWrite(key,button,tab,operation,controls=[]) {
  if(button.disabled)return;
  const ticket=beginSettingsWrite(key);if(!ticket)return;
  const locks=[button,...controls].map(control=>({control,disabled:control.disabled}));locks.forEach(({control})=>control.disabled=true);
  let after;
  try{after=await operation(ticket);}
  catch(error){if(settingsCurrent(ticket))setMessage(tab,error.message,'warn');}
  finally{finishSettingsWrite(ticket);locks.forEach(({control,disabled})=>control.disabled=disabled);}
  if(settingsCurrent(ticket)&&typeof after==='function')await after();
}
function writeAccepted(data,ticket,tab,failure=null) {
  if(!settingsCurrent(ticket)||adminDenied(data))return false;
  if(!data.ok){setMessage(tab,failure?failure(data):(data.message||data.error||'操作失败'),'error');return false;}
  return true;
}
function todayStr() {const d=new Date();return d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate());}

/* ================= 设置页导航 ================= */
const settingsTabs=Array.from(document.querySelectorAll('.set-nav [role=tab]'));
function selectSettingsTab(tab,focus=false,manual=true) {
  if(manual)allowRecoveryAutoSelect=false;
  lastSettingsTab=tab.id;
  settingsTabs.forEach(item=>{const selected=item===tab;item.setAttribute('aria-selected',String(selected));item.tabIndex=selected?0:-1;$(item.getAttribute('aria-controls')).hidden=!selected;});
  if(focus)tab.focus();
}
function settingsOrientation() {
  const narrow=window.matchMedia('(max-width: 899px)').matches;
  document.querySelector('.set-nav').setAttribute('aria-orientation',narrow?'horizontal':'vertical');return narrow;
}
settingsTabs.forEach((tab,index)=>{
  tab.onclick=()=>selectSettingsTab(tab);
  tab.onkeydown=event=>{
    const narrow=settingsOrientation();let next;
    if(event.key==='Home')next=0;else if(event.key==='End')next=settingsTabs.length-1;
    else if(event.key===(narrow?'ArrowRight':'ArrowDown'))next=(index+1)%settingsTabs.length;
    else if(event.key===(narrow?'ArrowLeft':'ArrowUp'))next=(index+settingsTabs.length-1)%settingsTabs.length;
    if(next!==undefined){event.preventDefault();selectSettingsTab(settingsTabs[next],true);}
  };
});
window.addEventListener('resize',settingsOrientation);settingsOrientation();
function openSettings() {
  const identity=window.App.getSession();if(!identity||identity.role!=='admin')return;
  settingsEpoch++;adminSession=identity.session_id;allowRecoveryAutoSelect=true;
  if(!$('admDate').value)$('admDate').value=todayStr();
  selectSettingsTab($(recoveryPending?'setTabRecovery':lastSettingsTab),false,false);
  $('setMask').classList.remove('hidden');loadSettingsAll();
}
function closeSettings() {
  settingsEpoch++;accountsReadRevision++;recoveryReadRevision++;adminSession='';settingsWrites.clear();editorState=null;editorSwitchPending=false;correctionFocus=null;undoLoading=false;
  $('setMask').querySelectorAll('input[autocomplete=new-password]').forEach(input=>input.value='');
  $('setMask').classList.add('hidden');$('accountList').replaceChildren();$('accountEditor').replaceChildren();$('accountEditor').classList.add('hidden');
}
function settingsKeydown(event) {
  if(event.key!=='Escape'||event.isComposing||event.defaultPrevented||$('setMask').classList.contains('hidden')||!$('loginMask').classList.contains('hidden')||document.querySelector('dialog[open]')||settingsWrites.size)return;
  event.preventDefault();closeSettings();focusScan();
}
document.addEventListener('keydown',settingsKeydown);
window.Settings={open:openSettings,close:closeSettings,notify:setMessage};

/* ================= 表格展示工具 ================= */
function setCell(row,text,className='') {
  const cell=document.createElement('td');cell.textContent=text;cell.className=className;row.appendChild(cell);return cell;
}
function setTable(host,headers) {
  const table=document.createElement('table');table.className='set-table';
  const head=document.createElement('thead'),row=document.createElement('tr'),body=document.createElement('tbody');
  headers.forEach(text=>{const cell=document.createElement('th');cell.scope='col';cell.textContent=text;row.appendChild(cell);});
  head.appendChild(row);table.append(head,body);host.appendChild(table);return body;
}
function setTag(parent,text) {
  const tag=document.createElement('span');tag.className='set-tag';tag.textContent=text;parent.appendChild(tag);
}
function setText(parent,tag,text,className='') {
  const node=document.createElement(tag);node.className=className;node.textContent=text;parent.appendChild(node);return node;
}
function setDailyBackup(state={}) {
  let text='每日备份：尚无记录';
  if(state.last_error || state.ok===false) {
    text='每日备份：失败，'+(state.last_error || '原因未知');
    if(state.next_retry_at)text+=' · 下次重试 '+fmtStamp(new Date(state.next_retry_at*1000).toLocaleString('sv-SE'));
  } else if(state.last_success_at)text='每日备份：已成功 '+fmtStamp(state.last_success_at);
  $('recoveryDaily').textContent=text;
}

/* ================= 共享盘同步 ================= */
async function loadPublicationStatus(onlyDaily=false) {
  return readSettings(onlyDaily?'daily':'publication',onlyDaily?'recovery':'publication',credential=>apiAdminGet('/admin/publication-status',credential),data=>{
    setDailyBackup(data.daily_backup);if(onlyDaily)return;
    const host=$('publicationStatus');host.replaceChildren();const body=setTable(host,['单位','状态','最近同步','失败原因','操作']);
    Object.values(data.units).forEach(state=>{
      const row=document.createElement('tr');setCell(row,unitLabel(state.unit_code));
      setCell(row,state.pending?'有新记录待同步':state.last_error?'同步失败':state.last_success_at?'已同步':'尚未同步');
      setCell(row,fmtStamp(state.last_success_at),'set-stamp');setCell(row,state.last_error||'—');
      const actions=setCell(row,'','set-row-actions'),button=document.createElement('button');button.className='btn ghost';button.textContent=state.last_error?'重新同步':'立即同步';
      button.onclick=()=>runSettingsWrite('publish-'+state.unit_code,button,'publication',async ticket=>{
        const result=await settingsPost('/admin/publish',{admin_pwd:ticket.session,unit_code:state.unit_code});
        const accepted=writeAccepted(result,ticket,'publication',d=>'同步失败，记录已保存在本机：'+(d.last_error||d.message||''));
        if(!settingsCurrent(ticket))return;
        if(accepted)setMessage('publication','已同步到共享盘','ok');return ()=>loadPublicationStatus();
      });actions.appendChild(button);body.appendChild(row);
    });
  });
}

/* ================= 备份恢复 ================= */
async function loadRecoveryPackages() {
  return readSettings('packages','recovery',credential=>apiAdminGet('/admin/recovery',credential),data=>{
    const host=$('recoveryPackages');$('recoveryDirectory').textContent='备份目录：'+data.backup_dir;host.replaceChildren();
    if(!data.packages.length)host.textContent='暂无备份';
    else {
      const body=setTable(host,['备份时间','类型','文件','操作']);
      data.packages.forEach(item=>{
        const row=document.createElement('tr'),time=fmtStamp(item.created_at);
        const type=item.filename.startsWith('daily-')?'每日':item.filename.startsWith('manual-')?'手动':item.filename.startsWith('before-restore-')?'恢复前':'其他';
        setCell(row,time,'set-stamp');setCell(row,type);setCell(row,item.filename,'set-file');
        const actions=setCell(row,''),button=document.createElement('button');button.className='btn ghost';button.textContent='恢复';
        button.onclick=async()=>{
          const context=settingsContext();
          if(button.disabled||!await CncUI.confirm('恢复到 '+time+' 的备份。恢复前会先自动备份当前数据；恢复后所有终端需重新登录，管理员核对完成前暂停新登记。','恢复到此备份')||!settingsCurrent(context))return;
          return runSettingsWrite('restore',button,'recovery',async ticket=>{
            const result=await settingsPost('/admin/recovery/restore',{admin_pwd:ticket.session,filename:item.filename},'restore');
            if(!writeAccepted(result,ticket,'recovery'))return;
            closeSettings();window.App.relogin('已恢复，请重新登录');
          });
        };actions.appendChild(button);body.appendChild(row);
      });
    }
    return loadRecoveryReconciliation();
  });
}
async function loadRecoveryReconciliation() {
  if(settingsWrites.has('recovery-close')||settingsWrites.has('recovery-reconcile'))return false;
  return readSettings('reconciliation','recovery',credential=>apiAdminGet('/admin/recovery/reconciliation',credential),result=>{
    const host=$('recoveryReconciliation'),state=result.reconciliation,draft={};
    if(host.dataset.recoveryToken===state.token)for(const id of ['recoveryUuid','recoveryClosureReason','recoveryReason']){const input=host.querySelector('#'+id);if(input)draft[id]=input.value;}
    host.replaceChildren();host.dataset.recoveryToken=state.token||'';host.hidden=!state.restored_at;
    recoveryPending=!!(state.restored_at&&state.pending);$('setRecoveryBanner').hidden=!recoveryPending;
    if(recoveryPending&&allowRecoveryAutoSelect)selectSettingsTab($('setTabRecovery'),false,false);
    allowRecoveryAutoSelect=false;if(!state.restored_at)return;
    setText(host,'h4','恢复后核对','set-subtitle');
    const safety=String(state.safety_backup||'').split(/[\\/]/).pop()||'—';
    setText(host,'p','恢复时间 '+fmtStamp(state.restored_at)+'　恢复前备份：'+safety,'set-note');
    setText(host,'p',state.pending?'核对未完成，暂停新登记、更正和共享盘同步。':'已记录核对结果。下列未确认的上一笔仍需处理。');
    const missing=state.missing_request_ids||[],gaps=state.revision_gaps||[];
    setText(host,'h5','未确认的上一笔　'+missing.length+' 笔','set-subtitle');
    if(!missing.length)setText(host,'p','无','set-note');
    else {
      const scroll=setText(host,'div','','set-table-scroll'),body=setTable(scroll,['编号','操作']);
      missing.forEach(id=>{const row=document.createElement('tr');setCell(row,id,'set-id');const cell=setCell(row,''),fill=document.createElement('button');fill.className='btn ghost';fill.textContent='填入';fill.onclick=()=>{$('recoveryUuid').value=id;$('recoveryClosureReason').focus();};cell.appendChild(fill);body.appendChild(row);});
    }
    setText(host,'h5','记录版本不一致　'+gaps.length+' 条','set-subtitle');
    if(!gaps.length)setText(host,'p','无','set-note');
    else {
      const scroll=setText(host,'div','','set-table-scroll'),body=setTable(scroll,['类别','记录编号','恢复前','备份中']);
      gaps.forEach(g=>{const row=document.createElement('tr');setCell(row,g.record_kind==='first_article'?'首件':g.channel==='qc'?'检验':'交检');setCell(row,g.record_uid,'set-id');setCell(row,'恢复前 第 '+g.live_revision+' 版');setCell(row,g.restored_revision==null?'无此记录':'备份中 第 '+g.restored_revision+' 版');body.appendChild(row);});
    }
    const uuidLabel=setText(host,'label','上一笔编号','set-label'),uuid=setText(host,'input','','set-input'),closureLabel=setText(host,'label','处理结果','set-label'),closureReason=setText(host,'input','','set-input');
    uuidLabel.htmlFor='recoveryUuid';uuid.id='recoveryUuid';uuid.type='text';closureLabel.htmlFor='recoveryClosureReason';closureReason.id='recoveryClosureReason';closureReason.type='text';
    uuid.value=draft.recoveryUuid||'';closureReason.value=draft.recoveryClosureReason||'';
    const close=setText(host,'button','记录处理结果','btn ghost');
    close.onclick=async()=>{
      if(!uuid.value.trim()||!closureReason.value.trim()){setMessage('recovery','请填写编号和处理结果','error');(!uuid.value.trim()?uuid:closureReason).focus();return;}
      const context=settingsContext();
      if(!await CncUI.confirm('记录后，原终端不再等待这笔结果，原编号不会重新提交。这不代表这笔已保存或未保存。','记录处理结果')||!settingsCurrent(context))return;
      return runSettingsWrite('recovery-close',close,'recovery',async ticket=>{
        const saved=await settingsPost('/admin/recovery/requests/close',{admin_pwd:ticket.session,request_id:uuid.value.trim(),reason:closureReason.value.trim()});
        if(!writeAccepted(saved,ticket,'recovery'))return;
        uuid.value='';closureReason.value='';setMessage('recovery','已记录处理结果','ok');return ()=>loadRecoveryReconciliation();
      },[uuid,closureReason]);
    };
    if(!state.pending)return;
    const label=setText(host,'label','核对结果','set-label'),reason=setText(host,'textarea','','set-input');label.htmlFor='recoveryReason';reason.id='recoveryReason';reason.rows=3;reason.value=draft.recoveryReason||'';
    const button=setText(host,'button','核对完成，允许新登记','btn ghost');
    button.onclick=async()=>{
      if(!reason.value.trim()){reason.setAttribute('aria-invalid','true');reason.focus();setMessage('recovery','请填写核对结果','error');return;}
      reason.removeAttribute('aria-invalid');const context=settingsContext();
      if(!await CncUI.confirm('已对照恢复前备份和原始记录完成核对？确认后恢复新登记。缺少的记录不会自动补上，未确认的上一笔不能直接重新提交。','确认核对完成')||!settingsCurrent(context))return;
      return runSettingsWrite('recovery-reconcile',button,'recovery',async ticket=>{
        const saved=await settingsPost('/admin/recovery/reconciliation',{admin_pwd:ticket.session,token:state.token,reason:reason.value.trim()});
        if(!writeAccepted(saved,ticket,'recovery'))return;
        setMessage('recovery','已记录核对结果','ok');
        return async()=>{await loadRecoveryReconciliation();await loadPublicationStatus();};
      },[reason]);
    };
  });
}
function loadSettingsAll() {loadPaths();loadSyncStatus();loadAccounts();loadUndoList();loadPublicationStatus();loadRecoveryPackages();}

/* ================= 任务采集与目录 ================= */
async function loadPaths(tab='tasks') {
  return readSettings('paths',tab,credential=>apiAdminGet('/admin/settings',credential),data=>{const s=data.settings||{};$('taskPublicationRoot').value=s.task_publication_root||'';$('actualPublicationRoot').value=s.actual_publication_root||'';});
}
async function savePaths(tab) {
  const task=tab==='tasks',field=task?'task_publication_root':'actual_publication_root',input=$(task?'taskPublicationRoot':'actualPublicationRoot'),button=$(task?'taskRootSaveBtn':'actualRootSaveBtn');
  return runSettingsWrite('path-'+tab,button,tab,async ticket=>{
    const data=await settingsPost('/admin/settings',{admin_pwd:ticket.session,[field]:input.value.trim()},'general','PUT');
    if(!writeAccepted(data,ticket,tab))return;
    setMessage(tab,'已保存','ok');if(!task)return ()=>loadPublicationStatus();
  });
}
async function doPull() {
  const button=$('pullBtn');
  if(button.disabled)return;
  button.textContent='采集中…';
  try{return await runSettingsWrite('pull',button,'tasks',async ticket=>{
    const data=await settingsPost('/admin/pull',{admin_pwd:ticket.session},'pull');if(!settingsCurrent(ticket)||adminDenied(data))return;
    const states=Object.values(data.units||{}),failed=states.filter(s=>!s.ok).length;
    setMessage('tasks',data.ok?'采集完成：'+states.length+' 个单位成功':failed+' 个单位采集失败，见下表',data.ok?'ok':'error');
    return ()=>{loadSyncStatus();if(data.ok)window.App.updateTaskStatus();};
  });}finally{button.textContent='立即采集';}
}
async function loadSyncStatus() {
  return readSettings('sync','tasks',credential=>apiAdminGet('/admin/sync-status',credential),data=>{
  const host=$('syncStatus');host.replaceChildren();
  const body=setTable(host,['单位','任务版本','状态','最近采集','说明']);
  (data.task_sources||[]).forEach(status=>{
    const row=document.createElement('tr');setCell(row,unitLabel(status.unit_code));
    setCell(row,status.generation==null?'—':'第 '+status.generation+' 版');
    setCell(row,({ok:'已采集',never_connected:'尚未采集',refresh_failed:'采集失败',unsupported:'版本不支持'}[status.state]||status.state));
    setCell(row,fmtStamp(status.last_success_at),'set-stamp');
    const automatic=status.automatic_collection;
    const notes=[status.error];
    if(automatic && automatic.enabled)notes.push(automatic.error?'自动接收异常：'+automatic.error:'自动接收');
    setCell(row,notes.filter(Boolean).join(' · ')||'—');body.appendChild(row);
  });
  });
}

/* ================= 记录更正 ================= */
function updateUndoPager() {
  $('admPage').textContent='第 '+(undoPage+1)+' 页 · 共 '+undoTotal+' 笔';
  $('admPrev').disabled=undoLoading||undoPage===0;$('admNext').disabled=undoLoading||(undoPage+1)*50>=undoTotal;
}
function restoreCorrectionFocus() {
  const target=correctionFocus;
  if(!target?.pending||target.epoch!==settingsEpoch||$('setMask').classList.contains('hidden')||document.querySelector('dialog[open]')||undoLoading)return;
  const button=$('admList').querySelectorAll('button');
  const current=Array.from(button).find(b=>b.dataset.recordId===target.recordId&&b.dataset.action===target.action);
  (current||$('admList')).focus();target.pending=false;
}
async function loadUndoList() {
  const date=$('admDate').value||todayStr(),team=$('admTeam').value==='__all__'?'':$('admTeam').value,sfc=$('admSfc').value.trim();
  const signature=JSON.stringify([date,team,sfc]);if(signature!==undoSignature){undoPage=0;undoSignature=signature;}
  const page=undoPage;let committed=false;undoLoading=true;updateUndoPager();
  const params=new URLSearchParams({date,team,sfc,limit:'50',offset:String(page*50)});
  return readSettings('undo','corrections',async credential=>{
    const responses=await Promise.allSettled([apiGet('/history?'+params,{'X-CNC-Session':credential}),page===0&&!sfc?apiAdminGet('/admin/undo?date='+encodeURIComponent(date)+'&team='+encodeURIComponent(team),credential):Promise.resolve({ok:true,records:[]})]);
    const denied=responses.find(result=>result.status==='fulfilled'&&isSettingsDenied(result.value));if(denied)return denied.value;
    const rejected=responses.find(result=>result.status==='rejected');if(rejected)throw rejected.reason;
    const [history,legacy]=responses.map(result=>result.value);
    return !history.ok?history:!legacy.ok?legacy:{...history,legacyRecords:legacy.records||[]};
  },data=>{
    undoTotal=data.total_count||0;
    if(undoPage>0&&undoPage*50>=undoTotal){undoPage=Math.max(0,Math.ceil(undoTotal/50)-1);return loadUndoList();}
    renderUndoList([...(data.records||[]),...data.legacyRecords.filter(r=>!r.record_id&&!r.card_op_id)]);
    undoCommittedPage=undoPage;undoCommittedSignature=signature;committed=true;
  },()=>{if(!committed){undoPage=undoCommittedPage;undoSignature=undoCommittedSignature;}undoLoading=false;updateUndoPager();restoreCorrectionFocus();});
}
function queryUndoList() {undoPage=0;return loadUndoList();}
window.refreshUndoHistory=()=>{if(adminSession&&!$('setMask').classList.contains('hidden'))return loadUndoList();};
$('correctionDialog').addEventListener('close',()=>{if(correctionFocus){correctionFocus.pending=true;restoreCorrectionFocus();}});
function renderUndoList(records) {
  const host=$('admList');host.replaceChildren();
  if(!records.length){setText(host,'p','无记录','set-note');return;}
  const scroll=setText(host,'div','','set-table-scroll set-correction-scroll'),body=setTable(scroll,['时间','流程卡号／任务号','零件·工序','班组','数量','状态','操作']);body.parentNode.classList.add('set-correction-table');
  records.forEach(r=>{
    const row=document.createElement('tr');if(r.voided)row.className='set-voided';
    setCell(row,fmtTime(r.reported_at),'set-time').dataset.label='时间';
    const task=setCell(row,'','set-record-task');task.dataset.label='流程卡号／任务号';setText(task,'div',r.sfc||'—');setText(task,'div',r.task_no||'—','set-note');
    setCell(row,(r.part_name||'—')+' · 工序 '+(r.op_no||'—')+' '+(r.op_name||''),'set-record-part').dataset.label='零件·工序';setCell(row,r.team||'—','set-record-team').dataset.label='班组';
    setCell(row,r.kind==='qc'?'合格 '+r.qualified_qty+' · 报废 '+r.rejected_qty:'交检 '+r.quantity+' 件','set-record-quantity').dataset.label='数量';
    const status=setCell(row,r.record_id?(r.voided?'已作废':'有效'):(r.voided?'已撤销':'旧版记录'),'set-record-state');status.dataset.label='状态';if(r.source_lifecycle==='revoked')setTag(status,'流程卡已撤销');
    const actions=setCell(row,'','set-row-actions set-record-actions');actions.dataset.label='操作';
    if(r.record_id) {
      if(r.can_correct)for(const action of ['edit',r.voided?'restore':'delete']) {
        const button=document.createElement('button');button.className='btn ghost';button.textContent=action==='edit'?'更正':action==='delete'?'作废':'恢复';button.dataset.recordId=r.record_id;button.dataset.action=action;
        button.onclick=()=>{correctionFocus={recordId:r.record_id,action,trigger:button,epoch:settingsEpoch,pending:false};window.App.openCorrection(r,action,{source:'settings'});};actions.appendChild(button);
      }
    } else if(!r.voided) {
      const button=setText(actions,'button','撤销','btn ghost');button.onclick=()=>runSettingsWrite('legacy-'+r.kind+'-'+r.id,button,'corrections',async ticket=>{
        const data=await settingsPost('/admin/undo',{admin_pwd:ticket.session,kind:r.kind,record_id:r.id});if(!writeAccepted(data,ticket,'corrections'))return;
        setMessage('corrections','已撤销','ok');return ()=>loadUndoList();
      });
    }
    body.appendChild(row);
  });
}

/* ================= 班组筛选 ================= */
function renderUndoTeamsDropdown() {
  const sel = $("admTeam");
  const prev = sel.value;
  sel.innerHTML = "";
  const all = document.createElement("option");
  all.value = "__all__";
  all.textContent = "全部班组";
  sel.appendChild(all);
  knownTeams.forEach((t) => {
    const o = document.createElement("option");
    o.value = t.name;
    o.textContent = t.name;
    sel.appendChild(o);
  });
  if (knownTeams.some((t) => t.name === prev)) sel.value = prev;
  else sel.value = "__all__";
}



/* ================= 账号 ================= */
async function loadAccounts() {
  return readSettings('accounts','accounts',credential=>apiAdminGet('/admin/accounts',credential),data=>{
  knownTeams=[...new Set((data.accounts||[]).flatMap(a=>a.scopes.map(s=>s.team_id)))].map((name,position)=>({name,position}));
  renderUndoTeamsDropdown();
  const host=$('accountList');host.innerHTML='';
  const body=setTable(host,['账号','角色','状态','登记权限','操作']);
  (data.accounts||[]).forEach(account=>{
    const row=document.createElement('tr');row.className='account-row';
    setCell(row,account.username);setCell(row,account.role==='admin'?'管理员':'操作人员');
    const status=setCell(row,account.enabled?'启用':'停用');if(account.must_change_password)setTag(status,'待改密码');
    const scopes=setCell(row,account.scopes.length?'':'—');
    account.scopes.forEach(s=>setText(scopes,'div',unitLabel(s.unit_code)+' · '+modeLabel(s.mode)+' · '+s.team_id+' · '+({none:'不能更正',team:'本班组可更正',unit:'全单位可更正'}[s.correction_scope]||'不能更正'),'set-scope'));
    const actions=setCell(row,'','set-row-actions'),edit=document.createElement('button');edit.className='btn ghost';edit.textContent='编辑';edit.dataset.accountId=String(account.id);edit.onclick=()=>editAccount(account,edit);actions.appendChild(edit);body.appendChild(row);
    const identity=window.App.getSession();
    if(identity && account.id!==identity.account_id) {
      const reset=document.createElement('button');reset.className='btn ghost';reset.textContent='重置密码';reset.onclick=()=>openPasswordReset(account,row,reset);actions.appendChild(reset);
    }
  });
  });
}

function accountPasswordInput(parent,label,id,errorId) {
  const field=document.createElement('div');field.className='password-field set-field';
  const caption=document.createElement('label');caption.textContent=label;caption.htmlFor=id;
  const controls=document.createElement('div');controls.className='password-control';
  const input=document.createElement('input');input.id=id;input.type='password';input.autocomplete='new-password';
  if (errorId) input.setAttribute('aria-describedby',errorId);
  const show=document.createElement('button');show.type='button';show.className='btn ghost';show.textContent='显示';
  show.setAttribute('aria-label','显示或隐藏'+label);show.setAttribute('aria-pressed','false');
  show.onclick=()=>{const visible=input.type==='password';input.type=visible?'text':'password';show.textContent=visible?'隐藏':'显示';show.setAttribute('aria-pressed',String(visible));};
  controls.append(input,show);field.append(caption,controls);parent.appendChild(field);return input;
}

function openPasswordReset(account,row,trigger) {
  if (trigger.disabled) return;
  trigger.disabled=true;
  const generation=settingsContext(),credential=adminSession;
  const current=()=>settingsCurrent(generation) && form.isConnected;
  const form=document.createElement('form');form.noValidate=true;form.className='set-password-reset';
  const resetRow=document.createElement('tr');resetRow.className='account-reset-row';
  const cell=document.createElement('td');cell.colSpan=5;resetRow.appendChild(cell);cell.appendChild(form);
  const errorId='accountResetError-'+account.id;
  const password=accountPasswordInput(form,'新密码','accountResetPwd-'+account.id,errorId);
  const again=accountPasswordInput(form,'再次输入','accountResetAgain-'+account.id,errorId);
  const note=document.createElement('div');note.className='set-note';note.textContent='至少 8 个字符，对方登录后需改成自己的密码';
  const error=document.createElement('div');error.id=errorId;error.className='err';error.setAttribute('role','status');
  const save=document.createElement('button');save.type='submit';save.className='btn primary';save.textContent='确定';
  const cancel=document.createElement('button');cancel.type='button';cancel.className='btn ghost';cancel.textContent='取消';
  let saving=false;
  const close=()=>{password.value='';again.value='';resetRow.remove();trigger.disabled=false;if(trigger.isConnected)trigger.focus();};
  cancel.onclick=()=>{if (!saving) close();};
  form.onsubmit=async e=>{
    e.preventDefault();if (saving) return;
    password.removeAttribute('aria-invalid');again.removeAttribute('aria-invalid');
    let invalid=null;
    if (Array.from(password.value).length<8) {error.textContent='新密码至少8个字符';invalid=password;}
    else if (password.value!==again.value) {error.textContent='两次输入的密码不一致';invalid=again;}
    if (invalid) {invalid.setAttribute('aria-invalid','true');invalid.focus();return;}
    const ticket=beginSettingsWrite('password-reset-'+account.id);if(!ticket)return;
    saving=true;error.textContent='正在保存';form.setAttribute('aria-busy','true');
    form.querySelectorAll('input,button').forEach(control=>{control.disabled=true;});
    try {
      const data=await settingsPost('/admin/accounts/password-reset',{admin_pwd:credential,account_id:account.id,new_password:password.value});
      if (!current()) {password.value='';again.value='';return;}
      if (adminDenied(data)) return;
      if (!data.ok) {error.textContent=data.message || '密码重置失败，请重试';return;}
      password.value='';again.value='';close();
      setMessage('accounts','密码已重置，对方需重新登录并修改密码','ok');
      await loadAccounts();
    } catch (e) {if (current()) error.textContent=e.message;}
    finally {
      finishSettingsWrite(ticket);saving=false;form.setAttribute('aria-busy','false');
      form.querySelectorAll('input,button').forEach(control=>{control.disabled=false;});
    }
  };
  form.append(note,error,save,cancel);row.after(resetRow);password.focus();
}

function editorFocus(state) {
  const replacement=state.accountId?Array.from($('accountList').querySelectorAll('button')).find(button=>button.dataset.accountId===String(state.accountId)):$('newAccountBtn');
  const target=state.trigger?.isConnected?state.trigger:replacement||$('newAccountBtn');target.focus();
}
function closeAccountEditor(state,focus=true) {
  if(state.fields.password)state.fields.password.value='';
  if(editorState===state){editorState=null;$('accountEditor').replaceChildren();$('accountEditor').classList.add('hidden');if(focus)editorFocus(state);}
}
async function editAccount(account={username:'',personnel_unit:'',role:'operator',enabled:true,scopes:[]},trigger=$('newAccountBtn')) {
  if(editorSwitchPending||editorState?.saving)return;
  if(editorState&&editorState.snapshot!==JSON.stringify(editorState.draft())) {
    const previous=editorState,context=settingsContext();editorSwitchPending=true;let discard;
    try{discard=await CncUI.confirm('放弃未保存的修改？','放弃修改');}finally{editorSwitchPending=false;}
    if(!discard||!settingsCurrent(context)||editorState!==previous)return;
  }
  if(editorState)closeAccountEditor(editorState,false);
  const box=$('accountEditor');box.replaceChildren();box.classList.remove('hidden');
  const grid=setText(box,'div','','set-form-grid'),fields={},scopeControls=[];
  const state={fields,trigger,accountId:account.id,saving:false};editorState=state;
  const input=(label,id,value)=>{const row=setText(grid,'label',label,'set-field'),control=document.createElement('input');control.id=id;control.type='text';control.value=value||'';row.appendChild(control);return control;};
  const select=(label,id,values,value,parent=grid)=>{
    const control=document.createElement('select');control.id=id;
    values.forEach(([key,text])=>{const option=document.createElement('option');option.value=key;option.textContent=text;control.appendChild(option);});control.value=value;
    if(parent.tagName==='TD'){control.setAttribute('aria-label',label);parent.appendChild(control);}else{const row=setText(parent,'label',label,'set-field');row.appendChild(control);}
    return control;
  };
  fields.username=input('账号','accountUsername',account.username);
  fields.personnel=select('所属单位','accountPersonnel',[['','未指定'],...['JJ','HGX','PQ','CG','ZL'].map(unit=>[unit,unitLabel(unit)])],account.personnel_unit||'');
  fields.role=select('角色','accountRole',[['operator','操作人员'],['admin','管理员']],account.role);
  fields.enabled=select('状态','accountEnabled',[['true','启用'],['false','停用']],String(account.enabled));
  if(!account.id)fields.password=accountPasswordInput(grid,'初始密码','accountInitialPwd','accountEditorError');
  setText(box,'h4','登记权限','set-subtitle');
  const list=setText(box,'datalist','');list.id='knownAccountTeams';knownTeams.forEach(team=>{const option=document.createElement('option');option.value=team.name;list.appendChild(option);});
  const scroll=setText(box,'div','','set-table-scroll'),body=setTable(scroll,['单位','登记类别','班组','更正范围','操作']);
  const optionsForMode=unit=>['CG','ZL'].includes(unit)?[['direct','合格登记']]:[['production','生产'],['quality','检验']];
  function replaceOptions(control,values,fallback) {
    const previous=control.value;control.replaceChildren();values.forEach(([key,text])=>{const option=document.createElement('option');option.value=key;option.textContent=text;control.appendChild(option);});control.value=values.some(([key])=>key===previous)?previous:fallback;
  }
  function updateCorrection(item) {
    const allowed=fields.role.value==='admin'||item.mode.value==='quality';
    replaceOptions(item.correction,[['none','不能更正'],['team','本班组'],...(allowed?[['unit','全单位']]:[])],'team');
  }
  function addScope(scope={unit_code:'JJ',mode:'production',team_id:'',correction_scope:'none'}) {
    const index=scopeControls.length,row=document.createElement('tr');body.appendChild(row);const cells=Array.from({length:5},()=>setCell(row,''));
    const unit=select('单位','accountScopeUnit-'+index,['JJ','HGX','PQ','CG','ZL'].map(code=>[code,unitLabel(code)]),scope.unit_code,cells[0]);
    const modes=optionsForMode(unit.value),mode=select('登记类别','accountScopeMode-'+index,modes,modes.some(([key])=>key===scope.mode)?scope.mode:modes[0][0],cells[1]);
    const team=document.createElement('input');team.id='accountScopeTeam-'+index;team.setAttribute('aria-label','班组');team.setAttribute('list',list.id);team.value=scope.team_id;cells[2].appendChild(team);
    const correction=select('更正范围','accountScopeCorrection-'+index,[['none','不能更正'],['team','本班组'],['unit','全单位']],scope.correction_scope,cells[3]);
    const item={row,unit,mode,team,correction,removed:false};scopeControls.push(item);updateCorrection(item);
    const remove=setText(cells[4],'button','移除','btn ghost');remove.onclick=()=>{item.removed=true;row.remove();};
    unit.onchange=()=>{const values=optionsForMode(unit.value);replaceOptions(mode,values,values[0][0]);updateCorrection(item);};mode.onchange=()=>updateCorrection(item);
  }
  (account.scopes||[]).forEach(addScope);fields.role.onchange=()=>scopeControls.filter(item=>!item.removed).forEach(updateCorrection);
  const add=setText(box,'button','添加登记权限','btn ghost');add.id='accountAddScope';add.onclick=()=>addScope();
  const error=setText(box,'div','','set-editor-error');error.id='accountEditorError';error.setAttribute('role','status');
  const save=setText(box,'button','保存','btn primary');save.id='accountSave';
  const cancel=setText(box,'button','取消','btn ghost');cancel.id='accountCancel';cancel.onclick=()=>{if(!state.saving)closeAccountEditor(state);};
  const draft=()=>({username:fields.username.value.trim(),personnel_unit:fields.personnel.value,role:fields.role.value,enabled:fields.enabled.value==='true',...(fields.password?{password:fields.password.value}:{}),scopes:scopeControls.filter(item=>!item.removed).map(item=>({unit_code:item.unit.value,mode:item.mode.value,team_id:item.team.value.trim(),correction_scope:item.correction.value}))});
  state.draft=draft;state.snapshot=JSON.stringify(draft());
  save.onclick=async()=>{
    if(state.saving||editorState!==state)return;
    const payload=draft(),active=scopeControls.filter(item=>!item.removed),issues=[];
    box.querySelectorAll('[aria-invalid]').forEach(control=>control.removeAttribute('aria-invalid'));error.textContent='';
    if(!payload.username)issues.push([fields.username,'请填写账号']);
    if(fields.password&&Array.from(payload.password).length<8)issues.push([fields.password,'初始密码至少8个字符']);
    if(payload.role==='operator'&&!active.length)issues.push([add,'请至少添加一条登记权限']);
    const seen=new Set();active.forEach((item,index)=>{const scope=payload.scopes[index],key=JSON.stringify([scope.unit_code,scope.mode,scope.team_id]);if(!scope.team_id)issues.push([item.team,'请填写班组']);else if(seen.has(key))issues.push([item.team,'登记权限重复']);seen.add(key);});
    if(issues.length){issues.forEach(([control])=>{control.setAttribute('aria-invalid','true');control.setAttribute('aria-describedby',error.id);});error.textContent=issues[0][1];issues[0][0].focus();return;}
    const ticket=beginSettingsWrite('account-editor');if(!ticket)return;
    state.saving=true;box.setAttribute('aria-busy','true');const locks=Array.from(box.querySelectorAll('input,select,button,textarea')).map(control=>({control,disabled:control.disabled}));locks.forEach(({control})=>control.disabled=true);
    try {
      const data=await settingsPost('/admin/accounts',{...payload,id:account.id,admin_pwd:ticket.session});
      if(!settingsCurrent(ticket)||editorState!==state){if(fields.password)fields.password.value='';return;}
      if(adminDenied(data))return;
      if(!data.ok){error.textContent=data.code==='INVALID_ACCOUNT'&&/UNIQUE/i.test(data.message||'')?'账号已存在':data.message||'账号保存失败';return;}
      closeAccountEditor(state,false);setMessage('accounts','已保存。该账号需重新登录','ok');await loadAccounts();
    } catch(failure){if(settingsCurrent(ticket)&&editorState===state)error.textContent=failure.message;}
    finally{finishSettingsWrite(ticket);state.saving=false;box.setAttribute('aria-busy','false');locks.forEach(({control,disabled})=>control.disabled=disabled);}
  };
}

/* ================= 事件接线 ================= */
$('newAccountBtn').onclick=()=>editAccount(undefined,$('newAccountBtn'));
$('setClose').onclick=closeSettings;$('pullBtn').onclick=doPull;
$('taskRootSaveBtn').onclick=()=>savePaths('tasks');$('actualRootSaveBtn').onclick=()=>savePaths('publication');
$('accountsRefreshBtn').onclick=loadAccounts;$('tasksRefreshBtn').onclick=loadSyncStatus;
$('publicationRefreshBtn').onclick=()=>loadPublicationStatus();$('recoveryRefreshBtn').onclick=()=>Promise.all([loadRecoveryPackages(),loadPublicationStatus(true)]);
$('correctionsRefreshBtn').onclick=loadUndoList;$('admSearch').onclick=queryUndoList;
$('admDate').onchange=queryUndoList;$('admTeam').onchange=queryUndoList;$('admSfc').oninput=()=>{undoPage=0;};
$('admSfc').onkeydown=event=>{if(event.key==='Enter'&&!event.isComposing){event.preventDefault();queryUndoList();}};
$('admPrev').onclick=()=>{if(!$('admPrev').disabled){undoPage--;return loadUndoList();}};
$('admNext').onclick=()=>{if(!$('admNext').disabled){undoPage++;return loadUndoList();}};
$('recoveryCreateBtn').onclick=()=>runSettingsWrite('backup',$('recoveryCreateBtn'),'recovery',async ticket=>{
  const result=await settingsPost('/admin/recovery/create',{admin_pwd:ticket.session});if(!writeAccepted(result,ticket,'recovery'))return;
  setMessage('recovery','备份已完成','ok');return ()=>loadRecoveryPackages();
});
