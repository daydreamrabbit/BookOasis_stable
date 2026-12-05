# -*- coding: utf-8 -*-
"""표준 OPDS (Moon+ Reader, Chunky, Calibre 등) 전용 XML 빌더 모듈"""

from datetime import datetime, timezone
import re
from api.opds_common.xml import (
    catalog_content_type,
    cover_links,
    escape_xml,
    entry_description,
    get_external_base_url,
    build_external_request_url,
)


PSE_NAMESPACE = 'http://vaemendis.net/opds-pse/ns'


def wants_pse_stream(request) -> bool:
    """OPDS-PSE(페이지 스트리밍)를 내보낼 앱인가. 지금은 KOReader만.
    2.8.5에서 모든 앱에 PSE 선언/링크를 내보낸 뒤 Moon+ Reader에서 읽기 버튼이 사라졌다는 신고(2.8.4는 정상)가 있어,
    다른 앱에는 2.8.4와 같은 피드를 준다."""
    return 'koreader' in (request.headers.get('User-Agent') or '').lower()


def build_opds_standard_xml(request, title: str, entries: list, start_path: str, search_path: str, next_link: str = None) -> str:
    """Moon+ Reader 등 표준 OPDS 앱 전용 XML (Acquisition 다운로드 중심)"""
    base_url = get_external_base_url(request)
    with_pse = wants_pse_stream(request)
    librera = bool(re.search(r'\blibrera\b', request.headers.get('User-Agent', ''), re.IGNORECASE))
    current_url = build_external_request_url(request)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog"'
        + (f' xmlns:pse="{PSE_NAMESPACE}">' if with_pse else '>'),
        f'  <id>{escape_xml(current_url)}</id>',
        f'  <title>{escape_xml(title)}</title>',
        f'  <updated>{now}</updated>',
        '  <author><name>BookOasis</name></author>',
        f'  <link rel="self" href="{escape_xml(current_url)}" type="{catalog_content_type(request.path)}"/>',
        f'  <link rel="start" href="{escape_xml(base_url + start_path)}" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>',
        f'  <link rel="search" href="{escape_xml(base_url + search_path)}" type="application/opensearchdescription+xml" title="Search Books"/>',
        f'  <link rel="search" href="{escape_xml(base_url + search_path)}?q={{searchTerms}}" type="application/atom+xml" title="Search Books"/>',
    ]
    if next_link:
        lines.append(
            f'  <link rel="next" href="{escape_xml(next_link)}" type="{catalog_content_type(request.path)}"/>'
        )

    for entry in entries:
        lines += [
            '  <entry>',
            f'    <title>{escape_xml(entry["title"])}</title>',
            f'    <id>{escape_xml(entry["id"])}</id>',
            f'    <updated>{now}</updated>',
        ]
        lines.extend(entry_description(entry))
        if entry.get('format_term'):
            lines.append(
                f'    <category term="{escape_xml(entry["format_term"])}" '
                f'label="{escape_xml(entry.get("format_label", entry["format_term"]))}"/>'
            )

        href = f"{base_url}{entry['href']}"
        if entry['type'] == 'navigation':
            lines.append(
                f'    <link rel="subsection" href="{escape_xml(href)}" '
                f'type="{catalog_content_type(entry["href"])}"/>'
            )
            lines.extend(cover_links(base_url, entry))
        elif entry['type'] == 'acquisition':
            # Librera renders both EPUB relations as download buttons. Keep Moon+'s direct-open link for other clients.
            if not (librera and entry['mime'] == 'application/epub+zip'):
                lines.append(
                    f'    <link rel="http://opds-spec.org/acquisition/open-book" '
                    f'href="{escape_xml(href)}" type="{escape_xml(entry["mime"])}"/>'
                )
            # 표준 OPDS Acquisition (fallback - Chunky, Calibre 등 호환)
            lines.append(
                f'    <link rel="http://opds-spec.org/acquisition" '
                f'href="{escape_xml(href)}" type="{escape_xml(entry["mime"])}"/>'
            )
            # OPDS-PSE 페이지 스트리밍 (KOReader: 내려받지 않고 페이지 단위로 보기)
            if with_pse and entry.get('pse_href') and entry.get('pse_count'):
                lines.append(
                    f'    <link rel="http://vaemendis.net/opds-pse/stream" type="image/jpeg" '
                    f'href="{escape_xml(base_url + entry["pse_href"])}" pse:count="{int(entry["pse_count"])}"/>'
                )
            lines.extend(cover_links(base_url, entry))
        lines.append('  </entry>')

    lines.append('</feed>')
    return '\n'.join(lines)
