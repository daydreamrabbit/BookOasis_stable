# -*- coding: utf-8 -*-
"""Shared XML and paging helpers for OPDS style feeds."""

import html
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from flask import Response

from utils.cover_helper import cached_cover_mime


def cover_links(base_url, entry):
    """Advertise a compatible raster representation for manual and missing book covers."""
    mime = entry.get('cover_mime')
    if entry.get('cover_url'):
        url = entry['cover_url']
        if url.partition('?')[0] == '/covers/fallback':
            href = base_url + '/static/images/default_cover.jpg'
            mime = 'image/jpeg'
        else:
            href = base_url + url
            mime = mime or 'image/png'
    elif entry.get('cover'):
        from services.book_cover_uploads import NEW_REF, OLD_REF
        cover = entry['cover']
        legacy = cover.removeprefix('/api/media/covers/').removeprefix('/covers/')
        if OLD_REF.fullmatch(legacy) or NEW_REF.fullmatch(cover) or cover.startswith('scanned/'):
            href = f"{base_url}/opds/artwork/{quote(legacy, safe='/')}/thumbnail.jpg"
            mime = 'image/jpeg'
        else:
            mime = mime or cached_cover_mime(cover)
            href = f"{base_url}/covers/{quote(cover, safe='/')}"
    else:
        return []

    type_attribute = f' type="{escape_xml(mime)}"' if mime else ''
    return [
        f'    <link rel="{rel}" href="{escape_xml(href)}"{type_attribute}/>'
        for rel in ('http://opds-spec.org/image', 'http://opds-spec.org/image/thumbnail')
    ]


def catalog_content_type(path):
    """Declare the type of the linked BookOasis catalog, including empty acquisition feeds."""
    acquisition_routes = {'series', 'recently-added', 'recently-read', 'favorite', 'search'}
    kind = 'acquisition' if acquisition_routes.intersection(path.split('/')) else 'navigation'
    return f'application/atom+xml;profile=opds-catalog;kind={kind}'


def private_atom_response(xml, path):
    response = atom_response(xml)
    response.content_type = catalog_content_type(path) + ";charset=utf-8"
    response.cache_control.no_store = True
    response.cache_control.private = True
    response.vary.update(('Authorization', 'Cookie', 'User-Agent'))
    return response


_INVALID_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def escape_xml(text: str) -> str:
    return html.escape(_INVALID_XML.sub('�', str(text)), quote=True)


def entry_description(entry):
    """Atom requires inline content when an entry has no alternate representation."""
    author = entry.get('author')
    citation = f"{entry['title']} — {author}" if author else entry['title']
    lines = [f'    <content type="text">{escape_xml(citation)}</content>']
    if author:
        lines.append(f'    <author><name>{escape_xml(author)}</name></author>')
    if entry.get('summary'):
        lines.append(f'    <summary type="text">{escape_xml(entry["summary"])}</summary>')
    return lines


def _get_forwarded_header(request, name: str) -> str:
    raw = (request.headers.get(name) or '').strip()
    if not raw:
        return ''
    return raw.split(',')[0].strip()


def _normalize_prefix(prefix: str) -> str:
    prefix = (prefix or '').strip()
    if not prefix:
        return ''
    if not prefix.startswith('/'):
        prefix = f'/{prefix}'
    return prefix.rstrip('/')


def get_external_base_url(request) -> str:
    scheme = _get_forwarded_header(request, 'X-Forwarded-Proto') or request.scheme
    host = _get_forwarded_header(request, 'X-Forwarded-Host') or request.host
    forwarded_port = _get_forwarded_header(request, 'X-Forwarded-Port')
    # A proxy may publish a different mount from the one used by the WSGI server.
    forwarded_prefix = _get_forwarded_header(request, 'X-Forwarded-Prefix')
    prefix = _normalize_prefix(forwarded_prefix or quote(request.script_root, safe='/'))

    # A bracketed IPv6 address may contain colons while carrying no port.
    if forwarded_port and (':' not in host or host.endswith(']')):
        is_default_port = (scheme == 'http' and forwarded_port == '80') or (scheme == 'https' and forwarded_port == '443')
        if not is_default_port:
            host = f'{host}:{forwarded_port}'

    return f'{scheme}://{host}{prefix}'


def build_external_request_url(request, query_params=None) -> str:
    base = f"{get_external_base_url(request)}{quote(request.path, safe='/')}"
    if query_params is None:
        query_string = request.query_string.decode('utf-8')
    else:
        query_string = urlencode(query_params, doseq=True)
    if query_string:
        return f'{base}?{query_string}'
    return base


def opensearch_description(request, short_name):
    template = escape_xml(build_external_request_url(request, {})) + '?q={searchTerms}'
    xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
  <ShortName>{escape_xml(short_name)}</ShortName>
  <Description>Search {escape_xml(short_name)} Catalog</Description>
  <InputEncoding>UTF-8</InputEncoding>
  <OutputEncoding>UTF-8</OutputEncoding>
  <Url type="application/atom+xml;profile=opds-catalog;kind=acquisition" template="{template}"/>
  <Url type="application/atom+xml" template="{template}"/>
</OpenSearchDescription>'''
    return Response(xml, content_type='application/opensearchdescription+xml; charset=utf-8')


def get_page_params(args, default_page_size: int, max_page_size: int):
    try:
        page = int(args.get('page', '1'))
    except ValueError:
        page = 1
    try:
        page_size = int(args.get('page_size', str(default_page_size)))
    except ValueError:
        page_size = default_page_size

    page = max(page, 1)
    page_size = min(max(page_size, 1), max_page_size)
    offset = (page - 1) * page_size
    return page, page_size, offset


def build_opds_xml(request, title: str, entries: list, start_path: str, search_path: str, next_link: str = None) -> str:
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
        f'  <link rel="self" href="{escape_xml(current_url)}" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>',
        f'  <link rel="start" href="{escape_xml(base_url + start_path)}" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>',
        # OpenSearch Description 문서 링크 (표준)
        f'  <link rel="search" href="{escape_xml(base_url + search_path)}" type="application/opensearchdescription+xml" title="Search Books"/>',
        # 직접 검색 URL 템플릿 링크 (KOReader, Chunky, Panels 등 다수 앱 호환)
        f'  <link rel="search" href="{escape_xml(base_url + search_path)}?q={{searchTerms}}" type="application/atom+xml" title="Search Books"/>',

    ]
    if next_link:
        lines.append(
            f'  <link rel="next" href="{escape_xml(next_link)}" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>'
        )

    for entry in entries:
        lines += [
            '  <entry>',
            f'    <title>{escape_xml(entry["title"])}</title>',
            f'    <id>{escape_xml(entry["id"])}</id>',
            f'    <updated>{now}</updated>',
        ]
        lines.extend(entry_description(entry))

        href = f"{base_url}{entry['href']}"
        if entry['type'] == 'navigation':
            lines.append(
                f'    <link rel="subsection" href="{escape_xml(href)}" '
                f'type="application/atom+xml;profile=opds-catalog;kind=navigation"/>'
            )
            lines.extend(cover_links(base_url, entry))
        elif entry['type'] == 'acquisition':
            lines.append(
                f'    <link rel="http://opds-spec.org/acquisition/open-book" '
                f'href="{escape_xml(href)}" type="{escape_xml(entry["mime"])}"/>'
            )
            lines.append(
                f'    <link rel="http://opds-spec.org/acquisition" '
                f'href="{escape_xml(href)}" type="{escape_xml(entry["mime"])}"/>'
            )
            lines.extend(cover_links(base_url, entry))
        lines.append('  </entry>')

    lines.append('</feed>')
    return '\n'.join(lines)


def atom_response(xml: str) -> Response:
    return Response(xml, mimetype='application/atom+xml; charset=utf-8')
