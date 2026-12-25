(() => {
    const dialog = document.getElementById('reply-ranking-dialog');
    const open = document.getElementById('reply-ranking-open');
    if (!dialog || !open) return;
    const list = document.getElementById('reply-ranking-list');
    const status = document.getElementById('reply-ranking-status');
    const me = document.getElementById('reply-ranking-me');
    const tabs = [...dialog.querySelectorAll('[data-period]')];
    let sequence = 0;
    let controller;
    function row(item) {
        const li = document.createElement('li');
        li.className = 'rr-row';
        const rank = document.createElement('span');
        rank.className = 'rr-rank';
        rank.textContent = ({1:'🥇', 2:'🥈', 3:'🥉'})[item.rank] || item.rank + '位';
        li.append(rank);
        if (item.icon_path) {
            try {
                const url = new URL(item.icon_path, location.origin);
                if (url.protocol === 'https:' || url.origin === location.origin) {
                    const img = document.createElement('img');
                    img.src = url.href;
                    img.alt = '';
                    img.loading = 'lazy';
                    li.append(img);
                }
            } catch (_) { /* Invalid icon URL. */ }
        }
        const name = document.createElement('span');
        name.className = 'rr-name';
        name.textContent = item.username;
        const count = document.createElement('span');
        count.textContent = item.reply_count + 'レス';
        li.append(name, count);
        return li;
    }
    async function load(period) {
        const current = ++sequence;
        if (controller) controller.abort();
        controller = new AbortController();
        tabs.forEach(t => t.setAttribute('aria-pressed', String(t.dataset.period === period)));
        list.replaceChildren();
        me.textContent = '';
        status.textContent = '読み込み中…';
        try {
            const res = await fetch('/api/reply-ranking?period=' + encodeURIComponent(period),
                {signal: controller.signal, cache: 'no-store'});
            if (!res.ok) throw new Error('request failed');
            const data = await res.json();
            if (current !== sequence) return;
            if (!data.success || !Array.isArray(data.items)) throw new Error('invalid response');
            list.replaceChildren(...data.items.map(row));
            status.textContent = data.items.length ? '' : '集計対象のレスはありません。';
            if (data.me) me.textContent = '自分の順位 ' + data.me.rank + '位 · ' + data.me.reply_count + 'レス';
        } catch (err) {
            if (current !== sequence || err.name === 'AbortError') return;
            status.textContent = 'ランキングを取得できませんでした。時間をおいて再度お試しください。';
        }
    }
    open.addEventListener('click', () => { dialog.showModal(); load('all'); });
    document.getElementById('reply-ranking-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => { ++sequence; if (controller) controller.abort(); });
    tabs.forEach(t => t.addEventListener('click', () => load(t.dataset.period)));
})();
