import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const header = await readFile(new URL('../templates/components/global_header.html', import.meta.url), 'utf8');
const mode = await readFile(new URL('../static/js/table_view/mode.js', import.meta.url), 'utf8');
const toggle = await readFile(new URL('../static/js/author_group_toggle.js', import.meta.url), 'utf8');

test('the unused table-view toggle is absent and stale preferences are forced to grid', () => {
  assert.doesNotMatch(header, /id="btn-view-table"/);
  assert.match(mode, /export function isTableViewAvailable\(\)\s*\{\s*return false;/);
  assert.match(mode, /export function isTableModeActive\(\)\s*\{\s*return false;/);
  assert.match(mode, /state\.listViewMode = 'grid'/);
  assert.match(mode, /classList\.remove\('table-mode'\)/);
  assert.match(toggle, /if \(mode === 'table'\) \{\s*setListViewMode\('grid'\);\s*syncTableModeUi\(\);\s*return;/);
});
