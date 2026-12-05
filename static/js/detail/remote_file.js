// 상세 화면에서 권이 원격(Google Drive·rclone 마운트 등) 파일인지 판단한다.
// 원격 ZIP은 쪽 오프셋을 미리 만들지 않으므로 "오프셋 없음" 경고를 띄우지 않는 데 쓴다.
// 서버가 is_remote_file(불리언)을 주면 그 값을 따른다. 그 필드가 없는 이전 서버에서만
// file_path에 원격 마운트를 뜻하는 글자가 들어 있는지로 짐작한다.
const REMOTE_PATH_KEYWORDS = ['gdrive', 'rclone', 'vfs', 'google_drive', 'onedrive', 'sharepoint', 'nas_share', 'webdav'];

export function isRemoteBookFile(book) {
  const flag = book?.is_remote_file;
  if (typeof flag === 'boolean') return flag;
  if (flag === 0 || flag === 1) return flag === 1;
  const path = String(book?.file_path || '').toLowerCase();
  return REMOTE_PATH_KEYWORDS.some((keyword) => path.includes(keyword));
}
