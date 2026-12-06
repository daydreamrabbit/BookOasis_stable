from unittest.mock import patch

from repositories import rated_series_page
from repositories import recent_additions
from repositories.series_progress_scope import _directory as progress_scope_directory
from services import series_service
from utils.series_paths import comparison_dir_for_book


def test_txt_and_epub_sibling_format_folders_share_comparison_directory():
    txt = '/library/작품/텍본/빙의한 망나니/빙의한 망나니 1-351.txt'
    epub = '/library/작품/이펍/빙의한 망나니/빙의한 망나니 01권.epub'

    expected = '/library/작품/빙의한 망나니'
    assert comparison_dir_for_book(txt, 'txt') == expected
    assert comparison_dir_for_book(epub, 'epub') == expected
    assert series_service._comparison_dir_for_book(txt, 'txt') == expected
    assert rated_series_page._dir(epub, 'epub') == expected


def test_only_matching_format_folder_marker_is_removed():
    assert comparison_dir_for_book('/library/텍본/작품/book.epub', 'epub') == '/library/텍본/작품'
    assert comparison_dir_for_book('/library/이펍/작품/book.txt', 'txt') == '/library/이펍/작품'
    assert comparison_dir_for_book('/library/다른폴더/작품/book.txt', 'txt') == '/library/다른폴더/작품'


def test_same_named_works_under_different_source_folders_stay_separate():
    txt = comparison_dir_for_book('/library/source-a/텍본/작품/book.txt', 'txt')
    epub = comparison_dir_for_book('/library/source-b/이펍/작품/book.epub', 'epub')
    assert txt == '/library/source-a/작품'
    assert epub == '/library/source-b/작품'
    assert txt != epub


def test_mariadb_group_directory_expression_handles_format_siblings():
    with patch.object(rated_series_page.database, 'is_mariadb_mode', return_value=True):
        expression = rated_series_page._directory_expression(None)

    assert "LOWER(b.file_format)='txt'" in expression
    assert "LOWER(b.file_format)='epub'" in expression
    assert "'텍본'" in expression
    assert "'이펍'" in expression


def test_recent_additions_uses_the_same_mariadb_group_directory():
    with patch.object(rated_series_page.database, 'is_mariadb_mode', return_value=True):
        expression = recent_additions._directory('b', maria=True)

    assert expression == rated_series_page._directory_expression(None, alias='b', maria=True)


def test_series_mark_unread_uses_the_same_cross_format_boundary():
    txt = {'file_path': '/library/텍본/작품/01.txt', 'file_format': 'txt'}
    epub = {'file_path': '/library/이펍/작품/01.epub', 'file_format': 'epub'}

    assert progress_scope_directory(txt) == progress_scope_directory(epub) == '/library/작품'


def test_mariadb_directory_expression_uses_unicode_safe_path_lengths():
    expression = rated_series_page._directory_expression(None, maria=True)

    assert 'CHAR_LENGTH' in expression
    assert "TRIM(TRAILING '/' FROM" in expression
