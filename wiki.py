"""talk-ch Wiki。閲覧は誰でも、編集は運営と承認された会員のみ。"""
import asyncio
import base64
import html
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from markupsafe import Markup

router = APIRouter()
_q = _templates = _public_id = None
_lock = asyncio.Lock()   # workerは1つなので、これで同時保存を防げる

STAFF_ROLES = ('admin', 'sub_admin', 'pr', 'proposal', 'log', 'patrol', 'dev')
APPROVER_ROLES = STAFF_ROLES   # 申請を承認できる役職。管理者だけにするなら ('admin',)
BAD_TITLE = re.compile(r'[\[\]#?/\\<>|{}\x00-\x1f]')
# プロフィールへのリンク: ["profile"|アカウント名](iPadの “ ” でも使える)
PROFILE = re.compile(r'\[["“”]profile["“”]\|([^\[\]|\n]+)\]')
TOKEN = re.compile(r'\[\[([^\[\]|\n]+)(?:\|([^\[\]\n]+))?\]\]|(https?://[^\s<>"\'\[\]|]+)|' + PROFILE.pattern
                   # [[["profile"|アカウント名]|表示する言葉]]
                   + r'|\[\[' + PROFILE.pattern + r'(?:\|([^\[\]\n]+))?\]\]')

# 見出しの目次用: 表示する言葉だけを残す
PROFILE_LABEL = re.compile(r'\[\[' + PROFILE.pattern.replace('(', '(?:', 1) + r'\|([^\[\]\n]+)\]\]')

CAT = re.compile(r'\[\[(?:カテゴリ|Category)[:：]([^\[\]|\n]+)\]\]\n?')

# 画像: [[画像:番号|大きさ|位置|説明]]
IMG = re.compile(r'\[\[(?:画像|Image)[:：]\s*([0-9]{1,12})\s*(?:\|([^\[\]\n]*))?\]\]')
IMG_MAX_BYTES = 2 * 1024 * 1024   # 1枚の上限
IMG_PER_DAY = 30                  # 1人が1日に追加できる枚数
IMG_SIZES = {'小': '200px', '中': '320px', '大': '480px', '最大': '100%'}
IMG_POSITIONS = {'左': 'left', '右': 'right', '中央': 'center'}


def split_cats(body):
    names = list(dict.fromkeys(n.strip() for n in CAT.findall(body) if n.strip()))
    return CAT.sub('', body).rstrip(), names


def _valid(name, limit=60):
    return 0 < len(name) <= limit and name not in ('.', '..') and not BAD_TITLE.search(name)


def _url(title):
    return '/wiki/p/' + quote(title, safe='')


def init(execute_query, templates, get_public_id):
    global _q, _templates, _public_id
    _q, _templates, _public_id = execute_query, templates, get_public_id


async def ensure_tables():
    # 主キーで「1記事につき1人1回」を保証する
    await _q("CREATE TABLE IF NOT EXISTS wiki_likes (page_id INTEGER NOT NULL, public_id TEXT NOT NULL, "
             "created_at TEXT NOT NULL, PRIMARY KEY (page_id, public_id))")
    await _q("CREATE TABLE IF NOT EXISTS wiki_pages (id INTEGER PRIMARY KEY AUTOINCREMENT, "
             "title TEXT NOT NULL UNIQUE, deleted INTEGER NOT NULL DEFAULT 0)")
    await _q("CREATE TABLE IF NOT EXISTS wiki_revisions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
             "page_id INTEGER NOT NULL, body TEXT NOT NULL, summary TEXT, username TEXT, created_at TEXT NOT NULL, "
             "editor_public_id TEXT, added_chars INTEGER NOT NULL DEFAULT 0)")
    # Existing revisions have no reliable user ID; leave them unattributed instead of guessing by username.
    revision_columns = {row['name'] for row in await _q("PRAGMA table_info(wiki_revisions)")}
    if 'editor_public_id' not in revision_columns:
        await _q("ALTER TABLE wiki_revisions ADD COLUMN editor_public_id TEXT")
    if 'added_chars' not in revision_columns:
        await _q("ALTER TABLE wiki_revisions ADD COLUMN added_chars INTEGER NOT NULL DEFAULT 0")
    await _q("CREATE INDEX IF NOT EXISTS idx_wiki_rev ON wiki_revisions(page_id, id)")
    await _q("CREATE INDEX IF NOT EXISTS idx_wiki_revisions_editor ON wiki_revisions(editor_public_id)")
    await _q("CREATE TABLE IF NOT EXISTS wiki_redirects (old_title TEXT PRIMARY KEY, page_id INTEGER NOT NULL)")
    await _q("CREATE TABLE IF NOT EXISTS wiki_editors (public_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
             "reason TEXT, decided_by TEXT, updated_at TEXT NOT NULL)")
    # 画像はDBに保存する(サーバーの再デプロイでファイルが消えないように)
    await _q("CREATE TABLE IF NOT EXISTS wiki_images (id INTEGER PRIMARY KEY AUTOINCREMENT, "
             "mime TEXT NOT NULL, data TEXT NOT NULL, username TEXT, uploader_public_id TEXT, created_at TEXT NOT NULL)")


def _now():
    return datetime.now(timezone(timedelta(hours=9))).strftime('%Y-%m-%d %H:%M')


async def _me(request):
    me = dict(pid=None, name='', status=None, staff=False, approver=False, can_edit=False, pending=0)
    if not request.session.get('member_id'):
        return me
    pid = await _public_id(request)
    rows = await _q("SELECT u.username, w.status FROM users u LEFT JOIN wiki_editors w "
                    "ON w.public_id = u.public_id WHERE u.id = ? AND u.public_id = ?",
                    [request.session.get('member_id'), pid])
    if not rows:
        return me
    role = request.session.get('staff_role')
    me.update(pid=pid, name=rows[0]['username'], status=rows[0]['status'],
              staff=role in STAFF_ROLES, approver=role in APPROVER_ROLES)
    me['can_edit'] = me['staff'] or me['status'] == 'approved'
    if me['approver']:
        res = await _q("SELECT COUNT(*) AS n FROM wiki_editors WHERE status = 'pending'")
        me['pending'] = res[0]['n'] if res else 0
    return me


def _image(number, options):
    """optionsはエスケープ済みの「大きさ|位置|枠なし|説明」。順番は自由。"""
    width, pos, classes, caption = IMG_SIZES['中'], '', [], []
    for raw in html.unescape(options or '').split('|'):
        word = raw.strip()
        size = re.fullmatch(r'([0-9]{1,4})\s*(px|%)?', word)
        if word in IMG_SIZES:
            width = IMG_SIZES[word]
        elif size:
            unit = size[2] or 'px'
            low, high = (5, 100) if unit == '%' else (20, 1000)
            width = f'{min(max(int(size[1]), low), high)}{unit}'
        elif word in IMG_POSITIONS:
            pos = IMG_POSITIONS[word]
        elif word == '枠なし':
            classes.append('plain')
        elif word == '回り込みなし':
            classes.append('nowrap')
        elif word:
            caption.append(word)
    text = html.escape('|'.join(caption), quote=True)
    cls = ' '.join(['wimg', pos or 'left-block', *classes])
    cap = f'<span class="cap">{text}</span>' if text else ''
    return (f'<span class="{cls}" style="width:{width}">'
            f'<a href="/wiki/img/{number}" target="_blank">'
            f'<img src="/wiki/img/{number}" alt="{text}" loading="lazy"></a>{cap}</span>')

# 取り消し線: -文字-。日付・電話番号・英単語のハイフンは対象外。HTMLタグの中は飛ばす
STRIKE = re.compile(r'(<a [^>]*>https?://[^<]*</a>|<[^>]*>)|(?<![A-Za-z0-9\-])-(?![\s\-])((?:<(?!br>)[^>]*>|[^<])+?)(?<![\s\-])-(?![A-Za-z0-9\-])')


def _strike(m):
    return m[1] or f'<s>{m[2]}</s>'


def _inline(text, titles, users):
    def link(m):
        image = IMG.fullmatch(m[0])
        if image:
            return _image(image[1], image[2])
        if m[4] is not None or m[5] is not None:   # ["profile"|アカウント名]
            name = html.unescape(m[4] or m[5]).strip()
            label = m[6] or html.escape(name, quote=False)
            if name not in users:   # 存在しないアカウントはリンクにしない
                return label
            return f'<a href="/profile/{quote(users[name], safe="")}">{label}</a>'
        raw_target = m[3] or m[1]
        target = html.unescape(raw_target).strip()
        try:
            parsed = urlsplit(target)
            is_external = (
                parsed.scheme.lower() in ('http', 'https')
                and bool(parsed.hostname)
                and not parsed.username
                and not parsed.password
                and not any(ord(char) < 0x20 or char == '\\' for char in target)
            )
        except ValueError:
            is_external = False
        if is_external:
            label = m[3] or m[2] or m[1]
            href = html.escape(target, quote=True)
            return f'<a href="{href}" target="_blank" rel="noopener noreferrer nofollow">{label}</a>'
        if m[3]:
            return m[3]
        name = html.unescape(m[1]).strip()
        new = '' if name in titles else ' class="new"'
        return f'<a href="/wiki/p/{quote(name, safe="")}"{new}>{m[2] or m[1]}</a>'
    text = TOKEN.sub(link, html.escape(text, quote=False))   # 先にエスケープしてから記法を変換
    text = re.sub(r"'''(.+?)'''", r'<b>\1</b>', text)
    text = re.sub(r"''(.+?)''", r'<i>\1</i>', text)
    return STRIKE.sub(_strike, text)


def render(body, titles, users=None):
    users = users or {}
    out, toc, buf, tag = [], [], [], None

    def flush():
        if buf:
            if tag == 'p':
                out.append('<p>' + '<br>'.join(buf) + '</p>')
            else:
                out.append(f'<{tag}>' + ''.join(f'<li>{x}</li>' for x in buf) + f'</{tag}>')
            buf.clear()

    for line in CAT.sub('', body).split('\n'):
        h = re.match(r'^(={2,3})\s*(.+?)\s*\1\s*$', line)
        if IMG.fullmatch(line.strip()):   # 画像だけの行は、段落に入れず単独で置く
            flush()
            out.append(_inline(line.strip(), titles, users))
            continue
        if h or not line.strip():
            flush()
            if h:
                level, anchor = len(h[1]), f's{len(toc) + 1}'
                toc.append((level, anchor, re.sub(r"\[\[(?:[^\]|]*\|)?|\]\]|'{2,}", '', STRIKE.sub(lambda m: m[1] or m[2], PROFILE.sub(r'\1', PROFILE_LABEL.sub(r'\1', IMG.sub('', h[2])))))))
                out.append(f'<h{level} id="{anchor}">{_inline(h[2], titles, users)}</h{level}>')
            continue
        kind = 'ul' if line.startswith('*') else 'ol' if line.startswith('#') else 'p'
        if kind != tag:
            flush()
            tag = kind
        buf.append(_inline(line if kind == 'p' else line[1:].strip(), titles, users))
    flush()
    return Markup(''.join(out)), toc


async def _titles():
    return {r['title'] for r in await _q("SELECT title FROM wiki_pages WHERE deleted = 0 UNION SELECT d.old_title FROM wiki_redirects d "
                                      "JOIN wiki_pages p ON p.id = d.page_id WHERE p.deleted = 0")}


async def _profile_ids(body):
    """本文の ["profile"|名前] に出てくるアカウントの {名前: public_id}。"""
    names = list(dict.fromkeys(n.strip() for n in PROFILE.findall(body)))
    users = {}
    for i in range(0, len(names), 90):   # DBのパラメータ数の上限に合わせて分割
        part = names[i:i + 90]
        rows = await _q(f"SELECT username, public_id FROM users WHERE username IN ({','.join('?' * len(part))})", part)
        users.update({r['username']: r['public_id'] for r in rows if r['public_id']})
    return users


async def _categories():
    rows = await _q("SELECT p.title, r.body FROM wiki_pages p JOIN wiki_revisions r ON r.id = "
                    "(SELECT MAX(id) FROM wiki_revisions WHERE page_id = p.id) WHERE p.deleted = 0 ORDER BY p.title")
    cats = {}
    for row in rows:
        for name in split_cats(row['body'])[1]:
            cats.setdefault(name, []).append(row['title'])
    return cats


async def _latest(title):
    rows = await _q("SELECT p.id AS pid, r.id AS rev, r.body, r.username, r.created_at FROM wiki_pages p "
                    "JOIN wiki_revisions r ON r.page_id = p.id WHERE p.title = ? AND p.deleted = 0 "
                    "ORDER BY r.id DESC LIMIT 1", [title])
    return rows[0] if rows else None


async def profile_badges(public_id, role=None):
    """Public Wiki badges and attributed contribution totals for a profile."""
    editor_rows, stats_rows = await asyncio.gather(
        _q("SELECT status FROM wiki_editors WHERE public_id = ?", [public_id]),
        _q("SELECT COUNT(*) AS edit_count, COALESCE(SUM(added_chars), 0) AS added_chars "
           "FROM wiki_revisions WHERE editor_public_id = ?", [public_id]),
    )
    stats = stats_rows[0] if stats_rows else {'edit_count': 0, 'added_chars': 0}
    edit_count = int(stats.get('edit_count') or 0)
    added_chars = int(stats.get('added_chars') or 0)
    editor = role in STAFF_ROLES or any(row.get('status') == 'approved' for row in (editor_rows or []))
    badges = []
    if editor:
        badges.append({'key': 'wiki-editor', 'label': 'Wiki編集者', 'title': 'Wiki編集者として活動できます'})
    for threshold in (10, 50, 100):
        if edit_count >= threshold:
            badges.append({'key': f'wiki-edits-{threshold}', 'label': f'Wiki編集 {threshold}回',
                           'title': f'保存したWiki編集が{threshold}回以上'})
    for threshold in (500, 2000, 10000):
        if added_chars >= threshold:
            badges.append({'key': f'wiki-added-{threshold}', 'label': f'Wiki加筆 {threshold:,}字',
                           'title': f'Wiki本文の純増が{threshold:,}字以上'})
    return {'badges': badges, 'edit_count': edit_count, 'added_chars': added_chars}


def _page(request, view, me, **ctx):
    return _templates.TemplateResponse(request, 'wiki.html', {'view': view, 'me': me, **ctx})


def _go(url):
    return RedirectResponse(url, status_code=303)


@router.get('/wiki')
async def index(request: Request, q: str = ''):
    q = q.strip()[:60]
    pages = await _q(
        "SELECT p.title FROM wiki_pages p WHERE p.deleted = 0 AND (? = '' OR instr(lower(p.title), lower(?)) "
        "OR instr(lower((SELECT body FROM wiki_revisions WHERE page_id = p.id ORDER BY id DESC LIMIT 1)), lower(?))) "
        "ORDER BY p.title LIMIT 500", [q, q, q])
    recent = await _q("SELECT p.title, r.username, r.summary, r.created_at FROM wiki_revisions r "
                      "JOIN wiki_pages p ON p.id = r.page_id WHERE p.deleted = 0 ORDER BY r.id DESC LIMIT 10")
    return _page(request, 'index', await _me(request), q=q, pages=pages, recent=recent,
                 cats=await _categories())


@router.get('/wiki/random')
async def random_page():
    rows = await _q("SELECT title FROM wiki_pages WHERE deleted = 0 ORDER BY RANDOM() LIMIT 1")
    return _go('/wiki/p/' + quote(rows[0]['title'], safe='') if rows else '/wiki')


@router.get('/wiki/p/{title}')
async def article(request: Request, title: str, rev: int = 0, err: int = 0):
    me = await _me(request)
    page = await _latest(title)
    if not page:
        moved = await _q("SELECT p.title FROM wiki_redirects d JOIN wiki_pages p ON p.id = d.page_id "
                         "WHERE d.old_title = ? AND p.deleted = 0", [title])
        if moved:
            return _go(_url(moved[0]['title']))
        return _page(request, 'missing', me, title=title)
    if rev and rev != page['rev']:
        old = await _q("SELECT id AS rev, body, username, created_at FROM wiki_revisions "
                       "WHERE id = ? AND page_id = ?", [rev, page['pid']])
        if old:
            page = {**page, **old[0], 'old': True}
    body, toc = render(page['body'], await _titles(), await _profile_ids(page['body']))
    like = (await _likes(page['pid'], me['pid']))
    return _page(request, 'article', me, like=like, title=title, page=page, body=body, toc=toc,
                 cats=split_cats(page['body'])[1], err=err)


@router.get('/wiki/history/{title}')
async def history(request: Request, title: str):
    revs = await _q("SELECT r.id, r.username, r.summary, r.created_at, length(r.body) AS size "
                    "FROM wiki_revisions r JOIN wiki_pages p ON p.id = r.page_id "
                    "WHERE p.title = ? AND p.deleted = 0 ORDER BY r.id DESC LIMIT 200", [title])
    return _page(request, 'history', await _me(request), title=title, revs=revs)


@router.get('/wiki/edit')
async def edit_form(request: Request, title: str = '', rev: int = 0):
    me = await _me(request)
    if not me['can_edit']:
        return _go('/wiki/apply')
    page = await _latest(title) if title else None
    text, summary = page['body'] if page else '', ''
    if page and rev:
        old = await _q("SELECT body FROM wiki_revisions WHERE id = ? AND page_id = ?", [rev, page['pid']])
        if old:
            text, summary = old[0]['body'], '過去の版に差し戻し'
    text, names = split_cats(text)
    return _page(request, 'edit', me, title=title, text=text, cats='、'.join(names), summary=summary,
                 base=page['rev'] if page else 0)


@router.post('/wiki/edit')
async def edit_save(request: Request):
    me = await _me(request)
    if not me['can_edit']:
        return _go('/wiki/apply')
    f = await request.form()
    title = str(f.get('title', '')).strip()
    text = str(f.get('body', '')).replace('\r\n', '\n')
    summary = str(f.get('summary', '')).strip()[:100]
    base = str(f.get('base', ''))
    base = int(base) if base.isdecimal() else 0
    error, preview = '', None
    text, in_body = split_cats(text)
    typed = [c.strip() for c in re.split(r'[、,，]', str(f.get('cats', ''))) if c.strip()]
    names = list(dict.fromkeys(typed + in_body))
    if not _valid(title):
        error = '記事名は60文字以内で、[ ] # ? / \\ < > | { } は使えません。'
    elif not text.strip() or len(text) > 30000:
        error = '本文は1〜30000文字で入力してください。'
    elif len(names) > 10 or not all(_valid(c, 30) for c in names):
        error = 'カテゴリは10個まで、各30文字以内で、[ ] # ? / \\ < > | { } は使えません。'
    elif f.get('action') == 'preview':
        preview = render(text, await _titles(), await _profile_ids(text))[0]
    else:
        async with _lock:
            found = await _q("SELECT id, deleted FROM wiki_pages WHERE title = ?", [title])
            page = await _latest(title)
            if found and found[0]['deleted'] and not me['staff']:
                error = 'この記事は削除されています。作り直せるのは運営だけです。'
            elif base and not page:
                error = 'この記事は名前が変更されたか、削除されました。本文を控えて、記事を開き直してください。'
            elif (page['rev'] if page else 0) != base:
                error = '同じ記事が先に更新されています。最新の内容を別タブで確認して取り込んでから、もう一度保存してください。'
                base = page['rev'] if page else 0
            else:
                old_text = split_cats(page['body'])[0] if page else ''
                added_chars = max(0, len(IMG.sub('', text)) - len(IMG.sub('', old_text)))
                if not found:
                    await _q("INSERT INTO wiki_pages (title) VALUES (?)", [title])
                    found = await _q("SELECT id FROM wiki_pages WHERE title = ?", [title])
                await _q("INSERT INTO wiki_revisions (page_id, body, summary, username, created_at, "
                         "editor_public_id, added_chars) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         [found[0]['id'], text + ''.join(f'\n[[カテゴリ:{c}]]' for c in names), summary, me['name'], _now(),
                          me['pid'], added_chars])
                await _q("UPDATE wiki_pages SET deleted = 0 WHERE id = ?", [found[0]['id']])
                return _go('/wiki/p/' + quote(title, safe=''))
    return _page(request, 'edit', me, title=title, text=text, cats='、'.join(names), summary=summary, base=base,
                 error=error, preview=preview)


@router.post('/wiki/delete')
async def delete(request: Request):
    if (await _me(request))['staff']:
        f = await request.form()
        await _q("UPDATE wiki_pages SET deleted = 1 WHERE title = ?", [str(f.get('title', ''))])
    return _go('/wiki')


@router.get('/wiki/apply')
async def apply_form(request: Request):
    return _page(request, 'apply', await _me(request))


@router.post('/wiki/apply')
async def apply_send(request: Request):
    me = await _me(request)
    reason = str((await request.form()).get('reason', '')).strip()[:500]
    if me['pid'] and reason and not me['can_edit'] and me['status'] != 'pending':
        await _q("INSERT INTO wiki_editors (public_id, status, reason, updated_at) VALUES (?, 'pending', ?, ?) "
                 "ON CONFLICT(public_id) DO UPDATE SET status = 'pending', reason = excluded.reason, "
                 "updated_at = excluded.updated_at", [me['pid'], reason, _now()])
    return _go('/wiki/apply')


@router.get('/wiki/requests')
async def requests_list(request: Request):
    me = await _me(request)
    if not me['approver']:
        return _go('/wiki')
    rows = await _q("SELECT w.public_id, w.status, w.reason, w.decided_by, w.updated_at, u.username "
                    "FROM wiki_editors w JOIN users u ON u.public_id = w.public_id "
                    "WHERE w.status IN ('pending', 'approved') ORDER BY w.status DESC, w.updated_at DESC")
    return _page(request, 'requests', me, rows=rows)


@router.post('/wiki/requests')
async def requests_decide(request: Request):
    me = await _me(request)
    if me['approver']:
        f = await request.form()
        status = 'approved' if f.get('decision') == 'approve' else 'rejected'
        await _q("UPDATE wiki_editors SET status = ?, decided_by = ?, updated_at = ? WHERE public_id = ?",
                 [status, me['name'], _now(), str(f.get('pid', ''))])
    return _go('/wiki/requests')


@router.get('/wiki/category/{name}')
async def category(request: Request, name: str):
    return _page(request, 'category', await _me(request), title='カテゴリ: ' + name, category=name,
                 names=(await _categories()).get(name, []))


@router.post('/wiki/rename')
async def rename(request: Request):
    me = await _me(request)
    if not me['staff']:
        return _go('/wiki')
    f = await request.form()
    old, new = str(f.get('title', '')), str(f.get('new', '')).strip()
    async with _lock:
        page = await _latest(old)
        if not page:
            return _go('/wiki')
        if new == old:
            return _go(_url(old))
        if not _valid(new) or await _q("SELECT id FROM wiki_pages WHERE title = ?", [new]):
            return _go(_url(old) + '?err=1')
        await _q("UPDATE wiki_pages SET title = ? WHERE id = ?", [new, page['pid']])
        await _q("DELETE FROM wiki_redirects WHERE old_title = ?", [new])
        await _q("INSERT OR REPLACE INTO wiki_redirects (old_title, page_id) VALUES (?, ?)", [old, page['pid']])
        await _q("INSERT INTO wiki_revisions (page_id, body, summary, username, created_at) VALUES (?, ?, ?, ?, ?)",
                 [page['pid'], page['body'], f'記事名を「{old}」から「{new}」に変更', me['name'], _now()])
    return _go(_url(new))


def _image_type(data):
    """ファイル名ではなく中身で判定する。SVGは受け付けない。"""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


@router.post('/wiki/image/upload')
async def image_upload(request: Request):
    me = await _me(request)

    def fail(message, status=400):
        return JSONResponse({'error': message}, status_code=status)

    if not me['can_edit']:
        return fail('画像を追加する権限がありません。', 403)
    upload = (await request.form()).get('file')
    if not hasattr(upload, 'read'):
        return fail('画像を選んでください。')
    data = await upload.read(IMG_MAX_BYTES + 1)
    if len(data) > IMG_MAX_BYTES:
        return fail('画像は2MBまでです。')
    mime = _image_type(data)
    if not mime:
        return fail('使えるのは JPEG・PNG・GIF・WebP です。')
    async with _lock:
        used = await _q("SELECT COUNT(*) AS n FROM wiki_images WHERE uploader_public_id = ? AND created_at >= ?",
                        [me['pid'], _now()[:10]])
        if used and used[0]['n'] >= IMG_PER_DAY:
            return fail(f'画像の追加は1日{IMG_PER_DAY}枚までです。', 429)
        await _q("INSERT INTO wiki_images (mime, data, username, uploader_public_id, created_at) "
                 "VALUES (?, ?, ?, ?, ?)",
                 [mime, base64.b64encode(data).decode('ascii'), me['name'], me['pid'], _now()])
        row = await _q("SELECT MAX(id) AS id FROM wiki_images WHERE uploader_public_id = ?", [me['pid']])
    return JSONResponse({'id': row[0]['id']})


@router.get('/wiki/img/{image_id}')
async def image_file(image_id: int):
    rows = await _q("SELECT mime, data FROM wiki_images WHERE id = ?", [image_id])
    if not rows:
        return Response(status_code=404)
    return Response(base64.b64decode(rows[0]['data']), media_type=rows[0]['mime'],
                    headers={'Cache-Control': 'public, max-age=3600', 'X-Content-Type-Options': 'nosniff'})


@router.get('/wiki/images')
async def image_list(request: Request):
    me = await _me(request)
    if not me['can_edit']:
        return _go('/wiki/apply')
    rows = await _q("SELECT id, username, created_at FROM wiki_images ORDER BY id DESC LIMIT 100")
    return _page(request, 'images', me, rows=rows)


@router.post('/wiki/image/delete')
async def image_delete(request: Request):
    if (await _me(request))['staff']:
        image_id = str((await request.form()).get('id', ''))
        if image_id.isdecimal():
            await _q("DELETE FROM wiki_images WHERE id = ?", [int(image_id)])
    return _go('/wiki/images')


@router.post('/wiki/category/delete')
async def category_delete(request: Request):
    """全記事からそのカテゴリを外す。記事は残り、各記事の履歴にも記録する。"""
    me = await _me(request)
    if not me['staff']:
        return _go('/wiki')
    name = str((await request.form()).get('name', ''))
    async with _lock:
        for title in (await _categories()).get(name, []):
            page = await _latest(title)
            if not page:
                continue
            text, names = split_cats(page['body'])
            body = text + ''.join(f'\n[[カテゴリ:{c}]]' for c in names if c != name)
            await _q("INSERT INTO wiki_revisions (page_id, body, summary, username, created_at) VALUES (?, ?, ?, ?, ?)",
                     [page['pid'], body, f'カテゴリ「{name}」を削除', me['name'], _now()])
    return _go('/wiki')


async def _likes(page_id, public_id):
    rows = await _q("SELECT COUNT(*) AS n, COALESCE(SUM(public_id = ?), 0) AS mine FROM wiki_likes "
                    "WHERE page_id = ?", [public_id or '', page_id])
    return {'count': rows[0]['n'], 'mine': bool(rows[0]['mine'])}


@router.post('/wiki/like')
async def like_article(request: Request):
    me = await _me(request)
    title = str((await request.form()).get('title', ''))
    wants_json = 'application/json' in request.headers.get('accept', '')
    if not me['pid']:
        return JSONResponse({'error': 'ログインが必要です。'}, status_code=401) if wants_json else _go('/login')
    page = await _latest(title)
    if not page:
        return JSONResponse({'error': '記事がありません。'}, status_code=404) if wants_json else _go('/wiki')
    # 押してあれば取り消し、なければ追加する
    async with _lock:
        if (await _likes(page['pid'], me['pid']))['mine']:
            await _q("DELETE FROM wiki_likes WHERE page_id = ? AND public_id = ?", [page['pid'], me['pid']])
        else:
            await _q("INSERT OR IGNORE INTO wiki_likes (page_id, public_id, created_at) VALUES (?, ?, ?)",
                     [page['pid'], me['pid'], _now()])
    if wants_json:
        return JSONResponse(await _likes(page['pid'], me['pid']))
    return _go(_url(title))
