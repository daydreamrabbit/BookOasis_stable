# -*- coding: utf-8 -*-
"""타치요미 / 미혼 등 비표준 앱 OPDS 전용 XML 빌더 모듈"""

from datetime import datetime, timezone
from api.opds_common.xml import (
    catalog_content_type,
    cover_links,
    escape_xml,
    entry_description,
    get_external_base_url,
    build_external_request_url,
)


def build_app_opds_xml(request, title: str, entries: list, start_path: str, search_path: str, next_link: str = None) -> str:
    """타치요미/미혼 전용 OPDS XML (실시간 이미지 스트리밍 open-book 링크 포함)"""
    base_url = get_external_base_url(request)
    current_url = build_external_request_url(request)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog">',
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
            # 타치요미 스트리밍용 open-book 링크 지원
            if entry.get('stream_href'):
                stream_url = f"{base_url}{entry['stream_href']}"
                lines.append(
                    f'    <link rel="http://opds-spec.org/acquisition/open-book" '
                    f'href="{escape_xml(stream_url)}" type="{escape_xml(entry.get("stream_mime", entry["mime"]))}"/>'
                )
            lines.append(
                f'    <link rel="http://opds-spec.org/acquisition" '
                f'href="{escape_xml(href)}" type="{escape_xml(entry["mime"])}"/>'
            )
            lines.extend(cover_links(base_url, entry))
        lines.append('  </entry>')

    lines.append('</feed>')
    return '\n'.join(lines)
