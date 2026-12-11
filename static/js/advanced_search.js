import {state} from './state.js';
import {closeLibrarySearchPreview} from './library_search_preview.js';
import {errorReference,stripErrorReference} from './app_state.js';

// 문구는 번역 키로만 둔다(advanced_search, 값 이름은 detail). 고정 문구는 data-i18n을 달아 i18n.translateDOM()이 바꾸고,
// 개수·값이 섞인 문구(버튼, 조건 칩, 선택 요약, 안내)는 언어가 바뀌면 relabel()이 다시 그린다.
const t=(key,vars)=>window.i18n?.t?.(key,vars||{})??key;
const fieldKeys=['categories','series','author','cover_artist','publisher','publication_status','genre','tags','rating'];
const optionKeys=['publisher','publication_status','genre','tags','rating'];
const postgresqlOptions=new Set(['publisher','genre','tags','publication_status','rating']);
const name=key=>t('advanced_search.field_'+key);
const adultRatings = {
  '19-manga': 'detail.age_adult_manga',
  '19-light-novel': 'detail.age_adult_lightnovel',
  '19-web-novel': 'detail.age_adult_webnovel',
};
const ratings={'0':'detail.content_rating_everyone','15':'detail.content_rating_15','18':'detail.content_rating_18',...adultRatings,'20':'detail.age_porn'};
const statuses={'0':'detail.status_ongoing','1':'detail.status_hiatus','2':'detail.status_completed','missing':'detail.status_missing','unknown':'detail.status_unknown','short':'detail.status_standalone'};
// 카테고리와 다섯 선택값은 '포함'(categories, genre …)과 '제외'(exclude_categories, exclude_genre …) 두 목록을 둔다.
// 한 값은 둘 중 한 곳에만 둔다(서버는 같은 값이 둘 다에 있으면 제외를 따른다). 저장된 조건에 exclude_*가 없으면 빈 목록이다.
const selectionKeys=['categories',...optionKeys];
const ex=key=>'exclude_'+key;
const empty=()=>({categories:[],series:'',author:'',cover_artist:'',publisher:[],publication_status:[],genre:[],tags:[],rating:[],genre_mode:'and',tags_mode:'and',...Object.fromEntries(selectionKeys.map(key=>[ex(key),[]]))});
const copy=value=>JSON.parse(JSON.stringify(value));
let panel,button,form,message,submit,retry,draft=empty(),choices={},request,serial=0,busy=false,openedType,optionsTimer,note=['',{}],fieldStatus={},optionState={},optionScope=0,optionJobs=new Set(),librariesState='',scopePending=false,fieldMode={};
// 패널을 다시 열 때 다시 쓰는 카테고리 목록(종류별)과 선택값(종류·범위·항목별). 1분이 지나거나 서재·등급·제외 설정이 바뀌었다는 알림이 오면 버린다.
// 사이드바가 서재 목록을 받으면(kiwiki_libraries_loaded) 그 목록을 그대로 쓴다. 권한과 등급은 서버가 요청마다 다시 확인한다.
const REUSE_MS=60_000;const reuse=new Map();
// 버릴 때마다 세대를 올린다. 요청을 보낸 뒤 세대가 바뀌었으면 그 응답은 기억하지 않는다(버리기 전의 값일 수 있다).
let reuseGeneration=0;
function reused(key){const hit=reuse.get(key);if(hit&&Date.now()-hit.at<REUSE_MS)return hit.value;reuse.delete(key);return null;}
function remember(key,value,generation=reuseGeneration){if(generation!==reuseGeneration)return;reuse.set(key,{at:Date.now(),value});}
function forget(test){reuseGeneration++;for(const key of [...reuse.keys()])if(!test||test(key))reuse.delete(key);}
const ofType=type=>key=>key.startsWith(`options:${type}:`)||key.startsWith(`libraries:${type}:`);
const optionsKey=(type,filters,key,section)=>`options:${type}:${section??""}:${JSON.stringify([[...filters.categories].sort(),[...filters.exclude_categories].sort()])}:${key}`;
const librariesKey=(type,section)=>`libraries:${type}:${section??""}`;
// 사이드바가 목록을 다시 받으면(스캔 완료·서재 변경 뒤 등) 그 종류의 선택값도 버린다.
window.addEventListener('kiwiki_libraries_loaded',e=>{const d=e.detail||{};forget(ofType(d.type));if(Array.isArray(d.libraries))remember(librariesKey(d.type,d.sectionId),d.libraries.map(l=>({value:String(l.id),label:l.name})));});
for(const name of ['kiwiki:libraries-changed','kiwiki:rating-changed','kiwiki:metadata-settings-saved'])window.addEventListener(name,()=>forget());
// 책이 바뀌면(스캔·메타데이터 수정 뒤 서버 알림, library_auto_refresh.js) 그 종류의 값을 버린다.
// 서버 알림이 없는 환경에서는 스캔이 끝났다는 알림(scan_activity_status.js)으로 모든 선택값을 버린다.
window.addEventListener('kiwiki:books-changed',e=>{const type=e.detail?.type;forget(type?ofType(type):null);});
window.addEventListener('kiwiki:scan-activity',e=>{if(e.detail&&e.detail.active===false)forget(key=>key.startsWith('options:'));});
// 그 항목에서 고른 값(포함·제외)의 수
const chosen=key=>draft[key].length+draft[ex(key)].length;
function el(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}
function tx(tag,key,cls){const n=el(tag,t(key),cls);n.dataset.i18n=key;return n;}
function label(key,value){return key==='categories'?(choices.categories||[]).find(v=>v.value===value)?.label||value:key==='rating'?(value==='19'?Object.values(adultRatings).map(k=>t(k)).join('·'):ratings[value]?t(ratings[value]):value):key==='publication_status'?(statuses[value]?t(statuses[value]):value):value;}
// failure: 실패한 응답의 본문. 공통 문구 뒤에 서버 안내(끝의 문의 번호를 뗀 것)와 문의 번호를 붙인다. 서버 문장은 받은 그대로이고,
// 언어를 바꾸면 공통 문구와 '문의 번호' 라벨만 다시 번역된다. 모두 textContent로만 넣는다.
function say(key,vars,failure){note=[key,vars||{},failure||null];if(!message)return;let text=key?t(key,vars):'';if(failure){const reference=errorReference(failure);const reason=stripErrorReference(failure.error||'',reference);if(reason&&reason!==text)text=text?`${text} ${reason}`:reason;if(reference)text+=` (${t('common.error_reference_label')}: ${reference})`;}message.textContent=text;}
// 실패 응답(4xx·5xx)도 JSON이면 본문을 읽어 오류의 data로 싣는다. JSON이 아니면 data 없이 실패로 본다.
async function json(url,signal){const r=await fetch(url,{signal,cache:'no-store'});const d=r.headers.get('content-type')?.includes('application/json')?await r.json().catch(()=>null):null;if(!r.ok||!d||!d.success){const e=Error(d?.error||'advanced search request failed');e.data=d&&typeof d==='object'?d:null;throw e;}return d;}
function position(){if(!panel||panel.hidden)return;const r=button.closest('.library-search-box').getBoundingClientRect();if(innerWidth>640){const top=Math.max(8,Math.min(r.bottom+8,innerHeight-200));panel.style.top=top+'px';panel.style.maxHeight=Math.max(120,innerHeight-top-8)+'px';panel.style.left=Math.max(8,Math.min(r.left,innerWidth-Math.min(860,innerWidth-16)-8))+'px';}else{panel.style.top='auto';panel.style.left='8px';panel.style.maxHeight='85dvh';}}
function close(){if(!panel)return;panel.hidden=true;button.setAttribute('aria-expanded','false');clearTimeout(optionsTimer);scopePending=false;request?.abort();abortOptions();serial++;busy=false;if(submit)submit.disabled=false;button.focus();}
// 선택값은 항목(details)을 처음 펼칠 때 그 항목만 받는다(fields). optionState[항목]: 없음(안 읽음)·'loading'·'loaded'(빈 목록 포함)·'error'.
// 고른 값이 있는 항목은 패널을 열 때와 카테고리를 바꿀 때 함께 받아 새 범위에 없는 값을 해제한다. 그런 요청이 진행 중일 때만 검색을 막는다.
function abortOptions(){for(const job of optionJobs)job.controller.abort();optionJobs.clear();}
function updateBusy(){busy=librariesState==='loading'||[...optionJobs].some(job=>job.prunes)||(scopePending&&optionKeys.some(k=>chosen(k)>0));if(submit)submit.disabled=busy;}
// 지금 받아야 하는 항목: 펼쳐져 있거나 고른 값이 있는 것.
function wantedOptions(){return optionKeys.filter(k=>chosen(k)>0||form.querySelector(`[data-field="${k}"]`)?.open);}
// 읽는 중이거나 읽은 항목은 다시 받지 않는다. 실패한 항목은 다시 펼치면 다시 받는다. 카테고리 목록을 받기 전에는 범위를 모르므로 기다린다.
// 카테고리 목록을 못 받았으면 항목을 펼칠 때 목록부터 다시 받는다.
function ensureOptions(keys,announce=false){if(librariesState==='failed')return loadCategories();if(librariesState!=='ready')return;keys=keys.filter(k=>!['loading','loaded'].includes(optionState[k]));if(keys.length)return loadOptions(keys,announce);if(announce)say('advanced_search.scope_hint');}
// 카테고리를 바꾸면 이전 응답과 진행 중 요청을 버리고 모든 항목을 '안 읽음'으로 돌린다. 펼친 항목과 고른 값이 있는 항목만 새 범위로 다시 받는다.
function scheduleOptionsLoad(){clearTimeout(optionsTimer);abortOptions();optionScope++;optionState={};for(const k of optionKeys){delete choices[k];renderChoices(k,true);}scopePending=true;updateBusy();optionsTimer=setTimeout(()=>{scopePending=false;updateBusy();ensureOptions(wantedOptions(),true);},250);}
// 항목마다 '포함 / 제외'(라디오 묶음, 기본 포함)를 둔다. 확인란은 지금 고른 쪽의 목록을 바꾸고, 다른 쪽에 있던 값을 고르면 그쪽에서 뺀다.
// 다른 쪽에 들어 있는 값은 이름 뒤에 '제외됨'·'포함됨'을 붙인다(확인란의 접근 가능한 이름에도 들어간다).
function renderChoices(key,loading=false,error=''){
  const field=form.querySelector(`[data-field="${key}"]`);if(!field)return;fieldStatus[key]={loading,error};
  // summary는 그대로 두고 나머지만 바꾼다. 목록을 다시 그려도 그 위에 있던 키보드 초점이 BODY로 빠지지 않는다.
  // 포함·제외 선택에 있던 초점은 새로 그린 선택(고른 쪽)으로 옮긴다.
  const hadFocus=field.contains(document.activeElement);const onMode=hadFocus&&!!document.activeElement.closest('.advanced-choice-mode');const summary=field.querySelector(':scope>summary')||field.appendChild(el('summary'));for(const n of [...field.childNodes])if(n!==summary)n.remove();const restore=()=>{if(onMode)field.querySelector('.advanced-choice-mode input:checked')?.focus();if(hadFocus&&!field.contains(document.activeElement))summary.focus();};
  // 제외가 없으면 전처럼 'N개 선택', 있으면 'N개 포함 · M개 제외'.
  const updateSummary=()=>{const kept=draft[key],dropped=draft[ex(key)],names=values=>values.map(v=>label(key,v)).join(', ');
    const text=dropped.length?[kept.length&&t('advanced_search.included_count',{count:kept.length}),t('advanced_search.excluded_count',{count:dropped.length})].filter(Boolean).join(' · '):kept.length?t('advanced_search.selected_count',{count:kept.length}):t('advanced_search.any');
    summary.replaceChildren(el('span',name(key)+' · '),el('span',text,'advanced-selection-count'));field.classList.toggle('has-selection',kept.length+dropped.length>0);
    summary.title=[kept.length&&names(kept),dropped.length&&t('advanced_search.excluded_values',{values:names(dropped)})].filter(Boolean).join(' / ')||t('advanced_search.any');};updateSummary();
  let draw;const modes=el('div',undefined,'advanced-choice-mode');modes.setAttribute('role','radiogroup');modes.setAttribute('aria-label',t('advanced_search.choice_mode',{field:name(key)}));
  for(const mode of ['include','exclude']){const row=el('label');const radio=el('input');radio.type='radio';radio.name='advanced-choice-mode-'+key;radio.value=mode;radio.checked=(fieldMode[key]||'include')===mode;radio.addEventListener('change',()=>{if(!radio.checked)return;fieldMode[key]=mode;draw?.();});row.append(radio,el('span',t('advanced_search.choice_'+mode)));modes.append(row);}
  field.append(modes);
  const input=el('input');input.type='search';input.placeholder=t('advanced_search.find_value',{field:name(key)});input.setAttribute('aria-label',input.placeholder);field.append(input);
  const list=el('div',undefined,'advanced-choice-list');field.append(list);
  if(loading){input.disabled=true;list.append(el('p',t('advanced_search.loading_values')));restore();return;}
  if(error){input.disabled=true;list.append(el('p',t(error)));restore();return;}
  draw=()=>{const excluding=fieldMode[key]==='exclude',mine=excluding?ex(key):key,other=excluding?key:ex(key);list.classList.toggle('is-exclude',excluding);list.replaceChildren();const matches=(choices[key]||[]).filter(v=>v.label.toLocaleLowerCase().includes(input.value.toLocaleLowerCase()));
    for(const v of matches){const row=el('label');const check=el('input');check.type='checkbox';check.checked=draft[mine].includes(v.value);const mark=draft[other].includes(v.value)?el('span',t(excluding?'advanced_search.marked_included':'advanced_search.marked_excluded'),'advanced-choice-other'):null;
      check.addEventListener('change',()=>{draft[mine]=check.checked?[...draft[mine],v.value]:draft[mine].filter(x=>x!==v.value);if(check.checked){draft[other]=draft[other].filter(x=>x!==v.value);mark?.remove();}updateSummary();if(key==='categories')scheduleOptionsLoad();});
      row.append(check,el('span',v.label));if(mark)row.append(mark);list.append(row);}
    if(!matches.length)list.append(el('p',t('advanced_search.no_values')));};input.addEventListener('input',draw);draw();restore();
}
// 요청한 항목에만 적용한다. 고른 값도 읽은 항목에서만 걸러 낸다. 실패 안내가 남아 있으면(다시 펼쳐 받은 경우) 지운다.
function applyOptions(keys,options,announce,prunes){
  let removed=0;for(const key of keys){const values=options[key]||[];for(const list of [key,ex(key)]){const prior=draft[list].length;draft[list]=draft[list].filter(x=>values.includes(x));removed+=prior-draft[list].length;}choices[key]=values.map(value=>({value,label:label(key,value)}));optionState[key]='loaded';renderChoices(key);}
  if(removed||announce||prunes||['advanced_search.options_failed','advanced_search.options_timeout'].includes(note[0]))say(removed?'advanced_search.removed_values':'advanced_search.scope_hint',{count:removed});
  updateBusy();
}
// announce: 패널을 열 때·카테고리를 바꿀 때만 상태 안내를 쓴다. 항목을 펼쳐 읽을 때는 그 항목 안에만 보이고, 실패와 값 해제만 안내한다.
async function loadOptions(keys,announce){
  const section=state.currentLibrarySectionId;
  if(state.librarySectionsEnabled){
    const unsupported=keys.filter(key=>!postgresqlOptions.has(key));
    if(unsupported.length)applyOptions(unsupported,{},false,false);
    keys=keys.filter(key=>postgresqlOptions.has(key));if(!keys.length)return;
  }
  const prunes=keys.some(k=>chosen(k)>0);const filters={categories:[...draft.categories],exclude_categories:[...draft.exclude_categories]};
  // 같은 종류·범위에서 1분 안에 받은 항목만 요청하면 다시 받지 않는다.
  const fresh=Object.fromEntries(keys.map(key=>[key,reused(optionsKey(openedType,filters,key,section))]));
  if(keys.every(key=>fresh[key])){applyOptions(keys,fresh,announce,prunes);return;}
  const controller=new AbortController();const job={controller,prunes};optionJobs.add(job);
  let timedOut=false;const timeout=setTimeout(()=>{timedOut=true;controller.abort();},30_000);const session=serial,scope=optionScope,type=openedType;
  for(const key of keys){optionState[key]='loading';renderChoices(key,true);}updateBusy();if(announce||job.prunes)say('advanced_search.options_loading');
  const generation=reuseGeneration;
  try{const q=new URLSearchParams({type,filters:JSON.stringify(filters),fields:keys.join(',')});if(section!=null)q.set('section_id',section);const data=await json('/api/media/advanced-search/options?'+q,controller.signal);
    // 요청한 항목만 기억한다(응답에 다른 항목이 있어도 쓰지 않는다).
    const received=Object.fromEntries(keys.map(key=>[key,data.options?.[key]||[]]));for(const key of keys)remember(optionsKey(type,filters,key,section),received[key],generation);
    if(session!==serial||scope!==optionScope||openedType!==state.currentLibraryType||section!==state.currentLibrarySectionId)return;
    applyOptions(keys,received,announce,job.prunes);
  }catch(e){if(session!==serial||scope!==optionScope)return;if(e.name==='AbortError'&&!timedOut)return;const reason=timedOut?'advanced_search.timeout_short':'advanced_search.load_failed_short';for(const key of keys){optionState[key]='error';renderChoices(key,false,reason);}say(timedOut?'advanced_search.options_timeout':'advanced_search.options_failed',undefined,timedOut?null:e.data);}
  finally{clearTimeout(timeout);optionJobs.delete(job);if(session===serial)updateBusy();}
}
async function apply(value){
  if(!['general','adult'].includes(state.currentLibraryType))return;
  state.advancedSearch=copy(value);state.groupMode='default';state.authorKeyFilter='';
  const search=document.getElementById('library-search');search.value=value.series;
  await window.selectCategory('all',false,{preserveSearch:true,searchNavigation:true,searchQuery:value.series,advancedSearch:copy(value)});
  if(panel&&!panel.hidden)close();renderActive();
}
async function resetSearch(){
  request?.abort();abortOptions();clearTimeout(optionsTimer);scopePending=false;serial++;draft=empty();state.advancedSearch=null;
  state.filterGenres=[];state.filterTags=[];state.filterMode='and';state.searchQuery='';
  document.getElementById('library-search').value='';
  if(panel&&!panel.hidden)close();
  await window.selectCategory('all');renderActive();
}
function renderActive(){
  if(!button)return;const active=state.advancedSearch;const bar=document.getElementById('advanced-search-active');
  // 조건 칩을 눌러 지우면 그 칩이 사라진다. 초점은 같은 자리의 칩(없으면 '전체 초기화', 막대가 닫히면 상세검색 버튼)으로 옮긴다.
  const focusAt=bar.contains(document.activeElement)?[...bar.children].indexOf(document.activeElement):-1;bar.replaceChildren();bar.setAttribute('aria-label',t('advanced_search.active_label'));let count=0;
  if(active){const values=key=>Array.isArray(active[key])?active[key]:active[key]?[active[key]]:[];
    const addChip=(store,text,value)=>{count++;const chip=el('button');chip.type='button';const mark=el('span',' ×');mark.setAttribute('aria-hidden','true');chip.append(el('span',text),mark);chip.setAttribute('aria-label',t('advanced_search.remove_condition',{condition:text}));chip.addEventListener('click',()=>{const next=copy(state.advancedSearch);next[store]=Array.isArray(next[store])?next[store].filter(v=>v!==value):'';apply(next);});bar.append(chip);};
    for(const key of fieldKeys){for(const value of values(key))addChip(key,`${name(key)}: ${label(key,value)}`,value);if(selectionKeys.includes(key))for(const value of values(ex(key)))addChip(ex(key),`${t('advanced_search.excluded_field',{field:name(key)})}: ${label(key,value)}`,value);}
    const reset=el('button',t('advanced_search.clear_all'));reset.type='button';reset.addEventListener('click',resetSearch);bar.append(reset);}
  bar.hidden=!active;button.replaceChildren();const icon=el('i',undefined,'fa-solid fa-sliders');icon.setAttribute('aria-hidden','true');button.append(icon,el('span',t('advanced_search.button_label'),'advanced-trigger-label'));if(count)button.append(el('span',String(count),'advanced-trigger-count'));button.classList.toggle('has-filters',count>0);button.title=active?t('advanced_search.button_change'):t('advanced_search.title');button.setAttribute('aria-label',count?t('advanced_search.button_count',{count}):t('advanced_search.title'));
  button.hidden=!['general','adult'].includes(state.currentLibraryType);
  if(focusAt>=0)((!bar.hidden&&bar.children[Math.min(focusAt,bar.children.length-1)])||(!button.hidden?button:document.getElementById('library-search')))?.focus();
}
// 언어를 바꾸면 버튼과 조건 칩을 다시 그리고, 열린 패널은 입력값·선택을 그대로 둔 채 개수·값이 섞인 문구만 다시 쓴다.
function relabel(){
  renderActive();if(!panel)return;panel.setAttribute('aria-label',t('advanced_search.title'));if(panel.hidden)return;
  for(const key of ['publication_status','rating'])if(choices[key])choices[key]=choices[key].map(v=>({value:v.value,label:label(key,v.value)}));
  for(const [key,s] of Object.entries(fieldStatus))renderChoices(key,s.loading,s.error);
  for(const select of form.querySelectorAll('.advanced-modes select'))select.setAttribute('aria-label',t('advanced_search.mode_'+select.name));
  say(...note);
}
async function open(){
  if(!panel.hidden){close();return;}openedType=state.currentLibraryType;if(!['general','adult'].includes(openedType))return;busy=true;
  closeLibrarySearchPreview();draft={...empty(),...copy(state.advancedSearch||{}),series:state.advancedSearch?.series??document.getElementById('library-search').value};
  // Saved searches can contain the legacy combined level-19 value.
  for(const key of selectionKeys)if(!Array.isArray(draft[ex(key)]))draft[ex(key)]=[];
  for(const key of ['rating',ex('rating')]){
    const savedRatings = Array.isArray(draft[key]) ? draft[key].map(String) : [];
    draft[key] = [...new Set(savedRatings.flatMap(value => value === '19' ? Object.keys(adultRatings) : [value]))];
  }
  // Keep explicit advanced scopes (including "all"); otherwise inherit the
  // category currently being browsed, never virtual home/history/favorite IDs.
  if(!state.advancedSearch&&/^[1-9]\d*$/.test(String(state.currentLibraryId))){
    draft.categories=[String(state.currentLibraryId)];
  }
  // 상세검색 없이 장르·태그 필터 창으로 고른 값과 연결 방식도 이어받는다. 상세검색을 적용하면 이동하면서 그 선택이 비워지므로,
  // 이어받지 않으면 그 조건이 말없이 사라졌다. 여기서 제외로 옮기면 상세검색이 마지막 선택이다.
  if(!state.advancedSearch&&((state.filterGenres||[]).length||(state.filterTags||[]).length)){
    draft.genre=[...(state.filterGenres||[])];draft.tags=[...(state.filterTags||[])];draft.genre_mode=draft.tags_mode=state.filterMode==='or'?'or':'and';
  }
  // 제외만 고른 항목은 '제외'로 펼쳐 보인다. 나머지는 '포함'.
  fieldMode=Object.fromEntries(selectionKeys.map(key=>[key,!draft[key].length&&draft[ex(key)].length?'exclude':'include']));
  choices={};fieldStatus={};optionState={};optionScope++;librariesState='loading';scopePending=false;clearTimeout(optionsTimer);
  form.replaceChildren();const textRow=el('div',undefined,'advanced-text-fields');for(const key of ['series','author','cover_artist']){const row=el('label');row.append(tx('span','advanced_search.field_'+key));const input=el('input');input.type='search';input.value=draft[key];input.maxLength=200;input.name=key;input.placeholder=t('advanced_search.placeholder_'+key);input.dataset.i18nPlaceholder='advanced_search.placeholder_'+key;input.addEventListener('input',()=>draft[key]=input.value);row.append(input);textRow.append(row);}form.append(textRow);
  const grid=el('div',undefined,'advanced-fields');for(const key of ['categories','publisher','publication_status','genre','tags','rating']){const field=el('details');field.dataset.field=key;if(optionKeys.includes(key))field.addEventListener('toggle',()=>{if(field.open)ensureOptions([key]);});grid.append(field);}form.append(grid);
  // An empty <details> displays the browser's default "Details" label.
  // Install stable summaries before revealing the panel, not after network I/O.
  for(const key of ['categories','publisher','publication_status','genre','tags','rating'])renderChoices(key,true);
  const modes=el('div',undefined,'advanced-modes');for(const key of ['genre','tags']){const row=el('label');row.append(tx('span','advanced_search.mode_'+key),' ');const select=el('select');select.name=key;select.setAttribute('aria-label',t('advanced_search.mode_'+key));for(const [value,text]of [['and','advanced_search.mode_and'],['or','advanced_search.mode_or']]){const opt=tx('option',text);opt.value=value;select.append(opt);}select.value=draft[key+'_mode'];select.addEventListener('change',()=>draft[key+'_mode']=select.value);row.append(select);modes.append(row);}form.append(modes);
  message=el('p','','advanced-message');message.setAttribute('role','status');note=['',{}];submit=tx('button','common.search','advanced-submit');submit.type='submit';submit.disabled=true;
  const actions=el('div',undefined,'advanced-actions');const reset=tx('button','common.reset','advanced-reset');reset.type='button';reset.addEventListener('click',resetSearch);
  // 카테고리 목록을 못 받으면 보이는 '다시 시도'. 창을 닫지 않고 입력값을 둔 채 다시 받는다.
  retry=tx('button','common.retry','advanced-retry');retry.type='button';retry.dataset.role='advanced-retry';retry.hidden=true;retry.addEventListener('click',()=>loadCategories());actions.append(retry,reset,submit);
  // 패널을 열면 바로 첫 입력칸으로 초점을 옮긴다(목록을 기다리지 않는다). Escape나 닫기는 상세검색 버튼으로 돌려준다.
  form.append(message,actions);panel.hidden=false;button.setAttribute('aria-expanded','true');position();form.querySelector('input')?.focus();
  ++serial;const known=reused(librariesKey(openedType,state.currentLibrarySectionId));
  if(known){applyCategories(known);await ensureOptions(wantedOptions(),true);}else await loadCategories();
}
function applyCategories(list){
  const positions=new Map(Array.from(document.querySelectorAll('#sidebar-categories li[data-type="custom"]'),
    (item,index)=>[String(item.dataset.id),index]));
  const position=value=>positions.get(value)??Number.MAX_SAFE_INTEGER;
  choices.categories=[...list].sort((a,b)=>position(a.value)-position(b.value));const allowed=new Set(list.map(v=>v.value));for(const key of ['categories',ex('categories')])draft[key]=draft[key].filter(v=>allowed.has(v));renderChoices('categories');librariesState='ready';retry.hidden=true;updateBusy();}
// 카테고리 목록(이름만, 수는 받지 않는다)을 받는다. 실패하면 '다시 시도'를 보이고, 누르거나 항목을 펼치면 창을 닫지 않고 다시 받는다.
async function loadCategories(){
  const session=serial,type=openedType,section=state.currentLibrarySectionId;request?.abort();const controller=new AbortController();request=controller;let timedOut=false;const timeout=setTimeout(()=>{timedOut=true;controller.abort();},30_000);
  const refocus=document.activeElement===retry;if(librariesState==='failed'){for(const key of ['categories',...optionKeys])renderChoices(key,true);say('');}
  librariesState='loading';retry.hidden=true;updateBusy();const generation=reuseGeneration;
  try{const query=new URLSearchParams({type,counts:'0'});if(section!=null)query.set('section_id',section);const data=await json('/api/media/libraries?'+query,controller.signal);if(session!==serial||request!==controller||section!==state.currentLibrarySectionId)return;const list=(data.libraries||[]).map(l=>({value:String(l.id),label:l.name}));remember(librariesKey(type,section),list,generation);applyCategories(list);await ensureOptions(wantedOptions(),true);if(!panel.hidden&&!panel.contains(document.activeElement)&&[document.body,null].includes(document.activeElement))form.querySelector('input')?.focus();}
  catch(e){if(session!==serial||request!==controller)return;if(e.name==='AbortError'&&!timedOut)return;librariesState='failed';busy=false;submit.disabled=false;for(const key of ['categories',...optionKeys])renderChoices(key,false,timedOut?'advanced_search.timeout_short':'advanced_search.load_failed_short');say(timedOut?'advanced_search.libraries_timeout':'advanced_search.libraries_failed',undefined,timedOut?null:e.data);retry.hidden=false;if(refocus)retry.focus();}
  finally{clearTimeout(timeout);}
}
export function initAdvancedSearch(){
  button=document.getElementById('btn-advanced-search');if(!button||button.dataset.bound)return;button.dataset.bound='1';
  panel=el('section',undefined,'advanced-search-panel');panel.id='advanced-search-panel';panel.hidden=true;panel.setAttribute('role','dialog');panel.setAttribute('aria-label',t('advanced_search.title'));
  const header=el('header');header.append(tx('strong','advanced_search.title'));const dismiss=tx('button','common.close');dismiss.type='button';dismiss.addEventListener('click',close);header.append(dismiss);panel.append(header);
  form=el('form');form.addEventListener('submit',e=>{e.preventDefault();if(!busy&&openedType===state.currentLibraryType)apply(draft);});panel.append(form);document.body.append(panel);
  button.addEventListener('click',open);window.addEventListener('resize',position);
  document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!panel.hidden){e.preventDefault();e.stopPropagation();close();}},true);
  document.addEventListener('pointerdown',e=>{if(!panel.hidden&&!e.composedPath().includes(panel)&&!e.composedPath().includes(button))close();});
  window.addEventListener('kiwiki:advanced-search-changed',()=>{if(!panel.hidden&&openedType!==state.currentLibraryType)close();renderActive();});
  document.addEventListener('i18nReady',relabel);window.addEventListener('kiwiki_language_changed',relabel);
  renderActive();
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',initAdvancedSearch);else initAdvancedSearch();
