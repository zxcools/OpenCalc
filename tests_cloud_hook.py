"""验证 main.py 里的云同步埋点（写库→待同步、删除→墓碑、sync_now 能跑通）

不联网：cloud_sync._http_json 换成内存假云端。
跑法：python tests_cloud_hook.py
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

TMP = os.path.join(tempfile.gettempdir(), "oc_cloud_hook")
if os.path.isdir(TMP):
    shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP)
os.environ["OC_NO_TAKEOVER"] = "1"
os.environ["OC_NO_AUTO_BACKUP"] = "1"
os.environ["OC_DATA_DIR"] = TMP

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import main            # noqa: E402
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


CLOUD = {}


def fake_http(url, payload=None, timeout=None):
    if "cgi-bin/token" in url:
        return {"access_token": "FAKE", "expires_in": 7200}
    tbl, act = payload["table"], payload["action"]
    if act == "push":
        CLOUD[tbl] = {"rows": payload["rows"], "pushed_at": int(time.time() * 1000)}
        return {"errcode": 0, "resp_data": json.dumps({"ok": True, "count": len(payload["rows"])})}
    snap = CLOUD.get(tbl) or {"rows": []}
    return {"errcode": 0, "resp_data": json.dumps({"ok": True, "rows": snap["rows"]})}


cs._http_json = fake_http
main._CLOUD_CFG["key"] = None

print("\n== 未配置：埋点必须完全不动作 ==")
main.equity_upsert("2026-11-24", 134353, 100000, "未配置时录的")
conn = main._fund_db()
cs.ensure_local(conn)
n = conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0]
check("没有 cloud_config.json → 不写 sync_state（不产生无谓开销）", n == 0, str(n))

print("\n== 配置后：写库/删除要留下痕迹 ==")
with open(os.path.join(TMP, "cloud_config.json"), "w", encoding="utf-8") as f:
    json.dump({"appid": "wxTEST", "appsecret": "sec", "env": "cloud1-test"}, f)
main._CLOUD_CFG["key"] = None     # 让 mtime 缓存失效（同秒写入 mtime 可能相同）

main.equity_upsert("2026-11-24", 134353, 100000, "改过")
n = conn.execute("SELECT COUNT(*) FROM sync_state WHERE tbl='equity_daily'").fetchone()[0]
check("equity_upsert 后 sync_state 有记录", n == 1, str(n))

main.equity_upsert("2026-11-25", 146426.12, 111234.03, "再录一天")
n = conn.execute("SELECT COUNT(*) FROM sync_state WHERE tbl='equity_daily'").fetchone()[0]
check("再录一天 → sync_state 变 2 条", n == 2, str(n))

main.equity_delete("2026-11-25")
t = conn.execute("SELECT COUNT(*) FROM sync_tombstone WHERE tbl='equity_daily'").fetchone()[0]
check("equity_delete → 留下 1 条墓碑", t == 1, str(t))
n = conn.execute("SELECT COUNT(*) FROM sync_state WHERE tbl='equity_daily'").fetchone()[0]
check("删除后 sync_state 只剩 1 条（被删的那条移出）", n == 1, str(n))

print("\n== 云同步接口 ==")
st = main.cloud_status()
check("cloud_status 认出已配置", st.get("configured") is True, str(st))

r = main.cloud_sync_now()
check("cloud_sync_now 跑通", r.get("ok") is True, str(r)[:200])
check("云端收到 equity_daily 快照（1 活 + 1 墓碑）",
      len(CLOUD.get("equity_daily", {}).get("rows") or []) == 2,
      str(len(CLOUD.get("equity_daily", {}).get("rows") or [])))
dele = [x for x in CLOUD["equity_daily"]["rows"] if x.get("_deleted")]
check("墓碑被推上去", len(dele) == 1 and dele[0]["_pk"] == "2026-11-25", str(dele))
check("推完墓碑表清空", conn.execute("SELECT COUNT(*) FROM sync_tombstone").fetchone()[0] == 0, "")

print("\n== 资金曲线也要同步 ==")
main.fund_upsert("期权买方", 2026, 11, 134353, 150000, 0, "月")
n = conn.execute("SELECT COUNT(*) FROM sync_state WHERE tbl='records'").fetchone()[0]
check("fund_upsert 后 sync_state 有 records 记录", n >= 1, str(n))
r = main.cloud_sync_now(tables=["records"])
check("records 同步成功", r.get("ok") is True, str(r)[:160])
rpk = [x["_pk"] for x in (CLOUD.get("records", {}).get("rows") or [])]
check("records 的 pk 是 策略|年|月", "期权买方|2026|11" in rpk, str(rpk))

print("\n== 禁用的开关 ==")
os.environ["OC_NO_CLOUD_SYNC"] = "1"
before = conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0]
main.equity_upsert("2026-11-26", 1, 1, "x")
after = conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0]
check("OC_NO_CLOUD_SYNC=1 时埋点不动作（测试防污染）", before == after, "%d→%d" % (before, after))
os.environ.pop("OC_NO_CLOUD_SYNC", None)

print("\n================================")
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
