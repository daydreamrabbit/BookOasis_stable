import unittest
from unittest.mock import patch

from builtin_providers.rabbit.deferred_metadata import library_allowed
from tools.scanner import vfs


class BookOasisScanScopeTests(unittest.TestCase):
    def test_automatic_scope_is_explicit_and_type_specific(self):
        self.assertFalse(library_allowed({}, 'general', 2))
        config = {'metadata_auto_library_scope': 'general:2, adult:5'}
        self.assertTrue(library_allowed(config, 'general', 2))
        self.assertFalse(library_allowed(config, 'general', 1))
        self.assertFalse(library_allowed(config, 'adult', 2))
        self.assertTrue(library_allowed(config, 'adult', 5))

    @patch('services.folder_watch_sources.mounted_remote', return_value=('remote:folder', 'remote:', 'folder'))
    @patch.object(vfs, '_scan_lists_match', side_effect=[False, False, True])
    @patch.object(vfs, '_refresh_forced_scan_scope', return_value=True)
    @patch('services.folder_watch_service.probe', return_value={})
    def test_force_scan_waits_for_mount_after_refresh(self, probe, refresh, match, mounted):
        with patch.object(vfs.time, 'sleep'):
            self.assertEqual(vfs.verify_forced_rclone_paths('general', 23, ['/book/folder']), {'/book/folder'})
        refresh.assert_called_once_with('general', 23, 'remote:', 'folder')
        self.assertEqual(probe.call_count, 4)

    @patch('services.folder_watch_sources.mounted_remote', return_value=('remote:folder', 'remote:', 'folder'))
    @patch.object(vfs, '_scan_lists_match', return_value=False)
    @patch.object(vfs, '_refresh_forced_scan_scope', return_value='RC 인증 또는 접근 권한을 확인해 주세요')
    @patch('services.folder_watch_service.probe', return_value={})
    def test_force_scan_refuses_unverified_mount(self, probe, refresh, match, mounted):
        with self.assertRaisesRegex(RuntimeError, 'RC 인증'):
            vfs.verify_forced_rclone_paths('general', 23, ['/book/folder'])
        self.assertEqual(probe.call_count, 2)
