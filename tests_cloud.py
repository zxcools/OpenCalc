"""cloud_sync 的单元测试（不联网：把 _http_json 换成内存里的假云端）

跑法：python tests_cloud.py
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

TMP = os.path.join(tempfile.gettempdir(), "oc_cloud_test")
if os.path.isdir(TMP):
    shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP)
os.environ["OC_NO_TAKEOVER"] = "1"
os.environ["OC_DATA_DIR"] = TMP

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cloud_sync as cs  # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  OK   %s" % name)
    else:
        FAIL += 1
        print("  FAIL %s | %s" % (name, detail))


# ---------------- 假云端 ----------------
CLOUD = {}
CALLS = {"token": 0, "push": 0, "pull": 0}


def fake_http(url, payload=None, timeout=None):
    if "cgi-bin/token" in url:
        CALLS["token"] += 1
        # 参数名必须是 secret（写成 appsecret 微信会报 41004），这里守一道
        assert "secret=" in url and "appsecret=" not in url, "token 参数名写错了: " + url
        return {"access_token": "FAKE_TOKEN", "expires_in": 7200}
    assert "invokecloudfunction" in url, url
    tbl = payload["table"]
    act = payload["action"]
    if act == "push":
        CALLS["push"] += 1
        CLOUD[tbl] = {"rows": payload["rows"], "pushed_at": int(time.time() * 1000),
                      "device": payload.get("device")}
        return {"errcode": 0, "resp_data": json.dumps({"ok": True, "count": len(payload["rows"])})}
    if act == "pull":
        CALLS["pull"] += 1
        snap = CLOUD.get(tbl) or {"rows": []}
        return {"errcode": 0, "resp_data": json.dumps(
            {"ok": True, "rows": snap["rows"], "count": len(snap["rows"])})}
    raise AssertionError("bad action " + act)


cs._http_json = fake_http


# ---------------- 造库 ----------------
_DB_N = [0]


def new_db():
    """每次用新的库文件名（同一个文件被上一个连接占着，Windows 上删不掉）"""
    _DB_N[0] += 1
    p = os.path.join(TMP, "funds_%d.db" % _DB_N[0])
    c = sqlite3.connect(p)
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE equity_daily (d TEXT PRIMARY KEY, equity REAL, available REAL,"
              " note TEXT, created_at TEXT, updated_at TEXT)")
    c.execute("CREATE TABLE records (strategy TEXT, year INT, month INT, initial_equity REAL,"
              " end_equity REAL, cash_flow REAL, note TEXT, created_at TEXT, updated_at TEXT)")
    cs.ensure_local(c)
    return c


def write_cfg(ok=True):
    p = os.path.join(TMP, "cloud_config.json")
    if os.path.isfile(p):
        os.remove(p)
    if not ok:
        return
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"appid": "wxTEST", "appsecret": "sec", "env": "cloud1-test"}, f)


def clear_state():
    for n in ("cloud_state.json", "cloud_token.json"):
        p = os.path.join(TMP, n)
        if os.path.isfile(p):
            os.remove(p)


print("\n== cloud_sync 基础 ==")
write_cfg(False)
c = new_db()
r = cs.sync_all(c, TMP)
check("未配置时 sync_all 不报错、返回 not_configured",
      r.get("ok") is False and r.get("skipped") == "not_configured", str(r))
check("未配置时 status.configured=False", cs.status(TMP)["configured"] is False, str(cs.status(TMP)))

check("时间戳解析: '2026-11-25T22:00:00' 能转毫秒",
      cs._ts_of({"updated_at": "2026-11-25T22:00:00"}) > 1_700_000_000_000,
      str(cs._ts_of({"updated_at": "2026-11-25T22:00:00"})))
check("时间戳解析: 空/非法 → 0",
      cs._ts_of({"updated_at": None}) == 0 and cs._ts_of({"updated_at": "abc"}) == 0, "")
check("时间戳解析: 优先 updated_at",
      cs._ts_of({"updated_at": "2026-11-25T00:00:00", "created_at": "2026-01-01T00:00:00"})
      > cs._ts_of({"updated_at": "2026-01-01T00:00:00"}), "")

print("\n== push（本地 → 云端） ==")
write_cfg(True)
clear_state()
CLOUD.clear()
c = new_db()
c.execute("INSERT INTO equity_daily VALUES ('2026-11-24',134353,100000,'a','2026-11-24T15:10:00','2026-11-24T15:10:00')")
c.execute("INSERT INTO equity_daily VALUES ('2026-11-25',146426.12,111234.03,'b','2026-11-25T15:10:00','2026-11-25T15:10:00')")
r = cs.sync_all(c, TMP)
snap = CLOUD.get("equity_daily") or {}
check("push 后云端有 2 条", len(snap.get("rows") or []) == 2, str(len(snap.get("rows") or [])))
check("快照里每条带 _pk/_ts/data",
      all(("_pk" in x and "_ts" in x and "data" in x) for x in snap["rows"]), str(snap["rows"][:1]))
check("_pk = 日期", snap["rows"][0]["_pk"] == "2026-11-24", snap["rows"][0]["_pk"])
check("records 空表也推了空快照（不代表错误）", CLOUD.get("records") is not None, str(CLOUD.keys()))
check("token 只取了一次（有缓存）", CALLS["token"] == 1, str(CALLS))

print("\n== pull（云端 → 本地） ==")
# ⚠ 每次都要重新从 CLOUD 取：push 会把整个 dict 换掉，旧引用就失效了
snap = CLOUD["equity_daily"]
snap["rows"].append({"_pk": "2026-11-26", "_ts": cs._ts_of({"updated_at": "2026-11-26T15:10:00"}),
                     "_deleted": 0,
                     "data": {"d": "2026-11-26", "equity": 150000, "available": 120000,
                              "note": "手机录的", "created_at": "2026-11-26T15:10:00",
                              "updated_at": "2026-11-26T15:10:00"}})
r = cs.sync_all(c, TMP)
rows = {x["d"]: x for x in c.execute("SELECT * FROM equity_daily")}
check("云端新增的那条被拉进本地", "2026-11-26" in rows, str(list(rows)))
check("拉进来的字段完整", rows.get("2026-11-26")["equity"] == 150000
      and rows["2026-11-26"]["note"] == "手机录的", str(dict(rows.get("2026-11-26") or {})))
check("汇总里 pull 计数正确", r["tables"]["equity_daily"]["pull"]["pulled"] == 1,
      str(r["tables"]["equity_daily"]))

print("\n== 冲突：云端更新 → 覆盖本地 ==")
snap = CLOUD["equity_daily"]
row26 = [x for x in snap["rows"] if x["_pk"] == "2026-11-26"][0]
row26["data"]["equity"] = 199999                    # 云端把 11-26 改了
row26["_ts"] = cs._ts_of({"updated_at": "2026-11-26T20:00:00"})
cs.sync_all(c, TMP)
v = c.execute("SELECT equity FROM equity_daily WHERE d='2026-11-26'").fetchone()[0]
check("云端 _ts 更大 → 本地被覆盖成 199999", v == 199999, str(v))

print("\n== 冲突：本地更新 → 不被覆盖 ==")
c.execute("UPDATE equity_daily SET equity=123456, updated_at='2026-11-27T09:00:00' WHERE d='2026-11-26'")
c.commit()
cs.touch(c, "equity_daily", "2026-11-26",
         cs._ts_of({"updated_at": "2026-11-27T09:00:00"}))
cs.sync_all(c, TMP)
v = c.execute("SELECT equity FROM equity_daily WHERE d='2026-11-26'").fetchone()[0]
check("本地 _ts 更大 → 本地保留 123456", v == 123456, str(v))
cloud_v = [x for x in CLOUD["equity_daily"]["rows"] if x["_pk"] == "2026-11-26"][0]["data"]["equity"]
check("push 把本地的新值推上去了", cloud_v == 123456, str(cloud_v))

print("\n== 删除：墓碑传播 ==")
c.execute("DELETE FROM equity_daily WHERE d='2026-11-26'")
c.commit()
cs.tombstone(c, "equity_daily", "2026-11-26", int(time.time() * 1000))
cs.sync_all(c, TMP)
hits = [x for x in CLOUD["equity_daily"]["rows"] if x["_pk"] == "2026-11-26"]
check("云端同一 pk 只有一条（不会活行+墓碑并存）", len(hits) == 1, str(hits))
check("墓碑推上去带 _deleted=1", bool(hits) and hits[0].get("_deleted") == 1, str(hits))
check("推完墓碑表清空（不会反复发）",
      c.execute("SELECT COUNT(*) FROM sync_tombstone").fetchone()[0] == 0, "")

# 另一台设备拉到墓碑 → 本地也删
c2 = new_db()
c2.execute("INSERT INTO equity_daily VALUES ('2026-11-26',1,1,'','2026-11-26T00:00:00','2026-11-26T00:00:00')")
c2.commit()
clear_state()
r = cs.sync_all(c2, TMP)
check("另一台设备拉到墓碑 → 本地那条被删掉",
      c2.execute("SELECT COUNT(*) FROM equity_daily WHERE d='2026-11-26'").fetchone()[0] == 0,
      str(r["tables"]["equity_daily"]["pull"]))

print("\n== 复合主键（records） ==")
c.execute("INSERT INTO records (strategy,year,month,initial_equity,end_equity,cash_flow,note,"
          "created_at,updated_at) VALUES ('期权买方',2026,10,107436,134353,3000,'x',"
          "'2026-11-01T00:00:00','2026-11-01T00:00:00')")
c.commit()
cs.sync_all(c, TMP)
rec = [x for x in CLOUD["records"]["rows"] if x["_pk"] == "期权买方|2026|10"]
check("复合主键拼成 '策略|年|月'", len(rec) == 1, str([x["_pk"] for x in CLOUD["records"]["rows"]]))
c3 = new_db()
clear_state()
cs.sync_all(c3, TMP)
got = c3.execute("SELECT * FROM records").fetchall()
check("复合主键能从云端还原到另一台设备", len(got) == 1 and got[0]["strategy"] == "期权买方",
      str([dict(x) for x in got]))

print("\n== 容错 ==")
cs._http_json = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network down"))
r = cs.sync_all(c, TMP)
check("网络炸了 → ok=False，但不抛异常", r.get("ok") is False and "error" in str(r["tables"]),
      str(r["tables"]))
cs._http_json = fake_http

c.execute("DROP TABLE records")      # 表不存在也要能跑
c.commit()
clear_state()
try:
    r = cs.sync_all(c, TMP)
    check("本地缺某张表时不崩（跳过该表）", True, "")
except Exception as e:  # noqa: BLE001
    check("本地缺某张表时不崩（跳过该表）", False, str(e))

print("\n================================")
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
