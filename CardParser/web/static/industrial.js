/* Local primitives only. No cross-module runtime or network dependency. */
(function(){
  'use strict';
  const units=Object.freeze({JJ:'机加车间',HGX:'修整车间',PQ:'喷涂车间',CG:'采购部',ZL:'质量部'});
  function confirmAction(text,action='确认操作'){
    return new Promise(resolve=>{
      const prior=document.activeElement,dialog=document.createElement('dialog');dialog.className='ui-confirm';
      const title=document.createElement('h2');title.id='uiConfirmTitle';title.textContent=action;
      const content=document.createElement('p');content.id='uiConfirmText';content.textContent=text;
      const footer=document.createElement('footer'),cancel=document.createElement('button'),yes=document.createElement('button');
      cancel.textContent='取消';yes.textContent=action;yes.className='ui-danger';
      dialog.setAttribute('aria-labelledby',title.id);dialog.setAttribute('aria-describedby',content.id);
      function finish(value){dialog.close();dialog.remove();if(prior && prior.isConnected)prior.focus();resolve(value)}
      cancel.onclick=()=>finish(false);yes.onclick=()=>finish(true);
      dialog.addEventListener('cancel',e=>{e.preventDefault();finish(false)});
      footer.append(cancel,yes);dialog.append(title,content,footer);document.body.append(dialog);dialog.showModal();cancel.focus();
    });
  }
  function search(input,run,onEdit=()=>{}){
    let timer,composing=false;
    // Keep the field's name stable when its label also contains the clear action.
    if(!input.getAttribute('aria-label'))input.setAttribute('aria-label',(input.labels.length ? input.labels[0].textContent.trim() : input.placeholder) || '搜索');
    const clear=document.createElement('button');clear.type='button';clear.className='ui-search-clear';clear.textContent='清空';
    clear.setAttribute('aria-label','清空搜索');input.insertAdjacentElement('afterend',clear);
    function sync(){clear.hidden=!input.value}
    function schedule(){sync();onEdit();clearTimeout(timer);if(!composing)timer=setTimeout(run,300)}
    input.addEventListener('compositionstart',()=>{composing=true;clearTimeout(timer)});
    input.addEventListener('compositionend',()=>{composing=false;schedule()});
    input.addEventListener('input',schedule);
    input.addEventListener('keydown',e=>{if(e.key==='Enter' && !e.isComposing && !composing){e.preventDefault();clearTimeout(timer);run()}});
    clear.onclick=()=>{clearTimeout(timer);input.value='';sync();onEdit();run();input.focus()};sync();
    return {invalidate:()=>clearTimeout(timer)};
  }
  // Upgrade existing application overlays without replacing their lifecycle or business handlers.
  function overlays(){
    let active=null,prior=null;
    const masks=Array.from(document.querySelectorAll('.mask,.modal-overlay'));
    const isVisible=el=>!!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
    function reconcile(){
      const open=masks.filter(isVisible).pop() || null;
      if(open===active)return;
      if(active){active.removeAttribute('aria-modal');for(const child of document.body.children)child.inert=false}
      if(!open){const closing=active;if(active && active.contains(document.activeElement) && prior && prior.isConnected && isVisible(prior))prior.focus();active=null;if(closing)closing.dispatchEvent(new Event('cnc:closed'));return}
      prior=document.activeElement;active=open;open.setAttribute('role','dialog');open.setAttribute('aria-modal','true');
      const title=open.querySelector('h2,h3');if(title){if(!title.id)title.id=open.id+'Title';open.setAttribute('aria-labelledby',title.id)}
      for(const child of document.body.children)if(child!==open && !child.contains(open) && child.tagName!=='DIALOG')child.inert=true;
      const focus=open.querySelector('input:not([type=hidden]),button,select');if(focus)focus.focus();
    }
    new MutationObserver(reconcile).observe(document.body,{subtree:true,attributes:true,attributeFilter:['class','style','hidden']});
    document.addEventListener('keydown',e=>{
      if(!active || document.querySelector('dialog[open]') || e.key!=='Tab')return;
      const focusables=Array.from(active.querySelectorAll('button,input,select,textarea,a[href],[tabindex]')).filter(el=>!el.disabled && isVisible(el));
      if(!focusables.length)return;
      const first=focusables[0],last=focusables[focusables.length-1];
      if(e.shiftKey && document.activeElement===first){e.preventDefault();last.focus()}
      else if(!e.shiftKey && document.activeElement===last){e.preventDefault();first.focus()}
    });reconcile();
  }
  function environment(value){
    let banner=document.getElementById('cncEnvironment');
    if(!banner){banner=document.createElement('div');banner.id='cncEnvironment';banner.className='cnc-environment';banner.setAttribute('role','status');document.body.prepend(banner)}
    banner.textContent={test:'测试环境',development:'开发环境',production:'正式环境'}[value] || '环境识别失败，请核对实例配置';
  }
  async function identifyEnvironment(){
    const endpoint=document.body.dataset.environmentEndpoint;
    if(!endpoint)return;
    environment(null);
    try{const response=await fetch(endpoint);if(!response.ok)throw new Error('环境识别失败');const config=await response.json();environment(config.environment)}
    catch(_){environment(null)}
  }
  window.CncUI={units,unitName:code=>units[code] || code || '—',confirm:confirmAction,search,environment};
  document.addEventListener('DOMContentLoaded',overlays);
  document.addEventListener('DOMContentLoaded',identifyEnvironment);
})();
