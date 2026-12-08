#!/usr/bin/env bash
# Clone or fast-forward the configured Kiwiki checkout, then run install.sh.
set -euo pipefail

# KIWIKI_* settings first; BOOKOASIS_* from before the rename still work.  # kiwiki-rename: keep
REPO_URL="${KIWIKI_REPO_URL:-${BOOKOASIS_REPO_URL:-https://github.com/daydreamrabbit/BookOasis_stable.git}}"  # kiwiki-rename: keep
REPO_BRANCH="${KIWIKI_REPO_BRANCH:-${BOOKOASIS_REPO_BRANCH:-main}}"  # kiwiki-rename: keep
SRC_DIR="${KIWIKI_SRC_DIR:-${BOOKOASIS_SRC_DIR:-}}"  # kiwiki-rename: keep
if [[ -z "$SRC_DIR" ]]; then
    # Keep updating a checkout made before the rename instead of cloning a second copy.
    SRC_DIR="$HOME/.kiwiki/src"
    if [[ ! -e "$SRC_DIR" && -e "$HOME/.bookoasis/src/.git" ]]; then  # kiwiki-rename: keep
        SRC_DIR="$HOME/.bookoasis/src"  # kiwiki-rename: keep
    fi
fi

die() {
    printf '[Kiwiki] %s\n' "$*" >&2
    exit 1
}

# HTTPS and SSH are alternative clone transports for the same GitHub repo.
repo_identity() {
    local url=${1%/}
    case "$url" in
        https://github.com/*) url=${url#https://github.com/} ;;
        git@github.com:*) url=${url#git@github.com:} ;;
        ssh://git@github.com/*) url=${url#ssh://git@github.com/} ;;
        *) printf 'url:%s\n' "$url"; return ;;
    esac
    printf 'github.com/%s\n' "${url%.git}" | LC_ALL=C tr '[:upper:]' '[:lower:]'
}

check_checkout() {
    local origin expected branch changes
    origin=$(git -C "$SRC_DIR" remote get-url origin) || die "기존 작업본의 origin을 확인하세요."
    expected=$(git -C "$SRC_DIR" ls-remote --get-url -- "$REPO_URL")
    [[ $(repo_identity "$origin") == "$(repo_identity "$expected")" ]] ||
        die "기존 작업본의 origin이 설치 대상과 다릅니다. 별도 설치 경로를 지정하세요."

    branch=$(git -C "$SRC_DIR" symbolic-ref --quiet HEAD) || die "기존 작업본이 브랜치에 있지 않습니다."
    [[ "$branch" == "refs/heads/$REPO_BRANCH" ]] || die "기존 작업본이 설치 대상 브랜치와 다릅니다."
    changes=$(git -C "$SRC_DIR" status --porcelain --untracked-files=normal)
    [[ -z "$changes" ]] || die "작업본에 저장할 변경이 있습니다. 먼저 변경을 정리하세요."
}

# Git stores an absolute origin for a local-path clone.
if [[ "$REPO_URL" != *://* && -d "$REPO_URL" ]]; then
    REPO_URL=$(CDPATH= cd -- "$REPO_URL" && pwd -P)
fi

command -v git >/dev/null || die "Git을 설치한 뒤 다시 실행하세요."
git check-ref-format --branch "$REPO_BRANCH" >/dev/null || die "설치할 브랜치 이름을 확인하세요."

if [[ -e "$SRC_DIR/.git" ]]; then
    check_checkout

    git -C "$SRC_DIR" fetch --no-tags origin "refs/heads/$REPO_BRANCH"
    target=$(git -C "$SRC_DIR" rev-parse --verify 'FETCH_HEAD^{commit}')
    # Fetch can take long enough for another process to switch or edit the checkout.
    check_checkout
    git -C "$SRC_DIR" merge-base --is-ancestor HEAD "$target" ||
        die "로컬에 원격에 없는 커밋이 있습니다. 기존 이력을 확인하세요."
    git -C "$SRC_DIR" merge --ff-only --no-overwrite-ignore "$target"
else
    mkdir -p "$(dirname "$SRC_DIR")"
    git clone --depth 1 --branch "$REPO_BRANCH" -- "$REPO_URL" "$SRC_DIR"
    check_checkout
fi

[[ -f "$SRC_DIR/install.sh" ]] || die "설치 경로에서 install.sh를 찾을 수 없습니다."
exec bash "$SRC_DIR/install.sh" "$@"
