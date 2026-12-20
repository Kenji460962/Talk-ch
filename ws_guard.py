"""WebSocket の「接続の入口」と「接続後のメッセージ」を守る層(flood_guard.py と役割を分けてある)。

flood_guard.py  … 書き込み(POST)の中身と振る舞い。スレ用WebSocketの【同時接続数】(ws_acquire)もここ。
ws_guard.py     … 次の3つだけを担当する。flood_guard の同時接続数の上限とは重複しない。
  ① 再接続の頻度制限      : 切って繋いでを繰り返す接続を、会員/端末/IPの単位で絞る
  ② 接続後のメッセージ頻度 : 接続ごとのトークンバケット + 違反の積み上げ(ping連打・巨大メッセージ)
  ③ DM用WebSocketのIP単位の同時接続上限 (スレ用は flood_guard.ws_acquire が既に持っているので作らない)
既存の会員単位の上限(app.py の _dm_ws_acquire / DM_WS_PER_MEMBER_MAX)・端末単位の上限は、そのまま残る。

■ 「攻撃者の通信で正常ユーザーが巻き込まれない」ための設計
  ・IPは1人として数えない(学校・Webプロキシ・携帯回線は1つのIPを大勢が共有する)。
  ・ログイン会員は IPの枠を一切消費しない/IPの枠で止められない。会員は会員ID単位の枠だけで数える。
  ・過去に10秒以上ふつうに繋がっていた端末(cookie)は「実績あり」として、IPの枠から外す。
    → 使い捨てcookieを大量に作る攻撃者は実績が付かないので、IPの枠(未知の端末の分)だけを使い切る。
      実績のある普通の利用者はその影響を受けない。
  ・拒否された試行は記録しない(攻撃者が叩き続けても、正常な人の待ち時間が延びていかない)。
  ・違反のペナルティは「その会員/端末」にかかる。IP全体を止めるのは、そのIPから実績のない端末が
    短時間に大量に違反したときだけで、対象は「会員でも実績ありでもない接続」に限る。
  ・ペナルティは段階的(30秒→60秒→…最大10分)で、30分おとなしければ元に戻る。BANはしない(BANは既存機能)。
  ・拒否は接続前(accept前)に行う。DBやセッション参照より先に判定するので、攻撃時のコストが小さい。

状態はすべてメモリ上(単一worker前提。flood_guard と同じ)。件数の上限を持ち、メモリは有界。
"""
import ipaddress
import os
import re
import time
from collections import OrderedDict, deque

# =========================================================
# 設定値(環境変数で上書き可。まずはこのままでよい)
# =========================================================
def _env_num(name, default, cast=float):
    try:
        return cast(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# --- ① 再接続(接続試行)の頻度: (窓の秒数, 上限回数)。許可された試行だけ数える ---
CONNECT_MEMBER = (60.0, _env_num('WSG_CONNECT_MEMBER', 12, int))        # 会員1人あたり 1分に12回
CONNECT_TOKEN = (60.0, _env_num('WSG_CONNECT_TOKEN', 12, int))          # 端末(cookie)1台あたり 1分に12回
CONNECT_IP_UNKNOWN = (60.0, _env_num('WSG_CONNECT_IP_UNKNOWN', 120, int))  # IPごと・「実績のない端末」全員の合計(共有IPを考えて大きめ)
CONNECT_IP_ANON = (60.0, _env_num('WSG_CONNECT_IP_ANON', 30, int))      # IPごと・cookieなしの接続の合計(cookieは最初のアクセスで配られるので、持たないのは疑わしい)
# 繋いですぐ切る接続(3秒未満)を繰り返す端末
SHORT_LIVED_SECONDS = 3.0
SHORT_LIVED_LIMIT = (60.0, _env_num('WSG_SHORT_LIVED', 8, int))         # 1分に8回で段階ペナルティ
ESTABLISH_SECONDS = 10.0                                                # これ以上、違反なく繋がっていた端末は「実績あり」
ESTABLISHED_MAX = 50000                                                 # 実績あり端末の記憶件数(古いものから捨てる)
ESTABLISHED_TTL = 24 * 3600.0

# --- ③ DM用の同時接続: IPごと(会員は共有IPにも多くいるので大きめ) ---
DM_WS_PER_IP = _env_num('WSG_DM_PER_IP', 80, int)

# --- ② 接続後のメッセージ頻度(接続ごとのトークンバケット) ---
# クライアントは約25秒ごとに 'ping' を送るだけ。スリープ復帰で数通まとめて出ても通る余裕を持たせる。
MSG_BURST = _env_num('WSG_MSG_BURST', 6, int)             # 一度に受け付けられる通数
MSG_REFILL_PER_SEC = _env_num('WSG_MSG_REFILL', 0.25)     # 4秒に1通ずつ回復
MSG_MAX_LEN = 64                                          # 'ping' が正規。これを超える本文は不正(捨てて違反加点)
MSG_HARD_LEN = 1024                                       # これを超えたら即切断(巨大メッセージ)
VIOL_WINDOW = 60.0
VIOL_CLOSE_SCORE = 8                                      # 1分に8点で切断。バケット切れ=1点、長すぎる本文=3点
VIOL_WEIGHT_RATE, VIOL_WEIGHT_LONG = 1, 3

# --- 段階ペナルティ(会員/端末単位) ---
PENALTY_BASE, PENALTY_MAX, PENALTY_RESET = 30.0, 600.0, 1800.0

# --- IP単位の一時制限(実績のない端末の違反が、そのIPから大量に出たときだけ) ---
IP_VIOL_LIMIT = (60.0, _env_num('WSG_IP_VIOL', 15, int))
IP_PENALTY_SECONDS = 60.0

TRACK_MAX_KEYS = 30000
TRUSTED_IPS = {ip.strip() for ip in os.environ.get('WSG_TRUSTED_IPS', '').split(',') if ip.strip()}   # 監視ツール等。制限しない

_TOKEN_RE = re.compile(r'^[A-Za-z0-9._-]{8,100}$')


def _now() -> float:           # テストで差し替えられるように分けてある
    return time.monotonic()


# =========================================================
# 状態
# =========================================================
_connects = {}        # ('m',id)/('t',token)/('iu',ipk)/('ia',ipk) -> deque[時刻]
_short_lived = {}     # identity key -> deque[時刻]
_penalty = {}         # identity key -> [解除時刻, レベル, 最後の違反時刻]
_ip_viol = {}         # ipk -> deque[時刻]
_ip_penalty = {}      # ipk -> 解除時刻
_established = OrderedDict()   # token -> 失効時刻
_dm_ip = {}           # ipk -> DM接続数
_stats = {'admitted': 0, 'denied_connect': 0, 'denied_penalty': 0, 'denied_capacity': 0,
          'msg_dropped': 0, 'closed_violation': 0}
_last_prune = 0.0


# =========================================================
# 補助
# =========================================================
def ip_key(ip) -> str:
    """IPv6 は端末が /64 の中で自由にアドレスを変えられるので /64 単位にまとめる。"""
    if not ip:
        return 'unknown'
    try:
        a = ipaddress.ip_address(str(ip))
        if a.version == 6:
            return str(ipaddress.ip_network(f'{a}/64', strict=False))
        return str(a)
    except ValueError:
        return str(ip)[:64]


def valid_token(t) -> bool:
    return bool(t) and bool(_TOKEN_RE.match(t))


def _slide(dq, now, window):
    while dq and now - dq[0] > window:
        dq.popleft()


def _wait_for(dq, now, window, limit) -> int:
    """このdequeが上限に達していれば、空くまでの秒数(切り上げ)。空いていれば0。"""
    _slide(dq, now, window)
    if len(dq) >= limit:
        return max(1, int(window - (now - dq[0])) + 1)
    return 0


def _is_established(token, now) -> bool:
    exp = _established.get(token)
    if exp is None:
        return False
    if exp < now:
        _established.pop(token, None)
        return False
    return True


def _establish(token, now):
    _established[token] = now + ESTABLISHED_TTL
    _established.move_to_end(token)
    while len(_established) > ESTABLISHED_MAX:
        _established.popitem(last=False)


def _penalize(keys, now):
    """会員/端末に段階ペナルティ(30s→60s→…最大600s)。30分おとなしければレベルは戻る。"""
    for k in keys:
        cur = _penalty.get(k)
        level = 1
        if cur and now - cur[2] < PENALTY_RESET:
            level = min(cur[1] + 1, 6)
        dur = min(PENALTY_BASE * (2 ** (level - 1)), PENALTY_MAX)
        _penalty[k] = [now + dur, level, now]


def _penalty_wait(keys, now) -> int:
    w = 0
    for k in keys:
        cur = _penalty.get(k)
        if cur and cur[0] > now:
            w = max(w, int(cur[0] - now) + 1)
    return w


def _ip_violation(ipk, now):
    """実績のない接続の違反をIPごとに数える。たまった時だけ、そのIPの「未知の接続」を一時的に止める。"""
    dq = _ip_viol.setdefault(ipk, deque())
    _slide(dq, now, IP_VIOL_LIMIT[0])
    dq.append(now)
    if len(dq) >= IP_VIOL_LIMIT[1]:
        _ip_penalty[ipk] = now + IP_PENALTY_SECONDS
        print(f'[ws_guard] {ipk} から実績のない接続の違反が多発。{int(IP_PENALTY_SECONDS)}秒、未知の接続を止めます(会員・実績ある端末は影響なし)')
        dq.clear()


# =========================================================
# 入口: 接続してよいか
# =========================================================
class Ticket:
    """1本のWebSocket接続に対応する。切断時に必ず release() か cancel() を呼ぶ(二重に呼んでも安全)。"""
    __slots__ = ('scope', 'ipk', 'keys', 'member', 'token', 'known', 'bypass',
                 'start', '_tokens', '_tok_at', '_viol', 'violated', '_done', '_dm_counted')

    def __init__(self, scope, ipk, keys, member, token, known, bypass, now, dm_counted):
        self.scope, self.ipk, self.keys, self.member = scope, ipk, keys, member
        self.token, self.known, self.bypass = token, known, bypass
        self.start = now
        self._tokens = float(MSG_BURST)
        self._tok_at = now
        self._viol = deque()
        self.violated = False
        self._done = False
        self._dm_counted = dm_counted

    # ---- 接続後のメッセージ ----
    def on_message(self, length: int) -> str:
        """受信した1通を判定する。 'ok'=処理してよい / 'drop'=無視する / 'close'=切断すること。
        'close' のときは、会員/端末へのペナルティもここで記録済み。"""
        now = _now()
        hard_len = 4096 if self.scope == 'game' else MSG_HARD_LEN
        max_len = 2048 if self.scope == 'game' else MSG_MAX_LEN
        if length > hard_len:
            return self._violate(now, VIOL_CLOSE_SCORE, force=True)
        weight = 0
        if length > max_len:
            weight = VIOL_WEIGHT_LONG
        else:
            refill = 1.0 if self.scope == 'game' else MSG_REFILL_PER_SEC
            self._tokens = min(float(MSG_BURST), self._tokens + (now - self._tok_at) * refill)
            self._tok_at = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return 'ok'
            weight = VIOL_WEIGHT_RATE
        _stats['msg_dropped'] += 1
        return self._violate(now, weight)

    def _violate(self, now, weight, force=False) -> str:
        _slide(self._viol, now, VIOL_WINDOW)
        for _ in range(weight):
            self._viol.append(now)
        if force or len(self._viol) >= VIOL_CLOSE_SCORE:
            self.violated = True
            _stats['closed_violation'] += 1
            if not self.bypass:
                _penalize(self.keys, now)
                if not self.member and not self.known:
                    _ip_violation(self.ipk, now)
            return 'close'
        return 'drop'

    # ---- 後始末 ----
    def _free_dm(self):
        if self._dm_counted:
            n = _dm_ip.get(self.ipk, 0) - 1
            if n > 0:
                _dm_ip[self.ipk] = n
            else:
                _dm_ip.pop(self.ipk, None)
            self._dm_counted = False

    def cancel(self):
        """アプリ側の別の理由(BAN・未ログイン・他の上限)で接続しなかったとき。統計には影響させない。"""
        if self._done:
            return
        self._done = True
        self._free_dm()

    def release(self):
        """通常の切断。長く問題なく繋がっていた端末を「実績あり」にし、すぐ切る接続を繰り返す端末を絞る。"""
        if self._done:
            return
        self._done = True
        self._free_dm()
        if self.bypass:
            return
        now = _now()
        dur = now - self.start
        if dur >= ESTABLISH_SECONDS and not self.violated:
            if self.token and not self.member:
                _establish(self.token, now)
        elif dur < SHORT_LIVED_SECONDS and not self.violated:
            for k in self.keys:
                dq = _short_lived.setdefault(k, deque())
                _slide(dq, now, SHORT_LIVED_LIMIT[0])
                dq.append(now)
            if any(len(_short_lived.get(k, ())) >= SHORT_LIVED_LIMIT[1] for k in self.keys):
                _penalize(self.keys, now)
                for k in self.keys:
                    _short_lived.pop(k, None)
                if not self.member and not self.known:
                    _ip_violation(self.ipk, now)


class _Bypass(Ticket):
    pass


def admit(scope, ip, token=None, member_id=None):
    """接続を受け付けてよいか判定する(accept前に呼ぶ)。
    戻り値: (Ticket or None, 待ち秒数, 理由)。Ticket が None なら 1013 などで閉じる。
      scope: 'thread' / 'dm'
    スレ用の同時接続数の上限は flood_guard.ws_acquire の仕事なのでここでは見ない。"""
    now = _now()
    ipk = ip_key(ip)
    has_token = valid_token(token)
    if ip in TRUSTED_IPS:
        return Ticket(scope, ipk, [], bool(member_id), token if has_token else None, True, True, now, False), 0, ''
    _maybe_prune(now)

    # --- 誰として数えるか ---
    if member_id:
        keys = [('m', member_id)]
        known = True                                   # 会員はIPの枠を使わない/止められない
    elif has_token:
        keys = [('t', token)]
        known = _is_established(token, now)            # 実績のある端末もIPの枠から外す
    else:
        keys = [('a', ipk)]                            # cookieなし: IP単位の匿名枠(疑わしい接続)
        known = False

    # --- 段階ペナルティ(会員/端末単位) ---
    w = _penalty_wait(keys, now)
    if w:
        _stats['denied_penalty'] += 1
        return None, w, 'penalty'
    # --- IP単位の一時制限(会員・実績ある端末は対象外) ---
    if not known and _ip_penalty.get(ipk, 0) > now:
        _stats['denied_penalty'] += 1
        return None, int(_ip_penalty[ipk] - now) + 1, 'ip_penalty'

    # --- ① 再接続頻度(使う枠をすべて確認してから、まとめて記録する) ---
    buckets = []
    if member_id:
        buckets.append((('m', member_id), CONNECT_MEMBER))
    elif has_token:
        buckets.append((('t', token), CONNECT_TOKEN))
        if not known:
            buckets.append((('iu', ipk), CONNECT_IP_UNKNOWN))
    else:
        buckets.append((('ia', ipk), CONNECT_IP_ANON))
    wait = 0
    for bk, (window, limit) in buckets:
        wait = max(wait, _wait_for(_connects.setdefault(bk, deque()), now, window, limit))
    if wait:
        _stats['denied_connect'] += 1
        return None, wait, 'reconnect'

    # --- ③ DMのIP単位の同時接続(スレ用は flood_guard 側) ---
    dm_counted = False
    if scope == 'dm':
        if _dm_ip.get(ipk, 0) >= DM_WS_PER_IP:
            _stats['denied_capacity'] += 1
            return None, 5, 'ip_capacity'
        _dm_ip[ipk] = _dm_ip.get(ipk, 0) + 1
        dm_counted = True

    for bk, _lim in buckets:
        _connects[bk].append(now)
    _stats['admitted'] += 1
    return Ticket(scope, ipk, keys, bool(member_id), token if has_token else None, known, False, now, dm_counted), 0, ''


def snapshot() -> dict:
    now = _now()
    return {**_stats, 'penalized': sum(1 for v in _penalty.values() if v[0] > now),
            'ip_penalized': sum(1 for v in _ip_penalty.values() if v > now),
            'established_tokens': len(_established), 'dm_ips': len(_dm_ip)}


# =========================================================
# メモリ掃除(admit から1分に1回だけ走る)
# =========================================================
def _maybe_prune(now):
    global _last_prune
    if now - _last_prune < 60.0:
        return
    _last_prune = now
    for table, ttl in ((_connects, 70.0), (_short_lived, 70.0), (_ip_viol, 70.0)):
        for k in [k for k, dq in table.items() if not dq or now - dq[-1] > ttl]:
            table.pop(k, None)
    for k in [k for k, v in _penalty.items() if v[0] < now and now - v[2] > PENALTY_RESET]:
        _penalty.pop(k, None)
    for k in [k for k, t in _ip_penalty.items() if t < now]:
        _ip_penalty.pop(k, None)
    for k in [k for k, t in _established.items() if t < now]:
        _established.pop(k, None)
    for table in (_connects, _short_lived, _ip_viol, _penalty, _ip_penalty):
        if len(table) > TRACK_MAX_KEYS:
            for k in list(table)[:len(table) - TRACK_MAX_KEYS // 2]:    # 最後の砦: 古い(挿入順が先頭の)ものから半分まで捨てる
                table.pop(k, None)

