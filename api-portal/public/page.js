const $=id=>document.getElementById(id);
$('url').textContent=location.origin+'/api/v1';
async function copy(text,button){try{await navigator.clipboard.writeText(text);button.textContent='已复制';}catch{$('status').textContent='复制失败，请选中文字复制。';}}
$('copyUrl').onclick=()=>copy($('url').textContent,$('copyUrl'));
$('copyKey').onclick=()=>copy($('secret').textContent,$('copyKey'));
async function api(path,method='GET',body,token){
 const headers={'X-Jarvis-UI':'1'};
 if(body)headers['Content-Type']='application/json';
 if(token)headers.Authorization='Bearer '+token;
 const res=await fetch('/api/'+path,{method,headers,body:body?JSON.stringify(body):undefined,cache:'no-store'});
 const data=await res.json();
 if(!res.ok)throw Error(data.detail||'请求失败');return data;
}
async function load(){
 $('refresh').disabled=true;$('create').disabled=true;$('rows').replaceChildren();
 try{
  const rows=await api('keys');
  for(const k of rows){
   const tr=$('rows').insertRow();
   for(const v of [k.name,k.id.slice(0,8)+'…'+k.id.slice(-8),k.masked,k.created||'未知',k.last_used||'尚无记录'])tr.insertCell().textContent=v;
   tr.cells[1].title=k.id;
   const b=document.createElement('button');b.textContent='撤销';b.onclick=async()=>{
    if(confirm('撤销「'+k.name+'」的访问权限？')){b.disabled=true;try{await api('keys/'+k.id,'DELETE');await load();}catch(e){$('status').textContent=e.message;b.disabled=false;}}
   };tr.insertCell().append(b);
  }
  $('status').textContent='';$('empty').hidden=!!rows.length;$('empty').textContent='还没有 API Key';$('create').disabled=false;
 }catch(e){$('empty').hidden=false;$('empty').textContent=e.message;$('status').textContent='';}
 finally{$('refresh').disabled=false;}
}
$('refresh').onclick=load;
$('create').onclick=()=>{
 $('form').reset();$('advanced').hidden=false;$('advanced').open=false;$('projects').hidden=true;$('projects').replaceChildren();$('label').hidden=false;$('name').disabled=false;$('submit').hidden=false;$('secretBox').hidden=true;
 $('title').textContent='创建 API Key';$('close').textContent='取消';$('help').textContent='默认允许通用语音和逐次审批的桌面请求。';$('dialog').showModal();$('name').focus();
};
$('close').onclick=()=>$('dialog').close();$('dialog').onclose=()=>{$('secret').textContent='';};
$('caps').onchange=async()=>{
 const check=$('caps').querySelector('[value="review"]');
 $('projects').hidden=!check.checked;
 if(!check.checked || $('projects').children.length)return;
 try{
  const projects=await api('keys/options');
  for(const p of projects){const label=document.createElement('label'),box=document.createElement('input');box.type='checkbox';box.value=p.id;label.append(box,document.createTextNode(p.name));$('projects').append(label);}
  if(!projects.length)$('projects').textContent='尚未登记项目';
 }catch(e){$('help').textContent=e.message;check.checked=false;}
};
$('form').onsubmit=async e=>{
 e.preventDefault();const name=$('name').value.trim();if(!name)return;$('submit').disabled=true;
 try{const k=await api('keys','POST',{name,scopes:[...$('caps').querySelectorAll(':checked')].map(e=>e.value),projects:[...$('projects').querySelectorAll(':checked')].map(e=>e.value)});$('advanced').hidden=true;$('secret').textContent=k.token;$('label').hidden=true;$('name').disabled=true;$('submit').hidden=true;
 $('secretBox').hidden=false;$('copyKey').textContent='复制 Key';$('title').textContent='API Key 已创建';$('help').textContent='请现在复制完整 Key，关闭后仅显示掩码。';$('close').textContent='完成';await load();
 }catch(e){$('help').textContent=e.message;}finally{$('submit').disabled=false;}
};
(async()=>{
 const ticket=new URLSearchParams(location.hash.slice(1)).get('ticket');history.replaceState(null,'',location.pathname);
 try{if(ticket)await api('login','POST',null,ticket);await load();}catch(e){$('empty').textContent=e.message;}
})();
