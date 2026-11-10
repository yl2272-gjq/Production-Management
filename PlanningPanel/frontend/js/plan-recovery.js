/* Uses the existing local-management boundary and CncUI confirmation. */
window.recoveryPreview=null;
let recoveryPauseToken=null;
let recoveryBusy=false,recoveryRequest=null,recoveryRetry=false,recoverySequence=0,recoveryOffset=0,recoveryEntries=[],recoveryLabels={};
const recoveryElement=id=>document.getElementById(id);
const recoveryState={current:'当前',pending:'待排产',assigned:'已安排',hold:'暂不排产',completed:'人工完工',deleted:'已删除'};
function recoveryAvailability(){
 recoveryElement('recoveryFields').disabled=recoveryBusy||recoveryRetry;
 recoveryElement('recoveryPreviewButton').disabled=recoveryBusy||recoveryRetry;
 recoveryElement('recoveryCancel').disabled=recoveryBusy||recoveryRetry;
 recoveryElement('recoveryConfirmButton').disabled=recoveryBusy||(!recoveryRetry&&(!window.recoveryPreview?.can_confirm||!recoveryElement('recoveryActor').value.trim()||!recoveryElement('recoveryReason').value.trim()||!recoveryElement('recoveryAcknowledged').checked));
 recoveryElement('recoveryConfirmButton').textContent=recoveryRetry?'以同一请求核查结果':'确认并重新发布';
}
function recoveryCapacityText(capacity){
 if(!capacity)return '日产量未接入';
 const value=v=>v==null?'待核查':v;
 return `本批：每夹 ${value(capacity.parts_per_fixture)} 件 · 加工 ${value(capacity.process_minutes)} 分钟 · 装夹 ${value(capacity.setup_minutes)} 分钟\n`+
  (capacity.status==='ok'?`预计 ${capacity.daily_capacity.toFixed(1)} 件/天（21小时/天参考能力，非实际报工）`:'工时待核查');
}
function recoveryRowText(row,capacity){
 if(!row)return '本版本无此项（不代表已找回或已删除）';
 if(row.management_state)return `${recoveryState[row.management_state]} · 管理修订 ${row.revision} · 工序 ${row.card_op_id}`;
 return `数量 ${row.quantity} · ${recoveryState[row.state]} · 修订 ${row.lifecycle_revision||1}${row.frozen?' · 已冻结':''}\n拆分出的各段 ${row.plan_item_id}\n当前安排：${row.machine_name||'无'} ${row.start_at||''} ${row.end_at||''}\n最后安排：${row.last_planned_machine_name||'无'} ${row.last_planned_start_at||''} ${row.last_planned_end_at||''}\n${recoveryCapacityText(capacity)}`;
}
function renderRecoveryRows(){
 const body=recoveryElement('recoveryRows');body.replaceChildren();
 for(const item of recoveryEntries.slice(recoveryOffset,recoveryOffset+50)){
  const tr=document.createElement('tr'),row=item.local||item.shared,label=recoveryLabels[row.card_op_id||row.plan_item_id]||{};
  for(const value of [`${item.kind}\n${label.task_no||'缺少本地身份，请核查权威备份'} / ${label.sfc||'旧任务'} / ${label.name||''}`,recoveryRowText(item.local,item.local_capacity),recoveryRowText(item.shared,item.shared_capacity)]){
   const td=document.createElement('td');td.textContent=value;td.style.whiteSpace='pre-wrap';tr.appendChild(td);
  }body.appendChild(tr);
 }
 recoveryElement('recoveryPage').textContent=`${recoveryEntries.length?recoveryOffset+1:0}—${Math.min(recoveryOffset+50,recoveryEntries.length)} / ${recoveryEntries.length} 项`;
 recoveryElement('recoveryPrev').disabled=recoveryOffset===0;recoveryElement('recoveryNext').disabled=recoveryOffset+50>=recoveryEntries.length;
}
async function previewRecovery(){
 if(recoveryBusy||recoveryRetry)return;
 const sequence=++recoverySequence;recoveryBusy=true;window.recoveryPreview=null;recoveryRequest=null;recoveryElement('recoveryAcknowledged').checked=false;
 recoveryElement('recoveryPanel').hidden=false;recoveryElement('recoveryStatus').textContent='正在完整校验共享计划、历史及流程卡来源…';recoveryAvailability();
 try{
  const p=await apiPost('/tasks/publication/recovery/preview',{});if(sequence!==recoverySequence)return;
  window.recoveryPreview=p;recoveryPauseToken=p.token;
  if(typeof loadPlanPublication==='function')loadPlanPublication();
  recoveryLabels=p.labels;recoveryOffset=0;
  const local=new Map(p.local.items.map(r=>[r.plan_item_id,r])),shared=new Map(p.shared.items.map(r=>[r.plan_item_id,r]));
  recoveryEntries=[...new Set([...local.keys(),...shared.keys()])].map(id=>({kind:!local.has(id)?'共享独有（将失去）':!shared.has(id)?'本地独有':'双方拆分出的各段',local:local.get(id),shared:shared.get(id)}));
  const localCapacity=new Map((p.local.plan_capacity_v1?.items||[]).map(r=>[r.plan_item_id,r])),sharedCapacity=new Map((p.shared.plan_capacity_v1?.items||[]).map(r=>[r.plan_item_id,r]));
  const capacityChanged=new Set((p.capacity_changed||[]).map(r=>r.plan_item_id));
  for(const entry of recoveryEntries){const id=(entry.local||entry.shared).plan_item_id;entry.local_capacity=localCapacity.get(id);entry.shared_capacity=sharedCapacity.get(id);if(capacityChanged.has(id))entry.kind+=' · 本批工时／日产量变化';}
  const lo=new Map((p.local.operation_states||[]).map(r=>[r.card_op_id,r])),so=new Map((p.shared.operation_states||[]).map(r=>[r.card_op_id,r]));
  for(const id of new Set([...lo.keys(),...so.keys()]))recoveryEntries.push({kind:'工序管理状态（有拆分出的各段以拆分出的各段为准）',local:lo.get(id),shared:so.get(id)});
  recoveryElement('recoverySummary').textContent=`本地来源 ${p.local_source} · 版本 ${p.local_version} · ${p.local.items.length} 个拆分出的各段；共享来源 ${p.shared_source} · 版本 ${p.shared_version.generation} · ${p.shared.items.length} 个拆分出的各段。共享独有 ${p.shared_only.length}，本地独有 ${p.local_only.length}，计划变化 ${p.changed.length}，本批工时／日产量变化 ${(p.capacity_changed||[]).length}；拟发布新版本 ${p.next_generation}。`;
  recoveryElement('recoveryStatus').textContent=p.can_confirm?'校验完成。请核对差异、填写核查记录，再二次确认。':`存在 ${p.blockers.length} 项阻塞；按下列出口处理后重新预览。`;
  const blockers=recoveryElement('recoveryBlockers');blockers.replaceChildren();
  for(const b of p.blockers){const line=document.createElement('p');line.textContent=`${b.id}：${b.resolution} `;
   const button=document.createElement('button');button.type='button';button.className='btn';button.textContent=b.kind==='source'?'查看流程卡采集与源撤销':'打开计划管理核查';
   button.addEventListener('click',()=>{window.recoveryPreview=null;recoveryAvailability();if(b.kind==='source'){recoveryElement('cardSection').open=true;recoveryElement('collectCardButton').focus();recoveryElement('cardSection').scrollIntoView();}else{openPlanManager();const label=p.labels[b.card_op_id||b.id];if(label?.sfc){recoveryElement('planTargetField').value='sfc';recoveryElement('planTargetQuery').value=label.sfc;}recoveryElement('planManager').scrollIntoView();}});line.appendChild(button);blockers.appendChild(line);
  }renderRecoveryRows();
 }catch(e){recoveryElement('recoveryStatus').textContent='核查失败，保留现有计划。'+e.message+'；修正后重新预览。';}
 finally{recoveryBusy=false;recoveryAvailability();}
}
async function confirmRecovery(){
 if(recoveryBusy||!window.recoveryPreview)return;
 const preview=window.recoveryPreview;recoveryBusy=true;recoveryAvailability();
 try{
  if(!recoveryRetry){
   if(!await CncUI.confirm(`以本地 ${preview.local.items.length} 个拆分出的各段发布新版本 ${preview.next_generation}；共享独有 ${preview.shared_only.length} 项不会补建。将保存安全副本和核查审计。`,'确认并重新发布'))return;
   recoveryRequest={token:preview.token,request_id:crypto.randomUUID(),actor:recoveryElement('recoveryActor').value.trim(),reason:recoveryElement('recoveryReason').value.trim(),acknowledged:recoveryElement('recoveryAcknowledged').checked};
  }
  let response;
  try{response=await fetch('/api/tasks/publication/recovery/confirm',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(recoveryRequest)});}catch(e){recoveryRetry=true;throw new Error('结果未确认，请以同一请求核查结果；不要更换核查内容。');}
  let result;try{result=await response.json();}catch(e){recoveryRetry=true;throw new Error('响应不完整，请以同一请求核查结果。');}
  if(!response.ok){window.recoveryPreview=null;recoveryRetry=false;throw new Error((typeof result.detail==='string'?result.detail:'核查失败')+'；请重新预览。');}
  recoveryRetry=false;window.recoveryPreview=null;
  if(result.shared_state==='published')recoveryPauseToken=null;
  recoveryElement('recoveryStatus').textContent=(result.shared_state==='published'?`共享计划已发布 · 版本 ${result.generation}`:`本地核查已保存，共享未更新：${result.error}。使用“发布计划”；内容变化则重新预览。`)+` · 安全副本 ${result.recovery.safety_backup} · 审计 ${result.recovery.audit_ref}`;
  loadPlanPublication();loadOperations();
 }catch(e){recoveryElement('recoveryStatus').textContent=e.message;}
 finally{recoveryBusy=false;recoveryAvailability();}
}
async function cancelRecovery(){
 if(recoveryBusy||recoveryRetry)return;
 recoveryBusy=true;recoveryAvailability();
 try{
  const token=recoveryPauseToken||window.recoveryPreview?.token;
  if(token)await apiPost('/tasks/publication/recovery/cancel',{token});
  ++recoverySequence;window.recoveryPreview=null;recoveryPauseToken=null;
  recoveryElement('recoveryPanel').hidden=true;recoveryElement('recoveryPreviewButton').focus();
  if(typeof loadPlanPublication==='function')await loadPlanPublication();
 }catch(e){recoveryElement('recoveryStatus').textContent='取消核查失败，自动发布仍暂停：'+e.message;}
 finally{recoveryBusy=false;recoveryAvailability();}
}

document.addEventListener('DOMContentLoaded',()=>{
 recoveryElement('recoveryPreviewButton').addEventListener('click',previewRecovery);
 recoveryElement('recoveryConfirmButton').addEventListener('click',confirmRecovery);
 recoveryElement('recoveryCancel').addEventListener('click',cancelRecovery);
 for(const id of ['recoveryActor','recoveryReason','recoveryAcknowledged'])recoveryElement(id).addEventListener('input',recoveryAvailability);
 recoveryElement('recoveryPrev').addEventListener('click',()=>{recoveryOffset=Math.max(0,recoveryOffset-50);renderRecoveryRows();});
 recoveryElement('recoveryNext').addEventListener('click',()=>{recoveryOffset+=50;renderRecoveryRows();});
});
