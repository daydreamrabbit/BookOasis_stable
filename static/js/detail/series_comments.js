export function mountSeriesComments(root, type, libraryId, bookId) {
  const anchor = root.querySelector('[data-summary]')?.parentElement
    || root.querySelector('.book-summary-wrap');
  if (!anchor) return;
  const t = key => i18n.t('detail.' + key);
  const section = document.createElement('section');
  section.className = 'series-comments';
  const title = document.createElement('h2');
  title.textContent = t('comments');
  const cards = document.createElement('div');
  cards.className = 'series-comments-cards';
  cards.tabIndex = 0;
  cards.setAttribute('aria-label', t('comments'));
  const nav = document.createElement('div');
  for (const [direction, label, text] of [[-1, '이전 댓글', '‹'], [1, '다음 댓글', '›']]) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn-toggle';
    button.textContent = text;
    button.setAttribute('aria-label', label);
    button.addEventListener('click', () => cards.scrollBy({left: direction * cards.clientWidth}));
    nav.append(button);
  }
  const form = document.createElement('form');
  form.hidden = true;
  const comment = document.createElement('textarea');
  comment.required = true;
  comment.maxLength = 2000;
  comment.setAttribute('aria-label', t('comments'));
  const rating = document.createElement('select');
  rating.required = true;
  rating.setAttribute('aria-label', t('comment_rating'));
  rating.add(new Option(t('comment_rating'), ''));
  for (let step = 10; step > 0; step--) rating.add(new Option('★ ' + step / 2, String(step / 2)));
  const submit = document.createElement('button');
  submit.className = 'btn-toggle active';
  submit.textContent = t('comment_post');
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  form.append(comment, rating, submit);
  section.append(title, cards, nav, form, status);
  anchor.after(section);
  const url = '/api/media/detail/comments?' + new URLSearchParams({type, library_id: libraryId, book_id: bookId});

  function render(result) {
    if (!section.isConnected) return;
    cards.replaceChildren();
    for (const item of result.comments) {
      const card = document.createElement('article');
      const profile = document.createElement('strong');
      profile.textContent = item.author || t('comment_author');
      const score = document.createElement('span');
      score.textContent = '★ ' + item.rating;
      const text = document.createElement('p');
      text.textContent = item.text;
      const avatar = document.createElement('img');
      avatar.className = 'series-comment-avatar';
      avatar.alt = '';
      avatar.loading = 'lazy';
      avatar.addEventListener('error', () => avatar.remove(), {once: true});
      avatar.src = '/api/account/community/profiles/' + encodeURIComponent(item.user_id) + '/avatar';
      card.append(avatar, profile, score, text);
      cards.append(card);
    }
    cards.hidden = nav.hidden = !cards.childElementCount;
    form.hidden = result.written;
  }

  let drag;
  cards.addEventListener('pointerdown', event => {
    if (event.button !== 0 || event.pointerType !== 'mouse') return;
    drag = {id: event.pointerId, x: event.clientX, scroll: cards.scrollLeft};
    cards.setPointerCapture(event.pointerId);
  });
  cards.addEventListener('pointermove', event => {
    if (drag?.id === event.pointerId) cards.scrollLeft = drag.scroll + drag.x - event.clientX;
  });
  cards.addEventListener('lostpointercapture', () => { drag = null; });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    status.textContent = '';
    try {
      const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({text: comment.value, rating: Number(rating.value)})});
      const result = await response.json();
      if (!response.ok || !result.success) status.textContent = result.error || t('comment_failed');
      else render(result);
    } catch {
      status.textContent = t('comment_failed');
    } finally {
      submit.disabled = false;
    }
  });
  fetch(url, {cache: 'no-store'}).then(async response => {
    if (response.status === 404) return section.remove();
    const result = await response.json();
    if (!response.ok || !result.success) throw new Error();
    render(result);
  }).catch(() => { status.textContent = t('comment_load_failed'); });
}
