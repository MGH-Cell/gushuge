# -*- coding: utf-8 -*-
"""古书阁 · MySQL 数据库层（student 库）
职责：
  1. 连接池：threading + queue.Queue 实现，借出自动 ping 重连、归还自动回收，杜绝连接泄漏
  2. 建表：users / sessions / login_logs / questions / answer_records（幂等 CREATE IF NOT EXISTS）
  3. 业务 SQL：注册 / 登录 / 凭证解析 / 答题判题 / 历史 / 统计——全部事务化，异常统一抛 DBError
依赖：pip install pymysql   （MySQL 服务器 127.0.0.1:3306，库名 student，utf8mb4）
"""
import json
import os
import queue
import threading
import hashlib
import secrets
import time
import datetime
from contextlib import contextmanager

import pymysql

# ---- 连接参数（默认本机 Docker MySQL student 库，可用环境变量覆盖） ----
DB_CONFIG = {
    'host': os.environ.get('GUSHU_DB_HOST', '127.0.0.1'),
    'port': int(os.environ.get('GUSHU_DB_PORT', '3306')),
    'user': os.environ.get('GUSHU_DB_USER', 'root'),
    'password': os.environ.get('GUSHU_DB_PASSWORD', 'root'),
    'database': os.environ.get('GUSHU_DB_NAME', 'student'),
    'charset': 'utf8mb4',
    'connect_timeout': 3,
    'read_timeout': 5,
    'write_timeout': 5,
    'autocommit': False,   # 显式事务：正常 commit / 异常 rollback，保证原子性
    'init_command': "SET time_zone = '+08:00'",   # 会话时区统一北京时间（容器默认 UTC）
}
POOL_SIZE = max(2, min(32, int(os.environ.get('GUSHU_DB_POOL', '8') or 8)))
TOKEN_TTL_DAYS = max(1, int(os.environ.get('GUSHU_TOKEN_DAYS', '7') or 7))
MAX_PROGRESS_BYTES = 512 * 1024   # 单份学习进度上限，防止异常快照撑爆库/文件

_pool = None
_pool_lock = threading.Lock()
_down_until = 0.0   # 数据库熔断：连接失败后短暂跳过重试，避免每个请求都卡 3 秒


class DBError(Exception):
    """数据库操作异常（向上层传递安全提示，不泄露 SQL 细节）"""


def _safe_rollback(conn):
    try:
        conn.rollback()
    except Exception:
        _mark_down()


# ---------------- 连接池 ----------------
def _new_conn():
    return pymysql.connect(**DB_CONFIG)


def _mark_down(seconds=12):
    """标记数据库短暂不可用；期间直接走文件降级，避免请求逐个等待连接超时。"""
    global _down_until
    _down_until = time.time() + seconds


def _is_down():
    return time.time() < _down_until


def _mark_up():
    global _down_until
    _down_until = 0.0


def init_pool():
    """初始化连接池（幂等，线程安全）。连接失败统一抛 DBError（保证上层可接住降级）"""
    global _pool, _down_until
    if _pool is not None:
        return _pool
    if _is_down():
        raise DBError('数据库暂不可用')
    with _pool_lock:
        if _pool is None:
            if _is_down():
                raise DBError('数据库暂不可用')
            pool = queue.Queue(maxsize=POOL_SIZE)
            try:
                for _ in range(POOL_SIZE):
                    pool.put(_new_conn())
            except Exception:
                # 关闭已经创建成功的连接，避免半途失败时泄漏
                while not pool.empty():
                    try:
                        pool.get_nowait().close()
                    except Exception:
                        pass
                _mark_down()
                raise DBError('数据库连接失败')
            _pool = pool
            _down_until = 0.0
    return _pool


@contextmanager
def lease():
    """借出一 条连接：用完自动归还；断线自动重连；异常自动回滚。
    用法：with lease() as conn:  with conn.cursor() as cur: ...
    正常离开上下文自动 commit，异常自动 rollback 并重新抛出。"""
    pool = init_pool()
    try:
        conn = pool.get(timeout=5)   # 池满最多等 5s，避免无限阻塞
    except queue.Empty:
        raise DBError('数据库繁忙，请稍后再试')
    try:
        try:
            conn.ping(reconnect=True)   # 失效连接自动重连
        except Exception:
            old = conn
            try:
                conn = _new_conn()      # 重连失败则整体换新连接
            except Exception:
                _mark_down()
                raise DBError('数据库连接失败')
            try:
                old.close()
            except Exception:
                pass
        try:
            yield conn
            conn.commit()
            _mark_up()
        except DBError:
            _safe_rollback(conn)
            raise
        except Exception as e:
            _safe_rollback(conn)
            raise DBError('数据操作失败：' + type(e).__name__)
    finally:
        pool.put(conn)   # 无论成败必归还，杜绝泄漏


# ---------------- 建表（幂等） ----------------
DDL = [
    """CREATE TABLE IF NOT EXISTS users (
        id BIGINT AUTO_INCREMENT PRIMARY KEY COMMENT '用户ID',
        username VARCHAR(50) NOT NULL COMMENT '用户名(书名)',
        password_hash CHAR(64) NOT NULL COMMENT 'PBKDF2-SHA256 摘要(加密密码)',
        salt CHAR(32) NOT NULL COMMENT '随机盐',
        nickname VARCHAR(90) NULL COMMENT '昵称',
        email VARCHAR(120) NULL COMMENT '邮箱',
        status TINYINT NOT NULL DEFAULT 1 COMMENT '1正常 0禁用',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '注册时间',
        last_login_at DATETIME NULL COMMENT '最近登录时间',
        UNIQUE KEY uq_username (username)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token CHAR(32) NOT NULL PRIMARY KEY COMMENT '登录凭证',
        user_id BIGINT NOT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        expires_at DATETIME NOT NULL COMMENT '过期时间',
        KEY idx_sessions_uid (user_id),
        CONSTRAINT fk_sessions_user FOREIGN KEY (user_id) REFERENCES users(id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci""",
    """CREATE TABLE IF NOT EXISTS login_logs (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        user_id BIGINT NULL COMMENT 'MySQL 用户ID(旧文件用户可为空)',
        username VARCHAR(50) NOT NULL,
        ip VARCHAR(45) NOT NULL DEFAULT '' COMMENT '来源IP(IPv6兼容)',
        success TINYINT NOT NULL DEFAULT 0 COMMENT '1成功 0失败',
        msg VARCHAR(100) NOT NULL DEFAULT '' COMMENT '结果说明',
        login_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY idx_logs_uid (user_id),
        KEY idx_logs_time (login_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci""",
    """CREATE TABLE IF NOT EXISTS questions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        chapter VARCHAR(60) NOT NULL COMMENT '篇目',
        qtype ENUM('choice','blank') NOT NULL DEFAULT 'choice' COMMENT '题型',
        title VARCHAR(255) NOT NULL COMMENT '题干',
        options JSON NULL COMMENT '选择题选项 ["A. ..","B. .."]',
        answer VARCHAR(200) NOT NULL COMMENT '标准答案(blank可多候选用|分隔)',
        score INT NOT NULL DEFAULT 10 COMMENT '分值',
        KEY idx_q_chapter (chapter)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci""",
    """CREATE TABLE IF NOT EXISTS answer_records (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        user_id BIGINT NOT NULL COMMENT '答题用户',
        question_id INT NOT NULL COMMENT '题目',
        answer VARCHAR(255) NOT NULL DEFAULT '' COMMENT '用户作答内容',
        is_correct TINYINT NOT NULL DEFAULT 0 COMMENT '判题结果 1对 0错',
        score INT NOT NULL DEFAULT 0 COMMENT '本题得分(对=题目分值,错=0)',
        answered_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '答题时间',
        KEY idx_rec_uid (user_id),
        KEY idx_rec_qid (question_id),
        CONSTRAINT fk_rec_user FOREIGN KEY (user_id) REFERENCES users(id),
        CONSTRAINT fk_rec_q FOREIGN KEY (question_id) REFERENCES questions(id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci""",
    """CREATE TABLE IF NOT EXISTS categories (
        id INT AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(60) NOT NULL COMMENT '分类名',
        descr VARCHAR(200) NOT NULL DEFAULT '' COMMENT '分类说明',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
        UNIQUE KEY uq_cat_name (name)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci""",
    """CREATE TABLE IF NOT EXISTS user_progress (
        user_id BIGINT NOT NULL PRIMARY KEY COMMENT '用户ID',
        blob LONGTEXT NOT NULL COMMENT '学习进度快照 gushi_v1(JSON)',
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最近同步时间',
        CONSTRAINT fk_progress_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci""",
]


def ensure_database():
    """自愈：student 库不存在（如 Docker 容器重建）时自动建库。
    连接时指定不存在的库会报 1044 Access denied，故此处先不带库名连接 server 层。"""
    cfg = {k: v for k, v in DB_CONFIG.items() if k != 'database'}
    dbname = str(DB_CONFIG.get('database') or 'student').replace('`', '``')
    conn = pymysql.connect(**cfg)
    try:
        with conn.cursor() as cur:
            cur.execute('CREATE DATABASE IF NOT EXISTS `%s` '
                        'CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci' % dbname)
        conn.commit()
    finally:
        conn.close()


def ensure_columns():
    """幂等扩列：老库升级（users 加 nickname/email/avatar）——查 information_schema 后再 ALTER"""
    dbname = DB_CONFIG.get('database') or 'student'
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='users'", (dbname,))
            cols = {r[0] for r in cur.fetchall()}
            if 'nickname' not in cols:
                cur.execute("ALTER TABLE users ADD COLUMN nickname VARCHAR(90) NULL "
                            "COMMENT '昵称' AFTER salt")
            if 'email' not in cols:
                cur.execute("ALTER TABLE users ADD COLUMN email VARCHAR(120) NULL "
                            "COMMENT '邮箱' AFTER nickname")
            if 'avatar' not in cols:
                cur.execute("ALTER TABLE users ADD COLUMN avatar MEDIUMBLOB NULL "
                            "COMMENT '头像图片字节(上限16MB,业务限2MB)' AFTER email")


def init_tables():
    """幂等建表 + 幂等扩列；questions 表为空时自动播种题库（28 题 = 7 篇课文 × 4 题）"""
    ensure_database()
    with lease() as conn:
        with conn.cursor() as cur:
            for ddl in DDL:
                cur.execute(ddl)
        with conn.cursor() as cur:
            cur.execute('DELETE FROM sessions WHERE expires_at<=NOW()')   # 清理过期会话
            cur.execute('SELECT COUNT(*) FROM questions')
            if cur.fetchone()[0] == 0:
                for row in SEED_QUESTIONS:
                    cur.execute(
                        'INSERT INTO questions (chapter,qtype,title,options,answer,score) '
                        'VALUES (%s,%s,%s,%s,%s,10)',
                        (row['chapter'], row['qtype'], row['title'],
                         json.dumps(row['options'], ensure_ascii=False) if row['options'] else None,
                         row['answer']))
    # 独立连接执行扩列，避免在持有建表事务时再借一条连接
    ensure_columns()


def db_ok():
    """健康检查"""
    try:
        with lease() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT 1')
                return cur.fetchone()[0] == 1
    except Exception:
        return False


# ---------------- 密码加密 ----------------
def _pbkdf2(pw, salt):
    """PBKDF2-HMAC-SHA256，10 万次迭代——抗彩虹表/暴力破解"""
    return hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), bytes.fromhex(salt), 100_000).hex()


def _new_salt():
    return secrets.token_hex(16)   # 32 hex chars，与 salt CHAR(32) 对齐


# ---------------- 注册 ----------------
def register_user(u, p, ip='', nickname=None, email=None):
    """注册：重名校验 + 加密存储 + 建会话。成功返回 token，重名返回 None，异常抛 DBError"""
    salt = _new_salt()
    token = secrets.token_hex(16)
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id FROM users WHERE username=%s', (u,))
            if cur.fetchone():
                return None   # 重复用户名
            try:
                cur.execute(
                    'INSERT INTO users (username,password_hash,salt,nickname,email,status) '
                    'VALUES (%s,%s,%s,%s,%s,1)',
                    (u, _pbkdf2(p, salt), salt,
                     (nickname or u)[:90], (email or '').strip()[:120] or None))
            except pymysql.err.IntegrityError:
                # 并发注册同名：唯一键兜底，按“用户名已被登记”处理，不降级成另一个文件账号
                return None
            cur.execute('SELECT LAST_INSERT_ID()')
            uid = cur.fetchone()[0]
            cur.execute(
                'INSERT INTO sessions (token,user_id,expires_at) '
                'VALUES (%s,%s,DATE_ADD(NOW(), INTERVAL %s DAY))',
                (token, uid, TOKEN_TTL_DAYS))
            cur.execute(
                'INSERT INTO login_logs (user_id,username,ip,success,msg) VALUES (%s,%s,%s,1,%s)',
                (uid, u, ip, '注册成功并自动登录'))
    return token


# ---------------- 登录 ----------------
def login_user(u, p, ip=''):
    """登录：校验凭证 + 记登录日志 + 签发 token。
    返回 (token, err)：token=None 表示失败；err ∈
      'ok' 成功 / 'nouser' 用户不存在（供上层降级兼容文件用户）/ 'bad' 口令错 / 'disabled' 已禁用
    数据库异常抛 DBError"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM sessions WHERE expires_at<=NOW()')
            cur.execute('SELECT id,password_hash,salt,status FROM users WHERE username=%s', (u,))
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    'INSERT INTO login_logs (user_id,username,ip,success,msg) VALUES (NULL,%s,%s,0,%s)',
                    (u, ip, '用户不存在'))
                return None, 'nouser'
            uid, ph, salt, status = row
            if status != 1:
                cur.execute(
                    'INSERT INTO login_logs (user_id,username,ip,success,msg) VALUES (%s,%s,%s,0,%s)',
                    (uid, u, ip, '账号被禁用'))
                return None, 'disabled'
            if _pbkdf2(p, salt) != ph:
                cur.execute(
                    'INSERT INTO login_logs (user_id,username,ip,success,msg) VALUES (%s,%s,%s,0,%s)',
                    (uid, u, ip, '密码错误'))
                return None, 'bad'
            token = secrets.token_hex(16)
            cur.execute(
                'INSERT INTO sessions (token,user_id,expires_at) '
                'VALUES (%s,%s,DATE_ADD(NOW(), INTERVAL %s DAY))',
                (token, uid, TOKEN_TTL_DAYS))
            cur.execute('UPDATE users SET last_login_at=NOW() WHERE id=%s', (uid,))
            cur.execute(
                'INSERT INTO login_logs (user_id,username,ip,success,msg) VALUES (%s,%s,%s,1,%s)',
                (uid, u, ip, '登录成功'))
    return token, 'ok'


def resolve_token(token):
    """解析登录凭证 → 用户名；无效/过期返回 None"""
    try:
        with lease() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT u.username FROM sessions s JOIN users u ON u.id=s.user_id '
                    'WHERE s.token=%s AND s.expires_at>NOW() AND u.status=1', (token,))
                row = cur.fetchone()
                return row[0] if row else None
    except DBError:
        return None


def user_id_of(u):
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id FROM users WHERE username=%s', (u,))
            row = cur.fetchone()
            return row[0] if row else None


def username_of(uid):
    """按 id 反查用户名（管理端同步文件降级副本时使用）"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT username FROM users WHERE id=%s', (uid,))
            row = cur.fetchone()
            return row[0] if row else None


def revoke_user_sessions(uid):
    """撤销某用户全部登录凭证（改密 / 禁用 / 删除时调用）"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM sessions WHERE user_id=%s', (uid,))
            return cur.rowcount


def delete_session(token):
    """退出登录：删除单个 token（数据库不可用时由上层忽略）"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM sessions WHERE token=%s', (token,))
            return cur.rowcount


def users_view():
    """用户信息总览（注册登录信息一目了然；密码仅展示哈希前 12 位脱敏标记）"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT u.id, u.username, u.nickname, u.email, u.status, u.created_at, '
                'u.last_login_at, (u.avatar IS NOT NULL) AS has_avatar, '
                '(SELECT COUNT(*) FROM login_logs g WHERE g.user_id=u.id AND g.success=1) AS login_cnt, '
                '(SELECT COUNT(*) FROM answer_records r WHERE r.user_id=u.id) AS quiz_cnt, '
                '(SELECT COUNT(*) FROM sessions s WHERE s.user_id=u.id AND s.expires_at>NOW()) AS active_sessions '
                'FROM users u ORDER BY u.id')
            rows = cur.fetchall()
    return [{'id': r[0], 'username': r[1], 'nickname': r[2], 'email': r[3],
             'status': '正常' if r[4] == 1 else '禁用',
             'password': 'PBKDF2$…（已加密）',
             'created_at': str(r[5]), 'last_login_at': str(r[6]) if r[6] else '—',
             'has_avatar': bool(r[7]),
             'login_cnt': int(r[8]), 'quiz_cnt': int(r[9]), 'active_sessions': int(r[10])}
            for r in rows]


def login_logs_view(limit=20):
    """最近登录日志（新→旧）"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT g.id, COALESCE(g.username,u.username) AS uname, g.ip, g.success, '
                'g.msg, g.login_at '
                'FROM login_logs g LEFT JOIN users u ON u.id=g.user_id '
                'ORDER BY g.id DESC LIMIT %s', (int(limit),))
            rows = cur.fetchall()
    return [{'id': r[0], 'username': r[1], 'ip': r[2],
             'result': '成功' if r[3] == 1 else '失败', 'msg': r[4], 'at': str(r[5])}
            for r in rows]


# ============ 账户管理（增/改/删） ============

def admin_add_user(u, p, nickname=None, email=None, status=1):
    """管理员添加账户：重名返回 None；密码同样 PBKDF2 加密存储。返回新用户 id"""
    salt = _new_salt()
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id FROM users WHERE username=%s', (u,))
            if cur.fetchone():
                return None
            cur.execute(
                'INSERT INTO users (username,password_hash,salt,nickname,email,status) '
                'VALUES (%s,%s,%s,%s,%s,%s)',
                (u, _pbkdf2(p, salt), salt, (nickname or u)[:90],
                 (email or '').strip()[:120] or None, 1 if status else 0))
            return cur.lastrowid


def admin_update_user(uid, nickname=None, email=None, status=None, password=None):
    """管理员修改账户：传了哪个字段改哪个；password 传则重新加密。返回是否命中"""
    sets, args = [], []
    if nickname is not None:
        sets.append('nickname=%s'); args.append(nickname.strip()[:90])
    if email is not None:
        sets.append('email=%s'); args.append(email.strip()[:120] or None)
    if status is not None:
        sets.append('status=%s'); args.append(1 if status else 0)
    if password:
        salt = _new_salt()
        sets.append('password_hash=%s'); sets.append('salt=%s')
        args += [_pbkdf2(password, salt), salt]
    if not sets:
        return False
    args.append(uid)
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('UPDATE users SET ' + ','.join(sets) + ' WHERE id=%s', args)
            return cur.rowcount > 0


def admin_delete_user(uid):
    """管理员删除账户：先清子表（答题/会话/进度/日志）再删用户，事务保证一致。返回是否命中"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM answer_records WHERE user_id=%s', (uid,))
            cur.execute('DELETE FROM sessions WHERE user_id=%s', (uid,))
            cur.execute('DELETE FROM user_progress WHERE user_id=%s', (uid,))
            cur.execute('UPDATE login_logs SET user_id=NULL WHERE user_id=%s', (uid,))
            cur.execute('DELETE FROM users WHERE id=%s', (uid,))
            return cur.rowcount > 0


# ============ 分类管理（增/改/删/查） ============

def cat_list():
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id,name,descr,created_at FROM categories ORDER BY id')
            rows = cur.fetchall()
    return [{'id': r[0], 'name': r[1], 'descr': r[2], 'created_at': str(r[3])}
            for r in rows]


def cat_add(name, descr=''):
    """新增分类：重名返回 None，成功返回 id"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id FROM categories WHERE name=%s', (name,))
            if cur.fetchone():
                return None
            cur.execute('INSERT INTO categories (name,descr) VALUES (%s,%s)',
                        (name.strip()[:60], (descr or '').strip()[:200]))
            return cur.lastrowid


def cat_update(cid, name=None, descr=None):
    sets, args = [], []
    if name is not None:
        sets.append('name=%s'); args.append(name.strip()[:60])
    if descr is not None:
        sets.append('descr=%s'); args.append(descr.strip()[:200])
    if not sets:
        return False
    args.append(cid)
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('UPDATE categories SET ' + ','.join(sets) + ' WHERE id=%s', args)
            return cur.rowcount > 0


def cat_delete(cid):
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM categories WHERE id=%s', (cid,))
            return cur.rowcount > 0


# ============ 用户头像（存数据库 BLOB） ============

def save_avatar(uid, data):
    """头像图片字节写入 users.avatar（MEDIUMBLOB）。返回是否命中"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('UPDATE users SET avatar=%s WHERE id=%s', (data, uid))
            return cur.rowcount > 0


def avatar_of(uid):
    """读取头像字节；无头像或用户不存在返回 None"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT avatar FROM users WHERE id=%s', (uid,))
            row = cur.fetchone()
            return bytes(row[0]) if row and row[0] else None


# ============ 学习进度快照（数据库持久化，文件侧同步镜像） ============

def normalize_blob(blob):
    """校验进度快照结构并序列化；异常抛 DBError（不把脏数据写进库）"""
    if not isinstance(blob, dict) or blob.get('v') != 1 or not isinstance(blob.get('p'), dict):
        raise DBError('进度数据无效')
    try:
        raw = json.dumps(blob, ensure_ascii=False, separators=(',', ':'))
    except (TypeError, ValueError):
        raise DBError('进度数据无法序列化')
    if len(raw.encode('utf-8')) > MAX_PROGRESS_BYTES:
        raise DBError('进度数据过大')
    return raw


def save_progress(u, blob):
    """写入/更新学习进度快照。用户不在 MySQL（文件降级账号）时返回 False。
    结构非法或超限抛 DBError；数据库不可用同样抛 DBError，由上层降级文件。"""
    raw = normalize_blob(blob)
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id FROM users WHERE username=%s', (u,))
            row = cur.fetchone()
            if not row:
                return False
            cur.execute(
                'INSERT INTO user_progress (user_id,blob,updated_at) VALUES (%s,%s,NOW()) '
                'ON DUPLICATE KEY UPDATE blob=VALUES(blob), updated_at=NOW()',
                (row[0], raw))
    return True


def progress_of(u):
    """读取学习进度快照；无记录/结构损坏返回 None，数据库异常抛 DBError"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT p.blob FROM user_progress p JOIN users u ON u.id=p.user_id '
                'WHERE u.username=%s', (u,))
            row = cur.fetchone()
    if not row or not row[0]:
        return None
    try:
        blob = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return blob if isinstance(blob, dict) else None


# ---------------- 答题 ----------------
def _norm_blank(s):
    """填空判题：去全部空白，英文统一小写"""
    return ''.join(str(s).split()).lower()


def quiz_questions():
    """题库列表（不泄露标准答案）"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id,chapter,qtype,title,options,score FROM questions ORDER BY id')
            rows = cur.fetchall()
    out = []
    for qid, ch, qt, ti, op, sc in rows:
        out.append({'id': qid, 'chapter': ch, 'qtype': qt, 'title': ti,
                    'options': json.loads(op) if op else None, 'score': sc})
    return out


def quiz_submit(u, qid, answer):
    """提交作答：服务端判题 + 写答题记录（事务）。返回 (correct, gain, standard_answer)"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id FROM users WHERE username=%s', (u,))
            row = cur.fetchone()
            if not row:
                raise DBError('用户不存在')
            uid = row[0]
            cur.execute('SELECT qtype,answer,score FROM questions WHERE id=%s', (qid,))
            q = cur.fetchone()
            if not q:
                raise DBError('题目不存在')
            qtype, std, qscore = q
            ans = str(answer or '').strip()[:255]
            if qtype == 'choice':
                correct = ans.upper() == str(std).strip().upper()
            else:
                correct = _norm_blank(ans) in [_norm_blank(x) for x in str(std).split('|')]
            gain = int(qscore) if correct else 0
            cur.execute(
                'INSERT INTO answer_records (user_id,question_id,answer,is_correct,score) '
                'VALUES (%s,%s,%s,%s,%s)',
                (uid, qid, ans, 1 if correct else 0, gain))
    return correct, gain, std


def quiz_history(u, limit=100):
    """答题历史（最新在前，含题目与标准答案便于复盘）"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT r.question_id,q.chapter,q.qtype,q.title,r.answer,q.answer,'
                'r.is_correct,r.score,r.answered_at '
                'FROM answer_records r JOIN questions q ON q.id=r.question_id '
                'JOIN users u ON u.id=r.user_id '
                'WHERE u.username=%s ORDER BY r.id DESC LIMIT %s', (u, int(limit)))
            rows = cur.fetchall()
    return [{'qid': r[0], 'chapter': r[1], 'qtype': r[2], 'title': r[3], 'my': r[4],
             'std': r[5], 'correct': bool(r[6]), 'score': r[7],
             'at': r[8].strftime('%Y-%m-%d %H:%M:%S') if isinstance(r[8], datetime.datetime) else str(r[8])}
            for r in rows]


def quiz_stats(u):
    """答题统计：总次数/正确数/正确率/总得分/覆盖篇目/各篇明细
    注意：MySQL SUM() 返回 Decimal，不可 JSON 序列化，统一强转 int"""
    with lease() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT COUNT(*),COALESCE(SUM(r.is_correct),0),COALESCE(SUM(r.score),0) '
                'FROM answer_records r JOIN users u ON u.id=r.user_id WHERE u.username=%s', (u,))
            total, right, gained = cur.fetchone()
            per = {}
            if total:
                cur.execute(
                    'SELECT q.chapter,COUNT(*),COALESCE(SUM(r.is_correct),0) '
                    'FROM answer_records r JOIN questions q ON q.id=r.question_id '
                    'JOIN users u ON u.id=r.user_id WHERE u.username=%s '
                    'GROUP BY q.chapter ORDER BY COUNT(*) DESC', (u,))
                for ch, c, r in cur.fetchall():
                    per[ch] = {'times': int(c), 'right': int(r)}
    total, right, gained = int(total), int(right), int(gained)
    return {'total': total, 'right': right,
            'rate': round(right / total * 100, 1) if total else 0.0,
            'gained': gained, 'chapters': len(per), 'per': per}


def log_login(u, ip='', success=1, msg=''):
    """补记登录日志（供文件降级通道使用，user_id 可为 NULL）"""
    try:
        with lease() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'INSERT INTO login_logs (user_id,username,ip,success,msg) '
                    'VALUES ((SELECT id FROM users WHERE username=%s),%s,%s,%s,%s)',
                    (u, u, ip, 1 if success else 0, msg))
    except DBError:
        pass   # 日志补记失败不影响主流程


# ---------------- 题库种子（7 篇课文 × 4 题 = 28 题） ----------------
SEED_QUESTIONS = [
    # 小石潭记
    {'chapter': '小石潭记', 'qtype': 'choice', 'title': '「潭中鱼可百许头」中「可」的意思是？',
     'options': ['A. 大约', 'B. 可以', 'C. 能够', 'D. 可爱'], 'answer': 'A'},
    {'chapter': '小石潭记', 'qtype': 'choice', 'title': '作者游小石潭的情感变化总体是？',
     'options': ['A. 始终欢快', 'B. 先乐后凄清', 'C. 始终忧伤', 'D. 平静无波'], 'answer': 'B'},
    {'chapter': '小石潭记', 'qtype': 'choice', 'title': '「斗折蛇行」形容的是？',
     'options': ['A. 溪身曲折', 'B. 岸势交错', 'C. 竹林摇曳', 'D. 日光浮动'], 'answer': 'A'},
    {'chapter': '小石潭记', 'qtype': 'blank', 'title': '补全：青树翠蔓，______，参差披拂。',
     'options': None, 'answer': '蒙络摇缀'},
    # 桃花源记
    {'chapter': '桃花源记', 'qtype': 'choice', 'title': '桃花源中人的祖先为躲避什么来到此处？',
     'options': ['A. 秦时战乱', 'B. 苛重赋税', 'C. 自然天灾', 'D. 沉重徭役'], 'answer': 'A'},
    {'chapter': '桃花源记', 'qtype': 'choice', 'title': '渔人离开时「处处志之」的目的是？',
     'options': ['A. 便于再寻', 'B. 赠别留念', 'C. 炫耀见闻', 'D. 遵桃源人所嘱'], 'answer': 'A'},
    {'chapter': '桃花源记', 'qtype': 'choice', 'title': '「不足为外人道也」体现了桃源人怎样的心思？',
     'options': ['A. 不愿外人惊扰', 'B. 炫耀富足', 'C. 邀人来访', 'D. 嘲笑渔人'], 'answer': 'A'},
    {'chapter': '桃花源记', 'qtype': 'blank', 'title': '补全：黄发垂髫，______。',
     'options': None, 'answer': '并怡然自乐'},
    # 陋室铭
    {'chapter': '陋室铭', 'qtype': 'choice', 'title': '「斯是陋室，惟吾德馨」中「馨」意为？',
     'options': ['A. 德行美好如香远播', 'B. 屋室破旧', 'C. 空间狭窄', 'D. 香草满堂'], 'answer': 'A'},
    {'chapter': '陋室铭', 'qtype': 'choice', 'title': '「可以调素琴、阅金经」表现主人怎样的生活？',
     'options': ['A. 安贫乐道', 'B. 追求奢华', 'C. 忙于公务', 'D. 闲极无聊'], 'answer': 'A'},
    {'chapter': '陋室铭', 'qtype': 'choice', 'title': '结尾引孔子语「何陋之有」意在？',
     'options': ['A. 自比君子，陋室不陋', 'B. 抱怨条件差', 'C. 炫耀学问', 'D. 谦虚客套'], 'answer': 'A'},
    {'chapter': '陋室铭', 'qtype': 'blank', 'title': '补全：苔痕上阶绿，______。',
     'options': None, 'answer': '草色入帘青'},
    # 爱莲说
    {'chapter': '爱莲说', 'qtype': 'choice', 'title': '「出淤泥而不染」形容莲花什么品质？',
     'options': ['A. 洁身自好', 'B. 争奇斗艳', 'C. 随波逐流', 'D. 孤芳自赏'], 'answer': 'A'},
    {'chapter': '爱莲说', 'qtype': 'choice', 'title': '文中「牡丹」象征哪类人？',
     'options': ['A. 追名逐利的富贵者', 'B. 隐逸高士', 'C. 谦谦君子', 'D. 山野村夫'], 'answer': 'A'},
    {'chapter': '爱莲说', 'qtype': 'choice', 'title': '「亭亭净植」中「植」意为？',
     'options': ['A. 笔直挺立', 'B. 种植', 'C. 移栽', 'D. 枯萎'], 'answer': 'A'},
    {'chapter': '爱莲说', 'qtype': 'blank', 'title': '补全：莲之出淤泥而不染，______。',
     'options': None, 'answer': '濯清涟而不妖'},
    # 记承天寺夜游
    {'chapter': '记承天寺夜游', 'qtype': 'choice', 'title': '「庭下如积水空明」写的是？',
     'options': ['A. 月光洒庭澄澈如水', 'B. 庭院积水成灾', 'C. 池塘游鱼可数', 'D. 夜雨连绵不绝'], 'answer': 'A'},
    {'chapter': '记承天寺夜游', 'qtype': 'choice', 'title': '「闲人」二字表达了作者怎样的心境？',
     'options': ['A. 贬谪中旷达自嘲', 'B. 百无聊赖的懒惰', 'C. 归隐田园的决心', 'D. 急于建功立业'], 'answer': 'A'},
    {'chapter': '记承天寺夜游', 'qtype': 'choice', 'title': '「念无与为乐者」中「念」意为？',
     'options': ['A. 考虑、想到', 'B. 思念', 'C. 诵读', 'D. 后悔'], 'answer': 'A'},
    {'chapter': '记承天寺夜游', 'qtype': 'blank', 'title': '补全：但少闲人如吾两人者____。',
     'options': None, 'answer': '耳'},
    # 三峡
    {'chapter': '三峡', 'qtype': 'choice', 'title': '三峡夏水的特点是？',
     'options': ['A. 水势迅疾', 'B. 清浅见底', 'C. 水位骤降', 'D. 平缓安静'], 'answer': 'A'},
    {'chapter': '三峡', 'qtype': 'choice', 'title': '「自非亭午夜分，不见曦月」说明三峡？',
     'options': ['A. 山高谷深遮天蔽日', 'B. 常年阴雨连绵', 'C. 昼夜明暗不分', 'D. 云雾缭绕如仙'], 'answer': 'A'},
    {'chapter': '三峡', 'qtype': 'choice', 'title': '猿鸣「哀转久绝」渲染了怎样的气氛？',
     'options': ['A. 秋日萧瑟凄清', 'B. 春日生机盎然', 'C. 夏日喧腾热烈', 'D. 冬日素净安静'], 'answer': 'A'},
    {'chapter': '三峡', 'qtype': 'blank', 'title': '补全：重岩叠嶂，隐天蔽日，自非亭午夜分，______。',
     'options': None, 'answer': '不见曦月'},
    # 答谢中书书
    {'chapter': '答谢中书书', 'qtype': 'choice', 'title': '「山川之美，古来共谈」中「共谈」意为？',
     'options': ['A. 共同欣赏谈论', 'B. 一起著书立说', 'C. 互相争辩', 'D. 都曾游历'], 'answer': 'A'},
    {'chapter': '答谢中书书', 'qtype': 'choice', 'title': '「夕日欲颓，沉鳞竞跃」中「沉鳞」指？',
     'options': ['A. 潜游水中的鱼', 'B. 沉没的船', 'C. 龟鳖之类', 'D. 水中荇藻'], 'answer': 'A'},
    {'chapter': '答谢中书书', 'qtype': 'choice', 'title': '文末「自康乐以来，未复有能与其奇者」感叹的是？',
     'options': ['A. 能赏奇山秀水之人稀少', 'B. 谢灵运后再无才子', 'C. 山水之美已然不再', 'D. 世人皆忙于功名'], 'answer': 'A'},
    {'chapter': '答谢中书书', 'qtype': 'blank', 'title': '补全：晓雾将歇，______。',
     'options': None, 'answer': '猿鸟乱鸣'},
]
