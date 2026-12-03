import assert from 'node:assert/strict';

globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.window = {};
const {
  isGeneralAdultRatingValue,
  isPornRatingValue,
  resolveContentRatingLabel,
} = await import('../static/js/detail/header_view.js');

assert.equal(resolveContentRatingLabel(19), '성인망가');
assert.equal(resolveContentRatingLabel(19, '', '라이트노벨, 성인'), '성인라노벨');
assert.equal(resolveContentRatingLabel(19, '라노벨', '성인'), '성인라노벨');
assert.equal(resolveContentRatingLabel(19, '라이트노벨', ''), '성인망가');
assert.equal(resolveContentRatingLabel(19, '웹소설', '성인'), '성인웹소설');
assert.equal(resolveContentRatingLabel(19, 'Web Novel', 'adult'), '성인웹소설');
assert.equal(resolveContentRatingLabel(20), '포르노');
assert.equal(resolveContentRatingLabel(12), '등급 확인 필요');
assert.equal(isPornRatingValue('adult only'), false);
assert.equal(isGeneralAdultRatingValue('adult only'), true);
assert.equal(isPornRatingValue('adult only 18+'), true);
assert.equal(isGeneralAdultRatingValue('m'), false);

console.log('PASS adult novel badges distinguish light novels, web novels and manga');
