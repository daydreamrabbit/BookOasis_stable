// 보스키(Boss Key) 이스터에그: Alt+Q 또는 qq(빠르게 두 번) 입력 시 위장 화면 표시
(function () {
    var IMAGE_URL = '/covers/fake_screen.png';
    var DOUBLE_Q_WINDOW_MS = 400;

    var overlay = null;
    var lastQTime = 0;

    // 글을 쓰는 중에 누른 키인지. 플러그인 위젯처럼 Shadow DOM 안에 있는 입력칸에서 누른 키는
    // document에서 event.target이 그림자 루트의 주인으로 보이므로, 실제로 키를 받은 요소
    // (composedPath()의 첫 요소)를 본다. 모듈이 아니라서 utils/key_target.js와 같은 판단을 따로 둔다.
    var EDITING_ROLES = ['textbox', 'searchbox', 'combobox', 'spinbutton'];

    function isTypingEvent(e) {
        if (e.isComposing || e.keyCode === 229) return true;
        var path = typeof e.composedPath === 'function' ? e.composedPath() : null;
        var target = path && path.length && path[0].nodeType === 1 ? path[0] : e.target;
        if (!target || target.nodeType !== 1) return false;
        var tag = target.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable) return true;
        var role = (target.getAttribute('role') || '').trim().toLowerCase();
        return EDITING_ROLES.indexOf(role) !== -1;
    }

    function showOverlay() {
        if (overlay) return;

        overlay = document.createElement('div');
        overlay.id = 'boss-key-overlay';
        overlay.style.cssText = [
            'position: fixed', 'inset: 0', 'z-index: 2147483647',
            'background: #202124 center / cover no-repeat',
            'background-image: url(' + IMAGE_URL + ')',
            'cursor: pointer'
        ].join(';');

        var closeOverlay = function () {
            if (!overlay) return;
            overlay.remove();
            overlay = null;
            document.removeEventListener('keydown', onOverlayKeydown, true);
        };

        function onOverlayKeydown() {
            closeOverlay();
        }

        overlay.addEventListener('click', closeOverlay);
        document.addEventListener('keydown', onOverlayKeydown, true);

        document.body.appendChild(overlay);
    }

    document.addEventListener('keydown', function (e) {
        if (overlay) return;

        if (e.altKey && (e.key === 'q' || e.key === 'Q')) {
            e.preventDefault();
            showOverlay();
            return;
        }

        if (isTypingEvent(e)) return;

        if (e.key === 'q' || e.key === 'Q') {
            var now = Date.now();
            if (now - lastQTime <= DOUBLE_Q_WINDOW_MS) {
                lastQTime = 0;
                showOverlay();
            } else {
                lastQTime = now;
            }
        }
    }, true);
})();
