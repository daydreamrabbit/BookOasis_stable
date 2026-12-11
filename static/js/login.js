const MAX_USERNAME_LENGTH = 128;
const MAX_PASSWORD_LENGTH = 256;
const MIN_PASSWORD_LENGTH = 4;

// 로그인·처음 관리자 만들기·초기 비밀번호 바꾸기 카드의 오류 안내.
// - 카드마다 오류 상자(#<card>-error, role="alert")가 하나다. 문구를 쓴 뒤 보이므로 화면 낭독기가 바로 읽는다.
// - 문제 입력칸에는 aria-invalid="true"와 오류 상자를 가리키는 aria-describedby를 달고, 첫 칸으로 초점을 옮긴다.
//   다시 보내면 지운다. 입력칸과 상관없는 실패(서버 연결, 로그인 제한)는 초점을 옮기지 않는다.
// - 화면 쪽 문구는 login 절의 번역 키로 쓰고, 언어를 바꾸면 아래 kiwiki_language_changed 처리기가 새 언어로 다시 쓴다.
//   서버가 보낸 문구는 이미 화면 언어로 번역돼 있으므로 글자 그대로 넣는다.
const AUTH_FIELDS = {
    login: ['username', 'password'],
    setup: ['setup-username', 'setup-display-name', 'setup-email', 'setup-password', 'setup-password-confirm'],
    change: ['new-password', 'confirm-password'],
};

function authText(key, vars, fallback) {
    const i18n = window.i18n;
    if (!i18n || typeof i18n.t !== 'function') return fallback;
    const text = i18n.t(key, vars || {}, fallback);
    return text === key ? fallback : text;
}

function clearAuthError(card) {
    const box = document.getElementById(`${card}-error`);
    box.style.display = 'none';
    AUTH_FIELDS[card].forEach((id) => {
        const field = document.getElementById(id);
        if (!field) return;
        field.removeAttribute('aria-invalid');
        const rest = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter((token) => token && token !== box.id);
        if (rest.length) field.setAttribute('aria-describedby', rest.join(' '));
        else field.removeAttribute('aria-describedby');
    });
}

// 서버 실패의 문의 번호. 틀린 비밀번호(401)·같은 아이디(409)·로그인 제한(429)은 사용자가 고칠 수 있는 결과라 붙이지 않는다.
// 번호는 서버가 본문 error_id로 준 것만 보인다(형식 오류 400·415의 request_rejection, 5xx의 failure_response).
// X-Request-ID 헤더는 모든 응답에 붙으므로(utils/request_reference.py) 본문 번호가 빠진 5xx에서만 쓴다.
// 그래서 짧은 비밀번호·확인 불일치 같은 400에는 번호가 없다. 모양은 앱의 공통 번호와 같다(app_state.js의 errorReference).
const ERROR_REFERENCE_PATTERN = /^[A-Za-z0-9-]{6,64}$/;
function failureReference(res, data) {
    if ([401, 409, 429].includes(res.status)) return '';
    const header = res.status >= 500 ? res.headers?.get?.('X-Request-ID') : '';
    const value = String(data?.error_id ?? header ?? '').trim();
    return ERROR_REFERENCE_PATTERN.test(value) ? value : '';
}

// 서버 실패 응답을 오류 상자 문구로: 서버 문구 끝의 " [번호]"는 떼고 번호는 아래 줄에 따로 둔다.
function serverFailure(res, data, fallback) {
    const reference = failureReference(res, data);
    let text = String(data?.error || '').trim();
    if (reference && text.endsWith(`[${reference}]`)) text = text.slice(0, -(reference.length + 2)).trimEnd();
    return text ? { text, reference } : { ...fallback, reference };
}

// 오류 상자 글: 문구 한 줄, 번호가 있으면 아래에 '문의 번호: …' 줄(번호는 번역·변환하지 않는다).
function renderAuthMessage(card) {
    const box = document.getElementById(`${card}-error`);
    const text = document.getElementById(`${card}-error-text`);
    const message = box?.authMessage;
    if (!message || !text) return;
    const parts = [message.key ? authText(message.key, message.vars, message.fallback) : message.text];
    if (message.reference) {
        const line = document.createElement('span');
        line.className = 'auth-error-ref';
        const code = document.createElement('span');
        code.className = 'auth-error-ref-id';
        code.setAttribute('translate', 'no');
        code.textContent = message.reference;
        line.append(`${authText('common.error_reference_label', null, '문의 번호')}: `, code);
        parts.push(line);
    }
    text.replaceChildren(...parts);
}

/**
 * @param {'login'|'setup'|'change'} card
 * @param {{key?: string, vars?: object, fallback?: string, text?: string, reference?: string}} message - 번역 키(화면 쪽) 또는 서버 문구(text), 문의 번호
 * @param {string[]} [fields] - 문제 입력칸 id. 첫 칸으로 초점을 옮긴다.
 */
function showAuthError(card, message, fields = []) {
    clearAuthError(card);
    const box = document.getElementById(`${card}-error`);
    box.authMessage = message;
    renderAuthMessage(card);
    fields.forEach((id) => {
        const field = document.getElementById(id);
        if (!field) return;
        field.setAttribute('aria-invalid', 'true');
        const tokens = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
        if (!tokens.includes(box.id)) tokens.push(box.id);
        field.setAttribute('aria-describedby', tokens.join(' '));
    });
    box.style.display = 'flex';
    if (fields.length) document.getElementById(fields[0])?.focus();
}

// 언어를 바꾸면 화면 쪽 문구(번역 키)와 '문의 번호' 라벨을 새 언어로 다시 쓴다. 서버 문구와 번호는 그대로 둔다.
window.addEventListener('kiwiki_language_changed', () => {
    Object.keys(AUTH_FIELDS).forEach(renderAuthMessage);
});

const serverUnreachable = { key: 'login.server_unreachable', fallback: '서버 연결 오류가 발생했습니다.' };
const tooLong = (field, limit) => (field === 'username'
    ? { key: 'login.username_too_long', vars: { limit }, fallback: `아이디는 최대 ${limit}자까지 입력할 수 있습니다.` }
    : { key: 'login.password_too_long', vars: { limit }, fallback: `비밀번호는 최대 ${limit}자까지 입력할 수 있습니다.` });

async function handleInitialSetup(e) {
    e.preventDefault();
    const username = document.getElementById('setup-username').value.trim();
    const password = document.getElementById('setup-password').value;
    const confirmPassword = document.getElementById('setup-password-confirm').value;
    clearAuthError('setup');

    if (username.length > MAX_USERNAME_LENGTH) {
        showAuthError('setup', tooLong('username', MAX_USERNAME_LENGTH), ['setup-username']);
        return;
    }
    if (password.length > MAX_PASSWORD_LENGTH || confirmPassword.length > MAX_PASSWORD_LENGTH) {
        showAuthError('setup', tooLong('password', MAX_PASSWORD_LENGTH),
            [password.length > MAX_PASSWORD_LENGTH ? 'setup-password' : 'setup-password-confirm']);
        return;
    }
    if (password.length < MIN_PASSWORD_LENGTH) {
        showAuthError('setup', { key: 'login.password_too_short', fallback: '비밀번호는 4자리 이상이어야 합니다.' }, ['setup-password']);
        return;
    }
    if (password !== confirmPassword) {
        showAuthError('setup', { key: 'login.password_mismatch', fallback: '비밀번호 확인이 일치하지 않습니다.' }, ['setup-password-confirm']);
        return;
    }

    const payload = { username, password, confirm_password: confirmPassword };
    const displayName = document.getElementById('setup-display-name');
    const email = document.getElementById('setup-email');
    if (displayName && email) {
        payload.display_name = displayName.value.trim();
        payload.email = email.value.trim();
    }

    try {
        const res = await fetch('/setup', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (data.success) window.location.href = '/';
        else {
            const fields = {
                display_name: 'setup-display-name', email: 'setup-email', username: 'setup-username',
                password: 'setup-password', confirm_password: 'setup-password-confirm',
            };
            const invalidIds = Object.keys(fields).filter(key => data.field_errors?.[key]).map(key => fields[key]);
            if (!invalidIds.length && res.status === 409) invalidIds.push('setup-username');
            showAuthError('setup', serverFailure(res, data, { key: 'login.setup_failed', fallback: '관리자 계정 생성에 실패했습니다.' }),
                invalidIds);
        }
    } catch (err) {
        showAuthError('setup', serverUnreachable);
    }
}

async function handleLogin(e) {
    e.preventDefault();
    const usernameInput = document.getElementById('username').value.trim();
    const passwordInput = document.getElementById('password').value;
    const rememberMeInput = document.getElementById('remember-me') ? document.getElementById('remember-me').checked : false;
    clearAuthError('login');

    if (usernameInput.length > MAX_USERNAME_LENGTH) {
        showAuthError('login', tooLong('username', MAX_USERNAME_LENGTH), ['username']);
        return;
    }
    if (passwordInput.length > MAX_PASSWORD_LENGTH) {
        showAuthError('login', tooLong('password', MAX_PASSWORD_LENGTH), ['password']);
        return;
    }

    try {
        const res = await fetch('/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                username: usernameInput,
                password: passwordInput,
                remember_me: rememberMeInput
            })
        });
        const data = await res.json();

        if (data.success) {
            if (data.is_default_password === 1) {
                const loginCard = document.getElementById('login-card');
                const changeCard = document.getElementById('change-card');

                loginCard.style.opacity = '0';
                setTimeout(() => {
                    loginCard.style.display = 'none';
                    changeCard.style.display = 'block';
                    changeCard.style.opacity = '0';
                    // 누른 로그인 단추가 사라지므로 새 비밀번호 칸으로 초점을 옮긴다.
                    document.getElementById('new-password')?.focus();
                    setTimeout(() => {
                        changeCard.style.opacity = '1';
                    }, 50);
                }, 300);
            } else {
                window.location.href = '/';
            }
        } else {
            // 401: 아이디나 비밀번호가 틀렸다(서버는 어느 쪽인지 알리지 않는다). 아이디는 그대로 두고 비밀번호 칸으로 간다.
            // 그 밖(입력 누락 400, 로그인 제한 429, 일시 장애 503)은 서버 문구만 보인다.
            const fields = res.status === 401 ? ['password', 'username'] : res.status === 400 ? ['username', 'password'] : [];
            showAuthError('login', serverFailure(res, data, { key: 'login.failed_msg', fallback: '로그인 실패' }), fields);
        }
    } catch (err) {
        showAuthError('login', serverUnreachable);
        console.error(err);
    }
}

async function handleChangePassword(e) {
    e.preventDefault();
    const newPw = document.getElementById('new-password').value;
    const confirmPw = document.getElementById('confirm-password').value;
    clearAuthError('change');

    if (newPw.length > MAX_PASSWORD_LENGTH || confirmPw.length > MAX_PASSWORD_LENGTH) {
        showAuthError('change', tooLong('password', MAX_PASSWORD_LENGTH),
            [newPw.length > MAX_PASSWORD_LENGTH ? 'new-password' : 'confirm-password']);
        return;
    }

    if (newPw !== confirmPw) {
        showAuthError('change', { key: 'login.password_mismatch', fallback: '비밀번호가 일치하지 않습니다.' }, ['confirm-password']);
        return;
    }

    if (newPw.trim() === 'admin') {
        showAuthError('change', { key: 'login.same_as_initial', fallback: '새 비밀번호는 초기 비밀번호와 다르게 입력해 주세요.' }, ['new-password']);
        return;
    }

    try {
        const res = await fetch('/change-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ new_password: newPw })
        });
        const data = await res.json();

        if (data.success) {
            window.location.href = '/';
        } else {
            // 400: 새 비밀번호 길이가 맞지 않다.
            showAuthError('change', serverFailure(res, data, { key: 'login.change_failed', fallback: '비밀번호 변경 실패' }),
                res.status === 400 ? ['new-password'] : []);
        }
    } catch (err) {
        showAuthError('change', serverUnreachable);
        console.error(err);
    }
}
