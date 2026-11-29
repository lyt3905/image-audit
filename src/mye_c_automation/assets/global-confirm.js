const el=id=>document.getElementById(id);
const photo=el('photo'),frame=el('frame'),region=el('box'),crop=el('crop');
let box=form.bbox.slice(),start=null,saving=false,ready=false;
function paint(){
 const missing=form.needsBox&&box.every((v,i)=>v===form.bbox[i]);
 region.hidden=missing;
 if(missing){crop.width=0;el('dims').textContent='尚未框选';sync();return}
 const [l,t,r,b]=box;
 Object.assign(region.style,{left:l*100+'%',top:t*100+'%',width:(r-l)*100+'%',height:(b-t)*100+'%'});
 if(!ready)return;
 const w=photo.naturalWidth,h=photo.naturalHeight;
 const width=(r-l)*w,height=(b-t)*h;
 const scale=Math.min(1,450/width,95/height);
 crop.width=Math.max(1,Math.round(width*scale));crop.height=Math.max(1,Math.round(height*scale));
 crop.getContext('2d').drawImage(photo,l*w,t*h,width,height,0,0,crop.width,crop.height);
 el('dims').textContent='选区占原图 '+((r-l)*(b-t)*100).toFixed(1)+'%';
}
function sync(){if(!form.pending)return;el('approve').disabled=el('brush').disabled=!ready||saving||(form.needsBox&&box.every((v,i)=>v===form.bbox[i]));el('reject').disabled=saving;el('keep').disabled=saving||form.needsBox}
function loaded(){ready=photo.naturalWidth>0;paint();sync()}
photo.addEventListener('load',loaded);photo.addEventListener('error',()=>{el('feedback').textContent='原图无法读取，请检查原图归档。';ready=false;sync()});
if(photo.complete)loaded();else paint();
if(form.pending){
 function point(e){const bounds=frame.getBoundingClientRect();return [Math.max(0,Math.min(1,(e.clientX-bounds.left)/bounds.width)),Math.max(0,Math.min(1,(e.clientY-bounds.top)/bounds.height))]}
 let old;
 function update(e){const p=point(e);box=[Math.min(start[0],p[0]),Math.min(start[1],p[1]),Math.max(start[0],p[0]),Math.max(start[1],p[1])];if(box[2]>box[0]&&box[3]>box[1])paint()}
 frame.onpointerdown=e=>{if(!ready||saving||e.button!==0)return;old=box.slice();start=point(e);frame.setPointerCapture(e.pointerId)};
 frame.onpointermove=e=>{if(start)update(e)};
 frame.onpointerup=e=>{if(!start)return;update(e);start=null;if(box[2]-box[0]<.003||box[3]-box[1]<.003)box=old;paint();sync()};
 frame.onpointercancel=()=>{if(start){box=old;start=null;paint()}};
 el('reset').onclick=()=>{box=form.bbox.slice();paint()};
 async function submit(action){
  if(saving)return;
  const useStore=el('scope').value==='store',owner=el('owner').value.trim();
  const edit=['rejected','keep'].includes(action)?{action}:{action:'active',bbox:box,complete:useStore,source_store:owner,reading_target:el('target').value};
  saving=true;sync();el('feedback').textContent='正在保存…';
  try{
   const brush=action==='brush';
   const response=await fetch(brush?'/stroke-prepare':'/global-save',{method:'POST',headers:{'Content-Type':'application/json','X-Review-Token':form.token},body:JSON.stringify({revision:form.revision,edits:{[form.key]:edit}})});
   const answer=await response.json();if(!response.ok)throw Error(answer.error);
   location.assign(brush?answer.url:answer.next_url||'/watermarks');
  }catch(err){saving=false;sync();el('feedback').textContent=err.message}
 }
 el('approve').onclick=()=>submit('active');el('brush').onclick=()=>submit('brush');el('reject').onclick=()=>submit('rejected');el('keep').onclick=()=>submit('keep')
}
