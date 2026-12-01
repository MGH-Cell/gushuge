# -*- coding: utf-8 -*-
"""古书阁 · 轻后端（仅 Python 标准库 + pymysql）
启动：python server.py  （端口 5500，同时服务静态文件与 API）
数据：MySQL student 库为用户/登录/答题权威存储（db.py，连接池+事务）；
      data/dh.json 兜底降级存储 + 社区/积分数据（token 与 MySQL 侧双向同步）
"""
import json, os, re, hashlib, secrets, threading, time
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

import db as db_mod

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, 'data')
DATA_FILE = os.path.join(DATA_DIR, 'dh.json')
LOCK = threading.Lock()

def load_db():
    try:
        with open(DATA_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {'users': {}, 'sessions': {}, 'events': {}, 'blobs': {}}

def save_db(db):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = DATA_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(db, f, ensure_ascii=False)
    os.replace(tmp, DATA_FILE)

def hash_pw(pw, salt):
    return hashlib.sha256((salt + ':' + pw).encode('utf-8')).hexdigest()

TTL_SECONDS = db_mod.TOKEN_TTL_DAYS * 86400
# 师者名单：优先读 data/dh.json 的 teachers；也可用 GUSHU_TEACHERS=甲,乙 注入（不默认放行任何用户名）
ENV_TEACHERS = {x.strip() for x in os.environ.get('GUSHU_TEACHERS', '').split(',') if x.strip()}

def session_owner(rec):
    """兼容旧版 sessions[token]=用户名 与新版 sessions[token]={u,exp}"""
    if isinstance(rec, dict):
        return rec.get('u')
    return rec if isinstance(rec, str) else None

def lookup_session(db, token):
    """解析文件会话；返回 (用户名, 是否需要回写)。过期/禁用会话会被顺带清除。"""
    if not token:
        return None, False
    sessions = db.setdefault('sessions', {})
    rec = sessions.get(token)
    if rec is None:
        return None, False
    u = session_owner(rec)
    if not u:
        sessions.pop(token, None)
        return None, True
    now = time.time()
    if isinstance(rec, dict):
        try:
            exp = float(rec.get('exp') or 0)
        except (TypeError, ValueError):
            exp = 0
    else:
        exp = 0
    if exp and exp <= now:
        sessions.pop(token, None)
        return None, True
    urec = db.get('users', {}).get(u)
    if isinstance(urec, dict) and urec.get('disabled'):
        sessions.pop(token, None)
        return None, True
    if not exp:
        # 旧版永久会话迁移为 7 天有效，兼顾老用户与安全
        sessions[token] = {'u': u, 'exp': now + TTL_SECONDS}
        return u, True
    return u, False

# 学分 = 完卷*100 + 完美卷*50 + 百题答对*5 + 错题掌握*8（按快照 gushi_v1 实时计算）
def calc_score(blob):
    try:
        p = blob.get('p', {})
        done = perfect = 0
        for pid, o in p.items():
            if not isinstance(o, dict):
                continue
            if o.get('done') or o.get('clear'):
                done += 1
                ex = o.get('exam') or {}
                if ex.get('perfect'):
                    perfect += 1
        b = blob.get('btf') or {}
        btf_right = len(b.get('answered') or [])
        btf_mastered = len(b.get('mastered') or [])
        return done * 100 + perfect * 50 + btf_right * 5 + btf_mastered * 8, \
               {'done': done, 'perfect': perfect, 'btfRight': btf_right, 'btfMastered': btf_mastered}
    except Exception:
        return 0, {'done': 0, 'perfect': 0, 'btfRight': 0, 'btfMastered': 0}

def user_score(db, u):
    return calc_score(db.get('blobs', {}).get(u, {}))

class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 静默访问日志

    # ---- 工具 ----
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self._api_no_store = True
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        # 静态页禁缓存：改版后浏览器永远拉最新，不再出现"首页点进去还是旧的"
        if not getattr(self, '_api_no_store', False):
            self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

    def read_body(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > 1 << 20:
                return None
            return json.loads(self.rfile.read(n).decode('utf-8'))
        except Exception:
            return None

    def _extract_token(self, body=None):
        """从 URL query / body.token / Authorization header 里提取 token"""
        # ① body 里显式传了
        if body:
            t = (body.get('token') or '')[0:64]
            if t:
                return t
        # ② URL query ?token=xxx
        try:
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            t = (q.get('token') or [''])[0]
            if t:
                return t
        except Exception:
            pass
        # ③ Authorization: Bearer xxx（测试里 http_json 用的方式）
        auth = self.headers.get('Authorization', '')
        if auth.lower().startswith('bearer '):
            return auth[7:].strip()[:64]
        return None

    def whoami(self, token=None):
        """解析 token 为用户名，未登录返回 None。token 缺省时自动探测。
        文件会话优先；文件里没有时会回查 MySQL 会话，防止 dh.json 重建后用户被误登出。"""
        if token is None:
            token = self._extract_token()
            if not token:
                return None
        dirty = False
        with LOCK:
            db = load_db()
            u, dirty = lookup_session(db, token)
            if dirty:
                save_db(db)
        if u:
            return u
        # MySQL 会话兜底（仅在文件会话缺失时查库，正常请求不增加开销）
        try:
            mu = db_mod.resolve_token(token)
        except Exception:
            mu = None
        if mu:
            with LOCK:
                db = load_db()
                db.setdefault('sessions', {})[token] = {'u': mu, 'exp': time.time() + TTL_SECONDS}
                save_db(db)
            return mu
        return None

    # ---- API ----
    def _db_sync_user(self, u, p, token):
        """MySQL 注册/登录成功后同步 dh.json（sessions 必同步保社区可用；users 补建保降级登录可用）"""
        with LOCK:
            dbx = load_db()
            salt = secrets.token_hex(8)
            rec = dbx.setdefault('users', {}).get(u)
            if not isinstance(rec, dict):
                rec = dbx['users'][u] = {'salt': salt, 'pw': hash_pw(p, salt), 'ts': time.time()}
            else:
                # 以 MySQL 当前密码为准，保证数据库故障时文件降级仍能登录
                rec['salt'] = salt
                rec['pw'] = hash_pw(p, salt)
                rec['disabled'] = False
            now = time.time()
            sessions = dbx.setdefault('sessions', {})
            sessions[token] = {'u': u, 'exp': now + TTL_SECONDS}
            # 顺手清理过期会话，避免文件无限膨胀
            for t, r in list(sessions.items()):
                exp = r.get('exp') if isinstance(r, dict) else 0
                if exp and exp <= now:
                    sessions.pop(t, None)
            save_db(dbx)

    def api_register(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = str(body.get('u') or '').strip()
        p = str(body.get('p') or '')
        if not (2 <= len(u) <= 12) or not re.fullmatch(r'[\w\u4e00-\u9fff\-]+', u):
            return self.send_json({'ok': 0, 'err': '用户名需 2~12 字（中文/字母/数字）'})
        if len(p) < 4:
            return self.send_json({'ok': 0, 'err': '密码至少 4 位'})
        ip = self.client_address[0]
        nickname = str(body.get('nickname') or '').strip()[:12] or None
        email = str(body.get('email') or '').strip()
        if email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
            return self.send_json({'ok': 0, 'err': '邮箱格式不正确'})
        with LOCK:
            db0 = load_db()
        if u in db0.get('users', {}):
            return self.send_json({'ok': 0, 'err': '此用户名已被登记'})
        if u in self._teachers(db0):
            return self.send_json({'ok': 0, 'err': '此用户名为师者保留'})
        # ① MySQL 优先：重名校验 + PBKDF2 加密存储 + 会话写入（事务）
        try:
            token = db_mod.register_user(u, p, ip, nickname=nickname, email=email)
            if token is None:
                return self.send_json({'ok': 0, 'err': '此用户名已被登记'})
            try:
                self._db_sync_user(u, p, token)
            except Exception:
                pass   # 文件镜像失败不影响 MySQL 主流程
            return self.send_json({'ok': 1, 'token': token, 'u': u, 'src': 'db'})
        except db_mod.DBError:
            pass   # 数据库不可用 → 降级文件存储
        # ② 降级：dh.json（原逻辑）
        with LOCK:
            db = load_db()
            if u in db.get('users', {}):
                return self.send_json({'ok': 0, 'err': '此用户名已被登记'})
            salt = secrets.token_hex(8)
            db.setdefault('users', {})[u] = {'salt': salt, 'pw': hash_pw(p, salt),
                                              'ts': time.time(), 'disabled': False}
            token = secrets.token_hex(16)
            db.setdefault('sessions', {})[token] = {'u': u, 'exp': time.time() + TTL_SECONDS}
            save_db(db)
        return self.send_json({'ok': 1, 'token': token, 'u': u, 'src': 'file'})

    def api_login(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = str(body.get('u') or '').strip()
        p = str(body.get('p') or '')
        ip = self.client_address[0]
        # ① MySQL 优先：凭证校验 + 登录日志 + token 签发（事务）
        try:
            token, err = db_mod.login_user(u, p, ip)
            if err == 'ok':
                try:
                    self._db_sync_user(u, p, token)
                except Exception:
                    pass   # 文件镜像失败不影响 MySQL 主流程
                return self.send_json({'ok': 1, 'token': token, 'u': u, 'src': 'db'})
            if err != 'nouser':   # 有记录但校验失败/被禁用
                msg = {'bad': '用户名或密码不正确', 'disabled': '此账号已被停用，请联系老师'}.get(
                    err, '用户名或密码不正确')
                return self.send_json({'ok': 0, 'err': msg})
            # 'nouser'：MySQL 无此用户 → 继续尝试文件用户（历史账号兼容）
        except db_mod.DBError:
            pass   # 数据库不可用 → 降级文件存储
        # ② 降级：dh.json（离线/数据库故障时仍可登录）
        with LOCK:
            db = load_db()
            rec = db.get('users', {}).get(u)
            if not isinstance(rec, dict) or not rec.get('salt') or not rec.get('pw'):
                return self.send_json({'ok': 0, 'err': '用户名或密码不正确'})
            if rec.get('disabled'):
                return self.send_json({'ok': 0, 'err': '此账号已被停用，请联系老师'})
            if rec['pw'] != hash_pw(p, rec['salt']):
                return self.send_json({'ok': 0, 'err': '用户名或密码不正确'})
            token = secrets.token_hex(16)
            db.setdefault('sessions', {})[token] = {'u': u, 'exp': time.time() + TTL_SECONDS}
            save_db(db)
        try:
            db_mod.log_login(u, ip, 1, '登录成功（文件通道）')   # 降级登录也记入 MySQL 登录日志
        except Exception:
            pass
        return self.send_json({'ok': 1, 'token': token, 'u': u, 'src': 'file'})

    def api_logout(self, body):
        """退出登录：同时撤销文件会话与 MySQL 会话；无 token 也返回成功（幂等）"""
        token = self._extract_token(body)
        if token:
            with LOCK:
                db = load_db()
                if db.get('sessions', {}).pop(token, None) is not None:
                    save_db(db)
            try:
                db_mod.delete_session(token)
            except Exception:
                pass
        return self.send_json({'ok': 1})

    # ---- 答题 API（student 库） ----
    def _auth2(self, body):
        """POST 接口鉴权：whoami 内部已含文件会话 + MySQL 会话兜底"""
        return self.whoami((body.get('token') or '')[0:64]) if body else None

    def api_quiz_questions(self):
        try:
            return self.send_json({'ok': 1, 'list': db_mod.quiz_questions()})
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})

    def api_quiz_submit(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self._auth2(body)
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        try:
            qid = int(body.get('qid') or 0)
        except (TypeError, ValueError):
            return self.send_json({'ok': 0, 'err': '题目编号无效'})
        answer = str(body.get('answer') or '')
        if not answer.strip():
            return self.send_json({'ok': 0, 'err': '还没作答'})
        try:
            correct, gain, std = db_mod.quiz_submit(u, qid, answer)
            return self.send_json({'ok': 1, 'correct': bool(correct), 'gain': gain, 'std': std})
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})

    def api_quiz_history(self):
        u = self.whoami()
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        try:
            return self.send_json({'ok': 1, 'u': u, 'rows': db_mod.quiz_history(u)})
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})

    def api_quiz_stats(self):
        u = self.whoami()
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        try:
            return self.send_json({'ok': 1, 'u': u, 'stats': db_mod.quiz_stats(u)})
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})

    def api_db_users(self):
        """用户信息总览（仅师者）：注册/登录信息 + 最近登录日志，密码脱敏"""
        if not self._require_teacher():
            return
        try:
            cfg = db_mod.DB_CONFIG
            return self.send_json({'ok': 1, 'rows': db_mod.users_view(),
                                   'logs': db_mod.login_logs_view(30),
                                   'db': '%s@%s:%s' % (cfg.get('database'), cfg.get('host'), cfg.get('port'))})
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})

    def _mirror_blob(self, u, blob):
        """把 MySQL 中的权威进度同步一份到 dh.json，供排行榜/降级模式即时读取"""
        with LOCK:
            db = load_db()
            if db.setdefault('blobs', {}).get(u) != blob:
                db['blobs'][u] = blob
                save_db(db)

    def _progress_blob(self, u):
        """读取进度：文件镜像是最新写入副本（每次保存同步写），
        文件缺失（如重建部署）时才回查 MySQL 并回填镜像。"""
        with LOCK:
            db = load_db()
            blob = db.get('blobs', {}).get(u)
        if blob is not None:
            return blob
        try:
            blob = db_mod.progress_of(u)
        except db_mod.DBError:
            blob = None
        if blob is not None:
            self._mirror_blob(u, blob)
        return blob

    def api_me(self):
        u = self.whoami()
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        blob = self._progress_blob(u)
        score, det = calc_score(blob or {})
        with LOCK:
            db = load_db()
        teacher = u in self._teachers(db)
        return self.send_json({'ok': 1, 'u': u, 'score': score, 'det': det, 'teacher': teacher})

    def api_track(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self._auth2(body)
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        ev = str(body.get('ev') or '')[:24]
        k = str(body.get('k') or '')[:12]
        if not ev:
            return self.send_json({'ok': 0, 'err': '缺事件'})
        item = {
            'ev': ev, 'k': k, 'v': body.get('v') or 0,
            't': body.get('t') or time.time() * 1000
        }
        blob = body.get('blob')
        if blob is not None:
            try:
                db_mod.normalize_blob(blob)   # 结构/大小校验，脏数据不落库
            except db_mod.DBError as e:
                return self.send_json({'ok': 0, 'err': str(e)})
        stored = 'file'
        if blob is not None:
            try:
                if db_mod.save_progress(u, blob):
                    stored = 'db'
            except db_mod.DBError:
                pass   # 数据库不可用：保留文件通道
        with LOCK:
            db = load_db()
            evs = db.setdefault('events', {}).setdefault(u, [])
            evs.append(item)
            del evs[:-500]  # 每人保留最近 500 条
            if blob is not None:
                db.setdefault('blobs', {})[u] = blob
            save_db(db)
        return self.send_json({'ok': 1, 'stored': stored})

    def api_sync(self):
        u = self.whoami()
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        blob = self._progress_blob(u)
        return self.send_json({'ok': 1, 'blob': blob})

    def api_sync_save(self, body):
        """显式保存学习进度：MySQL 持久化 + dh.json 镜像，数据库故障时纯文件降级"""
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self._auth2(body)
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        blob = body.get('blob')
        try:
            db_mod.normalize_blob(blob)
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        stored = 'file'
        try:
            if db_mod.save_progress(u, blob):
                stored = 'db'
        except db_mod.DBError:
            pass
        with LOCK:
            db = load_db()
            db.setdefault('blobs', {})[u] = blob
            save_db(db)
        return self.send_json({'ok': 1, 'stored': stored})

    def api_board(self):
        with LOCK:
            db = load_db()
        rows = []
        for u, rec in db.get('users', {}).items():
            score, det = user_score(db, u)
            evs = db.get('events', {}).get(u) or []
            last = evs[-1]['t'] if evs else rec.get('ts', 0) * 1000
            rows.append({'u': u, 'score': score, 'last': last, **det})
        rows.sort(key=lambda r: (-r['score'], r['u']))
        return self.send_json({'ok': 1, 'rows': rows})

    def api_history(self):
        u = self.whoami()
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        with LOCK:
            db = load_db()
        evs = list(db.get('events', {}).get(u) or [])
        evs.reverse()
        return self.send_json({'ok': 1, 'u': u, 'rows': evs})

    def api_teacher_students(self):
        """教师端学情总览：仅返回学生（排除师者）的篇目进度、百题错题与最近活动，不含密码。"""
        if not self._require_teacher():
            return
        with LOCK:
            db = load_db()
            teachers = self._teachers(db)
            users = dict(db.get('users', {}))
            blobs = dict(db.get('blobs', {}))
            events = dict(db.get('events', {}))
        now = time.time() * 1000
        rows = []
        for name, rec in users.items():
            if name in teachers:
                continue
            blob = blobs.get(name) or {}
            if not isinstance(blob, dict):
                blob = {}
            score, det = calc_score(blob)
            p = blob.get('p') if isinstance(blob.get('p'), dict) else {}
            pieces = {}
            recent = []
            for pid, o in p.items():
                if not isinstance(o, dict):
                    continue
                done = bool(o.get('done') or o.get('clear'))
                ex = o.get('exam') if isinstance(o.get('exam'), dict) else {}
                pieces[pid] = {
                    'done': done,
                    'perfect': bool(done and ex.get('perfect')),
                    'lit': len(o.get('lit') or []),
                    'attempts': int(ex.get('attempts') or 0),
                    'wrong': len(ex.get('wrong') or []),
                }
                for w in (ex.get('wrong') or [])[-2:]:
                    if isinstance(w, dict):
                        recent.append({'piece': pid, 'q': str(w.get('q') or ''),
                                       'you': str(w.get('you') or ''), 'right': str(w.get('right') or ''),
                                       'ts': int(w.get('ts') or 0), 'from': 'game'})
            btf = blob.get('btf') if isinstance(blob.get('btf'), dict) else {}
            answered = len(set(btf.get('answered') or []))
            mastered = set(btf.get('mastered') or [])
            wrong_map = {}
            for w in (btf.get('wrong') or []):
                if isinstance(w, dict) and w.get('qid'):
                    wrong_map[str(w['qid'])] = w
            pending = len([qid for qid in wrong_map if qid not in mastered])
            correct = max(0, answered - pending)
            rate = round(correct / answered * 100, 1) if answered else 0
            for wid, w in list(wrong_map.items())[-4:]:
                recent.append({'piece': str(w.get('piece') or ''), 'q': str(w.get('q') or ''),
                               'you': str(w.get('you') or ''), 'right': str(w.get('right') or ''),
                               'ts': int(w.get('ts') or 0), 'from': 'btf'})
            recent.sort(key=lambda x: x.get('ts') or 0, reverse=True)
            evs = events.get(name) or []
            last = 0
            if evs and isinstance(evs[-1], dict):
                last = int(evs[-1].get('t') or 0)
            if not last:
                last = int(float(rec.get('ts') or 0) * 1000)
            rows.append({
                'u': name, 'score': score,
                'done': det.get('done', 0), 'perfect': det.get('perfect', 0),
                'answered': answered, 'pending': pending, 'mastered': len([q for q in mastered if q]),
                'rate': rate, 'last': last,
                'pieces': pieces, 'recentWrong': recent[:8],
            })
        rows.sort(key=lambda r: (-(r['last'] or 0), -r['score']))
        summary = {
            'students': len(rows),
            'learning': sum(1 for r in rows if r['answered'] or r['done']),
            'active24': sum(1 for r in rows if r['last'] >= now - 86400000),
            'pending': sum(r['pending'] for r in rows),
            'done': sum(r['done'] for r in rows),
        }
        return self.send_json({'ok': 1, 'rows': rows, 'summary': summary})

    # ---- 社区 API ----
    def _teachers(self, db):
        """师者名单：data/dh.json 的 teachers 为准，GUSHU_TEACHERS 可追加。
        不再默认放行「老师」——避免同名注册即可获得管理权限。"""
        names = db.setdefault('teachers', [])
        return set(names) | ENV_TEACHERS

    def _notice(self, db, who, ntype, title, body):
        arr = db.setdefault('notices', {}).setdefault(who, [])
        arr.append({'ts': __import__('time').time() * 1000, 'type': ntype,
                    'title': title[:40], 'body': body[:200], 'read': False})
        del arr[:-100]  # 每人保留最近 100 条

    def api_community(self):
        u = self.whoami()
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        with LOCK:
            db = load_db()
            teachers = self._teachers(db)
            users = db.setdefault('users', {})
            me = users.setdefault(u, {})
            sq_ts = me.get('sq_ts', 0)
            notices = list(db.get('notices', {}).get(u) or [])
            notices.reverse()
            unread = sum(1 for n in notices if not n.get('read'))
            unread += sum(1 for b in db.get('boards', []) if b.get('ts', 0) > sq_ts)
        posts = sorted(db.get('posts', []), key=lambda p: p.get('ts', 0), reverse=True)[:200]
        groups = sorted(db.get('groups', []), key=lambda g: g.get('ts', 0))
        boards = sorted(db.get('boards', []), key=lambda b: b.get('ts', 0), reverse=True)[:50]
        return self.send_json({'ok': 1, 'u': u, 'teacher': u in teachers,
                               'posts': posts, 'groups': groups, 'boards': boards,
                               'notices': notices[:50], 'unread': unread})

    def api_sq_post(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self.whoami((body.get('token') or '')[0:64])
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        kind = body.get('kind')
        title = str(body.get('title') or '').strip()[:60]
        text = str(body.get('body') or '').strip()[:2000]
        gid = str(body.get('gid') or '')[:16]
        if kind not in ('q', 't', 'g'):
            return self.send_json({'ok': 0, 'err': '类型不明'})
        if not title or not text:
            return self.send_json({'ok': 0, 'err': '题目与正文都要写'})
        with LOCK:
            db = load_db()
            if kind == 'g':
                g = next((x for x in db.get('groups', []) if x.get('gid') == gid), None)
                if not g:
                    return self.send_json({'ok': 0, 'err': '小组不存在'})
                if u not in g.get('members', []):
                    return self.send_json({'ok': 0, 'err': '先加入小组再发帖'})
            pid = secrets.token_hex(4) + hex(int(__import__('time').time()))[2:]
            db.setdefault('posts', []).append({
                'id': pid, 'kind': kind, 'gid': gid if kind == 'g' else '',
                'author': u, 'title': title, 'body': text,
                'ts': __import__('time').time() * 1000, 'replies': []})
            save_db(db)
        return self.send_json({'ok': 1, 'id': pid})

    def api_sq_reply(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self.whoami((body.get('token') or '')[0:64])
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        pid = str(body.get('pid') or '')[:24]
        text = str(body.get('body') or '').strip()[:1000]
        if not text:
            return self.send_json({'ok': 0, 'err': '写点内容再回'})
        with LOCK:
            db = load_db()
            post = next((x for x in db.get('posts', []) if x.get('id') == pid), None)
            if not post:
                return self.send_json({'ok': 0, 'err': '帖子不见了'})
            if post.get('kind') == 'g':
                g = next((x for x in db.get('groups', []) if x.get('gid') == post.get('gid')), None)
                if g and u not in g.get('members', []):
                    return self.send_json({'ok': 0, 'err': '先加入小组再回帖'})
            teachers = self._teachers(db)
            post.setdefault('replies', []).append({
                'author': u, 'body': text,
                'ts': __import__('time').time() * 1000, 'teacher': u in teachers})
            if post.get('author') != u:
                kindname = {'q': '问题', 't': '话题', 'g': '组帖'}.get(post.get('kind'), '帖子')
                self._notice(db, post['author'], 'reply',
                             '你的' + kindname + '有了新回应',
                             u + '：' + text)
            save_db(db)
        return self.send_json({'ok': 1})

    def api_sq_group(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self.whoami((body.get('token') or '')[0:64])
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        name = str(body.get('name') or '').strip()[:20]
        desc = str(body.get('desc') or '').strip()[:120]
        if not name:
            return self.send_json({'ok': 0, 'err': '给小组起个名'})
        with LOCK:
            db = load_db()
            if any(g.get('name') == name for g in db.get('groups', [])):
                return self.send_json({'ok': 0, 'err': '已有同名小组'})
            gid = secrets.token_hex(4)
            db.setdefault('groups', []).append({
                'gid': gid, 'name': name, 'desc': desc,
                'owner': u, 'members': [u], 'ts': __import__('time').time() * 1000})
            save_db(db)
        return self.send_json({'ok': 1, 'gid': gid})

    def api_sq_join(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self.whoami((body.get('token') or '')[0:64])
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        gid = str(body.get('gid') or '')[:16]
        with LOCK:
            db = load_db()
            g = next((x for x in db.get('groups', []) if x.get('gid') == gid), None)
            if not g:
                return self.send_json({'ok': 0, 'err': '小组不存在'})
            mem = g.setdefault('members', [])
            if u in mem:
                if g.get('owner') == u:
                    return self.send_json({'ok': 0, 'err': '社长不能退自己组'})
                mem.remove(u)
                joined = False
            else:
                mem.append(u)
                joined = True
            save_db(db)
        return self.send_json({'ok': 1, 'joined': joined})

    def api_sq_read(self, body):
        u = self.whoami((body.get('token') or '')[0:64]) if body else None
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        with LOCK:
            db = load_db()
            me = db.setdefault('users', {}).setdefault(u, {})
            me['sq_ts'] = __import__('time').time() * 1000
            for n in db.get('notices', {}).get(u, []):
                n['read'] = True
            save_db(db)
        return self.send_json({'ok': 1})

    def api_sq_announce(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self.whoami((body.get('token') or '')[0:64])
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        with LOCK:
            db = load_db()
            teachers = self._teachers(db)
            if u not in teachers:
                return self.send_json({'ok': 0, 'err': '只有师者可以发通知'})
        kind = body.get('kind')
        title = str(body.get('title') or '').strip()[:60]
        text = str(body.get('body') or '').strip()[:1000]
        if kind not in ('hw', 'course', 'exam'):
            return self.send_json({'ok': 0, 'err': '通知类型不明'})
        if not title or not text:
            return self.send_json({'ok': 0, 'err': '题目与正文都要写'})
        with LOCK:
            db = load_db()
            db.setdefault('boards', []).append({
                'id': secrets.token_hex(4), 'kind': kind, 'title': title,
                'body': text, 'by': u, 'ts': __import__('time').time() * 1000})
            save_db(db)
        return self.send_json({'ok': 1})

    def api_sq_del(self, body):
        if not body:
            return self.send_json({'ok': 0, 'err': '请求无效'})
        u = self.whoami((body.get('token') or '')[0:64])
        if not u:
            return self.send_json({'ok': 0, 'err': '未登录'})
        pid = str(body.get('pid') or '')[:24]
        with LOCK:
            db = load_db()
            teachers = self._teachers(db)
            posts = db.get('posts', [])
            post = next((x for x in posts if x.get('id') == pid), None)
            if not post:
                return self.send_json({'ok': 0, 'err': '帖子不见了'})
            if post.get('author') != u and u not in teachers:
                return self.send_json({'ok': 0, 'err': '只能删自己的帖子'})
            posts.remove(post)
            save_db(db)
        return self.send_json({'ok': 1})

    # ---- 路由 ----
    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/api/me':
            return self.api_me()
        if path == '/api/sync':
            return self.api_sync()
        if path == '/api/board':
            return self.api_board()
        if path == '/api/history':
            return self.api_history()
        if path == '/api/community':
            return self.api_community()
        if path == '/api/quiz/questions':
            return self.api_quiz_questions()
        if path == '/api/quiz/history':
            return self.api_quiz_history()
        if path == '/api/quiz/stats':
            return self.api_quiz_stats()
        if path == '/api/db/users':
            return self.api_db_users()
        if path == '/api/teacher/students':
            return self.api_teacher_students()
        if path == '/api/avatar':
            return self.api_avatar(self.path.split('?')[1] if '?' in self.path else '')
        if path == '/api/admin/categories':
            return self.api_admin_categories()
        # 静态文件安全边界：禁止读取源码/数据/测试/构建目录，防止 dh.json 等敏感文件被直接下载
        from urllib.parse import unquote
        norm = unquote(path).replace('\\', '/')
        low = norm.lower()
        deny_prefix = ('/data/', '/tests/', '/publish/', '/__pycache__/', '/.git/',
                       '/001-', '/002-', '/003-', '/004-', '/005-', '/006-', '/007-')
        deny_ext = ('.py', '.mjs', '.json', '.log', '.db', '.zip', '.md', '.ps1', '.jsonl', '.pyc')
        if ('..' in norm) or low.startswith(deny_prefix) or low.endswith(deny_ext):
            return self.send_error(404, 'Not Found')
        return super().do_GET()

    def do_POST(self):
        path = self.path.split('?')[0]
        body = self.read_body()
        if path == '/api/register':
            return self.api_register(body)
        if path == '/api/login':
            return self.api_login(body)
        if path == '/api/logout':
            return self.api_logout(body)
        if path == '/api/sync':
            return self.api_sync_save(body)
        if path == '/api/track':
            return self.api_track(body)
        if path == '/api/community/post':
            return self.api_sq_post(body)
        if path == '/api/community/reply':
            return self.api_sq_reply(body)
        if path == '/api/community/group':
            return self.api_sq_group(body)
        if path == '/api/community/join':
            return self.api_sq_join(body)
        if path == '/api/community/read':
            return self.api_sq_read(body)
        if path == '/api/community/announce':
            return self.api_sq_announce(body)
        if path == '/api/community/del':
            return self.api_sq_del(body)
        if path == '/api/quiz/submit':
            return self.api_quiz_submit(body)
        if path == '/api/admin/user/add':
            return self.api_admin_user_add(body)
        if path == '/api/admin/user/update':
            return self.api_admin_user_update(body)
        if path == '/api/admin/user/delete':
            return self.api_admin_user_delete(body)
        if path == '/api/admin/categories':
            return self.api_admin_categories_post(body)
        if path == '/api/avatar/upload':
            return self.api_avatar_upload(body)
        if path == '/api/':
            return self.send_json({'ok': 0, 'err': '未知接口'})
        return super().do_POST()

    # ---- 管理接口鉴权 ----
    def _require_teacher(self, body=None):
        """要求登录 + 师者角色，返回用户名。失败直接送 401/403 并返回 None。"""
        token = self._extract_token(body)
        u = self.whoami(token) if token else None
        if not u:
            self.send_json({'ok': 0, 'err': '未登录'}, 401)
            return None
        with LOCK:
            db = load_db()
        if u not in self._teachers(db):
            self.send_json({'ok': 0, 'err': '仅师者可操作'}, 403)
            return None
        return u

    def _file_revoke_sessions(self, u):
        """撤销文件侧某用户的全部 token（改密/禁用/删除时与 MySQL 同步）"""
        with LOCK:
            db = load_db()
            sessions = db.get('sessions', {})
            changed = False
            for t, rec in list(sessions.items()):
                if session_owner(rec) == u:
                    sessions.pop(t, None)
                    changed = True
            if changed:
                save_db(db)

    def _file_sync_user(self, u, password=None, status=None, nickname=None, email=None, create=False):
        """把 MySQL 侧的账户变更同步到 dh.json 降级副本，数据库故障时仍按最新状态登录"""
        with LOCK:
            db = load_db()
            users = db.setdefault('users', {})
            rec = users.get(u)
            if not isinstance(rec, dict):
                if not create:
                    return False
                rec = users[u] = {'ts': time.time(), 'disabled': False}
            if password:
                salt = secrets.token_hex(8)
                rec['salt'] = salt
                rec['pw'] = hash_pw(password, salt)
            if status is not None:
                rec['disabled'] = not bool(status)
            if nickname is not None:
                rec['nickname'] = str(nickname)[:90]
            if email is not None:
                rec['email'] = str(email)[:120]
            save_db(db)
        return True

    def _file_delete_user(self, u):
        """删除文件降级副本：账户、会话、进度、事件与通知，防止删号后从文件通道“复活”"""
        with LOCK:
            db = load_db()
            db.get('users', {}).pop(u, None)
            db.get('blobs', {}).pop(u, None)
            db.get('events', {}).pop(u, None)
            db.get('notices', {}).pop(u, None)
            sessions = db.get('sessions', {})
            for t, rec in list(sessions.items()):
                if session_owner(rec) == u:
                    sessions.pop(t, None)
            teachers = db.get('teachers')
            if isinstance(teachers, list) and u in teachers:
                teachers.remove(u)
            save_db(db)

    # ---- 设置页：账户管理 ----
    def api_admin_user_add(self, body):
        if not self._require_teacher(body):
            return
        u = str(body.get('u') or '').strip()
        p = str(body.get('p') or '')
        if not (2 <= len(u) <= 50):
            return self.send_json({'ok': 0, 'err': '用户名需 2-50 字'})
        if not (4 <= len(p) <= 64):
            return self.send_json({'ok': 0, 'err': '密码需 4-64 位'})
        email = str(body.get('email') or '').strip()
        if email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
            return self.send_json({'ok': 0, 'err': '邮箱格式不正确'})
        try:
            status = 1 if int(body.get('status', 1) or 0) else 0
        except (TypeError, ValueError):
            status = 1 if body.get('status', 1) else 0
        nickname = str(body.get('nickname') or '').strip()[:12] or None
        with LOCK:
            db0 = load_db()
        if u in db0.get('users', {}):
            return self.send_json({'ok': 0, 'err': '此用户名已被登记'})
        try:
            uid = db_mod.admin_add_user(u, p, nickname=nickname, email=email, status=status)
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})
        if uid is None:
            return self.send_json({'ok': 0, 'err': '此用户名已被登记'})
        try:
            self._file_sync_user(u, password=p, status=status, nickname=nickname,
                                 email=email, create=True)
        except Exception:
            pass   # 文件镜像失败不影响 MySQL 主流程
        return self.send_json({'ok': 1, 'id': uid})

    def api_admin_user_update(self, body):
        if not self._require_teacher(body):
            return
        pwd = str(body['password']) if body.get('password') else None
        nickname = body.get('nickname') if 'nickname' in body else None
        email = body.get('email') if 'email' in body else None
        status = None
        if 'status' in body:
            try:
                status = 1 if int(body.get('status')) else 0
            except (TypeError, ValueError):
                status = 1 if body.get('status') else 0
        try:
            uid = int(body.get('uid') or 0)
            hit = db_mod.admin_update_user(uid, nickname=nickname, email=email,
                                           status=status, password=pwd)
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})
        if hit:
            # 密码重置 / 禁用立即失效所有已签发会话（数据库 + 文件双通道）
            revoke = bool(pwd) or status == 0
            try:
                uname = db_mod.username_of(uid)
            except Exception:
                uname = None
            if uname:
                try:
                    self._file_sync_user(uname, password=pwd, status=status,
                                         nickname=nickname, email=email)
                    if revoke:
                        self._file_revoke_sessions(uname)
                except Exception:
                    pass
            if revoke:
                try:
                    db_mod.revoke_user_sessions(uid)
                except Exception:
                    pass
        return self.send_json({'ok': 1 if hit else 0,
                               'err': None if hit else '账户不存在或无改动'})

    def api_admin_user_delete(self, body):
        if not self._require_teacher(body):
            return
        try:
            uid = int(body.get('uid') or 0)
        except (TypeError, ValueError):
            return self.send_json({'ok': 0, 'err': '参数不正确'})
        uname = None
        try:
            uname = db_mod.username_of(uid)
        except Exception:
            pass
        try:
            hit = db_mod.admin_delete_user(uid)
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})
        if hit and uname:
            try:
                self._file_delete_user(uname)
            except Exception:
                pass
        return self.send_json({'ok': 1 if hit else 0,
                               'err': None if hit else '账户不存在'})

    # ---- 设置页：分类管理 ----
    def api_admin_categories(self):
        if not self._require_teacher():
            return
        try:
            return self.send_json({'ok': 1, 'rows': db_mod.cat_list()})
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})

    def api_admin_categories_post(self, body):
        if not self._require_teacher(body):
            return
        act = str(body.get('act') or '')
        try:
            if act == 'add':
                name = str(body.get('name') or '').strip()
                if not (2 <= len(name) <= 60):
                    return self.send_json({'ok': 0, 'err': '分类名需 2-60 字'})
                cid = db_mod.cat_add(name, str(body.get('descr') or ''))
                if cid is None:
                    return self.send_json({'ok': 0, 'err': '同名分类已存在'})
                return self.send_json({'ok': 1, 'id': cid})
            if act == 'update':
                hit = db_mod.cat_update(int(body.get('id') or 0),
                                        name=body.get('name'), descr=body.get('descr'))
                return self.send_json({'ok': 1 if hit else 0,
                                       'err': None if hit else '分类不存在或无改动'})
            if act == 'delete':
                hit = db_mod.cat_delete(int(body.get('id') or 0))
                return self.send_json({'ok': 1 if hit else 0,
                                       'err': None if hit else '分类不存在'})
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})
        return self.send_json({'ok': 0, 'err': '未知操作'})

    # ---- 设置页：头像（前端 FileReader 转 dataURL，服务端解字节存 BLOB） ----
    def api_avatar_upload(self, body):
        if not self._require_teacher(body):
            return
        try:
            uid = int(body.get('uid') or 0)
        except ValueError:
            return self.send_json({'ok': 0, 'err': '参数不确'})
        img = str(body.get('img') or '')
        m = re.fullmatch(r'data:image/(png|jpeg|jpg|gif|webp);base64,([A-Za-z0-9+/=]+)', img)
        if not m:
            return self.send_json({'ok': 0, 'err': '仅支持 png/jpg/gif/webp 图片'})
        import base64 as _b64
        data = _b64.b64decode(m.group(2))
        if not (16 < len(data) <= 2 * 1024 * 1024):
            return self.send_json({'ok': 0, 'err': '图片需小于 2MB'})
        try:
            hit = db_mod.save_avatar(uid, data)
        except db_mod.DBError as e:
            return self.send_json({'ok': 0, 'err': str(e)})
        except Exception:
            return self.send_json({'ok': 0, 'err': '服务异常，请稍后再试'})
        return self.send_json({'ok': 1 if hit else 0,
                               'err': None if hit else '账户不存在',
                               'bytes': len(data)})

    def api_avatar(self, qs):
        """GET /api/avatar?uid=N → 图片字节直出；无头像回 404（前端 onerror 显占位）"""
        try:
            uid = int(dict(p.split('=', 1) for p in qs.split('&') if '=' in p).get('uid', 0))
        except ValueError:
            uid = 0
        try:
            data = db_mod.avatar_of(uid)
        except Exception:
            data = None
        if not data:
            self.send_response(404)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        mime = 'image/png' if data[:8] == b'\x89PNG\r\n\x1a\n' else 'image/jpeg'
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

if __name__ == '__main__':
    os.chdir(BASE)
    # 数据库初始化：连接池 + 建表 + 题库播种（失败不阻塞启动，自动降级文件存储）
    try:
        db_mod.init_tables()
        print('MySQL student 库已就绪（连接池 8 + 5 表 + 题库）')
    except Exception as e:
        print('[警告] MySQL 初始化失败，注册/登录/答题降级文件存储：', e)
    srv = None
    for port in (5500, 5757, 5800, 8765, 5900):
        try:
            srv = ThreadingHTTPServer(('127.0.0.1', port), Handler)
            break
        except OSError:
            continue
    if not srv:
        raise SystemExit('所有候选端口均被占用')
    print('古书阁后端已启 · http://localhost:%d' % srv.server_address[1])
    srv.serve_forever()
