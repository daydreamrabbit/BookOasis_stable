# -*- coding: utf-8 -*-
import os
import json
from flask import request

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
I18N_DIR = os.path.join(BASE_DIR, 'static', 'i18n')

_translations = {}
_loaded = False

def _load_translations():
    global _translations, _loaded
    if _loaded:
        return
    for lang in ['ko', 'en']:
        file_path = os.path.join(I18N_DIR, f"{lang}.json")
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                _translations[lang] = json.load(f)
        except Exception as e:
            print(f"[i18n] Error loading translation file {lang}.json: {e}")
            _translations[lang] = {}
    _loaded = True

# static/js/i18n.js saves the browser's language in the current cookie and expires the one from
# before the product was renamed. A browser that has not opened a page since still sends only the
# former cookie, so it is read when the current one is missing.
LANG_COOKIES = ('kiwiki_lang', 'bookoasis_lang')  # kiwiki-rename: keep (current, former)


def request_language(default='ko'):
    """Language chosen in this browser: the current cookie, else the former one, else default."""
    current, former = (request.cookies.get(name) for name in LANG_COOKIES)
    return current or former or default


def get_text(translation_key, lang=None, **kwargs):
    """
    Retrieve translation string.
    If lang is not provided, defaults to request cookie 'kiwiki_lang'.
    Falls back to 'ko' if not found.
    """
    if not _loaded:
        _load_translations()
        
    if not lang:
        try:
            lang = request_language('ko')
        except Exception:
            lang = 'ko'

    # Fallback to Korean if lang file is missing
    lang_dict = _translations.get(lang, _translations.get('ko', {}))
    
    # key structure: "category.key"
    keys = translation_key.split('.')
    val = lang_dict
    for k in keys:
        if isinstance(val, dict):
            val = val.get(k)
        else:
            val = None
            break
            
    if val is None:
        return translation_key

    if kwargs:
        try:
            return str(val).format(**kwargs)
        except Exception:
            return str(val)
            
    return str(val)

# alias
_t = get_text
