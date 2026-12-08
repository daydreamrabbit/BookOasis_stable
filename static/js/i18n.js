// -*- coding: utf-8 -*-
/**
 * Kiwiki i18n (국제화/다국어 지원) 엔진 v1.0
 */

// The Flask static URL includes the WSGI mount, even on a nested reader or login page.
const i18nAppPath = document.currentScript?.src
    ? new URL('../../', document.currentScript.src).pathname
    : '/';

// Browser data saved before the product was renamed (tools/kiwiki_rename.py) uses the former
// name. STORAGE_NAME is the current name; LEGACY_STORAGE_NAME stays as it is.
const STORAGE_NAME = 'kiwiki';
const LEGACY_STORAGE_NAME = 'bookoasis'; // kiwiki-rename: keep
// The chosen language is saved under LANG_KEY only. A browser that chose it before the rename may
// still hold LEGACY_LANG_KEY: the storage move below brings that value over, and syncServerLanguage()
// expires the former cookie.
const LANG_KEY = 'kiwiki_lang';
const LEGACY_LANG_KEY = 'bookoasis_lang'; // kiwiki-rename: keep
// Plugins written for the former name listen for this event; it is sent next to the current one.
const LEGACY_LANGUAGE_EVENT = 'bookoasis_language_changed'; // kiwiki-rename: keep
// Done-flag value once the former keys are moved. The release before wrote '1': it copied the values
// and left the former keys in place.
const STORAGE_MOVED = '2';

// Move settings saved under the former name (LEGACY_STORAGE_NAME + ':homeWidgetsLocked' and so on)
// to the current name, once per browser. A value already saved under the current name wins, and the
// former key is removed either way. A browser the release before already copied keeps its current
// values as they are (a setting reset since then stays reset) and only loses the former keys.
// Keys written under the former name later (a plugin that still uses it) are left alone.
function migrateLegacyStorage(storage = window.localStorage) {
    if (STORAGE_NAME === LEGACY_STORAGE_NAME || !storage) return 0;
    const done = `${STORAGE_NAME}:storage-migrated`;
    try {
        const previous = storage.getItem(done);
        if (previous === STORAGE_MOVED) return 0;
        let moved = 0;
        const keys = [];
        for (let index = 0; index < storage.length; index += 1) keys.push(storage.key(index));
        for (const key of keys) {
            if (typeof key !== 'string' || !key.startsWith(LEGACY_STORAGE_NAME)) continue;
            const rest = key.slice(LEGACY_STORAGE_NAME.length);
            if (!/^[._:-]/.test(rest)) continue;
            const next = STORAGE_NAME + rest;
            if (previous === null && storage.getItem(next) === null) {
                storage.setItem(next, storage.getItem(key));
                moved += 1;
            }
            storage.removeItem(key);
        }
        storage.setItem(done, STORAGE_MOVED);
        return moved;
    } catch {
        // Storage can be disabled or full; the current keys then start from their defaults.
        return 0;
    }
}

try {
    migrateLegacyStorage();
} catch {
    // Opening localStorage itself can throw when site data is blocked.
}
// The tab's own entries (the reader to reopen after a reload, the open settings tab) live in sessionStorage.
// Its done-flag is kept in that tab's sessionStorage, so every tab open during the upgrade copies once.
try {
    migrateLegacyStorage(window.sessionStorage);
} catch {
    // Same as above for sessionStorage.
}

function preferredLanguage() {
    const browserLang = (navigator.language || navigator.userLanguage || 'ko').split('-')[0];
    try {
        return localStorage.getItem(LANG_KEY) || browserLang;
    } catch {
        return browserLang;
    }
}

function syncServerLanguage(lang) {
    const secure = location.protocol === 'https:' ? '; Secure' : '';
    const path = i18nAppPath.replace(/\/$/, '') || '/';
    try {
        document.cookie = `${LANG_KEY}=${encodeURIComponent(lang)}; Path=${path}; Max-Age=31536000; SameSite=Lax${secure}`;
        // A browser that chose its language before the rename still sends the former cookie; expire it.
        document.cookie = `${LEGACY_LANG_KEY}=; Path=${path}; Max-Age=0; SameSite=Lax${secure}`;
    } catch {
        // A browser that blocks cookies can still render the chosen language.
    }
}

// 첫 화면(templates/index.html)은 언어 목록과 언어팩의 내용 지문 URL을 #i18n-boot에 싣는다(core.py i18n_boot).
// 그러면 언어 목록을 따로 묻지 않고, 이 스크립트가 읽히는 즉시(페이지를 읽는 동안) 팩을 받기 시작한다.
// 지문 URL은 내용이 바뀌면 바뀌므로 브라우저 캐시를 그대로 쓴다. 없는 페이지는 예전처럼 목록과 팩을 차례로 받는다.
function readBoot() {
    try {
        const node = document.getElementById('i18n-boot');
        const boot = node ? JSON.parse(node.textContent) : null;
        return boot && Array.isArray(boot.languages) && boot.packs ? boot : null;
    } catch {
        return null;
    }
}
const i18nBoot = readBoot();

function fetchLanguagePack(lang) {
    const versioned = i18nBoot && Object.prototype.hasOwnProperty.call(i18nBoot.packs, lang) ? i18nBoot.packs[lang] : '';
    const request = versioned
        ? fetch(versioned)
        : fetch(`${i18nAppPath}static/i18n/${encodeURIComponent(lang)}.json?rev=20261019-last-access`, { cache: 'no-cache' });
    return request.then((response) => {
        if (!response.ok) throw new Error(`Status ${response.status}`);
        return response.json();
    });
}

function bootLanguage() {
    const lang = preferredLanguage();
    return i18nBoot.languages.some(l => l.code === lang) ? lang : 'ko';
}

// 미리 받은 팩은 init()의 첫 loadLanguagePack()이 한 번 쓴다. 실패는 그때 알린다.
let earlyPack = i18nBoot ? { lang: bootLanguage(), dictionary: null } : null;
if (earlyPack) {
    earlyPack.dictionary = fetchLanguagePack(earlyPack.lang);
    earlyPack.dictionary.catch(() => {});
}

const i18n = {
    currentLang: preferredLanguage(),
    availableLanguages: [],
    dictionary: {},

    /**
     * i18n 시스템 초기화
     */
    async init() {
        if (i18nBoot) {
            this.availableLanguages = i18nBoot.languages;
        } else try {
            // 2. 백엔드로부터 활성화된 동적 언어팩 목록 로드
            const response = await fetch(i18nAppPath + 'api/i18n/languages');
            const data = await response.json();
            if (data.success) {
                this.availableLanguages = data.languages;
            }
        } catch (e) {
            console.error('[i18n] Failed to fetch language list', e);
            // API 로드 실패 시 기본값 세팅
            this.availableLanguages = [
                { code: 'ko', name: '한국어' },
                { code: 'en', name: 'English' }
            ];
        }

        // 감지된 언어가 스캔된 목록에 없으면 기본값(ko)으로 세팅
        if (!this.availableLanguages.some(l => l.code === this.currentLang)) {
            this.currentLang = 'ko';
        }

        // 3. 현재 언어팩 사전 데이터 로드
        await this.loadLanguagePack(this.currentLang);
    },

    /**
     * 특정 언어의 사전 데이터를 비동기로 로드
     */
    async loadLanguagePack(lang) {
        try {
            const early = earlyPack && earlyPack.lang === lang ? earlyPack.dictionary : null;
            earlyPack = null;
            this.dictionary = await (early || fetchLanguagePack(lang));
            this.currentLang = lang;
            // 화면 낭독기가 문구를 고른 언어로 읽도록 문서 언어도 맞춘다.
            document.documentElement.lang = lang;
            syncServerLanguage(lang);
            try {
                localStorage.setItem(LANG_KEY, lang);
            } catch {
                // The current page can still use the selected language when storage is disabled.
            }
        } catch (e) {
            console.error(`[i18n] Failed to load language pack for: ${lang}`, e);
            // 로드 실패 시 한국어 파일로 롤백 시도
            if (lang !== 'ko') {
                await this.loadLanguagePack('ko');
            }
        }
    },

    /**
     * 키 값을 기준으로 번역 데이터 획득 및 텍스트 템플릿 보간
     * @param {string} key - 점(.) 구분자로 연결된 번역 키 (예: 'login.title')
     * @param {object} variables - 템플릿 문자열 보간용 변수 객체
     */
    t(key, variables = {}, fallback = null) {
        if (typeof variables === 'string') {
            fallback = variables;
            variables = {};
        }
        const keys = key.split('.');
        let value = this.dictionary;
        
        for (const k of keys) {
            if (value && value[k] !== undefined) {
                value = value[k];
            } else {
                return fallback || key;
            }
        }

        if (typeof value !== 'string') {
            return fallback || key;
        }

        // 한 번에 바꾼다. 값 안의 '$&'·'$1' 같은 글자나 '{다른 변수}'가 다시 해석되지 않는다(제목·검색어가 그대로 보인다).
        const vars = variables || {};
        const result = value.replace(/\{([^{}]+)\}/g, (match, name) => (
            Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
        ));
        return result.replace(/\\n/g, '\n');
    },

    /**
     * data-i18n 속성이 매핑된 모든 DOM 요소를 일괄 자동 번역 적용
     */
    translateDOM(root = document) {
        // 1. 일반 콘텐츠 번역 (HTML 태그 포함 여부에 따라 분기)
        root.querySelectorAll('[data-i18n]').forEach(el => {
            const key = el.getAttribute('data-i18n');
            if (key) {
                const translated = this.t(key);
                // 번역문에 HTML 태그가 포함되어 있다면 innerHTML로 안전하게 삽입
                if (translated.includes('<') && translated.includes('>')) {
                    el.innerHTML = translated;
                } else {
                    el.textContent = translated;
                }
            }
        });

        // 2. 인풋 요소 등의 플레이스홀더 번역
        root.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
            const key = el.getAttribute('data-i18n-placeholder');
            if (key) {
                el.setAttribute('placeholder', this.t(key));
            }
        });

        // 3. 요소의 툴팁 도움말(title) 번역
        root.querySelectorAll('[data-i18n-title]').forEach(el => {
            const key = el.getAttribute('data-i18n-title');
            if (key) {
                el.setAttribute('title', this.t(key));
            }
        });
    },

    /**
     * 동적 다국어 셀렉터 UI 구성
     * @param {string} containerSelector - 셀렉터가 삽입될 부모 엘리먼트 선택자
     */
    /**
     * 언어 선택 목록을 그린다.
     * @param {string} containerSelector - 목록을 넣을 요소
     * @param {object} [options]
     * @param {string} [options.id] - select의 id. 화면의 <label for>와 이어 접근 가능한 이름을 준다.
     * @param {string} [options.describedBy] - 설명 문단의 id
     * @param {boolean} [options.plain] - 인라인 모양을 넣지 않고 페이지 CSS를 따른다(설정 화면).
     */
    renderLanguageSelector(containerSelector, options = {}) {
        const container = document.querySelector(containerSelector);
        if (!container) return;
        const { id = '', describedBy = '', plain = false } = options || {};

        // 기존 언어 선택기 제거 후 새로 그림
        container.querySelectorAll('.i18n-selector-wrapper').forEach(el => el.remove());

        const wrapper = document.createElement('div');
        wrapper.className = 'i18n-selector-wrapper';

        const select = document.createElement('select');
        select.className = 'form-select i18n-language-select';
        if (id) select.id = id;
        if (describedBy) select.setAttribute('aria-describedby', describedBy);
        if (!plain) {
            wrapper.style.display = 'inline-block';
            wrapper.style.marginLeft = '10px';
            select.style.padding = '4px 8px';
            select.style.fontSize = '12px';
            select.style.cursor = 'pointer';
            select.style.borderRadius = '4px';
            select.style.border = '1px solid var(--border-color, #dbdbdb)';
            select.style.backgroundColor = 'var(--bg-card, #ffffff)';
            select.style.color = 'var(--text-main, #333333)';
        }

        this.availableLanguages.forEach(lang => {
            const opt = document.createElement('option');
            opt.value = lang.code;
            opt.textContent = lang.name;
            // 언어 이름은 그 언어로 읽게 한다(예: 한국어 화면의 'English').
            opt.lang = lang.code;
            if (lang.code === this.currentLang) {
                opt.selected = true;
            }
            select.appendChild(opt);
        });

        select.addEventListener('change', async (e) => {
            const selectedLang = e.target.value;
            if (selectedLang !== this.currentLang) {
                // 로더 표시 등 사용자 차단 필요 시 처리 가능
                await this.loadLanguagePack(selectedLang);
                this.translateDOM();

                // 언어 팩을 받지 못해 한국어로 돌아갔으면 목록도 실제 언어를 보여 준다.
                // 설정 화면의 다른 선택기 상태도 함께 맞춘다.
                document.querySelectorAll('.i18n-language-select').forEach(sel => {
                    sel.value = this.currentLang;
                });

                // 언어 변경 후 커스텀 이벤트 전파 (필요시 리렌더링 바인딩용)
                window.dispatchEvent(new CustomEvent('kiwiki_language_changed', { detail: this.currentLang }));
                // Plugins written for the former name listen for this one (docs/kiwiki_rename_compat.md).
                if (LEGACY_LANGUAGE_EVENT !== 'kiwiki_language_changed') {
                    window.dispatchEvent(new CustomEvent(LEGACY_LANGUAGE_EVENT, { detail: this.currentLang }));
                }
            }
        });

        wrapper.appendChild(select);
        container.appendChild(wrapper);
    }
};

window.i18n = i18n;
// Serve the first API request in a returning reader's saved language.
syncServerLanguage(i18n.currentLang);

