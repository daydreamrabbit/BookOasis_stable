import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const source = await readFile(new URL('../static/js/utils/lazy_module.js', import.meta.url), 'utf8');
const readerLoader = await readFile(new URL('../static/js/reader_loader.js', import.meta.url), 'utf8');
const viewerTxt = await readFile(new URL('../static/js/viewer_txt.js', import.meta.url), 'utf8');
const remoteLog = await readFile(new URL('../static/js/remote_log.js', import.meta.url), 'utf8');
const { describeLoadFailure } = await import(
  `data:text/javascript;base64,${Buffer.from(source).toString('base64')}`
);

test('viewer load diagnostics show a useful path without exposing origin or query tokens', () => {
  const result = describeLoadFailure(new Error(
    'Failed to fetch https://oasis.example/static/js/viewer.js?session=private-token'
  ));
  assert.equal(result, 'Failed to fetch /static/js/viewer.js');
});

test('viewer entry catches synchronous open failures and reports their cause', () => {
  assert.match(readerLoader, /function invokeOpenReader\(viewer, args\)/);
  assert.match(readerLoader, /catch \(error\) \{\s*reportOpenFailure\(error\)/);
  assert.match(readerLoader, /\.catch\(\(\) => \{\s*\/\/ loadViewer가 구체적인 실패 원인을 기록하고 사용자에게 이미 알렸다\./);
});

test('TXT viewer diagnostic imports remain exported and use the admin controlled channel', () => {
  assert.match(viewerTxt, /import \{ isDiagKnownOff, remoteLog \} from '\.\/remote_log\.js'/);
  assert.match(remoteLog, /export function isDiagKnownOff\(\)/);
  assert.match(remoteLog, /if \(tag === 'txt-layout'\)\s*\{\s*remoteTxtLayoutLog\(tag, data\)/);
  assert.match(remoteLog, /const DIAG_STATE_URL = '\/api\/client-log\/state'/);
  assert.match(remoteLog, /if \(!enabled \|\| !events\.has\(tag\)/);
});
