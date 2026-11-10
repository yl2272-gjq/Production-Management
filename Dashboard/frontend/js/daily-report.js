/* 加工日报: local GET only; changing date, page, search or details never collects shared sources. */
(function () {
  'use strict';
  const esc=value=>String(value==null?'':value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const units={JJ:'机加车间',HGX:'修整车间',PQ:'喷涂车间'};
  const SHIFTS=['day','night','all'],MEASURES=[['production','production'],['qualified','quality'],['scrap','quality']];
  const SHIFT_NAMES={day:'日班',night:'夜班',all:'全天'},MEASURE_NAMES={production:'报工',qualified:'合格',scrap:'报废'};
  // Match the backend's Beijing production day regardless of browser/source timezone.
  const md=v=>{
    if(!/T.*(?:Z|[+-]\d\d:\d\d)$/i.test(v||''))return '';
    const stamp=new Date(Date.parse(v)+8*60*60*1000);
    return Number.isFinite(stamp.getTime())?stamp.toISOString().slice(5,16).replace('-','/').replace('T',' '):'';
  };
  // available!==true covers a missing coverage row: unknown is never shown as zero.
  function cellText(value,available){return available!==true?'未接入':value==null?'—':String(value);}
  function cellsHtml(cells,channels) {
    return MEASURES.map(([m,ch])=>SHIFTS.map(s=>{const v=cells[s][m],red=m==='scrap'&&v!=null&&Number(v)>0;
      return '<td class="num'+(red?' scrap-count':'')+'">'+esc(cellText(v,channels[ch]))+'</td>';}).join('')).join('');
  }
  function shiftLine(cells,channels){return SHIFTS.map(s=>SHIFT_NAMES[s]+' '+MEASURES.map(([m,ch])=>MEASURE_NAMES[m]+' '+cellText(cells[s][m],channels[ch])).join(' · ')).join('；');}
  function recordsHtml(records) {
    if(!records)return '';
    return '<ul class="daily-records">'+records.map(r=>'<li>'+esc(md(r.recorded_at))+' '+esc(SHIFT_NAMES[r.shift])+' '+
      (r.channel==='production'?'报工 '+esc(r.production_qty):'合格 '+esc(r.qualified_qty)+' · 报废 '+esc(r.scrap_qty))+'（修订 '+esc(r.revision)+'）</li>').join('')+'</ul>';
  }
  function sfcHtml(items,channels) {
    return items.map(d=>'<article class="sfc-detail"><b>'+esc(d.sfc)+'</b> · '+esc(d.record_count!=null?d.record_count:(d.records||[]).length)+' 笔<p>'+esc(shiftLine(d.cells,channels))+'</p>'+recordsHtml(d.records)+'</article>').join('');
  }
  function partRowHtml(row) {
    return '<tr class="part-row"><td colspan="11"><b>'+esc(row.task_no_raw||row.task_no)+'</b> · '+esc(row.drawing_nos.join(' / ')||row.material_code)+' · '+esc(row.material_names.join(' / '))+
      (row.hidden_in_progress?' <small>（加工进度中已隐藏）</small>':'')+'</td></tr>';
  }
  function rowHtml(row,index,channels) {
    return '<tr class="proc-row" data-row="'+index+'"><td class="proc-name" title="工序代码 '+esc(row.procedure_code)+'">'+
      (row.seqs.length?'<span class="proc-seq">'+esc(row.seqs.join('/'))+'</span>':'')+'<b>'+esc(row.names.join(' / ')||row.procedure_code)+'</b></td>'+cellsHtml(row.cells,channels)+
      '<td><details class="daily-detail"><summary>'+esc(row.sfc_total)+' 张卡</summary><div class="detail-items">'+sfcHtml(row.sfc_details,channels)+'</div>'+
      '<p><button class="detail-prev" type="button" disabled>上一页</button> <span class="detail-info">1–'+row.sfc_details.length+' / 共 '+esc(row.sfc_total)+' 张</span> <button class="detail-next" type="button"'+(row.sfc_total<=50?' disabled':'')+'>下一页</button></p></details></td></tr>';
  }
  function tableHtml(data) {
    let last=null,html='';
    data.rows.forEach((row,i)=>{const key=JSON.stringify([row.task_no,row.material_code]);if(key!==last){html+=partRowHtml(row);last=key;}html+=rowHtml(row,i,data.channels);});
    return html;
  }
  function notesText(data) {
    const c=data.counts,n=[];
    if(c.revoked_excluded)n.push('另有已撤销卡的登记 '+c.revoked_excluded+' 笔未计入');
    if(c.voided_excluded)n.push('另有已作废 '+c.voided_excluded+' 笔未计入');
    if(c.uncatalogued)n.push('未采集卡目录的登记 '+c.uncatalogued+' 笔，请先采集最新流程卡');
    if(c.bad_time)n.push('登记时间待核查 '+c.bad_time+' 笔（不归入任何班次）');
    return n.join('；');
  }
  function windowText(w){return '日班 '+md(w.day[0])+'–'+md(w.day[1]).slice(-5)+' · 夜班 '+md(w.night[0])+'–'+md(w.night[1]);}
  function asOfText(data) {
    const end=Date.parse(data.window.all[1]),values=[data.as_of.production,data.as_of.quality];
    const text=[['生产',values[0]],['检验',values[1]]].map(([label,v])=>label+'数据截至 '+(v?md(v):'时间未知')).join(' · ');
    if(data.future)return text+' · 所选日期尚未开始';
    return values.some(v=>!v||Date.parse(v)<end)?text+' · 所选日期之后的登记需再次采集':text;
  }
  function summaryText(data) {
    return '本日 '+data.procedures+' 道工序有登记，共 '+data.counts.records+' 笔；按登记时间归班，只计当前有效卡，首件不计入；不同工序数量不相加。'+
      (data.filtered_total!==data.procedures?'（搜索后 '+data.filtered_total+' 道）':'');
  }
  function unavailableText(source) {
    if(source&&!source.available&&source.details&&source.details.not_published)return '报工尚未发布';
    if(source&&!source.available&&(source.state==='refresh_failed'||source.state==='unsupported'))return '采集失败，无数据';
    return '报工未接入';
  }
  window.DailyReportView={cellText,cellsHtml,tableHtml,sfcHtml,notesText,windowText,asOfText,summaryText,unavailableText};
  const $=id=>document.getElementById(id);
  if(!$('dailyView')) return;
  let unit='JJ',date=null,offset=0,lastData=null,sequence=0,loaded=false,opened=false,pendingRequests=0;
  const auto=window.AutoRefresh?window.AutoRefresh.register('daily',{
    reload:context=>load(context),isBusy:()=>pendingRequests>0||!!(document.querySelector&&document.querySelector('#dailyBody details[open]'))
  }):null;
  async function request(url) {
    const response=await fetch(url);let result;
    try{result=await response.json();}catch(err){throw new Error('服务返回无效响应 ('+response.status+')，请核查服务日志');}
    if(!response.ok) throw new Error(typeof result.detail==='string'?result.detail:'请求失败 ('+response.status+')');
    return result;
  }
  const shift=(value,days)=>{const p=value.split('-').map(Number);return new Date(Date.UTC(p[0],p[1]-1,p[2]+days)).toISOString().slice(0,10);};
  function pager(data) {
    const total=data.total||0;
    $('dailyPageInfo').textContent=total?'第 '+(data.offset+1)+'–'+Math.min(total,data.offset+data.limit)+' 个零件 / 共 '+total+' 个零件':'共 0 个零件';
    $('dailyPrevPage').disabled=data.offset===0;$('dailyNextPage').disabled=data.offset+data.limit>=total;
  }
  function render(data) {
    lastData=data;loaded=true;date=data.date;if(auto)auto.loaded(data);
    const name=units[data.unit]||data.unit;
    $('dailyTitle').textContent=name+'加工日报';$('dailyDate').value=data.date;
    $('dailyWindow').textContent=windowText(data.window);
    $('dailySources').textContent=window.PageSources?window.PageSources.line(data,[['流程卡',data.sources.card],[name+'报工',data.source]]):'';
    if(!data.source.available){
      $('dailyBody').innerHTML='';$('dailyAsOf').textContent='';$('dailySummary').textContent='';$('dailyNotes').textContent='';
      $('dailyEmpty').hidden=false;$('dailyEmpty').textContent=unavailableText(data.source);pager(data);return;
    }
    $('dailyAsOf').textContent=asOfText(data);$('dailySummary').textContent=summaryText(data);
    $('dailyBody').innerHTML=tableHtml(data);
    $('dailyEmpty').hidden=data.rows.length>0;
    $('dailyEmpty').textContent=data.counts.records?'没有符合搜索条件的工序。':'本日无登记（生产数据截至 '+(md(data.as_of.production)||'时间未知')+'）。';
    $('dailyNotes').textContent=notesText(data);pager(data);
  }
  async function load(autoContext=null) {
    pendingRequests++;
    const current=++sequence,query=new URLSearchParams({unit,offset,search:$('dailySearch').value.trim()});
    if(date)query.set('date',date);
    $('dailyPrevPage').disabled=$('dailyNextPage').disabled=true;
    try{const data=await request('/api/sources/daily?'+query);if(current!==sequence)return false;if(autoContext&&!autoContext.canApply()){if(lastData)pager(lastData);return {deferred:true};}render(data);return true;}
    catch(err){if(current===sequence){$('dailySummary').textContent='日报读取失败：'+err.message+(lastData?' · 保留上次显示':'');if(lastData)pager(lastData);}return false;}
    finally{pendingRequests--;}
  }
  async function loadDetails(details,next) {
    const tr=details.closest('tr'),row=lastData&&lastData.rows[Number(tr.dataset.row)];if(!row||details.dataset.busy==='1')return;
    const info=details.querySelector('.detail-info'),prev=details.querySelector('.detail-prev'),after=details.querySelector('.detail-next');
    details.dataset.busy='1';prev.disabled=after.disabled=true;let current=Number(details.dataset.offset||0);
    try{
      const q=new URLSearchParams({unit:lastData.unit,date:lastData.date,task_no:row.task_no,material_code:row.material_code,procedure_code:row.procedure_code,snapshot:lastData.data_version||lastData.snapshot,offset:next});
      const page=await request('/api/sources/daily/details?'+q);current=page.offset;details.dataset.offset=current;details.dataset.loaded='1';
      details.querySelector('.detail-items').innerHTML=sfcHtml(page.items,lastData.channels);
      info.textContent=page.total?(current+1)+'–'+(current+page.items.length)+' / 共 '+page.total+' 张':'共 0 张';
    }catch(err){info.textContent='明细读取失败，保留上一页：'+err.message;}
    finally{details.dataset.busy='';prev.disabled=current===0;after.disabled=current+50>=(row.sfc_total||0);}
  }
  // Records are fetched when a detail is first opened, then by explicit paging only.
  $('dailyBody').addEventListener('toggle',event=>{const d=event.target;if(d&&d.classList&&d.classList.contains('daily-detail')&&d.open&&d.dataset.loaded!=='1')loadDetails(d,0);},true);
  $('dailyBody').addEventListener('click',event=>{
    const button=event.target&&event.target.closest?event.target.closest('.detail-prev,.detail-next'):null;if(!button)return;
    const details=button.closest('details'),offsetNow=Number(details.dataset.offset||0);
    loadDetails(details,button.classList.contains('detail-prev')?Math.max(0,offsetNow-50):offsetNow+50);
  });
  $('dailyDate').addEventListener('change',()=>{date=$('dailyDate').value||null;offset=0;load();});
  $('dailyPrev').addEventListener('click',()=>{if(lastData){date=shift(lastData.date,-1);offset=0;load();}});
  $('dailyNext').addEventListener('click',()=>{if(lastData){date=shift(lastData.date,1);offset=0;load();}});
  $('dailyToday').addEventListener('click',()=>{date=null;offset=0;load();});
  $('dailyPrevPage').addEventListener('click',()=>{if(lastData){offset=Math.max(0,lastData.offset-lastData.limit);load();}});
  $('dailyNextPage').addEventListener('click',()=>{if(lastData){offset=lastData.offset+lastData.limit;load();}});
  if(window.CncUI&&window.CncUI.search)window.CncUI.search($('dailySearch'),()=>{offset=0;load();},()=>++sequence);
  window.DailyReport={
    show(next){opened=true;if(next!==unit||!loaded){unit=next;date=null;offset=0;$('dailySearch').value='';load();}},
    reload(){if(opened)return load();}
  };
})();
