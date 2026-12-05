import {bindShelfDrag} from './shelf_drag.js';

// 화면 언어 문구. 사전이 없거나 키가 없으면(노드 테스트, i18n 준비 전) 한국어 기본 문구를 쓴다.
function tr(key,fallback,vars){
  const value=typeof window!=='undefined'?window.i18n?.t?.(key,vars||{},fallback):null;
  return value&&value!==key?value:fallback;
}
// 개수가 1이면 '<키>_one' 문구(영어 단수형 "1 day", "1 page")를 먼저 쓴다. 없으면 기본 키를 쓴다.
function trCount(key,fallback,vars,count){
  if(Number(count)===1){const one=tr(`${key}_one`,'',vars);if(one)return one;}
  return tr(key,fallback,vars);
}
const uiLang=()=>(typeof window!=='undefined'&&window.i18n?.currentLang)||'ko';
// 날짜·월·요일 이름은 화면 언어의 Intl 형식을 쓴다(ko: 2026년 1월 1일, en: January 1, 2026).
let dayFormat=null;
function formatDay(date){
  const parsed=new Date(date+'T00:00:00Z');
  if(!Number.isFinite(parsed.getTime()))return date;
  const lang=uiLang();
  if(dayFormat?.lang!==lang)dayFormat={lang,format:new Intl.DateTimeFormat(lang,{year:'numeric',month:'long',day:'numeric',timeZone:'UTC'})};
  return dayFormat.format.format(parsed);
}

let savedActivityColor='#39d353';
let colorSaveQueue=Promise.resolve();
let colorRevision=0;
export function applyActivityColor(value){
  const color=/^#[0-9a-f]{6}$/i.test(value||'')?value.toLowerCase():'#39d353';
  savedActivityColor=color;
  document.documentElement.style.setProperty('--reading-activity-color',color);
  document.querySelectorAll('[data-activity-color]').forEach(input=>{input.value=color;});
}
export function initActivityColors(){
  document.querySelectorAll('[data-activity-color]').forEach(input=>{
    if(input.dataset.bound)return;
    input.dataset.bound='1';input.value=savedActivityColor;
    input.addEventListener('input',()=>{
      document.documentElement.style.setProperty('--reading-activity-color',input.value);
    });
    input.addEventListener('change',()=>{
      const value=input.value,revision=++colorRevision;
      document.querySelectorAll('[data-activity-color]').forEach(el=>{el.value=value;});
      // Serialize saves: a slower old request must not overwrite a newer color.
      colorSaveQueue=colorSaveQueue.then(async()=>{
        try{
          const body=new FormData();body.append('key','READING_ACTIVITY_COLOR');body.append('value',value);
          const response=await fetch('/api/media/settings/user',{method:'POST',body});
          if(!response.ok||!response.headers.get('content-type')?.includes('application/json'))throw new Error(tr('dashboard.activity_color_save_fail','색상을 저장하지 못했습니다.'));
          const result=await response.json();if(!result.success)throw new Error(result.error||tr('dashboard.activity_color_save_fail','색상을 저장하지 못했습니다.'));
          savedActivityColor=value;
          if(revision===colorRevision)applyActivityColor(value);
          window.dispatchEvent(new CustomEvent('bookoasis:activity-color-saved',{detail:{color:value}}));
        }catch(error){
          if(revision===colorRevision)applyActivityColor(savedActivityColor);
          if(window.showToast)window.showToast(error.message,'error');
          const message=document.querySelector('[data-activity-color-message]');
          if(message)message.textContent=error.message;
        }
      });
    });
  });
}

const escape=value=>String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function activityTip(date,entry,future,today){
  const books=Math.max(0,Math.floor(Number(entry.book_count)||0));
  const pages=Math.max(0,Number(entry.pages_read)||0);
  const seconds=Math.max(0,Math.floor(Number(entry.duration_seconds)||0));
  const duration=seconds>0&&seconds<60?tr('dashboard.activity_seconds',`${seconds}초`,{n:seconds}):tr('dashboard.activity_minutes',`${Math.floor(seconds/60)}분`,{n:Math.floor(seconds/60)});
  const detail=future?tr('dashboard.activity_day_future','아직 오지 않은 날짜입니다.')
    :books||pages||seconds?tr('dashboard.activity_day_detail',`${books}권 · ${pages}페이지 · ${duration}`,{books,pages,duration})
    :tr('dashboard.activity_day_none','독서 기록이 없습니다.');
  const title=formatDay(date);
  return `data-profile-tip="${escape(title)}" data-profile-tip-detail="${escape(detail)}" tabindex="${date===today?'0':'-1'}"`;
}
export function activityCalendar(year,daily=[],today=new Date().toISOString().slice(0,10)){
  year=Number(year);
  if(!Number.isInteger(year)||year<2000||year>2100) throw new Error(tr('dashboard.activity_invalid_year','올바르지 않은 연도입니다.'));
  const first=Date.UTC(year,0,1),last=Date.UTC(year+1,0,1),leading=new Date(first).getUTCDay();
  const days=Math.round((last-first)/86400000),weeks=Math.ceil((leading+days)/7);
  const byDate=new Map(daily.filter(v=>v&&typeof v.date==='string').map(v=>[v.date,v]));
  const cells=[];let active=0;
  for(let i=0;i<leading;i++) cells.push('<span class="reading-activity-day is-empty" aria-hidden="true"></span>');
  for(let i=0;i<days;i++){
    const date=new Date(first+i*86400000).toISOString().slice(0,10),entry=byDate.get(date)||{};
    const pages=Math.max(0,Number(entry.pages_read)||0),minutes=Math.max(0,Math.floor((Number(entry.duration_seconds)||0)/60));
    const score=Math.max(pages,minutes,Number(entry.book_count)||0),future=date>today;
    const level=future||score<=0?0:score<10?1:score<30?2:score<80?3:4;
    if(level)active++;
    const label=future?trCount('dashboard.activity_cell_future',`${date} · ${pages}페이지 · ${minutes}분 · 아직 오지 않은 날짜`,{date,pages,minutes},pages)
      :trCount('dashboard.activity_cell',`${date} · ${pages}페이지 · ${minutes}분`,{date,pages,minutes},pages);
    cells.push(`<span class="reading-activity-day${future?' is-future':''}" data-date="${date}" data-level="${level}" ${activityTip(date,entry,future,today)} aria-label="${escape(label)}"></span>`);
  }
  const monthName=new Intl.DateTimeFormat(uiLang(),{month:'short',timeZone:'UTC'});
  const weekdayName=new Intl.DateTimeFormat(uiLang(),{weekday:'short',timeZone:'UTC'});
  const months=Array.from({length:12},(_,month)=>{
    const column=Math.floor((leading+(Date.UTC(year,month,1)-first)/86400000)/7)+1;
    return `<span style="grid-column:${column}">${escape(monthName.format(new Date(Date.UTC(year,month,1))))}</span>`;
  }).join('');
  // 2026-01-04는 일요일이다. 일·화·목·토 줄에만 요일 이름을 쓴다.
  const weekdays=[0,1,2,3,4,5,6].map(day=>`<span>${day%2?'':escape(weekdayName.format(new Date(Date.UTC(2026,0,4+day))))}</span>`).join('');
  const legend=`<div class="reading-activity-legend"><span>${escape(tr('dashboard.activity_less','적음'))}</span>${[0,1,2,3,4].map(level=>`<i data-level="${level}"></i>`).join('')}<span>${escape(tr('dashboard.activity_more','많음'))}</span></div>`;
  return {year,days,weeks,active,html:`<div class="reading-activity-annual"><div class="reading-activity-scroll" tabindex="0" aria-label="${escape(tr('dashboard.activity_scroll_year',`${year}년 독서 활동, 좌우로 이동`,{year}))}"><div class="reading-activity-chart" style="--activity-weeks:${weeks}"><div class="reading-activity-months">${months}</div><div class="reading-activity-weekdays" aria-hidden="true">${weekdays}</div><div class="reading-activity-days" role="img" aria-label="${escape(tr('dashboard.activity_days_label',`${year}년 일별 독서 활동`,{year}))}">${cells.join('')}</div></div></div><div class="reading-activity-footer"><span>${escape(trCount('dashboard.activity_year_total',`${year}년 · ${active}일 독서`,{year,days:active},active))}</span>${legend}</div></div>`};
}

const annualResizeObservers=new WeakMap();
// 언어를 바꾸면 마지막으로 그린 달력과 기록을 같은 자료로 다시 그린다.
const annualRenders=new Map();
export function renderActivityCalendar(target,year,daily,today){
  if(!target)return;
  annualRenders.set(target,[year,daily,today]);
  annualResizeObservers.get(target)?.disconnect();
  window.dispatchEvent(new CustomEvent('bookoasis:activity-rendering'));
  const result=activityCalendar(year,daily,today);target.innerHTML=result.html;
  const scroll=target.querySelector('.reading-activity-scroll');bindShelfDrag(scroll);
  // On narrow screens show the current month rather than only January.
  const current=target.querySelector(`[data-date="${today||new Date().toISOString().slice(0,10)}"]`);
  let lastWidth=0;
  const revealCurrent=()=>{
    const width=scroll.clientWidth;
    if(!width||width===lastWidth)return;
    lastWidth=width;
    if(current)scroll.scrollLeft=Math.max(0,current.offsetLeft-width+50);
  };
  revealCurrent();
  if(typeof ResizeObserver!=='undefined'){
    const observer=new ResizeObserver(revealCurrent);observer.observe(scroll);
    annualResizeObservers.set(target,observer);
  }
}

// Dashboard history runs from January 1 through today. A narrow card scrolls;
// resizing must never silently change which past dates are included.
export function activityHistory(daily=[],today=new Date().toISOString().slice(0,10)){
  const date=new Date(today+'T00:00:00Z');
  if(!Number.isFinite(date.getTime()))throw new Error(tr('dashboard.activity_invalid_date','올바르지 않은 날짜입니다.'));
  const year=date.getUTCFullYear(),start=Date.UTC(year,0,1),leading=new Date(start).getUTCDay();
  const days=Math.round((date.getTime()-start)/86400000)+1,weeks=Math.ceil((leading+days)/7);
  const byDate=new Map(daily.map(entry=>[entry.date,entry]));
  const cells=Array.from({length:days},(_,i)=>{
    const key=new Date(start+i*86400000).toISOString().slice(0,10),entry=byDate.get(key)||{};
    const pages=Math.max(0,Number(entry.pages_read)||0),minutes=Math.max(0,Math.floor((Number(entry.duration_seconds)||0)/60));
    const score=Math.max(pages,minutes,Number(entry.book_count)||0),future=key>today;
    const level=future||score<=0?0:score<10?1:score<30?2:score<80?3:4;
    const title=trCount('dashboard.activity_cell',`${key} · ${pages}페이지 · ${minutes}분`,{date:key,pages,minutes},pages);
    return `<span class="reading-activity-day${future?' is-future':''}" data-date="${key}" data-level="${level}" ${activityTip(key,entry,future,today)} aria-label="${escape(title)}"></span>`;
  });
  const padding='<span class="reading-activity-day is-empty" aria-hidden="true"></span>'.repeat(leading);
  return {year,days,weeks,start:new Date(start).toISOString().slice(0,10),html:`<div class="reading-activity-mini-scroll" tabindex="0" aria-label="${escape(tr('dashboard.activity_scroll_range',`${year}년 1월 1일부터 ${today}까지 독서 활동, 좌우로 이동`,{year,today:formatDay(today)}))}"><div class="reading-activity-mini-grid" style="--activity-mini-weeks:${weeks}" role="img" aria-label="${escape(tr('dashboard.activity_days_label',`${year}년 일별 독서 활동`,{year}))}">${padding}${cells.join('')}</div></div><div class="reading-activity-mini-legend"><span>${escape(tr('dashboard.activity_year',`${year}년`,{year}))}</span><div class="reading-activity-legend"><span>${escape(tr('dashboard.activity_less','적음'))}</span>${[0,1,2,3,4].map(level=>`<i data-level="${level}"></i>`).join('')}<span>${escape(tr('dashboard.activity_more','많음'))}</span></div></div>`};
}

let activityRequest=null;
let historyResizeObserver=null;
// 홈 기록의 마지막 상태: {target,daily,today} 또는 {target,failed:true}. 언어를 바꾸면 이 상태로 다시 그린다.
let lastHistory=null;
const activityLoadFailText=()=>tr('dashboard.activity_load_fail','활동 기록을 불러오지 못했습니다. 홈을 다시 열어 주세요.');
export function renderActivityHistory(target,daily,today){
  if(!target)return;
  lastHistory={target,daily,today};
  historyResizeObserver?.disconnect();
  window.dispatchEvent(new CustomEvent('bookoasis:activity-rendering'));
  target.innerHTML=activityHistory(daily,today).html;
  const scroll=target.querySelector('.reading-activity-mini-scroll');
  bindShelfDrag(scroll);
  let lastWidth=0;
  const revealToday=()=>{
    const width=scroll.clientWidth;
    if(!width||width===lastWidth)return;
    lastWidth=width;
    scroll.scrollLeft=Math.max(0,scroll.scrollWidth-width);
  };
  revealToday();
  if(typeof ResizeObserver!=='undefined'){
    historyResizeObserver=new ResizeObserver(revealToday);
    historyResizeObserver.observe(scroll);
  }
}
export async function loadDashboardActivity(libraryType='general'){
  initActivityColors();
  const target=document.getElementById('dashboard-activity-calendar');if(!target)return;
  activityRequest?.abort();const controller=new AbortController();activityRequest=controller;
  try{
    const response=await fetch(`/api/dashboard/activity?library_type=${encodeURIComponent(libraryType)}`,{signal:controller.signal});
    if(!response.ok||!response.headers.get('content-type')?.includes('application/json'))throw new Error('activity request failed');
    const data=await response.json();if(!data.success)throw new Error('activity request failed');
    if(activityRequest!==controller)return;
    renderActivityHistory(target,data.activity.daily,data.activity.today);
  }catch(e){if(e.name!=='AbortError'&&activityRequest===controller){lastHistory={target,failed:true};target.textContent=activityLoadFailText();}}
}

if(typeof window!=='undefined')window.addEventListener('bookoasis:view-changing',event=>{
  if(event.detail?.viewName!=='dashboard'){activityRequest?.abort();activityRequest=null;historyResizeObserver?.disconnect();}
});
// 사전이 늦게 준비되었거나(i18nReady) 언어를 바꾸면 마지막으로 그린 기록과 달력을 같은 자료로 다시 그린다.
function rerenderActivityText(){
  if(lastHistory?.target?.isConnected){
    if(lastHistory.failed)lastHistory.target.textContent=activityLoadFailText();
    else renderActivityHistory(lastHistory.target,lastHistory.daily,lastHistory.today);
  }
  for(const [target,args] of [...annualRenders]){
    if(target.isConnected)renderActivityCalendar(target,...args);else annualRenders.delete(target);
  }
}
if(typeof window!=='undefined'){
  window.addEventListener('bookoasis_language_changed',rerenderActivityText);
  document.addEventListener('i18nReady',rerenderActivityText);
}
