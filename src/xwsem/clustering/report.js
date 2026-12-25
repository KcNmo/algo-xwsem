'use strict';
const $ = id => document.getElementById(id);
const {meta, views, files, names, review} = JSON.parse($('data').textContent);
const escapeText = value => String(value ?? '—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const fmt = n => n == null ? '—' : n.toLocaleString('zh-CN',{maximumFractionDigits:1});
const pct = n => n == null ? '—' : (100*n).toFixed(1)+'%';
const sum = values => values.reduce((a,b)=>a+b,0);
const unique = items => [...new Set(items)].sort();
const dot = color => `<i class="dot" style="--color:${color}"></i>`;
const palette = ['#406ff2','#0caf98','#f49332','#9266ed','#e05b87','#1aabd5','#75ae35','#ed654b','#527fb5','#bc68c3','#cb9a21','#25916d'];
const colorOf = id => id<1 ? '#9daabe' : palette[(id-1)%palette.length];
const icons = {
  map:'M5 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6 M18 21a4 4 0 1 0 0-8 4 4 0 0 0 0 8 M17 8a2 2 0 1 0 0-4 2 2 0 0 0 0 4 M6 20a2 2 0 1 0 0-4 2 2 0 0 0 0 4 M10 12h.7',
  bars:'M3 3v18h18M8 16V9m5 7V4m5 12v-5',help:'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M12 17h.01M9 9a3 3 0 1 1 4.5 2.6Q12 12.3 12 14',
  download:'M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5',date:'M3 5h18v16H3zM7 3v4m10-4v4M3 10h18',
  tag:'M3 3h8l10 10-8 8L3 11zM7.5 7.5h.4',box:'M8 3H4v4m7-4h3m3 0h4v4m0 4v3m0 3v4h-4m-3 0h-3m-3 0H4v-4m0-3v-3',
  hand:'M8 12V5a1.5 1.5 0 0 1 3 0v6-8a1.5 1.5 0 0 1 3 0v8-6a1.5 1.5 0 0 1 3 0v7-4a1.5 1.5 0 0 1 3 0v7a7 7 0 0 1-7 7c-4 0-6-3-10-9-1-2 1-3 3-1l2 2z',
  lasso:'M7 16C0 13 2 3 12 3c13 0 12 14-1 14m-1 0q0 5-5 4M10 16a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
  expand:'M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5',plus:'M5 12h14M12 5v14',minus:'M5 12h14',
  fit:'M3 8V4h5m8 0h5v4M3 16v4h5m8 0h5v-4M8 8h8v8H8z',
  search:'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0M16 16l5 5',close:'M6 6l12 12M6 18 18 6',
  files:'M3 7h18v14H3zM6 3h12M10 11l5 3-5 3z',copy:'M8 8h13v13H8zM4 16H3V3h13v1',
  pie:'M10 3a9 9 0 1 0 11 11H10zM14 2v8h8a9 9 0 0 0-8-8',
  target:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 8v4l3 2',
  cross:'M9 4H4v5M4 4l16 16m-5 0h5v-5M15 4h5v5m0-5-6 6M4 15v5h5m-5 0 6-6'
};
const icon = key => `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[key]}"/></svg>`;
document.querySelectorAll('[data-icon]').forEach(e=>e.innerHTML=icon(e.dataset.icon));
$('demo').hidden=!meta.simulation;
$('dates').innerHTML=icon('date')+escapeText(meta.start ? meta.start+' 至 '+meta.end : '日期未知');
const sampled = files.length < meta.files;
if(sampled){
  $('warning').hidden=false;
  $('warning').textContent=`地图、清单和网页导出使用 ${fmt(files.length)} 个抽样文件。概览、排行和统计分析基于全量。全量清单见 cluster_members.csv。`;
}
const index=new Map(files.map((f,i)=>[f.i,i]));
const levels={coarse:'粗',medium:'中',fine:'细'};
let view=meta.params.views[0], level=meta.params.levels.includes('medium')?'medium':meta.params.levels[0];
let data, result, stats, active=null, selected=null, visible=[], page=0, tool='pan', tags=true;
const buttons=(id,items,names)=>$(id).innerHTML=items.map(k=>`<button data-key="${k}">${escapeText(names[k])}</button>`).join('');
buttons('views',meta.params.views,names);
buttons('levels',meta.params.levels,levels);
for(const id of ['views','levels']){
  $(id).onclick=e=>{
    const k=e.target.dataset.key;
    if(!k) return;
    if(id==='views') view=k; else level=k;
    update();
  };
}
const subjects=unique(files.flatMap(f=>f.subjects));
const albums=unique(files.flatMap(f=>f.aliases.map(a=>a.album)));
const dates=unique(files.map(f=>f.primary.date).filter(Boolean));
const choices=(id,label,items)=>$(id).innerHTML=`<option value="">全部${label}</option>`+
  items.map(v=>`<option value="${escapeText(v)}">${escapeText(v)}</option>`).join('');
choices('album','专辑',albums);
choices('subject','学科',subjects);
const descriptions=files.map(f=>[f.summary,f.idea,...f.keywords,...f.knowledge_points,...f.subjects,...f.aliases.map(a=>a.id)].join(' ').toLowerCase());
const labelOf = i => result.labels[i];
const groupName = id => id>0 ? result.groups[id-1].name : id===0 ? '离群' : '缺少特征';
const groupText = id => (id>0?String(id).padStart(2,'0')+' · ':'')+groupName(id);
const bar = (w,c) => `<span class="track"><i style="--color:${c};--width:${w}%"></i></span>`;
function update(){
  data=views[view]; result=data.levels[level]; stats=meta.results[view].levels[level];
  for(const id of ['views','levels']) for(const b of $(id).children){
    b.setAttribute('aria-pressed',b.dataset.key===(id==='views'?view:level));
  }
  const metrics=[['files','素材记录',fmt(meta.assets)],['copy','独立文件',fmt(meta.files)],
    ['map','聚类数量',fmt(stats.clusters)],['pie','前五簇占比',pct(stats.top5)],
    ['target','离群占比',pct(stats.outlier_rate)],['cross','特征覆盖率',pct(stats.coverage)]];
  $('metrics').innerHTML=metrics.map(([key,k,v])=>`<div class="metric"><small>${icon(key)}${k}</small><b>${v}</b></div>`).join('');
  const n=data.xy.filter(Boolean).length;
  $('points').textContent=fmt(n)+' 个点'+(n<files.length?' · '+fmt(files.length-n)+' 个未投影':'');
  $('source').textContent=(meta.simulation?'模拟快照':'特征快照')+' · '+meta.snapshot_id.slice(0,12)+'  /  '+names[view]+'视角 · '+levels[level]+'粒度  /  '+(meta.results[view].projection==='umap'?'UMAP 二维投影':'小样本示意布局')+'，图上距离仅供探索';
  $('hint').textContent=meta.results[view].projection==='umap'?'每点代表一个文件 · 滚轮缩放，拖动平移':'小样本示意布局，位置不表示相似度';
  resetFilters(); resetView(); colorize();
  if(!$('stats').hidden) analytics();
}

function showMap(on){
  $('audit').hidden=true;
  document.querySelector('.options').hidden=$('metrics').hidden=false;
  for(const id of ['pairsTab','daysTab']) $(id).setAttribute('aria-pressed',false);
  $('source').hidden=false;
  $('warning').hidden=!sampled;
  $('mapTab').setAttribute('aria-pressed',on); $('statsTab').setAttribute('aria-pressed',!on);
  $('explore').hidden=!on; $('stats').hidden=on; $('download').hidden=!on;
  if(on) resize(); else analytics();
}
$('mapTab').onclick=()=>showMap(true);
$('statsTab').onclick=()=>showMap(false);

function rank(){
  if(active!==null && active>0){detail(result.groups[active-1]);return;}
  const heading=`<div class="between sectionHead"><h2>聚类排行</h2><small>共 ${fmt(stats.clusters)} 簇</small></div>
    <div class="rankHeader"><span>聚类主题</span><span>文件数</span><span>占比</span></div>`;
  const list=result.groups.map(g=>`<button class="rankRow" data-group="${g.id}" title="${escapeText(groupText(g.id))}">
    <span class="rankName"><span class="row">${dot(colorOf(g.id))}<span class="cut">${escapeText(g.name)}</span></span>
    ${bar(g.files/result.groups[0].files*100,colorOf(g.id))}</span><strong>${fmt(g.files)}</strong><small>${pct(g.share)}</small></button>`).join('');
  $('rank').innerHTML=heading+`<div class="rankList">${list||'<p class="muted detail">未形成满足要求的聚类</p>'}</div>
    <div class="foot between"><button class="link" data-group="0">${dot(colorOf(0))}离群 ${fmt(stats.outliers)}</button>
    <button class="link" data-group="-1">缺少特征 ${fmt(stats.missing)}</button></div>`;
}
function assetLink(id, caption, fallback){
  const i=index.get(id);
  if(i==null) return `<small>${escapeText(fallback||'样本外文件 '+id)} · 未抽中</small>`;
  const f=files[i];
  return `<button data-file="${i}" class="asset"><span><span class="cut">${escapeText(f.primary.id)}</span>
    <small class="cut">${escapeText(f.summary||f.idea)}</small></span><small>${caption}</small></button>`;
}
function detail(g){
  $('rank').innerHTML=`<div class="between sectionHead"><button class="link" id="back">← 聚类排行</button><small>簇 ${g.id}</small></div>
    <div class="detail"><h2>${escapeText(g.name)}</h2>
    <p><strong>${fmt(g.files)}</strong> 个文件 · ${fmt(g.assets)} 条记录 · 占 ${pct(g.share)}</p>
    <p>${g.albums} 个专辑 · ${escapeText(g.subjects.join('、')||'学科未知')}${g.mode==='visual_context'?' · 无口播':''}</p>
    <p>${escapeText(g.keywords.join(' / '))}</p><p>${escapeText(g.points.join(' / '))}</p>
    <h3>簇内平均相似度　${fmt(g.mean)}</h3><small>${g.sampled?'抽样':'全簇'} · ${fmt(g.pairs)} 对可比文件</small>
    <p>第 10 百分位 ${fmt(g.p10)} · 达到 ${g.high_score} 分的配对 ${pct(g.high_rate)}</p>
    ${Object.entries(g.dimensions).map(([k,v])=>`<div class="dim">${escapeText(names[k])}${bar(v||0,colorOf(g.id))}<b>${fmt(v)}</b></div>`).join('')}
    <h3>代表素材</h3>${g.representatives.map((id,j)=>assetLink(id,j?'代表':'中心')).join('')}
    ${g.edge==null?'':'<h3>边缘素材</h3>'+assetLink(g.edge,'边缘')}</div>`;
  $('back').onclick=()=>focusGroup(null);
}
function focusGroup(id){
  active=id; selected=null;
  rank(); filter();
}
document.addEventListener('click',e=>{
  const button=e.target.closest('button');
  if(!button) return;
  if(button.hasAttribute('data-group')){
    if(!$('stats').hidden){showMap(true);resetFilters();window.scrollTo(0,0);}
    focusGroup(Number(button.dataset.group));
    if(innerWidth<=900 && button.closest('#captions')) $('rank').scrollIntoView({block:'nearest'});
  }
  if(button.hasAttribute('data-file')) openFile(Number(button.dataset.file));
});
function resetFilters(){
  for(const k of ['album','subject','status','query']) $(k).value='';
  focusGroup(null);
}
const pageSize=12;
let shown=new Set();
function filter(){
  const q=$('query').value.trim().toLowerCase(), album=$('album').value, subject=$('subject').value, status=$('status').value;
  visible=[];
  files.forEach((f,i)=>{
    if((active===null||active===labelOf(i)) && (!selected||selected.has(i)) &&
       (!q||descriptions[i].includes(q)) && (!album||f.aliases.some(a=>a.album===album)) &&
       (!subject||f.subjects.includes(subject)) && (!status||Math.sign(labelOf(i))===Number(status))) visible.push(i);
  });
  if(active>0) visible.sort((a,b)=>(result.scores[b]??-1)-(result.scores[a]??-1));
  shown=new Set(visible); page=0; table();
  $('selection').hidden=active===null && !selected && visible.length===files.length;
  $('selection').innerHTML=`${escapeText(active!==null?groupText(active):selected?'区域选择':'已筛选')} · ${fmt(visible.length)} 个文件 <button class="link" id="cancel">清除</button>`;
  $('cancel').onclick=resetFilters;
  $('download').disabled=!visible.length;
  $('download').title=`导出当前清单中的 ${visible.length} 个文件及其别名`;
  requestDraw();
}
function table(){
  $('count').textContent=fmt(visible.length)+' 个文件';
  const columns=['素材 ID','专辑','创建日期','所属聚类','学科','素材摘要','中心相似度'];
  const rows=visible.slice(page*pageSize,(page+1)*pageSize).map(i=>{
    const f=files[i], a=f.primary, id=labelOf(i);
    return `<tr><td><button class="link" data-file="${i}">${escapeText(a.id)}</button>${f.aliases.length>1?' +'+(f.aliases.length-1):''}</td>
      <td>${escapeText(a.album)}</td><td>${escapeText(a.date)}</td>
      <td>${dot(colorOf(id))}${escapeText(groupText(id))}</td><td>${escapeText(f.subjects.join('、')||'—')}</td>
      <td><span class="cut">${escapeText(f.summary||f.idea)}</span></td><td>${fmt(result.scores[i])}</td></tr>`;
  }).join('');
  $('rows').innerHTML=`<table><thead><tr>${columns.map(k=>'<th>'+k+'</th>').join('')}</tr></thead><tbody>${rows||'<tr><td colspan="7">没有符合条件的文件</td></tr>'}</tbody></table>`;
  $('page').textContent=`${page+1} / ${Math.max(1,Math.ceil(visible.length/pageSize))}`;
  $('prev').disabled=!page; $('next').disabled=(page+1)*pageSize>=visible.length;
}
$('prev').onclick=()=>{page--;table();};
$('next').onclick=()=>{page++;table();};
$('clear').onclick=resetFilters;
for(const k of ['query','album','subject','status']) $(k).oninput=filter;
$('download').onclick=()=>{
  const csv=v=>{
    let s=String(v??'').replace(/[\r\n]+/g,' ');
    if(/^\s*[=+\-@＝＋－＠]/.test(s)) s="'"+s;
    return '"'+s.replaceAll('"','""')+'"';
  };
  const rows=[['视角','粒度','簇编号','主题','素材 ID','专辑','版本','创建日期','中心相似度','摘要','文件摘要']];
  for(const i of visible){
    const f=files[i], id=labelOf(i);
    for(const a of f.aliases) rows.push([names[view],levels[level],id,groupName(id),a.id,a.album,a.version,a.date,result.scores[i],f.summary,f.content_id]);
  }
  const blob=new Blob(['\ufeff'+rows.map(r=>r.map(csv).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);a.download='素材清单-'+names[view]+'-'+levels[level]+'.csv';a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href),1500);
};

// 点位按投影的两个轴适配可用画布。坐标转换、命中测试和套索使用同一套 CSS 像素坐标。
const canvas=$('map'), ctx=canvas.getContext('2d');
let w=0,h=0,zoom=1,dx=0,dy=0,drag=null,frame=0,bounds,colors=[],pixels=[];
function colorize(){
  const key=$('color').value;
  $('tags').disabled=key!=='cluster';
  const categories={album:albums,date:dates,subject:subjects}[key];
  const mapping=new Map((categories||[]).map((value,i)=>[value,key==='date'?
    `hsl(${205+50*i/categories.length} 75% ${66-32*i/categories.length}%)`:colorOf(i+1)]));
  colors=files.map((f,i)=>{
    if(!categories) return colorOf(labelOf(i));
    return mapping.get(key==='subject'?f.subjects[0]:f.primary[key])||colorOf(0);
  });
  $('legend').innerHTML=categories?[...mapping].map(([k,c])=>`<span>${dot(c)}${escapeText(k)}</span>`).join(''):
    `<span>${dot(colorOf(0))}离群文件</span><span>颜色区分聚类</span>`;
  requestDraw();
}
$('color').onchange=colorize;
function requestDraw(){
  if(!frame) frame=requestAnimationFrame(()=>{frame=0;draw();});
}
function resize(){
  w=canvas.clientWidth;h=canvas.clientHeight;
  const ratio=Math.min(devicePixelRatio||1,2.5);
  canvas.width=Math.round(w*ratio);canvas.height=Math.round(h*ratio);
  ctx.setTransform(ratio,0,0,ratio,0,0);
  requestDraw();
}
function resetView(){
  zoom=1;dx=dy=0;
  bounds=[Infinity,-Infinity,Infinity,-Infinity];
  for(const p of data.xy) if(p){
    bounds[0]=Math.min(bounds[0],p[0]);bounds[1]=Math.max(bounds[1],p[0]);
    bounds[2]=Math.min(bounds[2],p[1]);bounds[3]=Math.max(bounds[3],p[1]);
  }
  requestDraw();
}
function screen([x,y]){
  const [a,b,c,d]=bounds;
  return [w/2+dx+(x-(a+b)/2)/(b-a||1)*(w-Math.min(124,w*.17))*zoom,
          h/2+dy-(y-(c+d)/2)/(d-c||1)*(h-88)*zoom];
}
function outline(path){
  const shape=new Path2D();
  const [x,y]=path[0], [u,v]=path.at(-1);
  if(tool==='box') shape.rect(x,y,u-x,v-y);
  else {shape.moveTo(x,y);for(const p of path)shape.lineTo(...p);shape.closePath();}
  return shape;
}
function draw(){
  if(!w||!h||!data) return;
  ctx.clearRect(0,0,w,h);
  const centers=new Map();
  const radius=Math.max(1.7,Math.min(3.1,Math.sqrt(w*h/Math.max(1,data.xy.length))*.18))*Math.min(1.75,Math.sqrt(zoom));
  ctx.lineWidth=.55;ctx.strokeStyle='#ffffffc9';
  pixels=data.xy.map((p,i)=>{
    if(!p) return null;
    const [x,y]=screen(p);
    if(x<-8||x>w+8||y<-8||y>h+8) return null;
    const id=labelOf(i);
    if(shown.has(i)&&id>0 && id<=30){
      if(!centers.has(id)) centers.set(id,[0,0,0]);
      const group=centers.get(id);group[0]+=x;group[1]+=y;group[2]++;
    }
    ctx.globalAlpha=shown.has(i)?(id>0?.79:.63):.085;
    ctx.fillStyle=colors[i];ctx.beginPath();ctx.arc(x,y,id>0?radius:radius*.78,0,Math.PI*2);ctx.fill();
    if(radius>2) ctx.stroke();
    return [x,y];
  });
  ctx.globalAlpha=1;
  if(drag&&tool!=='pan'){
    const shape=outline(drag.path);
    ctx.lineWidth=1.4;ctx.setLineDash([5,3]);ctx.fillStyle='#2e62ee1a';ctx.strokeStyle='#2d5bce';
    ctx.fill(shape);ctx.stroke(shape);ctx.setLineDash([]);
  }
  $('blank').hidden=Number.isFinite(bounds[0]);
  const captions=[],boxes=[];
  if(tags && $('color').value==='cluster' && !drag && tool==='pan'){
    const limit=w<480?6:10;
    for(const g of result.groups.slice(0,30)){
      if(!centers.has(g.id)||captions.length>=limit) continue;
      const [sx,sy,n]=centers.get(g.id);
      if(n<2) continue;
      const name=g.name.split(' · ')[0].slice(0,8);
      const half=20+name.length*6;
      const x=Math.min(w-half-3,Math.max(half+3,sx/n));
      const y0=sy/n;
      const gap=Math.min(62,19+Math.sqrt(n)*radius);
      const y=[y0-gap,y0+gap,y0-gap-12,y0+gap+12].find(y=>y>15&&y<h-15&&
        !boxes.some(([u,v,r])=>Math.abs(x-u)<half+r && Math.abs(y-v)<29)&&
        !pixels.some(p=>p&&Math.abs(p[0]-x)<half&&Math.abs(p[1]-y)<15));
      if(y==null) continue;
      boxes.push([x,y,half]);
      captions.push(`<button data-group="${g.id}" style="left:${x}px;top:${y}px">${dot(colorOf(g.id))}${escapeText(name)}</button>`);
    }
  }
  $('captions').innerHTML=captions.join('');
}
function hit([x,y],touch=false){
  let best=null, dist=touch?225:56;
  pixels.forEach((p,i)=>{
    if(!p||!shown.has(i)) return;
    const d=(p[0]-x)**2+(p[1]-y)**2;
    if(d<=dist){best=i;dist=d;}
  });
  return best;
}
function position(e){
  const r=canvas.getBoundingClientRect();
  return [e.clientX-r.left,e.clientY-r.top];
}
function tooltip(p){
  const i=hit(p), tip=$('tip');
  canvas.style.cursor=i!=null?'pointer':tool==='pan'?'grab':'crosshair';
  tip.hidden=i==null;
  if(i==null) return;
  const f=files[i];
  tip.innerHTML=`<b>${escapeText(groupText(labelOf(i)))}</b> · ${escapeText(f.primary.id)}
    <p>${escapeText(f.summary||'暂无摘要')}</p>${escapeText(f.idea)}<br>${escapeText(f.knowledge_points.join(' / '))}`;
  tip.style.left=Math.max(3,Math.min(w-tip.offsetWidth-4,p[0]+14))+'px';
  tip.style.top=Math.max(3,p[1]+tip.offsetHeight+18>h?p[1]-tip.offsetHeight-12:p[1]+12)+'px';
}
function magnify(factor,[x,y]=[w/2,h/2]){
  const scale=Math.max(.5,Math.min(24,zoom*factor));
  dx=(dx-(x-w/2))*scale/zoom+(x-w/2);dy=(dy-(y-h/2))*scale/zoom+(y-h/2);
  zoom=scale;$('tip').hidden=true;requestDraw();
}
canvas.onwheel=e=>{e.preventDefault();magnify(Math.exp(-e.deltaY*.0018),position(e));};
$('plus').onclick=()=>magnify(1.35);
$('minus').onclick=()=>magnify(1/1.35);
$('reset').onclick=resetView;
$('tags').onclick=()=>{
  tags=!tags;$('tags').setAttribute('aria-pressed',tags);requestDraw();
};
$('expand').onclick=()=>{
  const big=$('plot').parentElement.classList.toggle('big');
  $('expand').title=big?'退出放大':'放大地图';$('expand').setAttribute('aria-label',$('expand').title);
};
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'&&!$('dialog').open && document.querySelector('.big')) $('expand').click();
});
document.querySelectorAll('[data-tool]').forEach(button=>button.onclick=()=>{
  tool=button.dataset.tool;
  requestDraw();
  document.querySelectorAll('[data-tool]').forEach(b=>b.setAttribute('aria-pressed',b===button));
  $('hint').textContent=tool==='pan'?'每点代表一个文件 · 滚轮缩放，拖动平移':tool==='box'?'拖出矩形选择素材':'沿目标文件外围绘制选区';
});
canvas.onpointerdown=e=>{
  if(!e.isPrimary||e.button!==0) return;
  $('tip').hidden=true;canvas.setPointerCapture(e.pointerId);
  drag={path:[position(e)],dx,dy,moved:false};canvas.style.cursor=tool==='pan'?'grabbing':'crosshair';
};
canvas.onpointermove=e=>{
  if(!e.isPrimary) return;
  const p=position(e);
  if(!drag){if(e.pointerType!=='touch')tooltip(p);return;}
  const [x,y]=drag.path[0], u=p[0]-x, v=p[1]-y;
  if(Math.hypot(u,v)>4) drag.moved=true;
  if(!drag.moved) return;
  drag.path.push(p);
  if(tool==='pan'){dx=drag.dx+u;dy=drag.dy+v;}
  requestDraw();
};
canvas.onpointerup=e=>{
  if(!drag||!e.isPrimary) return;
  const p=position(e);
  if(!drag.moved){
    const i=hit(p,e.pointerType==='touch');
    if(i!=null) openFile(i);
  }else if(tool!=='pan'){
    drag.path.push(p);
    const shape=outline(drag.path);
    ctx.save();ctx.resetTransform();
    selected=new Set();
    pixels.forEach((p,i)=>{if(p && shown.has(i)&&ctx.isPointInPath(shape,...p))selected.add(i);});
    ctx.restore();active=null;rank();filter();
  }
  drag=null;requestDraw();
};
canvas.onpointercancel=canvas.onlostpointercapture=()=>{drag=null;requestDraw();};
canvas.onpointerleave=()=>{$('tip').hidden=true;};

function modal(title,html){
  $('dialogTitle').textContent=title;$('body').innerHTML=html;
  $('dialog').showModal();$('dialog').scrollTop=0;
}
$('close').onclick=()=>$('dialog').close();
function openFile(i){
  const f=files[i], id=labelOf(i);
  $('tip').hidden=true;
  modal('素材详情',`<h3>${escapeText(f.primary.id)}</h3>
    <p>${dot(colorOf(id))}　${escapeText(groupText(id))}　中心相似度 ${fmt(result.scores[i])}</p>
    <h3>模型摘要</h3><p>${escapeText(f.summary||'暂无摘要')}</p>
    <h3>创意构思</h3><p>${escapeText(f.idea)}</p>
    <p>${escapeText([...f.education_stage,...f.subjects,...f.knowledge_points].join(' · '))}</p>
    <small>缺失通道　${escapeText(f.missing.join('、')||'无')}</small>
    <h3>同文件记录</h3>${f.aliases.map(a=>`<p>${escapeText(a.id)} · 专辑 ${escapeText(a.album)} · 版本 ${escapeText(a.version)} · ${escapeText(a.date)}</p>`).join('')}
    ${review?`<button data-check-id="${escapeText(f.primary.id)}">查看该素材的复核配对</button>`:''}
    <h3>相似文件 · ${escapeText(names[view])}视角</h3>
    ${data.near[i].map(([j,s,aid])=>assetLink(j,fmt(s),aid+' · '+fmt(s))).join('')||'没有可比邻居'}
    <small>按高维分数降序，含未达到连边门槛的近邻。</small>`);
}
$('help').onclick=()=>{
  const p={...meta.params,...meta.params.profiles[view]}, filters=meta.filters;
  modal('统计口径',`<h3>分析范围</h3>
    <p>${meta.simulation?'本报告使用模拟向量与手写样例。':''}本次共 ${fmt(meta.assets)} 条有效成片记录，同文件只参与一次聚类。专辑和日期筛选先于聚类执行。</p>
    <p>专辑　${escapeText(filters.albums.join('、')||'全部')}　素材 ID 限定　${filters.asset_count||'无'}</p>
    <p>教育属性　${escapeText([...filters.education_stage,...filters.subjects,...filters.knowledge_points].join('、')||'全部')}</p>
    <h3>聚类和地图</h3>
    <p>取最多 ${p.neighbors} 个近邻，保留不低于 ${p.min_score} 分的正分连边，使用 Leiden 分组。少于 ${p.min_size} 个文件的组归为离群。综合视角下有无口播分开建图。各视角独立编号。</p>
    <p>标签取自高频关键词、场景或创意。二维位置仅供浏览，同簇不能直接判定为重复。没有可比邻居的文件仅在清单中展示。</p>
    <p>特征覆盖率按可用文件数除以全部文件数，离群占比以可用文件为分母。各簇份额、前五簇占比均以全部文件为分母。有效聚类数以已成簇文件为基数，取各簇份额平方和的倒数。跨专辑比例以簇为单位。</p>
    ${review?'<h3>复核与趋势</h3><p>近重复候选逐条对照组内最早代表。同日可组队。历史命中只对照此前日期，按创建日回看当前快照，排除同日及未来成片。首日作底库，缺少可比对象单列。分数使用实验阈值，页面展示值有舍入。口播差异包含转写误差。复核结果仅保留在当前页面，请及时导出。</p>':''}
    <p>每簇最多随机抽取 ${p.sample_size} 个文件计算可比文件对均分，从中选出覆盖充分且平均分最高的中心。边缘样片为与中心相似度最低的可比文件。</p>
    <h3>查看与导出</h3><p>清单筛选、框选和套索取交集，不改变概览。着色与列表采用代表记录的专辑、日期和首个学科。点开可查所有别名，导出包含选中文件的所有记录。长 ID 请按文本导入。</p>`);
};
function heat(title,caption,columns,groups,values,maximum){
  const cells=groups.map((g,i)=>{
    const row=values[i].map(x=>{
      const intensity=x==null?0:Math.min(1,x/maximum);
      const bg=x==null?'#f2f3f6':`hsl(222 76% ${98-54*intensity}%)`;
      return `<td style="background:${bg};color:${intensity>.67?'white':'#192d50'}">${fmt(x)}</td>`;
    }).join('');
    return `<tr><th scope="row"><button class="link cut" data-group="${g.id}">${escapeText(groupText(g.id))}</button></th>${row}</tr>`;
  }).join('');
  return `<section class="panel"><div class="between sectionHead"><h2>${title}</h2><small>前 ${groups.length} 簇</small></div>
    <div class="scroll"><table><thead><tr><th>聚类主题</th>${columns.map(k=>'<th scope="col">'+escapeText(k)+'</th>').join('')}</tr></thead>
    <tbody>${cells}</tbody></table></div><p>${caption}　颜色越深，数值越大。</p></section>`;
}
function drawTrend(){
  const group=Number($('trend').value), values=result.date_counts[group];
  const max=Math.max(1,...values);
  $('bars').innerHTML=values.map((n,i)=>{
    const day=result.dates[i];
    return `<div class="day" title="${day} · ${n} 个文件">${n}
      <i style="height:${108*n/max}px;background:${colorOf(group+1)}"></i>
      <small>${day.slice(5)}</small></div>`;
  }).join('');
}
function trends(groups){
  if(!result.dates.length) return '<section class="panel"><p>缺少创建日期，无法展示趋势。</p></section>';
  return `<section class="panel"><div class="between sectionHead"><h2>每日文件数</h2>
    <select id="trend" aria-label="查看聚类趋势">${groups.map((g,i)=>`<option value="${i}">${escapeText(groupText(g.id))}</option>`).join('')}</select>
    </div><div class="scroll"><div id="bars"></div></div>
    <p>北京时间 ${result.dates[0]} 至 ${result.dates.at(-1)}，最多 90 天。零值表示所选范围内当天没有对应记录，缺少创建日期的记录不计入。</p></section>`;
}
function analytics(){
  const groups=result.groups.slice(0,result.matrix.length);
  $('stats').innerHTML=`<section class="panel"><div class="sectionHead between"><h2>内容集中度</h2><small>全量独立文件</small></div>
    <p style="padding-top:0;color:var(--ink);font-size:14px">最大簇占 ${pct(stats.top1)}　 ·　前五簇占 ${pct(stats.top5)}　 ·　有效聚类数 ${fmt(stats.effective)}　 ·　跨专辑聚类占 ${pct(stats.cross_album)}</p></section>`;
  const ann=meta.results[view].ann;
  $('stats').innerHTML+=`<section class="panel"><div class="sectionHead between"><h2>分组稳定性与召回</h2><small>高维近邻图</small></div>
    <p>更换随机种子后的调整兰德指数（ARI） ${stats.stability_ari==null?'—':stats.stability_ari.toFixed(3)}
    ${stats.trial_min_score==null?'':' · 连边门槛提高到 '+stats.trial_min_score+' 分时的 ARI '+(stats.threshold_ari==null?'—':stats.threshold_ari.toFixed(3))}
    · ${ann?'抽样 '+ann.queries+' 条，近邻召回率 '+pct(ann.recall_at_k):'精确检索，无需近似召回估计'}。ARI 越接近 1，两次分组越一致。业务准确性仍需人工核对。</p></section>`;
  if(!groups.length){$('stats').innerHTML+='<p>当前视角暂无可分析的聚类。</p>';return;}
  $('stats').innerHTML+=trends(groups)+
    heat('专辑 × 聚类','每个文件在同一专辑只计一次，可跨专辑出现。最多展示文件数最高的 50 个专辑。',
         result.albums,groups,result.album_counts,Math.max(1,...result.album_counts.flat()))+
    (result.dates.length?heat('创建日期 × 聚类','按北京时间统计，每个文件在同一天只计一次，可跨日出现。',
         result.dates,groups,result.date_counts,Math.max(1,...result.date_counts.flat())):'')+
    heat('簇间相似度','比较各簇中心文件，分值范围 0–100。横线表示不可比。',groups.map(g=>g.id),groups,result.matrix,100);
  if($('trend')){ $('trend').onchange=drawTrend;drawTrend(); }
}
update();
new ResizeObserver(resize).observe($('plot'));
resize();
