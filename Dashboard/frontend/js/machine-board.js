/* 机加车间上机计划: reads the locally collected plan, card and first-article snapshot via GET; never collects. */
(function () {
  'use strict';
  const $=id=>document.getElementById(id);
  const esc=value=>String(value==null?'':value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const weekdays=['周日','周一','周二','周三','周四','周五','周六'];
  // Source times may use any ISO offset; workshop clocks always use Beijing time.
  const hm=v=>{
    if(!/T.*(?:Z|[+-]\d\d:\d\d)$/i.test(v||''))return v||'—';
    const stamp=new Date(Date.parse(v)+8*60*60*1000);
    return Number.isFinite(stamp.getTime())?stamp.toISOString().slice(5,16).replace('-','/').replace('T',' '):(v||'—');
  };
  function dayHeader(column) {
    const p=column.date.split('-').map(Number),d=new Date(Date.UTC(p[0],p[1]-1,p[2]));
    return '<div class="day-header"><span class="day-date">'+p[1]+'/'+p[2]+'</span><span class="day-weekday">'+weekdays[d.getUTCDay()]+(column.today?' · 今天':'')+'</span>'+
      (column.rest?'<span class="day-rest-label">休息日'+(column.rest.label?'（'+esc(column.rest.label)+'）':'')+'</span>':'')+
      (column.rest_with_items?'<span class="mp-warn">休息日有安排，请核对排产</span>':'')+'</div>';
  }
  function statusBadge(item){return '<span class="mp-badge mp-'+esc(item.status)+'">'+esc(item.status_text)+'</span>'+(item.status_note?' <small>'+esc(item.status_note)+'</small>':'');}
  function cardHtml(item) {
    const id=esc(String(item.plan_item_id||'').slice(0,8));
    const head=item.source_kind==='legacy'?'<div class="pc-legacy">旧排产任务（未关联流程卡）</div><div class="pc-op">计划项 '+id+'</div>':
      item.catalog_missing?'<div class="pc-legacy">卡目录未包含此工序，请先采集最新流程卡</div><div class="pc-op">计划项 '+id+'</div>':
      '<div class="pc-row"><span class="pc-task-no">'+esc(item.task_no)+'</span></div><div class="pc-drawing">'+esc(item.drawing_no)+' · '+esc(item.part_name)+'</div>'+
      '<div class="pc-op" title="工序代码 '+esc(item.procedure_code)+' · SFC '+esc(item.sfc)+'">'+esc(item.seq)+' · '+esc(item.op_name)+'</div>';
    return '<div class="plan-card">'+head+(item.revoked?'<span class="mp-warn">源卡已撤销</span>':'')+
      '<div class="pc-machine">设备 '+esc(item.machine||'—')+' <span class="pc-qty">计划 ×'+esc(item.quantity)+'</span></div>'+
      '<div class="pc-time">'+esc(hm(item.start_at))+' → '+esc(hm(item.end_at))+'</div>'+(item.end_issue?'<span class="mp-warn">结束时间待核查</span>':'')+
      '<div class="pc-status">'+statusBadge(item)+'</div></div>';
  }
  function boardHtml(data) {
    return data.columns.map(c=>'<section class="day-column'+(c.today?' today':'')+'" aria-label="'+esc(c.date)+'">'+dayHeader(c)+'<div class="day-card-list">'+
      (c.items.length?c.items.map(cardHtml).join(''):'<div class="day-empty">无上机计划</div>')+'</div></section>').join('');
  }
  function firstArticleText(fa) {
    if(!fa.available)return '首件：'+fa.reason+'，上机状态显示为未知';
    if(fa.retained)return '首件：报工端未提供首件（可能未启用或已回退），显示截至 '+hm(fa.as_of)+' 的首件';
    return '首件数据截至 '+(fa.as_of?hm(fa.as_of):'时间未知')+(fa.stale?'（本轮采集失败）':'');
  }
  function footerHtml(data) {
    const parts=['<p>'+esc(firstArticleText(data.first_article))+'</p>'];
    if(!data.calendar_available)parts.push('<p>排产端未发布休息日，空白日期不代表工作日。</p>');
    parts.push('<p>未安排时间：待排产 '+data.unscheduled.pending+' 项 · 暂不排产 '+data.unscheduled.hold+' 项 · 时间待核查 '+data.time_issues.length+' 项</p>');
    if(data.time_issues.length)parts.push('<details class="time-issues"><summary>时间待核查（'+data.time_issues.length+'）</summary>'+data.time_issues.map(cardHtml).join('')+'</details>');
    return parts.join('');
  }
  window.MachineBoardView={cardHtml,statusBadge,boardHtml,footerHtml,firstArticleText};
  if(!$('machineView')) return;
  let loaded=false,busy=false,start=null,lastData=null,opened=false,pendingReload=false;
  const auto=window.AutoRefresh?window.AutoRefresh.register('machine',{
    reload:context=>load(context),isBusy:()=>busy||!!(document.querySelector&&document.querySelector('#machineFooter details[open]'))
  }):null;
  async function request(url) {
    const response=await fetch(url);let result;
    try{result=await response.json();}catch(err){throw new Error('服务返回无效响应 ('+response.status+')，请核查服务日志');}
    if(!response.ok) throw new Error(typeof result.detail==='string'?result.detail:'请求失败 ('+response.status+')');
    return result;
  }
  const shift=(value,days)=>{const p=value.split('-').map(Number);return new Date(Date.UTC(p[0],p[1]-1,p[2]+days)).toISOString().slice(0,10);};
  async function load(autoContext=null) {
    if(busy)return false;const previousState=$('planState').textContent;busy=true;['machinePrev','machineToday','machineNext'].forEach(id=>{$(id).disabled=true;});$('planState').textContent='正在读取上机计划…';
    try{
      const data=await request('/api/sources/machine-plan'+(start?'?start='+start:''));if(autoContext&&!autoContext.canApply()){$('planState').textContent=previousState;return {deferred:true};}loaded=true;lastData=data;start=data.start;if(auto)auto.loaded(data);
      $('planDateRange').textContent=data.dates[0]+' ~ '+data.dates[data.dates.length-1];
      $('machineSources').textContent=window.PageSources?window.PageSources.line(data,[['计划',data.sources.plan],['流程卡',data.sources.card],['机加报工/首件',data.sources.actual.JJ]]):'';
      $('machineGrid').innerHTML=boardHtml(data);$('machineFooter').innerHTML=footerHtml(data);
      $('planState').textContent=data.plan_available?'':'计划尚未成功采集，暂无上机安排；请在排产端发布计划后等待自动采集，或在 A 上点“手动采集”。';
      return true;
    }catch(err){$('planState').textContent='上机计划读取失败：'+err.message+(lastData?' · 保留上次显示':'');return false;}
    finally{busy=false;['machinePrev','machineToday','machineNext'].forEach(id=>{$(id).disabled=false;});if(pendingReload){pendingReload=false;load();}}
  }
  window.MachineBoard={show(){opened=true;if(!loaded)load();},reload(){if(!opened)return;if(busy){pendingReload=true;return;}return load();}};
  $('machinePrev').addEventListener('click',()=>{if(lastData){start=shift(lastData.start,-7);load();}});
  $('machineNext').addEventListener('click',()=>{if(lastData){start=shift(lastData.start,7);load();}});
  $('machineToday').addEventListener('click',()=>{start=null;load();});
})();
