/* "本页数据" line for the daily report and machine plan; reads public source states only, never fetches. */
(function () {
  'use strict';
  const chip=(v,seconds)=>{const m=/^\d{4}-(\d\d-\d\d)T(\d\d:\d\d)(?::(\d\d))?/.exec(v||'');return m?m[1]+' '+m[2]+(seconds?':'+(m[3]||'00'):''):'时间未知';};
  function roundOf(sources) {
    const all=[sources.card,sources.plan].concat(Object.values(sources.actual||{})).filter(Boolean);
    return all.map(s=>s.round).filter(Boolean).sort((a,b)=>String(a.started_at).localeCompare(String(b.started_at))).pop()||null;
  }
  function stateText(source,round) {
    if(!source)return '无数据';
    if(!source.available&&source.details&&source.details.not_published)return '尚未发布';
    if(!source.available)return (source.state==='refresh_failed'||source.state==='unsupported')?'采集失败，无数据':'尚未接入';
    const version='第 '+source.version.generation+' 版';
    if(source.state!=='ok')return version+'（本轮采集失败，显示 '+chip(source.snapshot_collected_at||source.last_success_at)+' 采集的数据）';
    if(!source.round||!round||source.round.id!==round.id)return version+'（未参加最近一轮采集）';
    return version+(source.round.result==='unchanged'?'（版本未变）':'（本轮成功）');
  }
  const clock=()=>new Date(Date.now()+8*3600000).toISOString().slice(11,19);
  let checkedAt=null;
  function autoText(info,data) {
    const auto=info.auto_collect||{},suffix=' · 最近检查 '+(checkedAt||'时间未知');
    if(!auto.enabled)return '自动采集未开启，数据需在 A 上手动采集'+suffix;
    const sources=data&&data.sources||{},all=[sources.card,sources.plan].concat(Object.values(sources.actual||{})).filter(Boolean);
    const collected=all.map(s=>s.snapshot_collected_at||s.last_success_at).filter(Boolean).sort().pop();
    const match=/T(\d\d:\d\d)/.exec(collected||'');
    if(auto.consecutive_failures>=3)return '自动采集连续失败，正在显示 '+(match?match[1]:'时间未知')+' 的数据，请在 A 上查看来源详情'+suffix;
    if(!auto.healthy)return '自动采集已停止，请检查 A 上的看板服务'+suffix;
    const seconds=auto.interval_seconds||60;
    return '自动采集：每 '+(seconds%60===0?seconds/60+' 分钟':seconds+' 秒')+suffix;
  }
  function update(info,data) {
    checkedAt=clock();
    if(typeof document==='undefined')return;
    const text=autoText(info,data),warning=!(info.auto_collect&&info.auto_collect.enabled&&info.auto_collect.healthy);
    for(const id of ['progressSources','dailySources','machineSources']){
      const node=document.getElementById(id);if(!node||!node.textContent)continue;
      node.textContent=node.textContent.split(' · 自动采集')[0]+' · '+text;
    }
    const digest=document.getElementById('autoCollectDigest');if(digest)digest.textContent='｜'+text;
    const health=document.getElementById('autoCollectStatus');if(health){health.hidden=!warning;health.textContent=warning?text:'';}
  }
  function line(data,pairs) {
    const round=roundOf(data.sources),parts=[round?'采集轮次 '+chip(round.started_at,true):'尚未采集'];
    pairs.forEach(([label,source])=>{
      parts.push(label+' '+stateText(source,round));
      if(source&&source.regression_warnings){
        const w=source.regression_warnings,actual=[],first=[];
        if(w.actual_missing>0)actual.push('报工记录减少 '+w.actual_missing+' 笔');
        if(w.actual_revision_back>0)actual.push((actual.length?'':'报工记录')+'修订倒退 '+w.actual_revision_back+' 笔');
        if(w.first_article_missing>0)first.push('首件记录减少 '+w.first_article_missing+' 笔');
        if(w.first_article_revision_back>0)first.push((first.length?'':'首件记录')+'修订倒退 '+w.first_article_revision_back+' 笔');
        const groups=[actual.join('、'),first.join('、')].filter(Boolean);
        if(groups.length)parts.push(label+'：'+groups.join('；')+'，可能为来源恢复，请核对');
      }
    });
    if(data.refresh_in_progress)parts.push('采集进行中，页面数据可能部分更新，完成后请重新读取');
    return '本页数据：'+parts.join(' · ')+' · '+autoText(data,data);
  }
  window.PageSources={chip,roundOf,stateText,line,autoText,update};
})();
