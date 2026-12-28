/* Shanbay-style memorization module for Android & iOS (shared WebView assets). */
'use strict';

let memSession=null,memPhase='home',memFilterKind='all',memFilterSource='all',memMode='shanbay',memPendingAction=null,memLastParams=null;
let memChoiceOptions=[],memChoiceCorrect='';

function memStore(){
 if(!state.memorize)state.memorize={cards:[],progress:{},daily:{},settings:{daily_new_limit:20,daily_review_limit:60,group_size:10,auto_pronounce:true,order_mode:'freq'}};
 if(!Array.isArray(state.memorize.cards))state.memorize.cards=[];
 if(!state.memorize.progress)state.memorize.progress={};
 if(!state.memorize.daily)state.memorize.daily={};
 if(!state.memorize.settings)state.memorize.settings={daily_new_limit:20,daily_review_limit:60,group_size:10,auto_pronounce:true,order_mode:'freq'};
 return state.memorize;
}

function memTodayStr(){
 const d=new Date();
 return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
}

function memStreak(){
 const daily=memStore().daily||{};
 const active=new Set(Object.entries(daily).filter(([,v])=>v&&(Number(v.new_done||0)+Number(v.review_done||0))>0).map(([k])=>k));
 if(!active.size)return 0;
 const cur=new Date();
 const fmt=dt=>`${dt.getFullYear()}-${String(dt.getMonth()+1).padStart(2,'0')}-${String(dt.getDate()).padStart(2,'0')}`;
 if(!active.has(fmt(cur)))cur.setDate(cur.getDate()-1);
 let s=0;
 while(active.has(fmt(cur))){s++;cur.setDate(cur.getDate()-1);}
 return s;
}

function memMergedCards(kind='all',source='all',leechOnly=false){
 const store=memStore(),prog=store.progress||{};
 return store.cards.map(c=>{
  const p=prog[c.k]||{state:'new',due:'',interval_days:0,ease:2.5,reps:0,lapses:0,is_leech:false,last_reviewed:''};
  return {card_key:c.k,term:c.t,kind:c.kind||'word',meaning:c.m,phonetic:c.ph||'',sources:c.s||[],example:c.ex||'',freq:Number(c.f||1),order_index:Number(c.oi||0),...p};
 }).filter(c=>{
  if((kind==='word'||kind==='phrase')&&c.kind!==kind)return false;
  if(source&&source!=='all'&&!c.sources.includes(source))return false;
  if(leechOnly&&!c.is_leech)return false;
  return true;
 });
}

function memSources(){
 const map=new Map();
 for(const c of memStore().cards){
  for(const s of (c.s||[]))map.set(s,(map.get(s)||0)+1);
 }
 return Array.from(map.entries());
}

function memSummary(kind='all',source='all'){
 const store=memStore(),set=store.settings,cards=memMergedCards(kind==='leech'?'all':kind,source,false);
 const now=Date.now(),today=(store.daily||{})[memTodayStr()]||{new_done:0,review_done:0,checked_in:false};
 const total=cards.length;
 const wordsTotal=cards.filter(c=>c.kind==='word').length;
 const phrasesTotal=cards.filter(c=>c.kind==='phrase').length;
 const newPool=cards.filter(c=>c.state==='new');
 const mastered=cards.filter(c=>c.state==='mastered'||Number(c.interval_days||0)>=21).length;
 const leech=cards.filter(c=>c.is_leech).length;
 const dueReviews=cards.filter(c=>(c.state==='learning'||c.state==='review')&&(!c.due||Date.parse(c.due)<=now));
 const newRem=Math.max(0,Number(set.daily_new_limit||20)-Number(today.new_done||0));
 const revRem=Math.max(0,Number(set.daily_review_limit||60)-Number(today.review_done||0));
 return {
  total,wordsTotal,phrasesTotal,newPool:newPool.length,dueReviews:dueReviews.length,mastered,leech,
  todayNewDone:Number(today.new_done||0),todayRevDone:Number(today.review_done||0),
  todayNewTodo:Math.min(newPool.length,newRem),todayRevTodo:Math.min(dueReviews.length,revRem),
  dailyNewLimit:Number(set.daily_new_limit||20),dailyRevLimit:Number(set.daily_review_limit||60),
  groupSize:Number(set.group_size||10),streak:memStreak(),checkedIn:Boolean(today.checked_in)
 };
}

function memBuildBatch({kind='all',source='all',leechOnly=false,reviewOnly=false,ignoreLimit=false,orderMode='freq'}){
 const store=memStore(),set=store.settings,groupSize=Math.max(1,Number(set.group_size||10));
 const cards=memMergedCards(kind,source,leechOnly);
 const now=Date.now(),today=(store.daily||{})[memTodayStr()]||{new_done:0,review_done:0};
 if(leechOnly){
  return cards.filter(c=>c.is_leech&&c.state!=='mastered').sort((a,b)=>(b.lapses-a.lapses)||String(a.due||'').localeCompare(String(b.due||''))).slice(0,groupSize);
 }
 let due=cards.filter(c=>(c.state==='learning'||c.state==='review')&&(!c.due||Date.parse(c.due)<=now))
  .sort((a,b)=>String(a.due||'').localeCompare(String(b.due||'')));
 if(!ignoreLimit){
  const cap=Math.max(0,Number(set.daily_review_limit||60)-Number(today.review_done||0));
  due=due.slice(0,cap);
 }
 const batch=due.slice(0,groupSize);
 if(reviewOnly||batch.length>=groupSize)return batch;
 let fresh=cards.filter(c=>c.state==='new');
 if(orderMode==='freq')fresh.sort((a,b)=>(b.freq-a.freq)||(a.order_index-b.order_index));
 else if(orderMode==='random'){for(let i=fresh.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[fresh[i],fresh[j]]=[fresh[j],fresh[i]];}}
 else fresh.sort((a,b)=>a.order_index-b.order_index);
 if(!ignoreLimit){
  const cap=Math.max(0,Number(set.daily_new_limit||20)-Number(today.new_done||0));
  fresh=fresh.slice(0,cap);
 }
 return batch.concat(fresh.slice(0,groupSize-batch.length));
}

function memHighlightExample(example,term){
 if(!example)return '';
 const safe=esc(example);
 let probe=String(term||'').replace(/\([^)]*\)/g,'').replace(/\b(?:sb\.?|sth\.?|one's)\b/ig,'').split(/[…/]|(?:\.\.\.)/)[0].trim();
 if(probe.length<2)return safe;
 const re=new RegExp('('+esc(probe).replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+')','ig');
 return safe.replace(re,'<span class="mem-hl">$1</span>');
}

function memSpeakTerm(term){
 const clean=String(term||'').replace(/\([^)]*\)/g,'').replace(/…|\.\.\./g,' ').trim();
 if(clean&&typeof speak==='function')speak(clean);
}

function memNormalizeSpell(text){
 return String(text||'').toLowerCase().replace(/’/g,"'").replace(/[^a-z0-9'\s-]/g,' ').replace(/\s+/g,' ').trim();
}

function memDistractors(card,count=3){
 const pool=memStore().cards.filter(c=>c.k!==card.card_key&&c.m&&c.m!==card.meaning);
 const same=pool.filter(c=>(c.kind||'word')===card.kind);
 const src=same.length>=count?same:pool;
 const picks=[];
 const copy=src.slice();
 while(picks.length<count&&copy.length){
  const idx=Math.floor(Math.random()*copy.length);
  const item=copy.splice(idx,1)[0];
  if(!picks.includes(item.m))picks.push(item.m);
 }
 return picks;
}

function isMemorizeActive(){return page==='memorize'&&memPhase!=='home';}

function renderMemorize(){
 if(memPhase==='home')return renderMemHome();
 if(memPhase==='summary')return renderMemSummary();
 return renderMemStudy();
}

function renderMemHome(){
 const store=memStore(),set=store.settings;
 const s=memSummary(memFilterKind,memFilterSource);
 const sources=memSources();
 const learned=s.total-s.newPool;
 const pct=s.total?Math.round(learned*100/s.total):0;
 const todoTotal=s.todayNewTodo+s.todayRevTodo;

 if(!store.cards.length){
  $('main').innerHTML=`<section class="card" style="text-align:center;padding:28px 16px">
   <h2 style="margin-top:0">背单词 · 扇贝模式</h2>
   <p class="muted">手机端尚未同步到《阅读必背词汇本》词库。</p>
   <p class="muted">请先在电脑端打开英语阅读标记器（已同步 2,785 条词汇+短语），然后点击下方按钮同步即可离线随时背诵。</p>
   <div class="actions" style="justify-content:center;margin-top:16px">
    <button id="memSyncNow" class="primary">立即同步电脑词库</button>
    <button id="memGoConnect">前往连接电脑</button>
   </div></section>`;
  $('memSyncNow').onclick=()=>sync(true);
  $('memGoConnect').onclick=()=>navigate('connect');
  return;
 }

 const btnLabel=memFilterKind==='leech'
  ?`开始攻克顽固词（${s.leech}）`
  :todoTotal>0
   ?`开始今日背诵（本组 ${Math.min(todoTotal,s.groupSize)} 条）`
   :'今日任务已完成 · 再加练一组';
 const btnDisabled=(memFilterKind==='leech'&&s.leech===0)||(memFilterKind!=='leech'&&todoTotal===0&&s.newPool===0&&s.dueReviews===0);

 $('main').innerHTML=`
  <div class="row actions" style="margin-top:4px">
   <h2 class="grow" style="margin:0">背单词 · 扇贝模式</h2>
   <span class="badge" style="background:#fef3c7;color:#92400e">🔥 ${s.streak} 天${s.checkedIn?' · 已打卡':''}</span>
   <button class="small" id="memSettingsBtn">计划</button>
  </div>
  <div class="mem-kpi-grid">
   <div class="stat-card"><div class="muted">今日待新学</div><div class="stat-num" style="color:#0f766e">${s.todayNewTodo}</div></div>
   <div class="stat-card"><div class="muted">今日待复习</div><div class="stat-num" style="color:var(--blue)">${s.todayRevTodo}</div></div>
   <div class="stat-card"><div class="muted">今日已完成</div><div class="stat-num" style="color:#15803d">${s.todayNewDone+s.todayRevDone}</div></div>
   <div class="stat-card"><div class="muted">顽固词</div><div class="stat-num" style="color:#b91c1c">${s.leech}</div></div>
  </div>
  <section class="card">
   <div style="font-weight:700;margin-bottom:4px">词库进度：已学 ${learned} / ${s.total}（${pct}%）</div>
   <div class="progress-track"><div class="progress-fill" style="width:${pct}%;background:#10b981"></div></div>
   <div class="muted">词汇 ${s.wordsTotal} + 短语 ${s.phrasesTotal} · 已掌握 ${s.mastered} · 每日新学 ${s.dailyNewLimit} / 复习 ${s.dailyRevLimit}</div>
  </section>
  <section class="card">
   <label style="margin-top:0">背诵范围（默认词汇+短语一起背）</label>
   <select id="memKindSel">
    <option value="all">全部一起背（词汇 + 短语）</option>
    <option value="word">仅背词汇</option>
    <option value="phrase">仅背短语</option>
    <option value="leech">顽固词专项（连错≥3次）</option>
   </select>
   <label>练习模式</label>
   <select id="memModeSel">
    <option value="shanbay">扇贝标准（认识 / 模糊 / 不认识）</option>
    <option value="choice">四选一速认（看英选义）</option>
    <option value="spell">看中拼写（巩固拼写）</option>
   </select>
   <label>按文章筛选</label>
   <select id="memSrcSel"><option value="all">全部文章（跨篇去重）</option>${sources.map(([name,cnt])=>`<option value="${esc(name)}">${esc(name)}（${cnt}）</option>`).join('')}</select>
   <label>出词顺序</label>
   <select id="memOrderSel">
    <option value="freq">真题高频优先</option>
    <option value="article">按词汇本顺序</option>
    <option value="random">随机乱序</option>
   </select>
  </section>
  <div class="actions">
   <button id="memStartBtn" class="mem-btn-start" style="flex:2" ${btnDisabled?'disabled':''}>${esc(btnLabel)}</button>
  </div>
  <div class="actions">
   <button id="memReviewOnlyBtn" style="flex:1">仅清复习</button>
   <button id="memBrowseBtn" style="flex:1">词表管理</button>
  </div>`;

 $('memKindSel').value=memFilterKind;
 $('memModeSel').value=memMode;
 $('memSrcSel').value=sources.some(([n])=>n===memFilterSource)?memFilterSource:'all';
 $('memOrderSel').value=set.order_mode||'freq';

 $('memKindSel').onchange=()=>{memFilterKind=$('memKindSel').value;renderMemHome();};
 $('memModeSel').onchange=()=>{memMode=$('memModeSel').value;};
 $('memSrcSel').onchange=()=>{memFilterSource=$('memSrcSel').value;renderMemHome();};
 $('memOrderSel').onchange=()=>{enqueue('memorize_settings',{order_mode:$('memOrderSel').value});sync();};
 $('memSettingsBtn').onclick=openMemSettings;
 $('memBrowseBtn').onclick=openMemBrowser;
 $('memStartBtn').onclick=()=>startMemBatch(false);
 $('memReviewOnlyBtn').onclick=()=>startMemBatch(true);
}

function startMemBatch(reviewOnly=false,ignoreLimit=false){
 const set=memStore().settings;
 const leechOnly=memFilterKind==='leech';
 const queryKind=(memFilterKind==='word'||memFilterKind==='phrase')?memFilterKind:'all';
 const s=memSummary(queryKind,memFilterSource);
 if(!reviewOnly&&!leechOnly&&(s.todayNewTodo+s.todayRevTodo)===0)ignoreLimit=true;
 memLastParams={kind:queryKind,source:memFilterSource,leechOnly,reviewOnly,ignoreLimit,orderMode:set.order_mode||'freq'};
 const cards=memBuildBatch(memLastParams);
 if(!cards.length){toast('当前筛选条件下没有待背词条');return;}
 memSession={total:cards.length,queue:cards.map(c=>({card:c,passesNeeded:1,firstOutcome:null,attempts:0})),current:null,graduated:[]};
 nextMemCard();
}

function nextMemCard(){
 if(!memSession)return;
 if(!memSession.queue.length){
  memSession.current=null;
  memPhase='summary';
  const s=memSummary();
  if((s.todayNewTodo+s.todayRevTodo)===0&&!s.checkedIn){enqueue('memorize_checkin',{});sync();}
  renderMemSummary();
  return;
 }
 memSession.current=memSession.queue.shift();
 memPhase='prompt';
 memPendingAction=null;
 if(memMode==='choice'){
  const c=memSession.current.card;
  memChoiceCorrect=c.meaning;
  memChoiceOptions=[c.meaning,...memDistractors(c,3)];
  for(let i=memChoiceOptions.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[memChoiceOptions[i],memChoiceOptions[j]]=[memChoiceOptions[j],memChoiceOptions[i]];}
 }
 renderMemStudy();
 if(memStore().settings.auto_pronounce!==false)memSpeakTerm(memSession.current.card.term);
}

function commitMemAction(action){
 if(!memSession||!memSession.current)return;
 const item=memSession.current;
 item.attempts+=1;
 if(action==='master'){
  enqueue('memorize_outcome',{card_key:item.card.card_key,outcome:'master'});sync();
  memSession.graduated.push({...item.card,sessionOutcome:'master'});
  nextMemCard();return;
 }
 if(action==='forgot'){
  if(!item.firstOutcome)item.firstOutcome='forgot';
  item.passesNeeded=2;
  memSession.queue.splice(Math.min(memSession.queue.length,2),0,item);
  nextMemCard();return;
 }
 if(action==='vague'){
  if(!item.firstOutcome)item.firstOutcome='vague';
  item.passesNeeded=Math.max(1,item.passesNeeded);
  memSession.queue.splice(Math.min(memSession.queue.length,3),0,item);
  nextMemCard();return;
 }
 if(!item.firstOutcome)item.firstOutcome='know';
 item.passesNeeded-=1;
 if(item.passesNeeded<=0){
  enqueue('memorize_outcome',{card_key:item.card.card_key,outcome:item.firstOutcome});sync();
  memSession.graduated.push({...item.card,sessionOutcome:item.firstOutcome});
  nextMemCard();
 }else{
  memSession.queue.splice(Math.min(memSession.queue.length,3),0,item);
  nextMemCard();
 }
}

function renderMemStudy(extraBanner=''){
 if(!memSession||!memSession.current){memPhase='home';renderMemHome();return;}
 const item=memSession.current,c=item.card;
 const done=memSession.graduated.length,total=memSession.total,pct=Math.round(done*100/Math.max(1,total));
 const badges=[
  `<span class="badge ${c.kind==='phrase'?'badge-custom':'badge-reading'}">${c.kind==='phrase'?'短语':'词汇'}</span>`,
  item.attempts>0?'<span class="badge" style="background:var(--err-bg);color:var(--err-fg)">组内回炉</span>':(c.state==='new'?'<span class="badge badge-listening">新词</span>':'<span class="badge" style="background:#fef3c7;color:#92400e">复习</span>'),
  c.freq>=2?`<span class="badge" style="background:#fce7f3;color:#9d174d">高频 ×${c.freq}</span>`:'',
  c.is_leech?'<span class="badge" style="background:var(--err-bg);color:var(--err-fg)">顽固词</span>':''
 ].filter(Boolean).join(' ');

 let bodyHtml='';
 let actionsHtml='';

 if(memPhase==='prompt'){
  if(memMode==='choice'){
   bodyHtml=`<div class="mem-choices">${memChoiceOptions.map((m,i)=>`<button class="mem-choice-btn" data-idx="${i}">${i+1}. ${esc(m)}</button>`).join('')}</div>`;
   actionsHtml=`<div class="actions"><button id="memMasterBtn" style="width:100%">太简单，斩</button></div>`;
  }else if(memMode==='spell'){
   bodyHtml=`<div style="margin:12px 0"><input id="memSpellInput" placeholder="输入对应的英文单词或短语…" autocomplete="off" autocapitalize="off" spellcheck="false"></div><div id="memSpellHintArea" class="muted" style="text-align:center"></div>`;
   actionsHtml=`<div class="actions"><button id="memSpellHintBtn" style="flex:1">首字母提示</button><button id="memSpellCheckBtn" class="primary" style="flex:2">检查拼写</button></div>`;
  }else{
   bodyHtml=`<p class="muted" style="text-align:center;margin:28px 0">先在心里回想中文释义，再点下方按钮</p>`;
   actionsHtml=`
    <div class="mem-action-row">
     <button id="memKnowBtn" class="mem-btn-ok">认识</button>
     <button id="memVagueBtn" class="mem-btn-warn">模糊</button>
     <button id="memForgotBtn" class="mem-btn-err">不认识</button>
    </div>
    <div class="actions" style="margin-top:6px"><button id="memMasterBtn" class="small" style="width:100%">太简单，斩（标记已掌握）</button></div>`;
  }
 }else if(memPhase==='hint'){
  const srcText=(c.sources||[]).slice(0,2).join('、')||'阅读必背词汇本';
  const masked=c.meaning.length>3?c.meaning.slice(0,2)+'……':'（请回想释义）';
  bodyHtml=c.example
   ?`<div class="muted" style="margin-top:10px">真题例句提示：</div><div class="reviewContext" style="margin:6px 0 12px">${memHighlightExample(c.example,c.term)}</div>`
   :`<div class="muted" style="margin-top:10px">出处提示：${esc(srcText)}</div><div style="margin:8px 0;font-size:17px">释义开头：${esc(masked)}</div>`;
  actionsHtml=`<div class="mem-action-row"><button id="memRecallBtn" class="mem-btn-ok">想起来了</button><button id="memStillForgotBtn" class="mem-btn-err">还是不认识</button></div>`;
 }else{
  const statusMap={know:'✓ 已认识',vague:'◐ 模糊（本组稍后再考一次）',forgot:'✗ 不认识（本组稍后回炉重考）'};
  const srcs=(c.sources||[]).slice(0,3).join(' / ')+((c.sources||[]).length>3?` 等 ${c.sources.length} 篇`:'');
  bodyHtml=`
   ${extraBanner?`<div style="margin-bottom:8px;font-weight:700">${extraBanner}</div>`:''}
   <div class="muted" style="margin-bottom:8px">${esc(statusMap[memPendingAction]||'')}</div>
   <div class="mem-meaning-box">${esc(c.meaning)}</div>
   ${c.example?`<div class="muted" style="margin-top:10px">真题原句：</div><div class="reviewContext" style="margin:4px 0 8px">${memHighlightExample(c.example,c.term)}</div>`:''}
   ${srcs?`<div class="muted" style="margin-top:6px">出处：${esc(srcs)}</div>`:''}`;
  actionsHtml=`
   <div class="mem-action-row">
    ${memPendingAction==='know'?'<button id="memOopsBtn" class="mem-btn-err" style="flex:1">记错了</button>':''}
    <button id="memNextBtn" class="primary" style="flex:2;height:46px;font-size:16px">下一个 →</button>
    <button id="memMasterBtn" style="flex:0.8">斩</button>
   </div>`;
 }

 const mainHeading=(memMode==='spell'&&memPhase==='prompt')?c.meaning:c.term;
 $('main').innerHTML=`
  <div class="row" style="margin:6px 0">
   <button class="small" id="memBackHome">← 返回</button>
   <div class="grow"><div class="progress-track" style="margin:0"><div class="progress-fill" style="width:${pct}%;background:#10b981"></div></div></div>
   <span class="muted">${done}/${total}</span>
  </div>
  <section class="card">
   <div class="row"><div class="grow" style="display:flex;gap:5px;flex-wrap:wrap">${badges}</div><button class="small" id="memSpeakBtn">▶ 发音</button></div>
   <div class="reviewWord" style="text-align:center;font-size:${mainHeading.length>22?'22px':'30px'}">${esc(mainHeading)}</div>
   ${c.phonetic&&!(memMode==='spell'&&memPhase==='prompt')?`<div class="muted" style="text-align:center">/${esc(c.phonetic)}/</div>`:''}
   ${bodyHtml}
  </section>
  ${actionsHtml}`;

 $('memBackHome').onclick=()=>{memPhase='home';renderMemHome();};
 $('memSpeakBtn').onclick=()=>memSpeakTerm(c.term);
 if($('memMasterBtn'))$('memMasterBtn').onclick=()=>commitMemAction('master');
 if($('memKnowBtn'))$('memKnowBtn').onclick=()=>{memPendingAction='know';memPhase='detail';renderMemStudy();};
 if($('memVagueBtn'))$('memVagueBtn').onclick=()=>{memPhase='hint';renderMemStudy();memSpeakTerm(c.term);};
 if($('memForgotBtn'))$('memForgotBtn').onclick=()=>{memPendingAction='forgot';memPhase='detail';renderMemStudy();};
 if($('memRecallBtn'))$('memRecallBtn').onclick=()=>{memPendingAction='vague';memPhase='detail';renderMemStudy();};
 if($('memStillForgotBtn'))$('memStillForgotBtn').onclick=()=>{memPendingAction='forgot';memPhase='detail';renderMemStudy();};
 if($('memOopsBtn'))$('memOopsBtn').onclick=()=>{memPendingAction='forgot';renderMemStudy('<span style="color:var(--err-fg)">已转为不认识，稍后本组回炉</span>');};
 if($('memNextBtn'))$('memNextBtn').onclick=()=>commitMemAction(memPendingAction||'know');
 document.querySelectorAll('.mem-choice-btn').forEach(btn=>btn.onclick=()=>{
  const chosen=memChoiceOptions[Number(btn.dataset.idx)];
  if(chosen===memChoiceCorrect){memPendingAction='know';memPhase='detail';renderMemStudy('<span style="color:var(--ok-fg)">✓ 回答正确！</span>');}
  else{memPendingAction='forgot';memPhase='detail';renderMemStudy(`<span style="color:var(--err-fg)">✗ 选错了（你选了：${esc(chosen)}）</span>`);}
 });
 if($('memSpellHintBtn'))$('memSpellHintBtn').onclick=()=>{
  const hint=c.term.split(/\s+/).map(w=>w[0]+'_'.repeat(Math.max(1,w.length-1))).join(' ');
  $('memSpellHintArea').textContent='首字母提示：'+hint;
 };
 const checkSpell=()=>{
  const typed=$('memSpellInput')?.value||'';
  if(memNormalizeSpell(typed)===memNormalizeSpell(c.term)){memPendingAction='know';memPhase='detail';renderMemStudy('<span style="color:var(--ok-fg)">✓ 拼写完全正确！</span>');}
  else{memPendingAction='forgot';memPhase='detail';renderMemStudy(`<span style="color:var(--err-fg)">✗ 拼写有误（你的输入：${esc(typed||'空')}）</span>`);}
 };
 if($('memSpellCheckBtn'))$('memSpellCheckBtn').onclick=checkSpell;
 if($('memSpellInput')){$('memSpellInput').focus();$('memSpellInput').onkeydown=e=>{if(e.key==='Enter')checkSpell();};}
}

function renderMemSummary(){
 const items=memSession?memSession.graduated:[];
 const s=memSummary();
 const labels={know:'✓ 一次过',vague:'◐ 模糊巩固',forgot:'✗ 回炉过关',master:'★ 已斩'};
 const doneAll=(s.todayNewTodo+s.todayRevTodo)===0;
 $('main').innerHTML=`
  <section class="card">
   <h2 style="margin-top:0;color:#059669">${doneAll?'🎉 今日背诵目标已达成！':`本组过关！已完成 ${items.length} 条`}</h2>
   <div class="muted">今日累计 ${s.todayNewDone+s.todayRevDone} 条 · 连续坚持 ${s.streak} 天 · 还剩新学 ${s.todayNewTodo} / 复习 ${s.todayRevTodo}</div>
  </section>
  ${items.map(it=>`<section class="card mem-sum-row" data-term="${esc(it.term)}" style="padding:12px 14px;margin-bottom:8px;cursor:pointer">
   <div class="row"><strong class="grow">${esc(it.term)}</strong><span class="muted">${labels[it.sessionOutcome]||'✓'}</span></div>
   <div class="muted" style="margin-top:3px">${esc(it.meaning)}</div>
  </section>`).join('')}
  <div class="actions">
   <button id="memSumHome" style="flex:1">返回首页</button>
   <button id="memSumNext" class="mem-btn-start" style="flex:2">继续下一组</button>
  </div>`;
 document.querySelectorAll('.mem-sum-row').forEach(el=>el.onclick=()=>memSpeakTerm(el.dataset.term));
 $('memSumHome').onclick=()=>{memPhase='home';renderMemHome();};
 $('memSumNext').onclick=()=>{
  const nextCards=memBuildBatch(memLastParams||{kind:'all',source:'all',orderMode:memStore().settings.order_mode||'freq'});
  if(!nextCards.length){
   const extra=memBuildBatch({...(memLastParams||{}),ignoreLimit:true});
   if(!extra.length){toast('当前范围已全部学完！');memPhase='home';renderMemHome();return;}
   memSession={total:extra.length,queue:extra.map(c=>({card:c,passesNeeded:1,firstOutcome:null,attempts:0})),current:null,graduated:[]};
  }else{
   memSession={total:nextCards.length,queue:nextCards.map(c=>({card:c,passesNeeded:1,firstOutcome:null,attempts:0})),current:null,graduated:[]};
  }
  nextMemCard();
 };
}

function openMemSettings(){
 const set=memStore().settings;
 const overlay=document.createElement('div');overlay.className='overlay';
 overlay.innerHTML=`<section class="sheet"><h3>背单词计划设置</h3>
  <label>每日新词目标</label><input id="msNew" type="number" min="5" max="200" value="${Number(set.daily_new_limit||20)}">
  <label>每日复习上限</label><input id="msRev" type="number" min="10" max="500" value="${Number(set.daily_review_limit||60)}">
  <label>每组过关词数</label><input id="msGrp" type="number" min="5" max="30" value="${Number(set.group_size||10)}">
  <label class="dock-check-label" style="margin-top:14px"><input id="msAuto" type="checkbox" ${set.auto_pronounce!==false?'checked':''}> 切到新词时自动播放发音</label>
  <div class="actions" style="margin-top:16px"><button id="msSave" class="primary" style="flex:1">保存</button><button id="msClose">取消</button></div>
 </section>`;
 document.body.appendChild(overlay);
 $('msClose').onclick=()=>overlay.remove();
 overlay.onclick=e=>{if(e.target===overlay)overlay.remove();};
 $('msSave').onclick=()=>{
  enqueue('memorize_settings',{
   daily_new_limit:Math.max(5,Math.min(200,Number($('msNew').value)||20)),
   daily_review_limit:Math.max(10,Math.min(500,Number($('msRev').value)||60)),
   group_size:Math.max(5,Math.min(30,Number($('msGrp').value)||10)),
   auto_pronounce:$('msAuto').checked
  });
  sync();overlay.remove();renderMemHome();toast('计划已保存');
 };
}

function openMemBrowser(){
 const overlay=document.createElement('div');overlay.className='overlay';
 overlay.innerHTML=`<section class="sheet"><h3>词表管理（词汇 + 短语）</h3>
  <input id="mbQuery" placeholder="搜索英文、中文或文章…">
  <div class="actions"><select id="mbState"><option value="all">全部状态</option><option value="new">未学新词</option><option value="review">复习中</option><option value="leech">顽固词</option><option value="mastered">已斩/已掌握</option></select></div>
  <div id="mbList" style="max-height:46vh;overflow:auto"></div>
  <div class="actions"><button id="mbClose" style="width:100%">关闭</button></div>
 </section>`;
 document.body.appendChild(overlay);
 const stMap={new:'新词',learning:'巩固中',review:'复习中',mastered:'已斩'};
 function draw(){
  const kw=$('mbQuery').value.trim().toLowerCase(),st=$('mbState').value;
  const list=memMergedCards('all','all',false).filter(c=>{
   if(st==='leech'&&!c.is_leech)return false;
   if((st==='new'||st==='review'||st==='mastered')&&c.state!==st)return false;
   if(kw&&!c.term.toLowerCase().includes(kw)&&!c.meaning.toLowerCase().includes(kw)&&!(c.sources||[]).some(s=>s.toLowerCase().includes(kw)))return false;
   return true;
  }).slice(0,120);
  $('mbList').innerHTML=list.map(c=>`<div class="card" style="padding:10px 12px;margin-bottom:8px">
   <div class="row"><strong class="grow" data-speak="${esc(c.term)}" style="cursor:pointer">${esc(c.term)}</strong>
   <span class="muted">${c.kind==='phrase'?'短语':'词汇'}·${stMap[c.state]||c.state}${c.freq>=2?` ×${c.freq}`:''}</span>
   ${c.state!=='new'?`<button class="small" data-reset="${esc(c.card_key)}">重置</button>`:''}</div>
   <div class="muted" style="margin-top:3px">${esc(c.meaning)}</div>
  </div>`).join('')||'<div class="empty">无匹配词条</div>';
  $('mbList').querySelectorAll('[data-speak]').forEach(el=>el.onclick=()=>memSpeakTerm(el.dataset.speak));
  $('mbList').querySelectorAll('[data-reset]').forEach(el=>el.onclick=()=>{enqueue('memorize_reset',{card_key:el.dataset.reset});sync();draw();renderMemHome();toast('已重置为新词');});
 }
 $('mbQuery').oninput=draw;$('mbState').onchange=draw;
 $('mbClose').onclick=()=>overlay.remove();
 overlay.onclick=e=>{if(e.target===overlay)overlay.remove();};
 draw();
}
