"""云端同步（微信云开发）—— 本地 SQLite 主库 ⇄ 云数据库副本

设计
----
1. **本地 SQLite 是唯一权威源**：读写/计算/统计/备份全在本地，云端只是中转
2. 云端只存**整表快照**（一个集合 `oc_snapshots`，每张表一个文档），
   所以一次同步只有 1~2 次云函数调用 —— 配额和耗时都可控，不会因为逐条写超时
3. 冲突用 **LWW**：每条记录带 `_ts`（毫秒，来自 updated_at），大的赢
4. 删除用**墓碑**：物理删除时在 `sync_tombstone` 记一行，同步时带 `_deleted=1` 上去，
   否则「A 端删了、B 端还留着」会被拉回来
5. 任何失败都只在日志里记一行，**绝不影响本地功能**

v1 同步范围：equity_daily（账户K线）+ records（资金曲线月度）
   trade_records 手机端 v1 不展示，等要做「看持仓」时再加（行多，需要分片）

CLI 自检：
    python cloud_sync.py status
    python cloud_sync.py sync
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime

# ===== 同步范围 =====
# pk: 本地主键列（复合键按顺序拼成 pk 串）
TABLES = {
    "equity_daily": {"cloud": "oc_snapshots", "pk": ["d"]},
    "records": {"cloud": "oc_snapshots", "pk": ["strategy", "year", "month"]},
}

TOKEN_URL = "https://api.weixin.qq.com/cgi-bin/token"
INVOKE_URL = "https://api.weixin.qq.com/tcb/invokecloudfunction"
FUNC_NAME = "ocSync"
HTTP_TIMEOUT = 15
DEVICE = (socket.gethostname() or "pc")[:32]

_LOCK = threading.Lock()


# ---------------------------------------------------------------- 配置 / 凭证

def config_path(data_dir):
    return os.path.join(data_dir, "cloud_config.json")


def load_config(data_dir):
    """读 cloud_config.json；缺失/字段不全 → None（视为未启用，不报错）"""
    p = config_path(data_dir)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:  # noqa: BLE001
        return None
    appid = str(cfg.get("appid") or "").strip()
    secret = str(cfg.get("appsecret") or "").strip()
    env = str(cfg.get("env") or "").strip()
    if not (appid and secret and env):
        return None
    return {"appid": appid, "appsecret": secret, "env": env,
            "enabled": bool(cfg.get("enabled", True))}


def _token_file(data_dir):
    return os.path.join(data_dir, "cloud_token.json")


def _load_token(data_dir, appid):
    """access_token 缓存；提前 5 分钟视为过期，避免踩 42001 边界"""
    try:
        with open(_token_file(data_dir), "r", encoding="utf-8") as f:
            d = json.load(f)
        if d.get("appid") == appid and d.get("token") and d.get("expire_at", 0) > time.time() + 300:
            return d["token"]
    except Exception:  # noqa: BLE001
        pass
    return None


def _save_token(data_dir, appid, token, expires_in):
    try:
        with open(_token_file(data_dir), "w", encoding="utf-8") as f:
            json.dump({"appid": appid, "token": token,
                       "expire_at": time.time() + int(expires_in or 7200)}, f)
        try:
            os.chmod(_token_file(data_dir), 0o600)
        except OSError:
            pass
    except Exception:  # noqa: BLE001
        pass


def _http_json(url, payload=None, timeout=HTTP_TIMEOUT):
    data = None
    hdrs = {"User-Agent": "OpenCalc-CloudSync/1.0"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def get_token(cfg, data_dir):
    tok = _load_token(data_dir, cfg["appid"])
    if tok:
        return tok
    # ⚠ 微信这个接口的参数名是 **secret**，不是 appsecret
    #   写成 appsecret 会返回 errcode 41004 "appsecret missing"（看着像没传参数，其实传错名字了）
    #   官方：GET /cgi-bin/token?grant_type=client_credential&appid=APPID&secret=APPSECRET
    qs = urllib.parse.urlencode({"grant_type": "client_credential",
                                 "appid": cfg["appid"], "secret": cfg["appsecret"]})
    d = _http_json(TOKEN_URL + "?" + qs)
    tok = d.get("access_token")
    if not tok:
        raise RuntimeError("取 access_token 失败: %s" % (d.get("errmsg") or d))
    _save_token(data_dir, cfg["appid"], tok, d.get("expires_in"))
    return tok


# ---------------------------------------------------------------- 本地元数据

def ensure_local(conn):
    """同步元数据表（不动业务表结构）"""
    conn.execute("CREATE TABLE IF NOT EXISTS sync_state ("
                 " tbl TEXT NOT NULL, pk TEXT NOT NULL, ts INTEGER NOT NULL,"
                 " PRIMARY KEY (tbl, pk))")
    conn.execute("CREATE TABLE IF NOT EXISTS sync_tombstone ("
                 " tbl TEXT NOT NULL, pk TEXT NOT NULL, ts INTEGER NOT NULL,"
                 " PRIMARY KEY (tbl, pk))")


def _ts_of(row):
    """updated_at / created_at → 毫秒时间戳；都没有 → 0（最旧）"""
    for key in ("updated_at", "created_at"):
        try:
            v = row[key]
        except (KeyError, IndexError):
            v = None
        if not v:
            continue
        s = str(v).strip().replace("/", "-")
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f",
                    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
            try:
                return int(datetime.strptime(s[:26], fmt).timestamp() * 1000)
            except ValueError:
                continue
    return 0


def _pk_of(spec, row):
    out = []
    for c in spec["pk"]:
        v = row[c] if c in row.keys() else ""
        out.append("" if v is None else str(v))
    return "|".join(out)


def touch(conn, tbl, pk, ts=None):
    """标记某主键"本地改过"（写库入口调用；纯本地，不联网）"""
    if tbl not in TABLES:
        return
    ensure_local(conn)
    conn.execute("INSERT INTO sync_state (tbl, pk, ts) VALUES (?,?,?) "
                 "ON CONFLICT(tbl, pk) DO UPDATE SET ts=excluded.ts",
                 (tbl, str(pk), int(ts if ts is not None else time.time() * 1000)))


def tombstone(conn, tbl, pk, ts=None):
    """记墓碑（物理删除时调用）"""
    if tbl not in TABLES:
        return
    ensure_local(conn)
    t = int(ts if ts is not None else time.time() * 1000)
    conn.execute("INSERT INTO sync_tombstone (tbl, pk, ts) VALUES (?,?,?) "
                 "ON CONFLICT(tbl, pk) DO UPDATE SET ts=excluded.ts", (tbl, str(pk), t))
    conn.execute("DELETE FROM sync_state WHERE tbl=? AND pk=?", (tbl, str(pk)))


def _columns(conn, tbl):
    return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % tbl)]


def _read_local(conn, tbl):
    """整表 → [{_pk, _ts, data}]"""
    try:
        cols = _columns(conn, tbl)
    except sqlite3.Error:
        return []
    if not cols:
        return []
    spec = TABLES[tbl]
    out = []
    for r in conn.execute("SELECT * FROM %s" % tbl):
        out.append({"_pk": _pk_of(spec, r), "_ts": _ts_of(r),
                    "data": {c: r[c] for c in cols}})
    return out


# ---------------------------------------------------------------- 云端调用

def invoke(cfg, data_dir, payload):
    tok = get_token(cfg, data_dir)
    qs = urllib.parse.urlencode({"access_token": tok, "env": cfg["env"], "name": FUNC_NAME})
    d = _http_json(INVOKE_URL + "?" + qs, payload)
    code = d.get("errcode", 0)
    if code in (40001, 40014, 42001):        # token 失效 → 清缓存重试一次
        try:
            os.remove(_token_file(data_dir))
        except OSError:
            pass
        tok = get_token(cfg, data_dir)
        qs = urllib.parse.urlencode({"access_token": tok, "env": cfg["env"], "name": FUNC_NAME})
        d = _http_json(INVOKE_URL + "?" + qs, payload)
        code = d.get("errcode", 0)
    if code:
        raise RuntimeError("云函数调用失败 [%s] %s" % (code, d.get("errmsg")))
    raw = d.get("resp_data") or "{}"
    res = json.loads(raw) if isinstance(raw, str) else (raw or {})
    if res.get("ok") is False:
        raise RuntimeError("云函数返回错误: %s" % (res.get("error") or res))
    return res


def push_table(conn, cfg, data_dir, tbl):
    """把本地整表（含墓碑）作为快照推上去
    ⚠ 同一个 pk 只能出现一次：本地已删（有墓碑）就把活行丢掉，否则云端会出现「活行+墓碑」两条
    ⚠ 推完要把每行的 ts 写进 sync_state 当基线 —— 不写的话下次 pull 判断不出"本地没改过"，
      会把云端同版本的记录全当成新数据重放（计数虚高，还可能覆盖本地）
    """
    live = {}
    for x in _read_local(conn, tbl):
        live[x["_pk"]] = {"_pk": x["_pk"], "_ts": x["_ts"], "_deleted": 0, "data": x["data"]}
    for r in conn.execute("SELECT pk, ts FROM sync_tombstone WHERE tbl=?", (tbl,)):
        live.pop(r["pk"], None)          # 本地已删 → 丢掉同 pk 的活行
        live[r["pk"]] = {"_pk": r["pk"], "_ts": r["ts"], "_deleted": 1, "data": None}
    rows = list(live.values())
    res = invoke(cfg, data_dir, {"action": "push", "table": tbl,
                                 "device": DEVICE, "rows": rows})
    if rows:
        conn.execute("DELETE FROM sync_tombstone WHERE tbl=?", (tbl,))
    # 同步基线：推上去的内容 = 本地当前状态
    for x in rows:
        if not x["_deleted"]:
            touch(conn, tbl, x["_pk"], x["_ts"])
    return {"pushed": int(res.get("count") or len(rows)), "cloud": TABLES[tbl]["cloud"]}


def _upsert_local(conn, tbl, doc):
    data = doc.get("data") or {}
    if not data:
        return False
    try:
        cols = _columns(conn, tbl)
    except sqlite3.Error:
        return False
    use = [c for c in cols if c in data]
    if not use:
        return False
    spec = TABLES[tbl]
    pk_vals = [data.get(c) for c in spec["pk"]]
    cond = " AND ".join("%s=?" % c for c in spec["pk"])
    has = conn.execute("SELECT 1 FROM %s WHERE %s" % (tbl, cond), pk_vals).fetchone()
    if has:
        conn.execute("UPDATE %s SET %s WHERE %s"
                     % (tbl, ", ".join("%s=?" % c for c in use), cond),
                     [data[c] for c in use] + pk_vals)
        return "update"
    conn.execute("INSERT INTO %s (%s) VALUES (%s)"
                 % (tbl, ", ".join(use), ", ".join("?" * len(use))),
                 [data[c] for c in use])
    return "insert"


def pull_table(conn, cfg, data_dir, tbl):
    """拉云端快照 → 逐条按 _ts 合并（云端更新的赢；本地更新的保留，等 push 覆盖）"""
    res = invoke(cfg, data_dir, {"action": "pull", "table": tbl})
    docs = res.get("rows") or []
    applied = skipped = removed = 0
    for doc in docs:
        try:
            pk = str(doc.get("_pk") or "")
            cts = int(doc.get("_ts") or 0)
        except (TypeError, ValueError):
            continue
        if not pk:
            continue
        spec = TABLES[tbl]
        pk_vals = pk.split("|") if len(spec["pk"]) > 1 else [pk]
        cond = " AND ".join("%s=?" % c for c in spec["pk"])
        row = conn.execute("SELECT ts FROM sync_state WHERE tbl=? AND pk=?", (tbl, pk)).fetchone()
        lts = int(row["ts"]) if row else 0
        tom = conn.execute("SELECT ts FROM sync_tombstone WHERE tbl=? AND pk=?", (tbl, pk)).fetchone()
        tts = int(tom["ts"]) if tom else 0
        if lts and lts == cts:                # 同一版本 → 幂等跳过（不写库、不计数）
            skipped += 1
            continue
        if tts and tts >= cts:                # 本地已删且不比云端旧 → 别把删掉的拉回来
            skipped += 1
            continue
        if lts and lts > cts:                 # 本地在云端版本之后又改过 → 保留本地
            skipped += 1
            continue
        if doc.get("_deleted"):
            cur = conn.execute("SELECT 1 FROM %s WHERE %s" % (tbl, cond), pk_vals).fetchone()
            if cur:
                conn.execute("DELETE FROM %s WHERE %s" % (tbl, cond), pk_vals)
                removed += 1
            conn.execute("DELETE FROM sync_state WHERE tbl=? AND pk=?", (tbl, pk))
            conn.execute("INSERT INTO sync_tombstone (tbl, pk, ts) VALUES (?,?,?) "
                         "ON CONFLICT(tbl, pk) DO UPDATE SET ts=excluded.ts", (tbl, pk, cts))
            continue
        if _upsert_local(conn, tbl, doc):
            applied += 1
            touch(conn, tbl, pk, cts)
        else:
            skipped += 1
    return {"pulled": applied, "skipped": skipped, "removed": removed,
            "cloud": TABLES[tbl]["cloud"]}


# ---------------------------------------------------------------- state / 入口

def _state_file(data_dir):
    return os.path.join(data_dir, "cloud_state.json")


def load_state(data_dir):
    try:
        with open(_state_file(data_dir), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(data_dir, st):
    try:
        with open(_state_file(data_dir), "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


def sync_all(conn, data_dir, tables=None, log=None):
    """一轮同步：**先 pull 再 push**（反了会把对方刚加的覆盖掉）
    任何异常都吞掉 → {"ok": False}，调用方不需要 try
    """
    def _log(msg):
        if log:
            try:
                log(msg)
            except Exception:  # noqa: BLE001
                pass

    cfg = load_config(data_dir)
    if not cfg or not cfg.get("enabled"):
        return {"ok": False, "skipped": "not_configured"}
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "skipped": "busy"}
    try:
        ensure_local(conn)
        out = {"ok": True, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "device": DEVICE, "tables": {}}
        for tbl in (tables or list(TABLES)):
            if tbl not in TABLES:
                continue
            try:
                pr = pull_table(conn, cfg, data_dir, tbl)
                pu = push_table(conn, cfg, data_dir, tbl)
                out["tables"][tbl] = {"pull": pr, "push": pu}
                _log("[cloud] %-13s 拉 %d / 删 %d / 推 %d"
                     % (tbl, pr["pulled"], pr["removed"], pu["pushed"]))
            except Exception as e:  # noqa: BLE001
                out["ok"] = False
                out["tables"][tbl] = {"error": str(e)[:200]}
                _log("[cloud] %-13s 失败: %s" % (tbl, str(e)[:140]))
        st = load_state(data_dir)
        st["last_sync"] = out["at"]
        st["last_ok"] = out["ok"]
        save_state(data_dir, st)
        return out
    finally:
        _LOCK.release()


def status(data_dir):
    cfg = load_config(data_dir)
    st = load_state(data_dir)
    return {"configured": bool(cfg), "enabled": bool(cfg and cfg.get("enabled")),
            "env": (cfg or {}).get("env", ""), "appid": (cfg or {}).get("appid", ""),
            "last_sync": st.get("last_sync", ""), "last_ok": st.get("last_ok")}


# ---------------------------------------------------------------- CLI

if __name__ == "__main__":
    import sys

    ddir = os.environ.get("OC_DATA_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data")
    mode = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    if mode == "status":
        print(json.dumps(status(ddir), ensure_ascii=False, indent=2))
    else:
        db = os.path.join(ddir, "funds.db")
        if not os.path.isfile(db):
            print("找不到库: %s" % db)
            sys.exit(1)
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        print(json.dumps(sync_all(c, ddir, log=print), ensure_ascii=False, indent=2))
