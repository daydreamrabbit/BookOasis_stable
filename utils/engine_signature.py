# -*- coding: utf-8 -*-
"""Kiwiki 엔진(스캐너, VFS 캐시 갱신)의 이름.

스캐너 기동 로그 한 줄과 rclone 원격 제어 요청의 User-Agent에 쓴다.
"""

ENGINE_NAME = 'Kiwiki Engine'
ENGINE_LICENSE = 'AGPLv3'
ENGINE_USER_AGENT = 'Kiwiki-Engine'


def engine_banner_line():
    """스캐너 기동 로그에 한 번 남기는 문구."""
    return f"{ENGINE_NAME} - Licensed under {ENGINE_LICENSE}. See LICENSE for corresponding source rights."
