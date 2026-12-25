'use strict';
if(review){
  const {pairs,assets,days,summary:s}=review;
  const thresholds=meta.rules.thresholds;
  const reasons={direct:'近重复候选',alias:'同一文件',history:'历史最佳',asr_same:'口播全文相同',asr_opening:'开头相同，全文有差异',script:'脚本高分',creative:'创意高分',visual:'画面高分'};
  const grades={high:'历史高相似',exact:'历史同文件',partial:'历史待复核',low:'历史低相似'};
  const dimensions=['visual','script','creative','marketing','narrative','presentation'];
  const decisions=['未复核','重复','有差异','不确定'];
  const votes=new Map(), videos=new Map();
  let pool=[], pos=0;
  for(const id of ['pairsTab','daysTab']) $(id).hidden=false;
  const options=items=>Object.entries(items).map(([k,v])=>`<option value="${k}">${escapeText(v)}</option>`).join('');
  $('reason').innerHTML=options({'':'全部配对',...reasons,...grades,pending:'尚未复核'});
  $('since').innerHTML=options({'':'全部日期',...Object.fromEntries(days.filter(d=>d.total).reverse().map(d=>[d.date,d.date]))});
  $('totals').innerHTML=[['范围内成片',s.total],['近重复候选组',s.groups],['组内成片',s.grouped],
    ['历史可判定',s.evaluated],['历史命中',s.hits],['历史命中率',pct(s.rate)]]
    .map(([k,v])=>`<div class="metric"><small>${k}</small><b>${v}</b></div>`).join('');
  function tab(history){
    window.scrollTo(0,0);
    for(const el of [$('explore'),$('stats'),$('metrics'),$('warning'),$('download'),$('source'),document.querySelector('.options')]) el.hidden=true;
    for(const id of ['mapTab','statsTab','pairsTab','daysTab']) $(id).setAttribute('aria-pressed',id===(history?'daysTab':'pairsTab'));
    $('audit').hidden=false;$('compare').hidden=history;$('history').hidden=!history;
    $('pairPanel').querySelectorAll('video').forEach(v=>v.pause());
    if(history) trend(); else show();
  }
  $('pairsTab').onclick=()=>tab(false);
  $('daysTab').onclick=()=>tab(true);
  for(const id of ['mapTab','statsTab']) $(id).addEventListener('click',()=>$('pairPanel').querySelectorAll('video').forEach(v=>v.pause()));
  function trend(){
    const rows=days.map(d=>`<tr><td>${d.date}</td><td>${d.total}</td><td>${d.evaluated}</td><td>${d.unknown}</td>
      <td>${d.exact}</td><td>${d.high}</td><td>${d.hits}</td><td>${pct(d.rate)}</td>
      <td>${d.asr_same_high} / ${d.asr_same}</td><td>${d.asr_opening_high} / ${d.asr_opening}</td>
      <td>${d.evaluated?`<button class="link" data-day="${d.date}">查看配对 →</button>`:d.baseline?'初始底库':'—'}</td></tr>`).join('');
    $('history').innerHTML=`<section class="panel"><div class="between sectionHead"><h2>每天有多少新片命中历史素材？</h2><small>北京时间 · 创建日</small></div>
      <p>首日 ${s.baseline} 条作为底库。每条新片只与更早日期的其他素材 ID 比较。历史命中率 =（同文件 + 主模式高相似）÷ 可判定成片数。信息不足 ${s.unknown} 条。</p>
      <div class="scroll"><div class="columns">${days.map(d=>`<button data-day="${d.date}" ${d.evaluated?'':'disabled'} title="${d.date} · ${d.hits} 条命中"><b>${pct(d.rate)}</b><i style="height:${Math.max(1,140*d.rate)}px"></i><small>${d.date.slice(5)}</small></button>`).join('')}</div></div></section>
      <section class="panel"><div class="sectionHead"><h2>逐日明细</h2></div>
      <p>口播对照列显示高相似或同文件命中数 / 文本符合条件的成片数。全文相同优先，开头相同按前 18 字比较。仅作复核线索。</p>
      <div class="scroll"><table><thead><tr>${['日期','新增','可判定','信息不足','同文件','高相似','合计命中','命中率','口播相同','开头相同','复核'].map(x=>'<th>'+x+'</th>').join('')}</tr></thead><tbody>${rows}</tbody></table></div></section>`;
  }
  $('history').onclick=e=>{
    const b=e.target.closest('[data-day]');if(!b)return;
    $('since').value=b.dataset.day;$('reason').value='history';$('findPair').value='';filterPairs();tab(false);
  };
  const priority=p=>p.reasons.includes('direct')?0:p.same_file?1:p.history?2:3;
  const ranked=pairs.map((_,i)=>i).sort((i,j)=>priority(pairs[i])-priority(pairs[j])||
    assets[pairs[j].query].date.localeCompare(assets[pairs[i].query].date)||
    (pairs[j].scores[pairs[j].mode]||0)-(pairs[i].scores[pairs[i].mode]||0));
  function filterPairs(){
    const r=$('reason').value, d=$('since').value, search=$('findPair').value.trim().toLowerCase();
    pool=ranked.filter(i=>{
      const p=pairs[i], a=assets[p.query], b=assets[p.reference];
      return (!r||p.reasons.includes(r)||r===p.history||r==='pending'&&!votes.has(i))&&(!d||d===a.date)&&
        (!search||[a.id,b.id,a.script,b.script,a.summary,b.summary].join(' ').toLowerCase().includes(search));
    });
    pos=0;show();
  }
  for(const id of ['reason','since','findPair']) $(id).oninput=filterPairs;
  // 两段口播按最长公共子序列着色。超长正文只比较共同首尾，限制浏览器临时内存。
  function diff(a,b){
    if(!a||!b)return [escapeText(a||'无口播'),escapeText(b||'无口播')];
    const x=Array.from(a),y=Array.from(b),n=x.length,m=y.length;
    if(n*m>2000000){
      let i=0,k=0;
      while(i<Math.min(n,m)&&x[i]===y[i])i++;
      while(k<Math.min(n,m)-i&&x[n-k-1]===y[m-k-1])k++;
      return [x,y].map(t=>escapeText(t.slice(0,i).join(''))+'<mark>'+escapeText(t.slice(i,t.length-k).join(''))+'</mark>'+escapeText(t.slice(t.length-k).join('')));
    }
    const a0=new Uint32Array((n+1)*(m+1)),at=(i,j)=>i*(m+1)+j;
    for(let i=n-1;i>=0;i--)for(let j=m-1;j>=0;j--)
      a0[at(i,j)]=x[i]===y[j]?a0[at(i+1,j+1)]+1:Math.max(a0[at(i+1,j)],a0[at(i,j+1)]);
    let i=0,j=0,l='',r='';
    const mark=s=>'<mark>'+escapeText(s)+'</mark>';
    while(i<n||j<m){
      if(i<n&&j<m&&x[i]===y[j]){l+=escapeText(x[i++]);r+=escapeText(y[j++]);}
      else if(j===m||i<n&&a0[at(i+1,j)]>=a0[at(i,j+1)]) l+=mark(x[i++]);
      else r+=mark(y[j++]);
    }
    return [l,r].map(s=>s.replaceAll('</mark><mark>',''));
  }
  function side(a,title,script){
    const url=videos.get(a.content_id);
    const lines=[['摘要',a.summary],['创意',a.idea],['开场',a.hook],['痛点',a.pain],['优惠',a.offer],
      ['学段',a.education_stage],['学科',a.subjects],['知识点',a.knowledge_points],['教学方法',a.teaching_methods]];
    return `<article class="panel">
      <div class="between"><h2>${title}</h2><small>${a.date} · 专辑 ${escapeText(a.album)}</small></div>
      <p class="assetId">${escapeText(a.id)} · v${escapeText(a.version)}</p>
      ${url?`<video controls preload="metadata" src="${escapeText(url)}"></video>`:''}
      <dl>${lines.map(([k,v])=>`<dt>${k}</dt><dd>${escapeText((Array.isArray(v)?v.join('、'):v)||'—')}</dd>`).join('')}</dl>
      <h3>口播原文　<small>高亮转写差异</small></h3><p class="scriptText">${script}</p></article>`;
  }
  function show(){
    const key=pool[pos],p=pairs[key],panel=$('pairPanel');
    if(!p){panel.innerHTML='<p class="panel empty">没有符合条件的配对，请调整筛选条件。</p>';return;}
    const a=assets[p.query], b=assets[p.reference], scripts=diff(a.script,b.script);
    const title=p.same_file?'同一文件':p.reasons.includes('direct')?'直接命中组代表':grades[p.history]||'分项高相似';
    const included=p.reasons.includes('direct')||p.same_file;
    const tags=p.reasons.map(r=>reasons[r]).concat(p.labels);
    const scoreKeys=[p.mode,...dimensions];
    const gates=meta.params.review.require.map(k=>names[k]+' ≥ '+thresholds[k]).join('、');
    panel.innerHTML=`<section class="panel proof">
      <div class="between"><h2>${title}${included?' · 第 '+a.group+' 组':''}</h2>
      <div class="row"><button id="backPair" ${pos?'':'disabled'}>上一对</button><small>${pos+1} / ${pool.length}</small><button id="nextPair" ${pos+1<pool.length?'':'disabled'}>下一对</button></div></div>
      <div class="scoreGrid">${scoreKeys.map(k=>`<div><small>${escapeText(names[k]||'画面与内容')}</small><strong>${fmt(p.scores[k])}</strong>${bar(p.scores[k]||0,'#345de9')}</div>`).join('')}</div>
      <p>${tags.map(t=>`<span class="tag">${escapeText(t)}</span>`).join('')}<small>可比通道 ${pct(p.coverage)}</small></p>
      <p class="muted">分组条件为同文件或直接达到 ${escapeText(gates)}。历史高相似按主模式 ≥ ${thresholds[p.mode]} 分。${p.mode==='visual_context'?'本片缺口播，请重点核对画面。':''}阈值待业务校准。</p>
      <div class="between vote"><div class="row"><b>整片复核</b>${decisions.map((d,i)=>`<button data-vote="${i}" aria-pressed="${(votes.get(key)||0)===i}">${d}</button>`).join('')}</div><small id="reviewCount"></small></div></section>
      <div class="sides">${side(a,'本片',scripts[0])}${side(b,p.history?'历史对照':'对照片',scripts[1])}</div>`;
    $('backPair').onclick=()=>{pos--;show();};$('nextPair').onclick=()=>{pos++;show();};
    const refresh=()=>{
      const known=[...votes].filter(([i,v])=>v!==3&&(pairs[i].history==='high'||pairs[i].history==='exact'));
      const agree=known.filter(([,v])=>v===1).length;
      $('reviewCount').textContent='已复核 '+votes.size+' 对 · 历史命中人工确认 '+agree+' / '+known.length+' 对'+(known.length?'（'+pct(agree/known.length)+'）':'')+' · 刷新前请导出';
      panel.querySelectorAll('[data-vote]').forEach(b=>b.setAttribute('aria-pressed',Number(b.dataset.vote)===(votes.get(key)||0)));
    };
    panel.querySelectorAll('[data-vote]').forEach(b=>b.onclick=()=>{
      const v=Number(b.dataset.vote); if(v)votes.set(key,v);else votes.delete(key);refresh();
    });
    refresh();
  }
  $('videos').onchange=e=>{
    for(const file of e.target.files){
      const id=file.name.split('.')[0];
      if(!assets.some(a=>a.content_id===id))continue;
      if(videos.has(id))URL.revokeObjectURL(videos.get(id));
      videos.set(id,URL.createObjectURL(file));
    }
    $('videos').parentElement.firstChild.textContent='已关联 '+videos.size+' 个原片';
    show();
  };
  $('body').addEventListener('click',e=>{
    const b=e.target.closest('[data-check-id]');if(!b)return;
    $('dialog').close();$('reason').value='';$('since').value='';$('findPair').value=b.dataset.checkId;
    filterPairs();tab(false);
  });
  $('exportReview').onclick=()=>{
    const rows=[['快照','专辑','本片ID','版本','对照专辑','对照ID','对照版本','历史判定','分组依据','复核结果']];
    for(const [i,v] of votes){
      const p=pairs[i], a=assets[p.query], b=assets[p.reference];
      rows.push([meta.snapshot_id,a.album,a.id,a.version,b.album,b.id,b.version,grades[p.history]||'',p.reasons.map(k=>reasons[k]).join('、'),decisions[v]]);
    }
    const quote=x=>'"'+String(x).replace(/[\r\n]+/g,' ').replace(/^(\s*[=+\-@＝＋－＠])/,"'$1").replaceAll('"','""')+'"';
    const blob=new Blob(['\ufeff'+rows.map(row=>row.map(quote).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'});
    const link=document.createElement('a');link.href=URL.createObjectURL(blob);link.download='人工复核.csv';link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),1000);
  };
  filterPairs();
}
