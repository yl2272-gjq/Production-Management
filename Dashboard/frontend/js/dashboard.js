/* GET reads local cache; only the explicit collection button issues POST. */
(function () {
  'use strict';
  const units={JJ:'机加车间',HGX:'修整车间',PQ:'喷涂车间',CG:'采购部',ZL:'质量部'};
  const DIRECT=['CG','ZL'];
  const esc=value=>String(value==null?'':value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const unitName=code=>units[code]||code;
  const isDirect=row=>row.unit_codes&&row.unit_codes.length>0&&row.unit_codes.every(u=>DIRECT.includes(u));
  // Source-side ISO text shown as written (date + minute); the browser clock never rewrites it.
  const shortTime=value=>{const m=/^(\d{4}-\d\d-\d\d)T(\d\d:\d\d)/.exec(value||'');return m?m[1]+' '+m[2]:(value||'—');};
  const chipTime=value=>{const m=/^\d{4}-(\d\d-\d\d)T(\d\d:\d\d)/.exec(value||'');return m?m[1]+' '+m[2]:(value||'—');};
  // A failed collection whose source simply has not published yet (backend flag set only without any earlier success).
  const notPublished=s=>!!(s&&!s.available&&s.details&&s.details.not_published);
  const unpublishedText={card:'流程卡尚未发布',plan:'计划尚未发布',actual:'报工尚未发布'};
  const sourceKind=s=>String(s&&s.details&&s.details.source||'').split(':')[0];
  // Unknown actual: never connected, not yet published, or a real failed collection without any snapshot.
  function missingActual(row,sources) {
    const states=(row.unit_codes||[]).map(u=>sources&&sources.actual&&sources.actual[u]).filter(Boolean);
    if(states.some(s=>!s.available&&(s.state==='refresh_failed'||s.state==='unsupported')&&!notPublished(s)))return '采集失败，无数据';
    return states.some(notPublished)?'报工尚未发布':'实际未接入';
  }
  function qualifiedText(row,sources) {
    if(row.coverage==='none') return missingActual(row,sources);
    if(row.coverage==='partial') return '数据不全：已知 '+row.known_qualified_qty+' / '+row.known_required_qty+'（共 '+row.required_qty+'）';
    return row.qualified_qty+' / '+row.required_qty;
  }
  // Reported quantity: production channel for JJ/HGX/PQ; CG/ZL direct registration counts as reported and qualified.
  function reportText(row,sources) {
    if(isDirect(row)) return row.coverage==='full'?row.qualified_qty+' / '+row.required_qty:qualifiedText(row,sources);
    if(row.production_qty!=null) return row.production_qty+' / '+row.required_qty;
    const known=(row.sfc_details||[]).some(d=>d.production_qty!=null);
    return known?'数据不全：已知 '+(row.known_production_qty||'0')+'（共 '+row.required_qty+'）':missingActual(row,sources);
  }
  // Machining plan cells say "not yet published" only when the plan source itself has never published; HGX/PQ keep "not connected".
  function planText(row,sources) {
    const units=row.unit_codes||[row.unit_code];
    if(row.plan_state==='not_connected'&&units.includes('JJ')&&sources&&notPublished(sources.plan))return '计划尚未发布';
    const labels={not_applicable:'不适用',not_connected:'计划未接入',not_imported:'未导入排产',completed:'人工完工',deleted:'排产已删除',pending:'未排产',hold:'暂不排产',partial_coverage:'计划数据不全',partial:'部分排产'};
    if(['not_applicable','not_connected','not_imported','completed','deleted'].includes(row.plan_state)) return labels[row.plan_state];
    if(row.plan_state==='partial_coverage') return labels[row.plan_state]+'：已知 '+row.known_planned_qty;
    return row.planned_qty+' / '+(row.plan_required_qty||row.required_qty)+(labels[row.plan_state]?' '+labels[row.plan_state]:'');
  }
  // Plan item dates are shown from the source's own date text (month/day weekday); the browser clock is never used.
  const WEEKDAYS=['周日','周一','周二','周三','周四','周五','周六'];
  const planInstant=v=>{
    const m=/^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)/.exec(v||'');if(!m)return null;
    const check=new Date(Date.UTC(+m[1],+m[2]-1,+m[3]));
    if(check.getUTCFullYear()!==+m[1]||check.getUTCMonth()!==+m[2]-1||check.getUTCDate()!==+m[3]||+m[4]>23||+m[5]>59)return null;
    const text=String(v).replace(' ','T');const d=new Date(/[zZ]$|[+-]\d\d:\d\d$/.test(text)?text:text+'+08:00');
    return Number.isFinite(d.getTime())?d:null;
  };
  const dateParts=v=>{const d=planInstant(v);if(!d)return null;const b=new Date(d.getTime()+8*3600000);return [b.getUTCFullYear(),b.getUTCMonth()+1,b.getUTCDate()];};
  const dayLabel=v=>{const d=dateParts(v);return d?d[1]+'/'+d[2]+' '+WEEKDAYS[new Date(Date.UTC(d[0],d[1]-1,d[2])).getUTCDay()]:'—';};
  // Backend text is authoritative. Fallback is for date-only presentation, never a capacity calculation.
  function finishText(item) {
    if(item.text)return item.text;
    const start=planInstant(item.start_at),end=planInstant(item.end_at);
    const a=dateParts(item.start_at),b=dateParts(item.end_at);if(!a||!b||end<=start)return '时间待核查';
    const days=Math.round((Date.UTC(b[0],b[1]-1,b[2])-Date.UTC(a[0],a[1]-1,a[2]))/86400000);
    return days===0?'当日完成':days===1?'次日完成':'日产量未接入';
  }
  // Unknown or missing values are styled apart from real quantities; the text itself is unchanged.
  function valueHtml(text) {
    const t=String(text==null?'':text);
    const cls=/^采集失败/.test(t)?'val-failed':/^数据不全/.test(t)?'val-partial':/尚未发布|未接入|^不适用$/.test(t)?'val-muted':'';
    return cls?'<span class="'+cls+'">'+esc(t)+'</span>':esc(t);
  }
  // One decimal exactly like Python '%.1f': exact binary ties (x.25 / x.75) round half to even, everything else via toFixed.
  function oneDecimal(value) {
    const n=Number(value);if(!Number.isFinite(n))return null;
    if(Number.isInteger(n*4)&&Math.abs(n*4)%2===1){
      const tenths=Math.floor(Math.abs(n)*10),even=tenths%2===0,chosen=(even?tenths:tenths+1)/10;
      return (n<0?'-':'')+chosen.toFixed(1);
    }
    return n.toFixed(1);
  }
  const BACKEND_RATE=/^预计 (\d+(?:\.\d+)?) 件\/天$/;
  // Merge the backend arrangements per machine: earliest start, latest end, rates and anomalies kept per machine.
  function machineGroups(display) {
    const groups=new Map(),overlap=new Set();
    for(const iv of display.intervals||[])if(iv.status==='machine_overlap')(iv.machine_ids||[]).forEach(id=>overlap.add(String(id)));
    for(const a of display.arrangements||[]){
      const hasId=a.machine_id!=null&&a.machine_id!=='',key=hasId?'id:'+a.machine_id:'name:'+(a.machine_name||'');
      let g=groups.get(key);
      if(!g){g={name:a.machine_name||a.machine_id||'设备未知',items:[],valid:[],start:null,end:null,startText:null,endText:null,badTime:false,overlap:hasId&&overlap.has(String(a.machine_id))};groups.set(key,g);}
      g.items.push(a);
      const s=planInstant(a.start_at),e=planInstant(a.end_at);
      // Backend verdict wins; the browser check only adds safety for text it cannot read.
      if(a.text==='时间待核查'||!s||!e||e<=s){g.badTime=true;continue;}
      g.valid.push(a);
      if(!g.start||s<g.start){g.start=s;g.startText=a.start_at;}
      if(!g.end||e>g.end){g.end=e;g.endText=a.end_at;}
    }
    return [...groups.values()].sort((x,y)=>(x.start?x.start.getTime():Infinity)-(y.start?y.start.getTime():Infinity)||String(x.name).localeCompare(String(y.name)));
  }
  // What one machine line says: same day / next day by Beijing dates, otherwise its daily figure (or why there is none).
  function machineFinish(g) {
    if(!g.valid.length)return {text:'时间待核查',tone:'warn'};
    const a=dateParts(g.startText),b=dateParts(g.endText);
    const days=Math.round((Date.UTC(b[0],b[1]-1,b[2])-Date.UTC(a[0],a[1]-1,a[2]))/86400000);
    const hoursBad=g.valid.some(i=>i.capacity_status==='invalid_hours'||i.hours_warning||(i.capacity_status==='ok'&&!Number.isFinite(Number(i.daily_capacity))));
    if(days===0||days===1)return {text:days===0?'当日完成':'次日完成',tone:'',hoursBad};
    if(hoursBad)return {text:'工时待核查',tone:'warn'};
    if(g.valid.some(i=>i.capacity_status!=='ok'))return {text:'日产量未接入',tone:'muted'};
    const rates=[...new Set(g.valid.map(i=>{const m=BACKEND_RATE.exec(i.text||'');return m?m[1]:oneDecimal(i.daily_capacity);}))].sort((x,y)=>Number(x)-Number(y));
    return {text:'预计 '+(rates.length===1?rates[0]:rates[0]+'–'+rates[rates.length-1])+' 件/天',tone:''};
  }
  // Machining rows: one line per machine and the latest off-machine date; anomalies always visible, nothing folded.
  function planCellHtml(row,sources) {
    const units=row.unit_codes||[];
    if(!units.includes('JJ')||['not_applicable','not_connected','not_imported','completed','deleted'].includes(row.plan_state))return valueHtml(planText(row,sources));
    const display=row.plan_display||{arrangements:[],intervals:[]};
    const groups=machineGroups(display),lines=[];
    for(const g of groups){
      const f=machineFinish(g),notes=[];
      if(f.hoursBad)notes.push('工时待核查');
      if(g.badTime&&g.valid.length)notes.push('另有时间待核查安排');
      if(g.overlap)notes.push('安排时间重叠');
      const title=g.items.map(i=>(i.start_at||'—')+' → '+(i.end_at||'—')+'（计划项：'+(i.plan_item_ids||[]).join('、')+'）').join('\n');
      lines.push('<div class="plan-line'+(f.tone==='warn'||notes.length?' plan-line-warn':f.tone==='muted'?' plan-line-muted':'')+'" title="'+esc(title)+'"><b>'+esc(g.name)+'</b> <span class="plan-rate">'+esc(f.text)+'</span>'+
        (g.valid.length?'<small class="plan-dates"><span class="nw">上机 '+esc(dayLabel(g.startText))+'</span> · <span class="nw">下机 '+esc(dayLabel(g.endText))+'</span></small>':'')+
        notes.map(n=>'<small class="plan-warning">'+esc(n)+'</small>').join('')+'</div>');
    }
    if(groups.length){
      const timeBad=groups.some(g=>g.badTime)||(display.warnings||[]).some(w=>/时间待核查/.test(w));
      const latest=groups.filter(g=>g.end).sort((x,y)=>y.end-x.end)[0];
      if(timeBad||!latest)lines.push('<div class="plan-finish plan-finish-warn">最晚下机待核查</div>');
      else lines.push('<div class="plan-finish"><span>'+(['partial','pending','partial_coverage'].includes(row.plan_state)?'已排部分最晚下机':'最晚下机')+'</span> <b class="nw">'+esc(dayLabel(latest.endText))+'</b></div>');
    }
    const rest={pending:groups.length?'部分未排产':'未排产',partial:'部分未排产',hold:'暂不排产',partial_coverage:'计划数据不全'}[row.plan_state];
    if(rest)lines.push('<div class="plan-rest">'+esc(rest)+'</div>');
    return lines.join('')||esc('未排产');
  }
  function sourceHtml(label,source) {
    const labels={ok:'采集成功',never_connected:'尚未接入',refresh_failed:'刷新失败',unsupported:'版本不支持'};
    const v=source.version,channels=source.channels||{},channelLabels={production:'报工',quality:'检验',direct:'直接登记',plan:'计划'};
    return '<article class="source '+(source.state==='ok'?'':'source-warning')+'"><b>'+esc(label)+'</b> · '+esc(notPublished(source)?unpublishedText[sourceKind(source)]||'尚未发布':labels[source.state]||source.state)+
      (source.available&&source.state!=='ok'?' · 保留旧快照':'')+
      (source.cache_lagging?'<p class="error">展示缓存落后，需重新采集 · 旧快照 '+esc(source.snapshot_collected_at||'时间未知')+'</p>':'')+
      (source.task_catalog_lagging?'<p class="error">此来源采用的任务目录较旧，需在源模块手动采集并发布，再采集看板。</p>':'')+
      (source.task_catalog_comparison_unknown?'<p class="error">旧包缺少任务来源信息，无法比较目录新旧，请在源模块核查后重新发布。</p>':'')+
      '<p>版本 '+(v?esc(v.generation)+' · '+esc(v.publication_id):'尚无有效版本')+'</p><p>发布 '+esc(v&&v.published_at||'—')+'<br>采集 '+esc(source.last_success_at||'—')+'</p>'+
      Object.keys(channels).map(c=>'<p>'+esc(channelLabels[c]||c)+'：'+(channels[c].available?'已覆盖 '+esc(channels[c].covered_count)+' 道':'数据未接入')+(channels[c].enabled===0?' · 当前登记通道停用':'')+(channels[c].status==='refresh_failed'?' · 源端刷新失败，旧覆盖':'')+'</p>').join('')+
      (source.source_times?'<p>源库快照 '+esc(JSON.stringify(source.source_times))+'</p>':'')+'<small>'+esc(source.source_path||'')+'</small>'+(source.error?'<p class="error">'+esc(source.error)+'</p>':'')+'</article>';
  }
  const stateName={complete:'合格完成',incomplete:'未完成',unknown:'数据不全',data_error:'需核查'};
  function sourceFlags(source,now) {
    const published=source.version&&source.version.published_at,time=Date.parse(published),age=Number.isFinite(time)?Math.max(0,Math.floor((now-time)/3600000)):null;
    const unpublished=notPublished(source),failed=(source.state==='refresh_failed'||source.state==='unsupported')&&!unpublished;
    return {published,age,failed,unpublished,stale:age!==null&&age>=24,missing:!source.available&&!failed&&!unpublished,lag:!!(source.cache_lagging||source.task_catalog_lagging||source.task_catalog_comparison_unknown)};
  }
  // Compact always-visible chip: status, source publication time with age, last successful collection.
  function sourceTimeHtml(label,source,now=Date.now()) {
    const f=sourceFlags(source,now);
    const status=f.unpublished?unpublishedText[sourceKind(source)]||'尚未发布':f.failed?'刷新失败'+(source.available?' · 保留旧快照':''):source.available?(source.last_refresh_changed===false?'成功 · 版本未变':'采集成功'):'尚未接入';
    const tone=f.failed||f.lag?'is-bad':f.stale?'is-warn':f.missing||f.unpublished?'is-off':'is-ok';
    return '<article class="source-chip '+tone+'" title="源发布时间 '+esc(f.published||'—')+'；最后成功采集 '+esc(source.last_success_at||'—')+'"><span class="chip-head"><b>'+esc(label)+'</b><span class="chip-status">'+esc(status)+'</span></span>'+
      '<span class="chip-time">源发布 '+esc(chipTime(f.published))+(f.age===null?'':'（距今 '+f.age+' 小时）')+'</span><span class="chip-time">成功采集 '+esc(chipTime(source.last_success_at))+'</span>'+
      (source.task_catalog_lagging?'<span class="error">任务目录较旧</span>':'')+
      (source.task_catalog_comparison_unknown?'<span class="error">无法比较目录新旧</span>':'')+
      (source.cache_lagging?'<span class="error">展示缓存落后，需重新采集 · 旧快照 '+esc(chipTime(source.snapshot_collected_at)||'时间未知')+'</span>':'')+
      (f.stale?'<span class="chip-warn" title="请核查源端；此提示不判断是否有新登记">超过24小时未发布</span>':'')+'</article>';
  }
  function sourceDigest(list,now=Date.now()) {
    const flags=list.map(s=>sourceFlags(s,now)),count=fn=>flags.filter(fn).length;
    const parts=[[flags.filter((f,i)=>f.failed&&list[i].available).length,'刷新失败（保留旧数据）'],[flags.filter((f,i)=>f.failed&&!list[i].available).length,'采集失败（无数据）'],[count(f=>f.unpublished),'尚未发布'],[count(f=>f.lag),'旧快照或目录滞后'],[count(f=>f.stale),'超过24小时未发布'],[count(f=>f.missing),'尚未接入']].filter(p=>p[0]).map(p=>p[0]+' 项'+p[1]);
    // Folded line keeps the necessary freshness: latest successful collection and oldest source publication with its age.
    const latest=list.map(s=>s.last_success_at).filter(Boolean).sort().pop();
    const oldest=flags.filter(f=>f.published).sort((a,b)=>Date.parse(a.published)-Date.parse(b.published))[0];
    return '：'+(parts.length?parts.join('，'):list.length+' 项均采集成功')+'｜最近成功采集 '+chipTime(latest)+(oldest?'｜最早源发布 '+chipTime(oldest.published)+'（距今 '+oldest.age+' 小时）':'');
  }
  function planItemsHtml(plans) {
    if(!plans.length) return '暂无计划项';
    return plans.map(p=>'<div class="plan-item">'+esc(p.machine_name||'无当前设备安排')+' · '+esc(p.quantity)+' · '+esc({assigned:'已安排',pending:'待排产',hold:'暂不排产',completed:'人工完工',deleted:'排产已删除'}[p.state]||p.state)+'<br>'+esc(p.start_at||'—')+' → '+esc(p.end_at||'—')+(p.last_planned_start_at?'<p>最后历史安排 '+esc(p.last_planned_machine_name)+' · '+esc(p.last_planned_start_at)+' → '+esc(p.last_planned_end_at)+'</p>':'')+'<small>'+esc(p.plan_item_id)+(p.frozen?' · 冻结':'')+' · 工时来源 '+esc(p.hours_source||'—')+'</small></div>').join('');
  }
  function detailHtml(items,sources) {
    return items.map(d=>'<article class="sfc-detail"><b>'+esc(d.sfc)+'</b>'+(d.source_lifecycle==='revoked'?' · 已撤销（历史）':'')+' · '+esc(unitName(d.unit_code))+' · 数量 '+esc(d.required_qty)+'<p>'+(d.qualified_qty==null&&(DIRECT.includes(d.unit_code)||d.production_qty==null)?esc(missingActual({unit_codes:[d.unit_code]},sources))+(DIRECT.includes(d.unit_code)?' · 直接登记，报工即合格':''):(d.qualified_qty==null?'合格 '+esc(missingActual({unit_codes:[d.unit_code]},sources)):'合格 '+esc(d.qualified_qty))+(DIRECT.includes(d.unit_code)?' · 直接登记，报工即合格':' · 报工 '+esc(d.production_qty==null?'未接入':d.production_qty))+' · 最终报废 '+esc(d.scrap_qty==null?'未接入':d.scrap_qty)+(d.actual_state&&d.actual_state!=='ok'&&d.qualified_qty!==null?' · 旧实际快照':''))+'</p><p>'+esc((t=>t.startsWith('计划')?t:'计划 '+t)(planText(d,sources)))+'</p>'+planItemsHtml(d.plan_items)+(d.errors.length?'<p class="error">'+esc(d.errors.join('；'))+'</p>':'')+'</article>').join('');
  }
  // Part-level counts by procedure. Unknown procedures are counted apart, never as zero or done.
  function partProgress(rows) {
    const n=v=>Number(v),plan={done:0,total:0,unknown:0,manual:0},report={done:0,total:rows.length,unknown:0},qual={done:0,total:rows.length,unknown:0,check:0};
    const unitsSeen=new Set();
    for(const row of rows){
      (row.unit_codes||[]).forEach(u=>unitsSeen.add(u));
      if((row.unit_codes||[]).includes('JJ')){
        plan.total++;
        if(row.plan_state==='assigned')plan.done++;
        else if(['not_connected','not_imported','partial_coverage'].includes(row.plan_state))plan.unknown++;
        else if(row.plan_state==='completed')plan.manual++;
      }
      const reported=isDirect(row)?(row.coverage==='full'?row.qualified_qty:null):row.production_qty;
      if(reported==null)report.unknown++;else if(n(reported)>=n(row.required_qty))report.done++;
      if(row.status==='complete')qual.done++;else if(row.status==='data_error')qual.check++;else if(row.status==='unknown')qual.unknown++;
    }
    plan.note=plan.total?'':[...unitsSeen].some(u=>u==='HGX'||u==='PQ')?'计划未接入':'不适用';
    return {plan,report,qual};
  }
  function laneHtml(kind,p,unit='道') {
    if(!p.total) return '<div class="lane lane-'+kind+' lane-na">'+esc(p.note||'不适用')+'</div>';
    const pct=v=>(100*v/p.total).toFixed(2)+'%',extra=[];
    if(p.unknown)extra.push(p.unknown+' '+unit+'未知');if(p.check)extra.push(p.check+' '+unit+'需核查');if(p.manual)extra.push(p.manual+' 道人工完工');
    return '<div class="lane lane-'+kind+(p.done===p.total?' lane-full':'')+'"><span class="lane-num"><b>'+p.done+'</b> / '+p.total+' '+unit+'</span>'+
      '<span class="lane-bar" aria-hidden="true"><i class="seg-done" style="width:'+pct(p.done)+'"></i><i class="seg-unknown" style="width:'+pct(p.unknown+(p.check||0))+'"></i></span>'+
      (extra.length?'<span class="lane-note">'+esc(extra.join('，'))+'</span>':'')+'</div>';
  }
  function partStatus(rows) {
    const s=rows.map(r=>r.status);
    return s.includes('data_error')?'data_error':s.every(v=>v==='complete')?'complete':s.includes('unknown')?'unknown':'incomplete';
  }
  // Card operation numbers (seq) for a procedure row; different cards may number the same procedure differently.
  const seqsOf=row=>[...new Set((row.sfc_details||[]).map(d=>Number(d.seq)).filter(Number.isFinite))].sort((a,b)=>a-b);
  function groupRows(rows) {
    const groups=[],byKey=new Map();
    rows.forEach((row,index)=>{const key=JSON.stringify([row.task_no,row.material_code]);let g=byKey.get(key);
      if(!g){g={key,items:[]};byKey.set(key,g);groups.push(g);}g.items.push({row,index,seq:seqsOf(row)[0]});});
    // Display order inside a part follows the card's operation number, then procedure code; aggregation is untouched.
    for(const g of groups){
      g.items.sort((a,b)=>(a.seq===undefined)-(b.seq===undefined)||(a.seq||0)-(b.seq||0)||String(a.row.procedure_code).localeCompare(String(b.row.procedure_code)));
      g.rows=g.items.map(i=>i.row);g.indexes=g.items.map(i=>i.index);delete g.items;
    }
    return groups;
  }
  function scrapHtml(row) {
    const partial=row.scrap_qty==null;
    const value=partial?row.known_scrap_qty:row.scrap_qty;
    if(!Number.isFinite(Number(value))||Number(value)<=0)return '';
    return '<span class="scrap-count">报废：'+esc(value)+(partial?'（已知）':'')+'</span>';
  }
  function hideButton(row,readOnly) {
    return readOnly?'':'<button class="toggle-hide" type="button">'+(row.hidden?'显示此组':'隐藏此组')+'</button>';
  }
  // Procedure row inside a part; rowHtml stays the per-procedure view used by tests and the hidden placeholder.
  function rowHtml(row,options={}) {
    const sources=options.sources;
    const preference=(options.inGroup?'':hideButton(row,options.readOnly))+(row.hidden&&!options.inGroup?'<small>已隐藏 · 仍计入当前统计</small>':'')+(row.new_hidden_sfcs&&row.new_hidden_sfcs.length&&!options.inGroup?'<p class="error">隐藏组有新卡：'+esc(row.new_hidden_sfcs.join('、'))+'，请核查</p>':'');
    if(row.hidden&&!options.showHidden)return '<tr><td>'+esc(row.task_no)+'</td><td>'+esc(row.material_code)+'</td><td>'+esc(row.procedure_code)+'</td><td colspan="5">'+preference+'</td></tr>';
    const total=row.sfc_total||row.sfc_details.length;
    return '<tr class="proc-row '+esc(row.status)+'"'+(options.parent!=null?' data-parent="'+options.parent+'"':'')+(options.index!=null?' data-row="'+options.index+'"':'')+(options.collapsed?' hidden':'')+'>'+
      '<td class="proc-name" colspan="2" title="工序代码 '+esc(row.procedure_code)+'">'+(seqsOf(row).length?'<span class="proc-seq">'+esc(seqsOf(row).join('/'))+'</span>':'')+'<b>'+esc(row.names.join(' / ')||row.procedure_code)+'</b><small>'+esc(row.unit_codes.map(unitName).join(' / '))+'</small></td>'+
      '<td class="num">'+esc(row.required_qty)+'</td>'+
      '<td class="cell-plan">'+planCellHtml(row,sources)+'</td>'+
      '<td class="cell-report">'+valueHtml(reportText(row,sources))+(isDirect(row)?'<small>直接登记，报工即合格</small>':'')+'</td>'+
      '<td class="cell-qual">'+valueHtml(qualifiedText(row,sources))+scrapHtml(row)+'</td>'+
      '<td><span class="state state-'+esc(row.status)+'">'+esc(stateName[row.status])+'</span>'+(row.revoked_sfc_count?'<small>历史含撤销 '+row.revoked_sfc_count+' 张</small>':'')+(row.stale_sources&&row.stale_sources.length?'<small class="error">存在旧来源快照</small>':'')+(row.catalog_reference_warning?'<small class="error">请先刷新卡目录</small>':'')+'</td>'+
      '<td>'+preference+'<details><summary>'+total+' 张卡</summary><div class="detail-items">'+detailHtml(row.sfc_details,sources)+'</div><p><button class="detail-prev" disabled>上一页</button> <span class="detail-info">1–'+row.sfc_details.length+' / 共 '+total+' 张</span> <button class="detail-next" '+(total<=50?'disabled':'')+'>下一页</button></p></details></td></tr>';
  }
  function toggleButton(cls,open,label,text) {
    return '<button class="'+cls+'" type="button" aria-expanded="'+open+'" aria-label="'+esc(label)+'"><span class="chev" aria-hidden="true"></span>'+esc(text)+'</button>';
  }
  // Part row: task no. leads so a task search lists its parts; procedures fold beneath.
  function partHtml(group,gi,options) {
    const rows=group.rows,first=rows[0],expanded=!!options.expanded,readOnly=options.readOnly,status=partStatus(rows),p=partProgress(rows);
    const qtys=[...new Set(rows.map(r=>r.required_qty))],qty=qtys.length===1?qtys[0]:qtys.map(Number).sort((a,b)=>a-b).filter((v,i,a)=>i===0||i===a.length-1).join('–');
    const warn=first.new_hidden_sfcs&&first.new_hidden_sfcs.length?'<p class="error">隐藏组有新卡：'+esc(first.new_hidden_sfcs.join('、'))+'，请核查</p>':'';
    // Drawing no. and part name lead; the material code (group key) stays searchable and on hover.
    const part='<td class="part-info" title="物料代码 '+esc(first.material_code)+'"><b class="part-drawing">'+(first.drawing_nos.length?first.drawing_nos:[first.material_code]).map(d=>'<span class="nw">'+esc(d)+'</span>').join(' / ')+'</b><span class="part-name">'+esc(first.material_names.join(' / '))+'</span></td>';
    const mat=' data-material="'+esc(first.material_code)+'"';
    if(first.hidden&&!options.showHidden)
      return '<tr class="part-row part-hidden" data-part="'+gi+'"'+mat+'><td class="part-task">'+esc(first.task_no)+'</td>'+part+'<td colspan="6"><small>已隐藏 · 仍计入当前统计（'+rows.length+' 道工序）</small>'+hideButton(first,readOnly)+warn+'</td></tr>';
    return '<tr class="part-row part-'+status+'" data-part="'+gi+'"'+mat+'><td class="part-task">'+toggleButton('part-toggle',expanded,'展开或收起 '+first.task_no+' '+first.material_code+' 的工序',first.task_no)+'<small>'+rows.length+' 道工序'+(first.hidden?' · 已隐藏':'')+'</small></td>'+part+
      '<td class="num">'+esc(qty)+'</td><td>'+laneHtml('plan',p.plan)+'</td><td>'+laneHtml('report',p.report)+'</td><td>'+laneHtml('qual',p.qual)+'</td>'+
      '<td><span class="state state-'+status+'">'+esc(stateName[status])+'</span></td><td>'+hideButton(first,readOnly)+warn+'</td></tr>'+
      rows.map((row,k)=>rowHtml(row,{inGroup:true,showHidden:true,readOnly,sources:options.sources,parent:gi,index:group.indexes[k],collapsed:!expanded})).join('');
  }
  window.DashboardView={esc,unitName,qualifiedText,reportText,planText,planCellHtml,valueHtml,oneDecimal,finishText,dayLabel,sourceHtml,sourceTimeHtml,sourceDigest,rowHtml,partProgress,partHtml,groupRows};
  const $=id=>document.getElementById(id);
  if(!$('progressApp')) return;
  const PAGE=20,openParts=new Set();
  let currentUnit='',lastData=null,lastGroups=[],requestSequence=0,summaryOffset=0,legacyOffset=0,pendingRequests=0;
  const auto=window.AutoRefresh?window.AutoRefresh.register('progress',{
    reload:context=>load(summaryOffset,legacyOffset,context),
    isBusy:()=>pendingRequests>0||!!(document.querySelector&&document.querySelector('#summaryBody details[open]'))
  }):null;
  async function request(url,options) {
    const response=await fetch(url,options);
    let result;
    try {result=await response.json();} catch(err) {throw new Error('服务返回无效响应 ('+response.status+')，请核查服务日志');}
    if(!response.ok) throw new Error(typeof result.detail==='string'?result.detail:'请求失败 ('+response.status+')');
    return result;
  }
  function sourceList(sources) {return [['流程卡目录',sources.card],['机加车间计划',sources.plan]].concat(Object.keys(units).map(u=>[unitName(u)+'实际',sources.actual[u]]));}
  function renderTable() {
    const data=lastData,readOnly=document.body.dataset.readOnly==='true',showHidden=$('showHidden').checked;
    lastGroups=groupRows(data.rows);
    $('summaryBody').innerHTML=lastGroups.map((g,gi)=>partHtml(g,gi,{expanded:openParts.has(g.key),readOnly,showHidden,sources:data.sources})).join('');
  }
  function render(data) {
    lastData=data;if(auto)auto.loaded(data);const sources=data.sources;
    $('sourceStates').innerHTML=sourceList(sources).map(p=>sourceHtml(p[0],p[1])).join('');
    renderTimes();
    renderTable();
    summaryOffset=data.offset||0;legacyOffset=data.legacy_offset||0;
    pager('summary',data.total==null?data.rows.length:data.total,summaryOffset,groupRows(data.rows).length,data.page_by==='part'?PAGE:50,data.page_by==='part'?'个零件':'项');
    pager('legacy',data.legacy_total==null?data.legacy_plans.length:data.legacy_total,legacyOffset,data.legacy_plans.length,50,'项');
    $('emptyState').hidden=data.rows.length>0;
    $('emptyState').textContent=data.rows.length||sources.card.available?'没有符合条件的工序。':'流程卡目录尚未成功采集；请先接入卡目录，再点“手动采集”。';
    $('hiddenCount').textContent=data.hidden_count?'已隐藏 '+data.hidden_count+' 个零件，仍计入统计。':'';
    const t=data.totals;
    $('scopeInfo').textContent=(data.scope==='including_revoked_history'?'历史核对（含已撤销）：':'当前有效卡：')+(t.tasks==null?'':t.tasks+' 个任务，')+(t.parts==null?'':t.parts+' 个零件，')+'共 '+t.rows+' 道工序'+(data.filtered_count!==t.rows?'，筛选后 '+data.filtered_count+' 道':'')+'。';
    const unknown=data.unknown_card_op_ids;$('catalogWarning').hidden=!unknown.length;
    $('catalogWarning').textContent=unknown.length?'存在 '+unknown.length+' 道未采集的卡工序引用，请先刷新卡目录。记录已保留，当前分母不能代表这些新卡。'+unknown.join('、'):'';
    $('legacyCount').textContent=data.legacy_total==null?data.legacy_plans.length:data.legacy_total;$('legacyBody').innerHTML=planItemsHtml(data.legacy_plans);
    if($('progressSources')&&window.PageSources){
      const selected=currentUnit?[currentUnit]:Object.keys(units),pairs=[['流程卡',sources.card]];
      if(!currentUnit||currentUnit==='JJ')pairs.push(['计划',sources.plan]);
      selected.forEach(unit=>pairs.push([unitName(unit)+(DIRECT.includes(unit)?'直接登记':'报工'),sources.actual[unit]]));
      $('progressSources').textContent=window.PageSources.line(data,pairs);
    }
  }
  function renderTimes() {
    if(!lastData||!$('sourceTimes')) return;
    const list=sourceList(lastData.sources);
    $('sourceTimes').innerHTML=list.map(p=>sourceTimeHtml(p[0],p[1])).join('');
    if($('sourceDigest')){const sources=list.map(p=>p[1]),f=sources.map(s=>sourceFlags(s,Date.now()));
      const text=sourceDigest(sources),cut=text.indexOf('｜'),tone=f.some(x=>x.failed||x.lag)?'digest-bad':f.some(x=>x.stale||x.missing)?'digest-warn':'';
      $('sourceDigest').innerHTML='<span class="'+tone+'">'+esc(text.slice(0,cut))+'</span>'+esc(text.slice(cut));}
  }
  // Folded by default; the choice is a per-terminal convenience only (storage may be unavailable).
  if($('sourcePanel')){
    try{$('sourcePanel').open=localStorage.getItem('dashboard.sourcePanelOpen')==='1';}catch(err){}
    $('sourcePanel').addEventListener('toggle',()=>{try{localStorage.setItem('dashboard.sourcePanelOpen',$('sourcePanel').open?'1':'0');}catch(err){}});
  }
  // Advance age labels locally; never collect or fetch on a clock tick.
  setInterval(renderTimes,60000);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden) renderTimes();});
  function pager(prefix,total,offset,count,size,noun){const info=$(prefix+'PageInfo');if(!info)return;info.textContent=total?`第 ${offset+1}–${offset+count} ${noun} / 共 ${total} ${noun}`:'共 0 '+noun;$(prefix+'Prev').disabled=offset===0;$(prefix+'Next').disabled=offset+size>=total;}
  async function load(offset=summaryOffset,oldOffset=legacyOffset,autoContext=null) {
    pendingRequests++;
    const sequence=++requestSequence,query=new URLSearchParams({unit:currentUnit,search:$('searchInput').value.trim(),status:$('statusFilter').value,limit:PAGE,page_by:'part',offset,legacy_offset:oldOffset,include_revoked:$('includeRevoked').checked});
    ['summaryPrev','summaryNext','legacyPrev','legacyNext'].forEach(id=>{if($(id))$(id).disabled=true;});
    try {
      const data=await request('/api/sources/summary?'+query);if(sequence!==requestSequence) return false;if(autoContext&&!autoContext.canApply()){if(lastData){pager('summary',lastData.total,summaryOffset,groupRows(lastData.rows).length,PAGE,'个零件');pager('legacy',lastData.legacy_total,legacyOffset,lastData.legacy_plans.length,50,'项');}return {deferred:true};}render(data);
      if($('actionStatus').textContent.startsWith('本地快照读取失败：'))$('actionStatus').textContent='已重新读取本地快照。';
      return true;
    } catch(err) {if(sequence===requestSequence) {$('actionStatus').textContent='本地快照读取失败：'+err.message+(lastData?' · 保留页面上次结果':'');if(lastData){pager('summary',lastData.total,summaryOffset,groupRows(lastData.rows).length,PAGE,'个零件');pager('legacy',lastData.legacy_total,legacyOffset,lastData.legacy_plans.length,50,'项');}}return false;}
    finally{pendingRequests--;}
  }
  // Show/hide procedure rows in place so open SFC details and their paging survive a toggle.
  function applyVisibility() {
    const body=$('summaryBody');if(!body.querySelectorAll)return;
    body.querySelectorAll('tr.part-row').forEach(tr=>{const g=lastGroups[Number(tr.dataset.part)],b=tr.querySelector('.part-toggle');if(g&&b)b.setAttribute('aria-expanded',String(openParts.has(g.key)));});
    body.querySelectorAll('tr.proc-row').forEach(tr=>{const g=lastGroups[Number(tr.dataset.parent)];if(g)tr.hidden=!openParts.has(g.key);});
  }
  const flip=(set,key)=>{if(set.has(key))set.delete(key);else set.add(key);};
  // One delegated handler covers part toggles, preference buttons and per-procedure SFC paging.
  $('summaryBody').addEventListener('click',async event=>{
    const target=event.target&&event.target.closest?event.target:null;if(!target||!lastData)return;
    const toggle=target.closest('.part-toggle');
    if(toggle){const g=lastGroups[Number(toggle.closest('tr').dataset.part)];if(g){flip(openParts,g.key);applyVisibility();}return;}
    const hide=target.closest('.toggle-hide');
    if(hide){
      const tr=hide.closest('tr'),g=lastGroups[Number(tr.dataset.part)],row=g&&g.rows[0];if(!row)return;hide.disabled=true;
      try{await request('/api/sources/hidden',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task_no:row.task_no,material_code:row.material_code,procedure_code:row.procedure_code,hidden:!row.hidden})});await load();$('actionStatus').textContent='显示偏好已保存，源卡与统计未变。';}
      catch(err){$('actionStatus').textContent='偏好保存失败，保留当前显示：'+err.message;}
      finally{hide.disabled=false;}
      return;
    }
    const pageButton=target.closest('.detail-prev,.detail-next');
    if(pageButton){
      const tr=pageButton.closest('tr'),row=lastData.rows[Number(tr.dataset.row)],details=pageButton.closest('details');if(!row||!details||details.dataset.busy==='1')return;
      const total=row.sfc_total||0,offset=Number(details.dataset.offset||0),next=pageButton.classList.contains('detail-prev')?Math.max(0,offset-50):offset+50;
      const prev=details.querySelector('.detail-prev'),after=details.querySelector('.detail-next'),info=details.querySelector('.detail-info');
      details.dataset.busy='1';prev.disabled=after.disabled=true;let current=offset;
      try{const q=new URLSearchParams({task_no:row.task_no,material_code:row.material_code,procedure_code:row.procedure_code,snapshot:lastData.data_version||lastData.snapshot,unit:currentUnit,offset:next,include_revoked:$('includeRevoked').checked});const page=await request('/api/sources/details?'+q);current=page.offset;details.dataset.offset=current;details.querySelector('.detail-items').innerHTML=detailHtml(page.items,lastData.sources);info.textContent=(page.total?`${current+1}–${current+page.items.length} / 共 ${page.total} 张`:'共 0 张');}
      catch(err){info.textContent='明细读取失败，保留上一页：'+err.message;}finally{details.dataset.busy='';prev.disabled=current===0;after.disabled=current+50>=total;}
    }
  });
  function setAll(open){openParts.clear();if(open)lastGroups.forEach(g=>openParts.add(g.key));applyVisibility();}
  if($('expandAll'))$('expandAll').addEventListener('click',()=>setAll(true));
  if($('collapseAll'))$('collapseAll').addEventListener('click',()=>setAll(false));
  if ($('refreshSources')) $('refreshSources').addEventListener('click',async function () {
    this.disabled=true;$('actionStatus').textContent='正在采集，逐来源校验…';
    try {
      const s=await request('/api/sources/refresh',{method:'POST'});
      const failures=[s.card,s.plan].concat(Object.values(s.actual)).filter(v=>v.state!=='ok').length;
      $('actionStatus').textContent=failures?'采集结束 · '+failures+' 个来源未成功，旧数据及时间已保留；请查看来源详情。':'采集成功 · 已采用各来源独立版本。';await load();if(window.DailyReport)window.DailyReport.reload();if(window.MachineBoard)window.MachineBoard.reload();
    } catch(err) {$('actionStatus').textContent='采集请求失败：'+err.message+' · 保留上次显示，请核对来源状态。';}
    finally {this.disabled=false;}
  });
  // Side navigation: progress keeps the unit filter; daily and machine views do their own local GETs.
  function selectView(button) {
    const view=button.dataset.view||'progress',unit=button.dataset.unit||'';
    if(window.AutoRefresh)window.AutoRefresh.activate(view);
    $('unitViews').querySelectorAll('button').forEach(b=>{if(b.classList)b.classList.toggle('selected',b===button);b.setAttribute('aria-pressed',String(b===button));});
    if($('progressView'))$('progressView').hidden=view!=='progress';
    if($('dailyView'))$('dailyView').hidden=view!=='daily';
    if($('machineView'))$('machineView').hidden=view!=='machine';
    // The fragment names a page only (no filters), so a workshop TV can open its view directly.
    try{if(window.history&&window.history.replaceState)window.history.replaceState(null,'','#'+(unit||'all')+'/'+view);}catch(err){}
    if(view==='machine'){if(window.MachineBoard)window.MachineBoard.show();return undefined;}
    if(view==='daily'){if(window.DailyReport)window.DailyReport.show(unit);return undefined;}
    if(currentUnit===unit&&lastData)return undefined;
    currentUnit=unit;if($('planLegend'))$('planLegend').hidden=!['','JJ'].includes(currentUnit);return load(0,0);
  }
  function initialButton() {
    try{
      const m=/^#(all|JJ|HGX|PQ|CG|ZL)\/(progress|daily|machine)$/.exec(window.location&&window.location.hash||'');if(!m)return null;
      return [...$('unitViews').querySelectorAll('button')].find(b=>(b.dataset.unit||'all')===m[1]&&(b.dataset.view||'progress')===m[2])||null;
    }catch(err){return null;}
  }
  $('unitViews').querySelectorAll('button').forEach(button=>button.addEventListener('click',()=>selectView(button)));
  CncUI.search($('searchInput'),()=>load(0,0),()=>++requestSequence);
  $('statusFilter').addEventListener('change',()=>load(0,0));
  $('includeRevoked').addEventListener('change',()=>load(0,0));
  $('showHidden').addEventListener('change',()=>{if(lastData)renderTable();});
  for(const prefix of ['summary','legacy'])for(const [direction,sign] of [['Prev',-1],['Next',1]])if($(prefix+direction))$(prefix+direction).onclick=()=>load(prefix==='summary'?Math.max(0,summaryOffset+sign*PAGE):summaryOffset,prefix==='legacy'?Math.max(0,legacyOffset+sign*50):legacyOffset);
  if ($('saveSources')) $('saveSources').addEventListener('click',async function () {
    this.disabled=true;
    try {await request('/api/config',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({card_source:$('cardSource').value.trim(),plan_source:$('planSource').value.trim(),actual_source:$('actualSource').value.trim()})});$('configStatus').textContent='路径已保存，点击“手动采集”后采用新来源。';}
    catch(err) {$('configStatus').textContent='保存失败：'+err.message;} finally {this.disabled=false;}
  });
  if ($('saveSources')) request('/api/config').then(c=>{for(const pair of [['cardSource','card_source'],['planSource','plan_source'],['actualSource','actual_source']]) $(pair[0]).value=c[pair[1]]||'';}).catch(err=>{$('configStatus').textContent='配置读取失败：'+err.message;});
  const first=initialButton(),started=first?selectView(first):undefined;
  if(!first&&window.AutoRefresh)window.AutoRefresh.activate('progress');
  Promise.resolve(started||load()).then(()=>{if(lastData) $('actionStatus').textContent='已读取本地快照 · 页面会检查新数据，空闲时自动更新。';if(window.AutoRefresh)window.AutoRefresh.start();});
})();
