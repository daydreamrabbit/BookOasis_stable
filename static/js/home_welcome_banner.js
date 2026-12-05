import {state} from './state.js';
import {fetchUserSettings, invalidateUserSettingsCache, requestJson} from './api.js';

export const welcomeDefaults = Object.freeze({
  eyebrow:'MY READING SPACE', title:'책이 있는 곳에\n언제나, 좋은 하루가.',
  subtitle:'BookOasis와 함께하는 나만의 독서 공간',
  images:['/static/images/home-reading-desk-v1.webp'],
  goal_minutes:60,quote:'조금씩이라도 계속 읽는 것이 중요합니다.'
});

// 화면 언어 문구. 사전이 아직 없으면(첫 렌더가 i18n 준비보다 빠를 때) 한국어 기본 문구를 쓴다.
function tr(key,fallback,vars){
  const value=typeof window!=='undefined'?window.i18n?.t?.(key,vars||{},fallback):null;
  return value && value!==key?value:fallback;
}

// 기본 문구(환영 문구·설명·오늘의 문구)는 화면 언어로 보여 준다. 사용자가 고쳐 쓴 문구는 그대로 둔다.
// 편집기에서 번역된 기본 문구를 그대로 저장하면 원래 기본값으로 바꿔 저장해서, 언어를 바꿔도 다시 번역된다.
const DEFAULT_TEXT_KEYS=Object.freeze({title:'dashboard.welcome_default_title',subtitle:'dashboard.welcome_default_subtitle',quote:'dashboard.welcome_default_quote'});
function localizedDefault(name){return tr(DEFAULT_TEXT_KEYS[name],welcomeDefaults[name]);}
export function welcomeDisplayText(name,value){
  return DEFAULT_TEXT_KEYS[name] && value===welcomeDefaults[name]?localizedDefault(name):value;
}
export function welcomeStoredText(name,value){
  return DEFAULT_TEXT_KEYS[name] && typeof value==='string' && value.trim()===localizedDefault(name).trim()?welcomeDefaults[name]:value;
}

export function normalizeWelcomeConfig(raw={}) {
  if(!raw || typeof raw!=='object' || Array.isArray(raw)) throw new Error(tr('dashboard.welcome_err_invalid','올바른 배너 설정이 아닙니다.'));
  const config={};
  for(const [name,max] of [['eyebrow',80],['title',200],['subtitle',200]]){
    const value=raw[name] ?? welcomeDefaults[name];
    if(typeof value!=='string' || value.length>max) throw new Error(tr('dashboard.welcome_err_text_length',`문구 길이를 확인해 주세요. (최대 ${max}자)`,{max}));
    config[name]=value.trim();
  }
  const images=raw.images ?? welcomeDefaults.images;
  if(!Array.isArray(images) || images.length>6) throw new Error(tr('dashboard.welcome_err_image_count','배경 이미지는 최대 6개입니다.'));
  config.images=[...new Set(images.map(image=>{
    if(typeof image!=='string' || image.length>480 || /[\\\s]/.test(image)) throw new Error(tr('dashboard.welcome_err_image_spaces','이미지 주소를 확인해 주세요. 공백은 %20으로 입력하세요.'));
    const path=image.startsWith('/') && !image.startsWith('//');
    const url=new URL(image,'https://bookoasis.invalid');
    if((!path && !image.startsWith('https://')) || url.username || url.password) throw new Error(tr('dashboard.welcome_err_image_scheme','https:// 또는 /로 시작하는 이미지 주소만 사용할 수 있습니다.'));
    return image;
  }))];
  if(!config.images.length) config.images=[...welcomeDefaults.images];
  config.goal_minutes=raw.goal_minutes??60;
  config.quote=raw.quote??welcomeDefaults.quote;
  if(!Number.isInteger(config.goal_minutes)||config.goal_minutes<1||config.goal_minutes>1440)throw new Error(tr('dashboard.welcome_err_goal','독서 목표는 1~1440분으로 입력해 주세요.'));
  if(typeof config.quote!=='string'||config.quote.length>160)throw new Error(tr('dashboard.welcome_err_quote','독서 문구는 160자 이하로 입력해 주세요.'));
  return config;
}

// 공용 요청(api.js requestJson)으로 보낸다. 로그인이 풀린 401은 거기서 'bookoasis:session-expired'로 알려
// 화면 위 안내(session_notice.js)가 뜬다. 실패 응답은 서버가 준 번역된 글을, 없으면 저장 실패 문구를 쓴다.
async function requestResult(url,options){
  const result=await requestJson(url,options);
  if(!result?.success) throw new Error(result?.error || tr('dashboard.welcome_err_save','저장하지 못했습니다.'));
  return result;
}

export function initWelcomeBanner(){
  const banner=document.querySelector('.home-welcome');
  if(!banner || banner.dataset.bound) return;
  banner.dataset.bound='true';
  const dialog=document.querySelector('.home-welcome-editor');
  const form=document.getElementById('home-welcome-editor-form');
  const error=document.getElementById('home-welcome-editor-error');
  let config=normalizeWelcomeConfig(),slide=0,loaded=false,saving=false,gesture=null,todayRequest=null,todaySeconds=0;
  // 오늘의 독서 요약: 'loading' | 'ready' | 'failed'. 언어를 바꾸면 같은 값으로 다시 쓴다.
  let today={state:'loading',books:0,pages:0};
  function renderToday(){
    const summary=document.getElementById('home-today-summary');
    if(today.state==='ready') summary.textContent=tr('dashboard.today_summary',`${today.books}권 · ${today.pages}페이지`,{books:today.books,pages:today.pages});
    else if(today.state==='failed') summary.textContent=tr('dashboard.today_load_fail','독서 기록을 불러오지 못했습니다.');
    else summary.textContent=tr('dashboard.today_loading','독서 기록을 불러오는 중…');
  }
  function renderGoal(){
    document.getElementById('home-today-goal').textContent=String(config.goal_minutes);
    document.getElementById('home-today-quote').textContent=`“${welcomeDisplayText('quote',config.quote)}”`;
    const minutes=Math.floor(todaySeconds/60),ratio=Math.min(1,todaySeconds/(config.goal_minutes*60)),ring=banner.querySelector('.home-today-ring');
    ring.setAttribute('aria-label',tr('dashboard.today_goal_label','오늘의 독서 목표'));
    ring.setAttribute('aria-valuemax',String(config.goal_minutes));ring.setAttribute('aria-valuenow',String(Math.min(config.goal_minutes,minutes)));
    ring.setAttribute('aria-valuetext',tr('dashboard.today_goal_value',`${minutes}분 / ${config.goal_minutes}분`,{minutes,goal:config.goal_minutes}));
    const circle=document.getElementById('home-today-ring-progress');
    circle.style.strokeDasharray=String(2*Math.PI*44);circle.style.strokeDashoffset=String(2*Math.PI*44*(1-ratio));
  }
  // 배너의 문구와 이름. 다시 그리지 않고 글자만 바꾸므로 언어를 바꿔도 초점이 그대로 남는다.
  function applyTexts(){
    document.getElementById('home-welcome-eyebrow').textContent=config.eyebrow;
    document.getElementById('home-welcome-title').textContent=welcomeDisplayText('title',config.title);
    document.getElementById('home-welcome-subtitle').textContent=welcomeDisplayText('subtitle',config.subtitle);
    banner.setAttribute('aria-roledescription',tr('dashboard.welcome_banner_role','슬라이드 배너'));
    const dots=banner.querySelector('.home-welcome-dots');
    dots.setAttribute('aria-label',tr('dashboard.welcome_backgrounds','배경 이미지 선택'));
    dots.querySelectorAll('[data-welcome-slide]').forEach(button=>{
      const n=Number(button.dataset.welcomeSlide)+1;
      button.setAttribute('aria-label',tr('dashboard.welcome_background_n',`배경 ${n}`,{n}));
    });
    renderGoal();renderToday();
  }
  function render(){
    const background=banner.querySelector('.home-welcome-background');
    background.style.backgroundImage=`url(${JSON.stringify(config.images[slide])})`;
    const navigation=banner.querySelector('.home-welcome-navigation');
    navigation.hidden=config.images.length<2;
    const dots=banner.querySelector('.home-welcome-dots');
    dots.replaceChildren(...config.images.map((_,index)=>{
      const button=document.createElement('button');button.type='button';
      button.dataset.welcomeSlide=String(index);
      button.setAttribute('aria-current',String(index===slide));return button;
    }));
    applyTexts();
  }
  function move(delta){slide=(slide+delta+config.images.length)%config.images.length;render();}
  function fill(value){
    for(const name of ['eyebrow','title','subtitle','goal_minutes','quote'])form.elements[name].value=welcomeDisplayText(name,value[name]);
    form.elements.images.value=value.images.join('\n');
  }
  async function loadConfig(){
    try{
      const data=await fetchUserSettings();
      if(!data?.success) throw new Error(data?.error || tr('dashboard.welcome_err_load','설정을 불러오지 못했습니다.'));
      if(data.settings?.HOME_WELCOME_CONFIG) config=normalizeWelcomeConfig(JSON.parse(data.settings.HOME_WELCOME_CONFIG));
      render();loaded=true;
    }catch(e){console.warn('[Welcome] 설정 로드 실패:',e.message);}
  }
  async function loadToday(){
    todayRequest?.abort();
    const controller=new AbortController();todayRequest=controller;
    const minutes=document.getElementById('home-today-minutes');
    minutes.textContent='—';today={state:'loading',books:0,pages:0};renderToday();
    todaySeconds=0;renderGoal();
    try{
      const data=await requestResult(`/api/dashboard/today?library_type=${encodeURIComponent(state.currentLibraryType||'general')}`,{signal:controller.signal});
      if(todayRequest!==controller) return;
      todaySeconds=Math.max(0,Number(data.today.duration_seconds)||0);renderGoal();
      minutes.textContent=String(Math.floor(todaySeconds/60));
      today={state:'ready',books:Number(data.today.books)||0,pages:Number(data.today.pages)||0};renderToday();
      // 도움말도 키를 함께 두어 언어를 바꾸면 translateDOM이 다시 번역한다.
      minutes.parentElement.dataset.i18nTitle='dashboard.today_source';
      minutes.parentElement.title=tr('dashboard.today_source','서버에 저장된 독서 기록 기준');
    }catch(e){if(e.name!=='AbortError' && todayRequest===controller){today={state:'failed',books:0,pages:0};renderToday();}}
  }
  let ready=null;
  function ensureConfig(){
    if(!ready) ready=loadConfig().finally(()=>{if(!loaded) ready=null;});
    return ready;
  }
  render();
  // 사전이 준비되거나(첫 화면) 내 설정에서 언어를 바꾸면 배너 문구와 이름을 다시 쓴다.
  document.addEventListener('i18nReady',applyTexts);
  window.addEventListener('bookoasis_language_changed',applyTexts);
  window.addEventListener('bookoasis:view-changing',event=>{
    if(event.detail?.viewName==='dashboard'){ensureConfig();loadToday();}
    else {todayRequest?.abort();todayRequest=null;}
  });
  document.addEventListener('click',async event=>{
    const button=event.target.closest?.('[data-welcome-action], [data-welcome-slide]');
    if(!button) return;
    if(button.dataset.welcomeSlide!==undefined){slide=Number(button.dataset.welcomeSlide);render();return;}
    const action=button.dataset.welcomeAction;
    if(action==='next') move(1);
    if(action==='previous') move(-1);
    if(action==='edit'){
      await ensureConfig();
      if(!loaded){error.textContent=tr('dashboard.welcome_err_load','설정을 불러오지 못했습니다. 새로고침 후 다시 시도하세요.');fill(config);dialog.showModal();return;}
      fill(config);error.textContent='';dialog.showModal();
    }
    if(action==='cancel' && !saving) dialog.close();
    if(action==='reset' && !saving) fill(welcomeDefaults);
  });
  form.addEventListener('submit',async event=>{
    event.preventDefault();if(saving) return;
    if(!loaded){error.textContent=tr('dashboard.welcome_err_load_save','설정 조회에 실패하여 저장할 수 없습니다. 새로고침해 주세요.');return;}
    try{
      // 화면 언어로 보여 준 기본 문구를 그대로 저장하면 원래 기본값으로 되돌려, 언어를 바꿔도 따라가게 한다.
      const raw=Object.fromEntries(['eyebrow','title','subtitle','images','quote'].map(name=>[name,name==='images'?form.elements[name].value.split('\n').map(v=>v.trim()).filter(Boolean):welcomeStoredText(name,form.elements[name].value)]));
      raw.goal_minutes=Number(form.elements.goal_minutes.value);
      const next=normalizeWelcomeConfig(raw);
      const value=JSON.stringify(next);
      if(value.length>4096) throw new Error(tr('dashboard.welcome_err_total','이미지 주소와 문구를 합쳐 4096자 이하로 입력해 주세요.'));
      saving=true;form.querySelector('[type="submit"]').disabled=true;error.textContent='';
      const body=new FormData();body.append('key','HOME_WELCOME_CONFIG');body.append('value',value);
      await requestResult('/api/media/settings/user',{method:'POST',body});
      invalidateUserSettingsCache();
      config=next;slide=0;render();dialog.close();
    }catch(e){error.textContent=e.message;}
    finally{saving=false;form.querySelector('[type="submit"]').disabled=false;}
  });
  dialog.addEventListener('cancel',event=>{if(saving) event.preventDefault();});
  banner.addEventListener('keydown',event=>{
    if(event.target!==banner || !['ArrowLeft','ArrowRight'].includes(event.key)) return;
    event.preventDefault();move(event.key==='ArrowRight'?1:-1);
  });
  banner.addEventListener('pointerdown',event=>{
    if(event.button!==0 || event.target.closest('button') || config.images.length<2) return;
    gesture={id:event.pointerId,x:event.clientX,y:event.clientY};banner.setPointerCapture(event.pointerId);
  });
  banner.addEventListener('pointerup',event=>{
    if(!gesture || gesture.id!==event.pointerId) return;
    const {x,y}=gesture;gesture=null;
    if(banner.hasPointerCapture(event.pointerId)) banner.releasePointerCapture(event.pointerId);
    const dx=event.clientX-x,dy=event.clientY-y;
    if(Math.abs(dx)>40 && Math.abs(dx)>Math.abs(dy)*1.3) move(dx<0?1:-1);
  });
  banner.addEventListener('pointercancel',()=>gesture=null);
  banner.addEventListener('lostpointercapture',()=>gesture=null);
}

if(typeof document!=='undefined'){
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',initWelcomeBanner,{once:true});
  else initWelcomeBanner();
}
