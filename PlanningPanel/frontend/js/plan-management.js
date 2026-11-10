/* R5.2 uses the maintained CncUI confirmation, local transient filters and exact IDs. */
let planTargets=[],planTargetOffset=0,planTargetTotal=0,planTargetSequence=0;
let planActionGate=false,planActionBusy=false,planActionPreview=null,planActionRequest=null,planActionRetry=false;
let planTargetSearchControl=null;
const planActionLabels={complete:'人工完工',delete:'删除计划',restore:'恢复到待排产'};
function currentPlanAction(){return document.querySelector('input[name=planActionKind]:checked').value;}
function planQueryPlaceholder(){document.getElementById('planTargetQuery').placeholder=({material_code:'输入完整零件号，如 PA8.035.1177',task_no:'输入完整任务号',sfc:'输入完整流程卡号（SFC）',drawing_no:'输入完整图号'})[document.getElementById('planTargetField').value];}
const planStateLabels={current:'当前',completed:'人工完工',deleted:'已删除'};
function planHistoryText(raw){if(!raw)return '无';const history=JSON.parse(raw);return `${history.machine_no} ${history.start_time} → ${history.end_time}`;}
function planManagerStatus(text){document.getElementById('planManagerStatus').textContent=text;}
function planActionAvailability(){
 document.getElementById('planManagerControls').disabled=planActionBusy||planActionRetry;
 document.getElementById('planActionPreview').disabled=planActionBusy||!planActionGate||planActionRetry;
 document.getElementById('planActionApply').disabled=planActionBusy||!planActionPreview||!planActionGate;
 document.getElementById('planActionApply').textContent=planActionRetry?'重试同一请求并核查':'确认并保存';
 document.getElementById('batchPlanDelete').disabled=!planActionGate||planActionBusy;
}
function invalidatePlanAction(){
 if(planActionBusy||planActionRetry)return;
 if(planTargetSearchControl)planTargetSearchControl.invalidate();
 planActionPreview=null;planActionRequest=null;document.getElementById('planActionEvidence').textContent='';planActionAvailability();
}
async function refreshPlanActionGate(){
 try{const gate=await apiGet('/tasks/plan-actions/capability');planActionGate=gate.enabled;
  if(!gate.enabled)planManagerStatus(gate.message);
 }catch(e){planActionGate=false;planManagerStatus('能力读取失败，请刷新查询：'+e.message);}
 planActionAvailability();
}
function openPlanManager(){document.getElementById('planManager').hidden=false;document.getElementById('planTargetQuery').focus();}
function planFilterParams(){
 const p=new URLSearchParams({source_kind:document.getElementById('planTargetSource').value,limit:'50',offset:String(planTargetOffset)});
 if(document.getElementById('planTargetSourceAction').checked)p.set('requires_source_action','true');
 if(document.getElementById('planTargetSatisfied').checked)p.set('satisfied_only','true');
 const value=document.getElementById('planTargetQuery').value.trim();if(value)p.set(document.getElementById('planTargetField').value,value);return p;
}
async function loadPlanTargets(offset=0){
 if(planActionBusy||planActionRetry)return;
 const sequence=++planTargetSequence;planTargetOffset=offset;invalidatePlanAction();
 const params=planFilterParams();document.getElementById('planTargetPageInfo').textContent='正在读取…';
 document.getElementById('planTargetPrev').disabled=document.getElementById('planTargetNext').disabled=true;
 try{
  const result=await apiGet('/tasks/plan-actions/targets?'+params);if(sequence!==planTargetSequence)return;
  planTargets=result.items;planTargetTotal=result.total;planTargetOffset=result.offset;renderPlanTargets();
  document.getElementById('planTargetPageInfo').textContent=`共 ${result.total} 项，当前第 ${result.total?result.offset+1:0}–${result.offset+result.items.length} 项（勾选只对本页有效）`;
  await refreshPlanActionGate();
 }catch(e){if(sequence!==planTargetSequence)return;planTargets=[];renderPlanTargets();planManagerStatus('查询失败，可刷新重试：'+e.message);}
 finally{if(sequence===planTargetSequence){document.getElementById('planTargetPrev').disabled=planTargetOffset===0;document.getElementById('planTargetNext').disabled=planTargetOffset+50>=planTargetTotal;}}
}
function renderPlanTargets(){
 const body=document.getElementById('planTargetBody');body.innerHTML='';
 if(!planTargets.length){body.innerHTML='<tr><td colspan="8">无匹配项，请核对完整值与来源</td></tr>';}
 planTargets.forEach((r,index)=>{
  const tr=document.createElement('tr'),select=document.createElement('td'),check=document.createElement('input');
  check.type='checkbox';check.dataset.index=index;check.setAttribute('aria-label',`${r.task_no} ${r.sfc||'旧任务'} ${r.op_content||r.op_no} ${r.plan_quantity}件`);
  check.addEventListener('change',()=>{invalidatePlanAction();renderPlanGroups();});select.append(check);tr.append(select);
  const history=r.last_plan_snapshot_json?JSON.parse(r.last_plan_snapshot_json):null;
  const flags=[r.frozen?'已冻结':'',r.source_lifecycle?.status==='revoked'?'流程卡已在 A 端撤销':'',r.jj_satisfied?'已满足投产数':'',r.split_group?'拆分组 '+r.split_group:''].filter(Boolean).join(' · ');
  const texts=[`${r.task_no}\n${r.sfc||'旧任务'}`,`${r.material_code||''} / ${r.drawing_no}`,`${r.procedure_code||r.op_no||''} ${r.op_content} · ${r.plan_quantity}件`,
   `${planStateLabels[r.lifecycle_state||r.management_state]}${r.kind==='card_op'?' / 还没有生成计划':''}`,flags,
   `${r.machine_no||'待排产'} ${r.start_time||''} ${r.end_time||''}`,history?history.machine_no+' '+history.start_time+' → '+history.end_time:'无历史安排'];
  texts.forEach((text,i)=>{const td=document.createElement('td');if(i===4){for(const flag of text.split(' · ').filter(Boolean)){const badge=document.createElement('span');badge.textContent=flag;badge.className=flag==='已满足投产数'?'jj-satisfied':'plan-marker';td.append(badge);}}else td.textContent=text;td.style.whiteSpace='pre-wrap';tr.append(td);});body.append(tr);
 });renderPlanGroups();
}
function selectedPlanTargets(){return Array.from(document.querySelectorAll('#planTargetBody input:checked')).map(c=>planTargets[Number(c.dataset.index)]);}
function renderPlanGroups(){
 const host=document.getElementById('planGroupConfirm');host.innerHTML='';const groups=new Map();
 for(const t of selectedPlanTargets()){const key=JSON.stringify(t.group);if(!groups.has(key))groups.set(key,t.group);}
 for(const [key,g] of groups){const label=document.createElement('label'),check=document.createElement('input');check.type='checkbox';check.dataset.group=key;
  check.addEventListener('change',invalidatePlanAction);label.append(check,document.createTextNode(`确认任务「${g.task_no}」 / ${g.material_code||'旧任务图号组'} / ${g.source_kind==='card'?'流程卡':'旧任务'} `));host.append(label,document.createElement('br'));}
}
async function createPlanActionPreview(){
 if(planActionBusy||!planActionGate||planActionRetry)return;
 const selected=selectedPlanTargets(),groups=Array.from(document.querySelectorAll('#planGroupConfirm input:checked')).map(c=>JSON.parse(c.dataset.group));
 if(!selected.length){planManagerStatus('请勾选明确计划项或还没有生成计划的卡工序');return;}
 if(groups.length!==document.querySelectorAll('#planGroupConfirm input').length){planManagerStatus('请逐任务确认所选来源组');return;}
 const selection={plan_item_ids:selected.filter(r=>r.kind==='plan_item').map(r=>r.target_id),card_op_ids:selected.filter(r=>r.kind==='card_op').map(r=>r.target_id),scope:document.getElementById('planWholeGroup').checked?'whole_group':'explicit',confirmed_groups:groups};
 const action=currentPlanAction();planActionBusy=true;planActionAvailability();
 try{
  if(selection.scope==='whole_group'){
   // Each checked task group is explicitly expanded to stable IDs before preview, never at apply.
   selection.plan_item_ids=[];selection.card_op_ids=[];
   for(const group of groups){let offset=0;const seen=new Set();
    while(true){const p=new URLSearchParams({source_kind:group.source_kind,task_no:group.task_no,limit:'100',offset:String(offset)});if(group.material_code)p.set('material_code',group.material_code);
     const page=await apiGet('/tasks/plan-actions/targets?'+p);
     if(page.total>10000)throw new Error('本组超过单次10000项，请分项处理');
     for(const row of page.items){if(seen.has(row.target_id))throw new Error('组成员在读取期间变化，请重新查询');seen.add(row.target_id);selection[row.kind==='plan_item'?'plan_item_ids':'card_op_ids'].push(row.target_id);}
     if(offset+100>=page.total)break;offset+=100;
    }
   }
  }
  const preview=await apiPost('/tasks/plan-actions/preview',{selection,action});planActionPreview=preview;planActionRequest=crypto.randomUUID();
  const host=document.getElementById('planActionEvidence');host.innerHTML='';
  const table=document.createElement('table'),head=document.createElement('tr');
  for(const label of ['任务','零件','工序','数量','现在状态','处理后状态或跳过原因','当前安排','历史安排']){const cell=document.createElement('th');cell.textContent=label;head.append(cell);}table.append(head);
  for(const e of [...preview.eligible,...preview.skipped]){const r=e.before,tr=document.createElement('tr');
   const outcome=e.after?planStateLabels[e.after.lifecycle_state||e.after.management_state]:({frozen:'已冻结，请先解冻',already_target:'已经是目标状态',invalid_transition:'需先恢复'}[e.reason]||e.reason);
   for(const text of [r.task_no,r.material_code||r.drawing_no,r.procedure_code||r.op_no,r.plan_quantity,planStateLabels[r.lifecycle_state||r.management_state],outcome,`${r.machine_no||'未安排'} ${r.start_time||''} ${r.end_time||''}`,planHistoryText(r.last_plan_snapshot_json)]){const cell=document.createElement('td');cell.textContent=text;tr.append(cell);}table.append(tr);
  }host.append(table);planManagerStatus('预览已保存。请核对每个任务、数量、冻结跳过项与历史安排。已报工数量保持不变。');
  if(!preview.eligible.length){planActionPreview=null;planManagerStatus('无可处理项，请核对跳过原因；冻结项须解冻后重新预览');}
 }catch(e){planActionPreview=null;planManagerStatus('预览失败：'+e.message);}
 finally{planActionBusy=false;planActionAvailability();}
}
async function savePlanAction(){
 if(planActionBusy||!planActionPreview||!planActionGate)return;
 const preview=planActionPreview,request=planActionRequest,retry=planActionRetry;planActionBusy=true;planActionAvailability();
 try{
  if(!retry && !await CncUI.confirm(`${planActionLabels[preview.action]}：明确处理 ${preview.eligible.length} 项，跳过 ${preview.skipped.length} 项。当前设备与时间撤下；历史及实际报工保留。恢复只回待排产。`,planActionLabels[preview.action]))return;
  const result=await apiPost('/tasks/plan-actions/apply',{preview_id:preview.preview_id,request_id:request});
  planActionRetry=false;planActionPreview=null;planManagerStatus(`已保存：${planActionLabels[result.action]} ${result.applied.length} 项，跳过 ${result.skipped.length} 项。计划会在几秒后自动发布到看板。`);
  await loadOperations();
 }catch(e){
  if(e.code){planActionRetry=false;planActionPreview=null;planManagerStatus(e.message+'；整次未保存，请重新预览');}
  else{planActionRetry=true;planManagerStatus('提交结果未知，请用同一请求重试并核查回执；不要重新勾选或重复执行。');}
 }finally{planActionBusy=false;planActionAvailability();document.getElementById('planActionApply').focus();}
}
function managePlanRows(rows,action='delete'){
 if(planActionBusy||planActionRetry)return;openPlanManager();invalidatePlanAction();document.querySelector(`input[name=planActionKind][value=${action}]`).checked=true;
 planTargets=rows.map(r=>({...r,kind:'plan_item',target_id:r.plan_item_id,plan_quantity:r.quantity,group:{task_no:r.task_no,material_code:r.material_code||null,source_kind:r.source_kind}}));renderPlanTargets();
 document.querySelectorAll('#planTargetBody input').forEach(c=>{c.checked=true;});renderPlanGroups();refreshPlanActionGate();
}
document.addEventListener('DOMContentLoaded',()=>{
 document.getElementById('planManagerOpen').addEventListener('click',openPlanManager);
 document.getElementById('planTargetSearch').addEventListener('click',()=>loadPlanTargets());
 document.getElementById('planTargetPrev').addEventListener('click',()=>loadPlanTargets(Math.max(0,planTargetOffset-50)));
 document.getElementById('planTargetNext').addEventListener('click',()=>loadPlanTargets(planTargetOffset+50));
 for(const id of ['planTargetField','planTargetSource','planTargetSourceAction','planTargetSatisfied','planActionKind','planWholeGroup'])document.getElementById(id).addEventListener('change',invalidatePlanAction);
 planTargetSearchControl=CncUI.search(document.getElementById('planTargetQuery'),()=>loadPlanTargets(),()=>{++planTargetSequence;invalidatePlanAction();});
 document.getElementById('planTargetField').addEventListener('change',planQueryPlaceholder);planQueryPlaceholder();
 document.getElementById('planActionPreview').addEventListener('click',createPlanActionPreview);
 document.getElementById('planActionApply').addEventListener('click',savePlanAction);refreshPlanActionGate();
});
