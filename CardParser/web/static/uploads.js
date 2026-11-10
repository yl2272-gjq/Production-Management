"use strict";
// One shared queue/validation/transport owner for both input flows.
const CncUploads = (() => {
  const get = id => document.getElementById(id);
  const size = n => n < 1024*1024 ? `${(n/1024).toFixed(1)} KiB` : `${(n/1024/1024).toFixed(2)} MiB`;
  class Queue {
    constructor(prefix, kind, limits) {
      this.prefix=prefix; this.kind=kind; this.limits=limits; this.files=[];
      this.busy=false; this.batch=null; this.xhr=null; this.cancelled=false; this.disabled=false;
      this.zone=get(prefix+'Drop'); this.input=get(prefix+'Input');
      this.zone.disabled=false;
      this.input.accept=(kind==='cards' ? limits.cards_extensions : limits.ledger_extensions).join(',');
      this.zone.addEventListener('click',()=>{if(!this.busy&&!this.disabled)this.input.click();});
      this.input.addEventListener('change',()=>{const files=Array.from(this.input.files);this.input.value='';void this.add(files);});
      this.zone.addEventListener('dragover',e=>{e.preventDefault();e.dataTransfer.dropEffect=this.busy||this.disabled?'none':'copy';if(!this.busy&&!this.disabled)this.zone.classList.add('dragover');});
      this.zone.addEventListener('dragleave',()=>this.zone.classList.remove('dragover'));
      this.zone.addEventListener('drop',e=>{e.preventDefault();this.zone.classList.remove('dragover');void this.add(Array.from(e.dataTransfer.files));});
      get(prefix+'Clear').addEventListener('click',()=>this.clear());
      get(prefix+'Cancel').addEventListener('click',()=>{this.cancelled=true;this.xhr?.abort();this.notice('正在取消上传；原输入保留，可重试。');});
      this.render();
    }
    notice(text,error=false) {const el=get(this.prefix+'QueueStatus');el.textContent=text;el.className=error?'err':'local-message';}
    changed() { document.dispatchEvent(new CustomEvent('cnc-files-changed',{detail:this.kind})); }
    lock(on) {
      this.busy=on;this.zone.setAttribute('aria-busy',String(on));
      const selectors=this.kind==='cards' ? '#formCard button, #formCard input, #formCard select' : '#ledgerDrop, #ledgerInput, #ledgerClear, #ledgerPathMode, #ledgerPath, #btnPreview, #localActor, #ledgerPreview button, #ledgerPreview input';
      if(on){this.saved=Array.from(document.querySelectorAll(selectors),el=>[el,el.disabled]);this.saved.forEach(([el])=>el.disabled=true);}
      else{this.saved?.forEach(([el,disabled])=>el.disabled=disabled);this.saved=null;}
      get(this.prefix+'Cancel').hidden=true; this.render();
    }
    mode(pathMode) {
      if(this.busy)return;
      this.clear();this.disabled=pathMode;get(this.prefix+'UploadPanel').hidden=pathMode;
      if(this.kind==='cards') get('cardDirectoryFields').disabled=!pathMode;
      else get('ledgerPath').disabled=!pathMode;
    }
    clear() {if(this.busy)return;this.files=[];this.input.value='';this.render();this.notice('尚未选择文件');this.changed();}
    async add(files) {
      if(this.busy||this.disabled||!files.length)return;
      if(this.kind==='ledger'&&files.length!==1){this.notice('一次只能导入一份工序信息台账，请重新选择一份。',true);return;}
      this.lock(true);this.notice('正在核对所选文件…');
      const problems=[];
      try {
        let total=this.kind==='ledger'?0:this.files.reduce((n,i)=>n+i.file.size,0);
        for(const file of files) {
          const ext='.'+file.name.split('.').pop().toLowerCase();
          const extensions=this.kind==='cards'?this.limits.cards_extensions:this.limits.ledger_extensions;
          let error=!extensions.includes(ext)?`不支持此格式，仅支持 ${extensions.join(' / ')}`:!file.size?'文件为空，请核查原文件':file.size>this.limits.max_file_bytes?'超过单文件64 MiB上限，请拆分文件':null;
          if(!error&&total+file.size>(this.kind==='cards'?this.limits.max_batch_bytes:this.limits.max_ledger_bytes))error='超过批量字节上限，请分批处理';
          if(!error&&this.kind==='cards'&&this.files.length>=this.limits.max_files)error='输入文件过多，请分批选择';
          if(error){problems.push(file.name+'：'+error);continue;}
          const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',await file.arrayBuffer())),b=>b.toString(16).padStart(2,'0')).join('');
          if(this.files.some(i=>i.hash===hash)){problems.push(file.name+'：完全相同文件已在清单中，请勿重复选择。');continue;}
          if(this.kind==='ledger')this.files=[];
          this.files.push({file,hash,status:'待处理'});total+=file.size;this.changed();
        }
        this.notice(problems.length?problems.join('\n'):`已准备 ${this.files.length} 份文件；点击“${this.kind==='cards'?'开始解析':'导入预览'}”后处理。`,Boolean(problems.length));
      } catch(error){this.notice('文件核对失败，请重新选择：'+error.message,true);}
      finally{this.lock(false);}
    }
    render() {
      const box=get(this.prefix+'Queue');box.replaceChildren();
      for(const item of this.files){
        const row=document.createElement('div');row.className='upload-file';
        const name=document.createElement('span');name.className='upload-name';name.textContent=item.file.name;
        const info=document.createElement('span');info.textContent=size(item.file.size);
        const status=document.createElement('span');status.className='upload-state';status.textContent=item.status;
        const remove=document.createElement('button');remove.type='button';remove.textContent='移除';remove.setAttribute('aria-label','移除 '+item.file.name);remove.disabled=this.busy;
        remove.addEventListener('click',()=>{if(this.busy)return;this.files=this.files.filter(i=>i!==item);this.render();this.changed();this.notice(this.files.length?`剩余 ${this.files.length} 份待处理文件。`:'尚未选择文件');this.zone.focus();});
        row.append(name,info,status,remove);box.append(row);
      }
      get(this.prefix+'Clear').disabled=this.busy||!this.files.length;
    }
    async release() {
      const batch=this.batch;this.batch=null;
      if(batch)try{await api('/api/uploads/discard',{batch});}catch{this.notice('临时上传清理未确认；保留原输入，可重试，服务稍后按受控规则清理。',true);}
    }
    uploadOne(item) {
      return new Promise((resolve,reject)=>{
        const xhr=this.xhr=new XMLHttpRequest();
        xhr.open('POST','/api/uploads/file?batch='+encodeURIComponent(this.batch)+'&name='+encodeURIComponent(item.file.name));
        xhr.setRequestHeader('Content-Type','application/octet-stream');xhr.setRequestHeader('X-CNC-Upload','1');xhr.timeout=120000;
        xhr.upload.onprogress=e=>{item.status=e.lengthComputable?`上传中 ${Math.round(e.loaded/e.total*100)}%`:'上传中';this.render();};
        xhr.onload=()=>{let d;try{d=JSON.parse(xhr.responseText);}catch{reject(Error(item.file.name+'：上传响应无效，请重试'));return;}
          xhr.status>=200&&xhr.status<300?resolve(d):reject(Error(d.error||item.file.name+'：上传失败，请重试'));};
        xhr.onerror=()=>reject(Error(item.file.name+'：上传中断，请核查连接后重试'));
        xhr.ontimeout=()=>reject(Error(item.file.name+'：上传超时，请核查连接后重试'));
        xhr.onabort=()=>reject(Error(item.file.name+'：上传已取消，可重新处理'));
        xhr.send(item.file);
      });
    }
    async send() {
      if(!this.files.length)throw Error('请先选择文件');
      this.cancelled=false;this.notice('正在上传；尚未解析或应用。');
      try {
        this.batch=(await api('/api/uploads/create',{kind:this.kind})).batch;
        get(this.prefix+'Cancel').hidden=false;get(this.prefix+'Cancel').disabled=false;
        for(const item of this.files){
          if(this.cancelled)throw Error('上传已取消，可重新处理');
          item.status='上传中';this.render();
          try {await this.uploadOne(item);item.status='上传完成';}
          catch(error){item.status=this.cancelled?'已取消':'上传失败';throw error;}
        }
        if(this.cancelled)throw Error('上传已取消，可重新处理');
        this.notice('上传完成，正在核查文件内容…');
        return this.batch;
      } catch(error){await this.release();throw error;}
      finally{this.xhr=null;get(this.prefix+'Cancel').hidden=true;this.render();}
    }
    statuses(text) {for(const item of this.files)item.status=text;this.render();this.notice(text);}
  }
  const queues={};
  return {setup(defaults){if(!queues.cards){queues.cards=new Queue('card','cards',defaults.upload_limits);queues.ledger=new Queue('ledger','ledger',defaults.upload_limits);
    get('cardDirectoryMode').addEventListener('change',()=>{queues.cards.mode(get('cardDirectoryMode').checked);document.querySelectorAll('#cardsList input').forEach(i=>i.checked=false);});
    get('ledgerPathMode').addEventListener('change',()=>queues.ledger.mode(get('ledgerPathMode').checked));
    document.addEventListener('dragover',e=>{if(Array.from(e.dataTransfer.types).includes('Files'))e.preventDefault();});
    document.addEventListener('drop',e=>{if(Array.from(e.dataTransfer.types).includes('Files'))e.preventDefault();});
  }return queues;},queues};
})();
