// 최근 읽은 도서(이력)의 '완료한 것 숨기기' 판정. 서재의 이력 목록(book_list.js)과 홈의 이력 줄(dashboard.js)이 같은 규칙을 쓴다.
// - 오디오북·영상: 서버의 완료 상태(is_completed)만 본다. 이 둘의 pages_read는 들은·본 초이고 total_pages는 트랙·회차 수라서,
//   둘을 비교하면 2회짜리 영상을 15초만 봐도 완료로 보고 숨겼다.
// - 책: 완료 상태이거나 끝 쪽까지 읽었으면 완료다(전과 같다).
// - 완료했어도 같은 시리즈에 덜 읽은 권이 남아 있으면(has_unfinished_siblings) 이어 읽을 수 있게 남긴다. 전에는 이력 목록만 이렇게 했고
//   홈의 이력 줄은 그런 시리즈도 숨겼다.
// 완료 상태는 서버가 0·1 정수로 준다(DB·Redis 진행 기록 모두). 다른 모양이 와도 같게 읽도록 숫자로 바꿔 본다.
const TIMED_FORMATS = new Set(['audiobook', 'audio', 'video']);

export function isFinishedHistoryItem(item) {
  const completed = Number(item?.is_completed) === 1;
  if (TIMED_FORMATS.has(String(item?.file_format || '').toLowerCase())) return completed;
  const total = Number(item?.total_pages) || 0;
  return completed || (total > 0 && (Number(item?.pages_read) || 0) >= total);
}

export function keepInHistory(item) {
  return !isFinishedHistoryItem(item) || Number(item?.has_unfinished_siblings || 0) === 1;
}
