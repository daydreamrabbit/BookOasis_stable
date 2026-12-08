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
  const form = document.createElement('form');
  form.hidden = true;
  form.className = 'series-comment-form';
  const comment = document.createElement('textarea');
  comment.required = true;
  comment.maxLength = 2000;
  comment.placeholder = t('comment_placeholder');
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
  const actions = document.createElement('div');
  actions.className = 'series-comment-actions';
  actions.append(rating, submit);
  form.append(comment, actions);
  section.append(title, cards, form, status);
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
      const header = document.createElement('header');
      header.append(avatar, profile, score);
      if (item.user_id === result.own_user_id) {
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'btn-toggle series-comment-delete';
        remove.textContent = i18n.t('common.delete');
        remove.addEventListener('click', async () => {
          if (remove.disabled || !confirm(t('comment_delete_confirm'))) return;
          remove.disabled = true;
          status.textContent = '';
          try {
            const response = await fetch(url, {method: 'DELETE'});
            const updated = await response.json();
            if (!response.ok || !updated.success) throw new Error(updated.error);
            form.reset();
            render(updated);
          } catch (error) {
            status.textContent = error.message || t('comment_delete_failed');
          } finally {
            remove.disabled = false;
          }
        });
        header.append(remove);
      }
      card.append(header, text);
      cards.append(card);
    }
    cards.hidden = !cards.childElementCount;
    form.hidden = result.written;
  }

  let drag;
  cards.addEventListener('pointerdown', event => {
    if (event.button !== 0 || event.pointerType !== 'mouse' || event.target.closest('button') || cards.scrollWidth <= cards.clientWidth) return;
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
