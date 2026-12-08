# -*- coding: utf-8 -*-
"""폴더 부속 이미지 판별.

책 파일이 없는 폴더도 이미지가 있으면 이미지 폴더 책(imgdir)으로 색인한다. 그런데 표지·배너 같은
부속 이미지(cover.jpg, folder.png, banner.webp …)는 책 페이지가 아니다. 시리즈 폴더에 cover.jpg와
info.yaml만 있을 때 그 폴더가 빈 책으로 색인되지 않도록, 탐색·폴더 처리·진행률 계산이 모두 이 규칙을
같이 쓴다. 스캐너 패키지를 불러오지 않는 가벼운 모듈이라 utils에서도 쓸 수 있다.
"""
import os

# 폴더 대표 이미지로 쓰는 이름(확장자 제외, 소문자). 스캐너가 표지로 읽는 cover/covers/folder,
# 배너로 읽는 banner, 미디어 서버가 흔히 두는 poster/thumb/fanart/background/backdrop.
FOLDER_SIDECAR_IMAGE_STEMS = frozenset({
    'cover', 'covers', 'folder', 'banner', 'poster', 'thumb', 'thumbnail',
    'fanart', 'background', 'backdrop',
})


def is_folder_sidecar_image(filename):
    """이름이 폴더 부속 이미지(예: Cover.JPG, banner.webp)면 True. 확장자는 따로 확인하지 않는다."""
    stem = os.path.splitext(os.path.basename(str(filename or '')))[0].strip().lower()
    return stem in FOLDER_SIDECAR_IMAGE_STEMS


def page_image_files(filenames, image_extensions):
    """이미지 폴더 책의 페이지가 될 수 있는 이미지 파일. 부속 이미지는 뺀다."""
    extensions = tuple(str(ext).lower() for ext in image_extensions)
    return [
        name for name in (filenames or [])
        if str(name).lower().endswith(extensions) and not is_folder_sidecar_image(name)
    ]
