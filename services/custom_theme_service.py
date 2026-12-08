# -*- coding: utf-8 -*-
"""
custom_theme_service.py – 사용자 정의 테마(YAML) 로더/검증기

`themes/*.yaml` 디렉토리를 스캔해 각 파일을 화이트리스트 규격으로 검증하고,
통과한 테마만 `[data-app-theme="ID"] { --app-x: value; ... }` CSS로 변환한다.
플러그인처럼 "실행되는 코드"가 아니라 순수 데이터 파일이므로, 신뢰 경계는
"화이트리스트에 없는 키/정규식에 안 맞는 값은 파일 전체를 통째로 거부"로 처리한다
(부분 적용 금지 - 일부만 통과시키면 나머지 필드가 기본 테마 값으로 새어나가
의도치 않은 색 조합이 생길 수 있다).
"""
import os
import re
import threading

import yaml

from utils.http_errors import failure_details
from utils.i18n import _t

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
THEMES_DIR = os.path.join(BASE_DIR, 'themes')

# 기존 8개 내장 테마가 실제로 정의하는 CSS 변수 화이트리스트.
# app-shadow / app-blur 는 box-shadow/filter 문법이 열려있어 주입 표면이 넓으므로
# 스펙에서 아예 지원하지 않는다 (테마 가이드 문서에도 명시).
REQUIRED_VARS = (
    'app-bg-main', 'app-bg-sidebar', 'app-bg-card', 'app-bg-card-hover',
    'app-text-primary', 'app-text-muted', 'app-text-secondary',
    'app-accent', 'app-accent-hover', 'app-accent-contrast',
    'app-border', 'app-border-light', 'app-input-bg',
    'app-panel-rgb', 'app-panel-border-rgb',
)
REQUIRED_VARS_SET = set(REQUIRED_VARS)

# rgb 트리플릿(알파 없는 "R, G, B")으로 쓰이는 변수 - 나머지는 전부 hex 색상값
RGB_TRIPLET_VARS = {'app-panel-rgb', 'app-panel-border-rgb'}

BUILTIN_THEME_IDS = {'purple', 'dark', 'light', 'sepia', 'blue', 'aquamarine', 'ironman', 'epaper'}

ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')
HEX_RE = re.compile(r'^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$')
RGB_TRIPLET_RE = re.compile(r'^\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*$')

_lock = threading.Lock()
_cache = {
    'themes': [],       # [{'id':..., 'label':..., 'vars': {...}}, ...] (검증 통과분만)
    'rejected': [],      # [{'file':..., 'reason':...}, ...] (마지막 스캔 기준)
}


def _validate_rgb_triplet(value):
    m = RGB_TRIPLET_RE.match(str(value))
    if not m:
        return False
    return all(0 <= int(g) <= 255 for g in m.groups())


def _validate_theme_dict(data, filename):
    """(ok, error_reason_or_None, cleaned_theme_or_None)"""
    if not isinstance(data, dict):
        return False, 'YAML 최상위가 객체(map)가 아님', None

    theme_id = data.get('id')
    if not isinstance(theme_id, str) or not ID_RE.match(theme_id):
        return False, "'id'가 없거나 형식이 잘못됨 (영소문자/숫자/-/_, 32자 이내)", None
    if theme_id in BUILTIN_THEME_IDS:
        return False, f"'id'가 내장 테마와 충돌함: {theme_id}", None

    label = data.get('label')
    if not isinstance(label, str) or not (1 <= len(label.strip()) <= 60):
        return False, "'label'이 없거나 1~60자 문자열이 아님", None

    raw_vars = data.get('vars')
    if not isinstance(raw_vars, dict):
        return False, "'vars'가 없거나 객체(map)가 아님", None

    unknown_keys = set(raw_vars.keys()) - REQUIRED_VARS_SET
    if unknown_keys:
        return False, '지원하지 않는 색상 키가 있습니다.', None

    missing_keys = REQUIRED_VARS_SET - set(raw_vars.keys())
    if missing_keys:
        return False, f"필수 키 누락: {', '.join(sorted(missing_keys))}", None

    cleaned_vars = {}
    for key in REQUIRED_VARS:
        value = raw_vars[key]
        if not isinstance(value, str):
            return False, f"'{key}' 값이 문자열이 아님", None
        value = value.strip()
        if key in RGB_TRIPLET_VARS:
            if not _validate_rgb_triplet(value):
                return False, f"'{key}' 값이 'R, G, B'(0-255) 형식이 아님", None
        else:
            if not HEX_RE.match(value):
                return False, f"'{key}' 값이 hex 색상(#rgb/#rrggbb/#rrggbbaa)이 아님", None
        cleaned_vars[key] = value

    return True, None, {'id': theme_id, 'label': label.strip(), 'vars': cleaned_vars}


def rescan_themes():
    """Refresh the cache and return the count and rejections from this scan."""
    themes = []
    rejected = []
    seen_ids = set()

    if os.path.isdir(THEMES_DIR):
        for entry in sorted(os.listdir(THEMES_DIR)):
            if not (entry.endswith('.yaml') or entry.endswith('.yml')):
                continue
            full_path = os.path.join(THEMES_DIR, entry)
            if not os.path.isfile(full_path):
                continue
            try:
                with open(full_path, 'r', encoding='utf-8') as fh:
                    data = yaml.safe_load(fh)
            except (yaml.YAMLError, UnicodeError) as error:
                mark = getattr(error, 'problem_mark', None)
                reason = (_t('api.err_theme_yaml_at', line=mark.line + 1, column=mark.column + 1)
                          if mark is not None else _t('api.err_theme_yaml'))
                rejected.append({'file': entry, 'reason': reason})
                continue
            except Exception as error:
                details = failure_details(error, 'theme_file_read_failed', 'api.err_theme_file_read')
                rejected.append({'file': entry, 'reason': details['error'], 'error_id': details['error_id']})
                continue

            ok, reason, cleaned = _validate_theme_dict(data, entry)
            if not ok:
                rejected.append({'file': entry, 'reason': reason})
                continue

            if cleaned['id'] in seen_ids:
                rejected.append({'file': entry, 'reason': f"id 중복 (이미 로드됨: {cleaned['id']})"})
                continue

            seen_ids.add(cleaned['id'])
            themes.append(cleaned)

    with _lock:
        _cache['themes'] = themes
        _cache['rejected'] = rejected

    return len(themes), list(rejected)


def load_themes():
    loaded, rejected = rescan_themes()
    return loaded, len(rejected)


def get_themes():
    with _lock:
        return list(_cache['themes'])


def get_last_rejected():
    with _lock:
        return list(_cache['rejected'])


def _opaque_rgb(value):
    digits = value[1:]
    if len(digits) == 3:
        digits = ''.join(char * 2 for char in digits)
    if len(digits) == 8 and digits[6:].lower() != 'ff':
        return None
    return tuple(int(digits[i:i + 2], 16) for i in (0, 2, 4))


def _relative_luminance(rgb):
    srgb = (component / 255 for component in rgb)
    linear = (channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
              for channel in srgb)
    return sum(channel * weight for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def _accent_deep(accent, ink):
    accent_rgb = _opaque_rgb(accent)
    ink_rgb = _opaque_rgb(ink)
    if accent_rgb is None or ink_rgb is None:
        # With translucent colors the container sets the effective colors.
        # Avoid darkening a configured pair differently at the two ends.
        return 'var(--app-accent)'

    ink_luminance = _relative_luminance(ink_rgb)
    accent_luminance = _relative_luminance(accent_rgb)
    lighter_background = accent_luminance >= ink_luminance

    def contrast(background):
        lighter, darker = (background, ink_luminance) if lighter_background else (ink_luminance, background)
        return (lighter + 0.05) / (darker + 0.05)

    if contrast(accent_luminance) < 4.5:
        return None
    # Account for 8-bit rendering at the end of the gradient. Rounding in
    # the direction of the foreground gives the lowest possible contrast.
    rounding = 0 if lighter_background else 99
    for percent in range(70, 100):
        mixed = ((channel * percent + rounding) // 100 for channel in accent_rgb)
        if contrast(_relative_luminance(mixed)) >= 4.5:
            if percent == 70:
                return None
            return f'color-mix(in srgb, var(--app-accent) {percent}%, black)'
    return 'var(--app-accent)'


def generate_css():
    """검증 통과한 테마들을 `[data-app-theme="id"] { --app-x: value; }` CSS 텍스트로 변환."""
    parts = []
    for theme in get_themes():
        lines = [f'[data-app-theme="{theme["id"]}"] {{']
        for key, value in theme['vars'].items():
            lines.append(f'    --{key}: {value};')
        accent_deep = _accent_deep(theme['vars']['app-accent'], theme['vars']['app-accent-contrast'])
        if accent_deep:
            lines.append(f'    --app-accent-deep: {accent_deep};')
        lines.append('}')
        parts.append('\n'.join(lines))
    return '\n\n'.join(parts)


def css_version(css=None):
    """generate_css() 결과의 짧은 내용 지문. 첫 화면이 CSS URL에 붙이고, 응답의 ETag로도 쓴다."""
    import hashlib
    text = generate_css() if css is None else css
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


# 서버 기동 시 최초 1회 스캔 (이후 재스캔은 관리자가 API로 트리거)
load_themes()
