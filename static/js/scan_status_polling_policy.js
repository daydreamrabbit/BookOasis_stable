export function evaluateScanPollingState({
  isActive,
  observedActive = false,
  consecutiveIdlePolls = 0,
  pollingStartedAt = 0,
  now = Date.now(),
  graceMs = 8000,
}) {
  if (isActive) {
    return {
      observedActive: true,
      consecutiveIdlePolls: 0,
      shouldStop: false,
    };
  }

  const nextIdlePolls = consecutiveIdlePolls + 1;
  const graceExpired = now - pollingStartedAt >= graceMs;
  return {
    observedActive,
    consecutiveIdlePolls: nextIdlePolls,
    shouldStop: observedActive || (graceExpired && nextIdlePolls >= 2),
  };
}

// 스캔하는 동안 본 작업들의 범위("dbType:libraryId", 모르면 '*')를 모아 두었다가, 스캔이 끝났을 때
// 지금 보는 화면과 관계있는 스캔이었을 때만 목록을 다시 맞춘다(다른 종류·다른 서재 스캔으로 목록이 바뀌지 않게).
export function scanScopesAffectView(scopes, type, libraryId) {
  if (!scopes || !scopes.size) return true;
  const currentType = String(type || 'general');
  const currentId = String(libraryId ?? '');
  const wide = ['home', 'history', 'all', 'favorite'].includes(currentId);
  for (const scope of scopes) {
    const cut = scope.indexOf(':');
    const scopeType = scope.slice(0, cut);
    const scopeLibrary = scope.slice(cut + 1);
    if (scopeType !== '*' && scopeType !== currentType) continue;
    if (scopeLibrary === '*' || wide || scopeLibrary === currentId) return true;
  }
  return false;
}
