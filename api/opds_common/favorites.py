"""Serve the acquisition feed linked from each OPDS catalog's Favorites entry."""
from flask import request

from api.opds_common.auth import current_opds_account, unauthorized_response
from api.opds_common.xml import build_external_request_url, get_page_params, private_atom_response
from api.opds_common.xml_app_opds import build_app_opds_xml
from api.opds_common.xml_opds import build_opds_standard_xml
from services.opds_service import get_favorite_books_page


def favorite_books_feed(is_adult, *, app_catalog):
    account = current_opds_account(is_adult=is_adult)
    if not account:
        return unauthorized_response('BookOasis App OPDS' if app_catalog else 'BookOasis OPDS Catalog')

    kind = 'adult' if is_adult else 'general'
    prefix = '/app-opds' if app_catalog else '/opds'
    root = prefix + ('-adult' if is_adult else '')
    page, size, offset = get_page_params(request.args, 100, 200)
    entries, more = get_favorite_books_page(
        kind, f'{prefix}/download/{kind}', f'app:{kind}' if app_catalog else kind, account, size, offset)
    next_link = build_external_request_url(request, {'page': page + 1, 'page_size': size}) if more else None
    render = build_app_opds_xml if app_catalog else build_opds_standard_xml
    xml = render(request, '즐겨찾기', entries, root, root + '/search', next_link=next_link)
    return private_atom_response(xml, request.path)
