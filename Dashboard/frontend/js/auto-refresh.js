/* The version GET reads local metadata. Reload only the visible view, preserving its controls. */
(function () {
  'use strict';
  const views=new Map(),$=id=>document.getElementById(id);
  let active=null,timer=null,running=false,checking=false,lastActivity=-Infinity,activity=0,epoch=0,latest=null;
  const hm=value=>{const match=/T(\d\d:\d\d:\d\d)/.exec(value||'');return match?match[1]:'时间未知';};
  const status=text=>{if($('actionStatus'))$('actionStatus').textContent=text;};
  const collectingText='采集进行中，暂不自动更新页面；可点此更新。';
  let beforeCollectionStatus=null;
  function updateCollectionStatus(info){
    const node=$('actionStatus');if(!node)return;
    if(info.refresh_in_progress){
      if(beforeCollectionStatus===null){beforeCollectionStatus=node.textContent;status(collectingText);}
    }else if(beforeCollectionStatus!==null){
      const previous=beforeCollectionStatus;beforeCollectionStatus=null;
      // Other reads or user actions may have replaced our temporary message.
      if(node.textContent===collectingText)status(previous);
    }
  }
  const current=()=>views.get(active);
  function updateStatus(info,record){if(window.PageSources&&window.PageSources.update)window.PageSources.update(info,record&&record.data||{});}
  let bannerButton=null,bannerRecord=null,bannerVersion=null;
  function banner(record){
    const node=$('autoRefreshBanner');if(!node)return;
    node.hidden=!(record&&record.pending);
    if(node.hidden)return;
    if(!bannerButton){
      bannerButton=document.createElement('button');bannerButton.type='button';
      bannerButton.addEventListener('click',()=>apply(current(),true));node.appendChild(bannerButton);
    }
    if(bannerRecord!==record||bannerVersion!==record.pending.data_version){
      bannerButton.textContent='有新数据（'+hm(record.pending.round&&record.pending.round.started_at)+'），点此更新';
      bannerRecord=record;bannerVersion=record.pending.data_version;
    }
    bannerButton.disabled=!!record.reloading;
  }
  function idle(record){
    const focus=document.activeElement;
    return !record.reloading&&!record.isBusy()&&Date.now()-lastActivity>120000&&
      !(focus&&focus.matches&&focus.matches('input,textarea,select,[contenteditable="true"]'));
  }
  async function apply(record,explicit=false){
    if(!record||!record.pending||record.reloading)return;
    const info=record.pending,view=active,startedActivity=activity,token=epoch;record.reloading=true;banner(record);
    try{
      const context={canApply:()=>current()===record&&active===view&&token===epoch&&!document.hidden&&
        (explicit||activity===startedActivity&&!(document.activeElement&&document.activeElement.matches&&document.activeElement.matches('input,textarea,select,[contenteditable="true"]')))};
      const ok=await record.reload(context);
      if(ok&&ok.deferred)return;
      if(ok===false)throw new Error('本页数据读取失败');
      record.pending=null;
      if(current()===record&&active===view){status('已更新到 '+hm(info.round&&info.round.started_at)+' 采集的数据');updateStatus(latest||info,record);}
    }catch(error){if(current()===record)status('自动更新失败：'+error.message+' · 保留上次显示，可点此更新重试。');}
    finally{record.reloading=false;if(current()===record)banner(record);}
  }
  async function check(){
    if(!running||document.hidden||checking)return;
    const token=epoch;checking=true;
    try{
      const response=await fetch('/api/sources/version',{method:'GET',cache:'no-store'});
      const info=await response.json();
      if(!response.ok||typeof info.data_version!=='string')throw new Error(typeof info.detail==='string'?info.detail:'服务返回无效版本');
      if(!running||document.hidden||token!==epoch)return;
      latest=info;const record=current();updateStatus(info,record);
      updateCollectionStatus(info);
      if(!record)return;
      if(info.data_version===record.version){record.pending=null;banner(record);return;}
      record.pending=info;banner(record);
      if(!info.refresh_in_progress&&idle(record))await apply(record);
    }catch(error){if(running&&!document.hidden&&token===epoch)status('版本检查失败：'+error.message+' · 保留上次显示，稍后重试。');}
    finally{checking=false;}
  }
  function pause(){if(timer!==null){clearInterval(timer);timer=null;}}
  function resume(){if(running&&!document.hidden&&timer===null)timer=setInterval(check,30000);}
  function register(name,options){
    const record={reload:options.reload,isBusy:options.isBusy,version:null,data:null,pending:null,reloading:false};
    views.set(name,record);
    return {loaded(data){record.data=data;record.version=data.data_version||null;
      if(record.pending&&record.pending.data_version===record.version)record.pending=null;
      if(current()===record){updateStatus(latest||data,record);banner(record);}}};
  }
  function activate(name){active=name;const record=current();banner(record);if(record)updateStatus(latest||record.data||{},record);}
  function start(){if(running)return;running=true;resume();}
  function stop(){running=false;epoch++;pause();}
  ['keydown','mousedown','mousemove','touchstart','input','compositionstart','toggle'].forEach(event=>document.addEventListener(event,()=>{lastActivity=Date.now();activity++;},true));
  document.addEventListener('visibilitychange',()=>{epoch++;if(document.hidden)pause();else if(running){resume();check();}});
  window.AutoRefresh={register,activate,start,stop};
})();
