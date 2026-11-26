/**
 * OpenCalc 云端同步 —— 整表快照读写
 *
 * 设计要点
 *  - 云端不存"逐条记录"，每张表只存**一个文档**（快照），所以一次同步只有 1~2 次调用
 *    这样既不吃配额，也不会因为逐条写导致云函数 3 秒超时
 *  - 冲突合并全部在客户端做（按每条记录的 _ts 比大小），云函数这里只负责存取，保持无状态
 *  - 集合 oc_snapshots 文档结构：
 *      { rows: [{_pk, _ts, _deleted, data}], count, device, pushed_at }
 *
 * 入参：
 *   { action:'push', table:'equity_daily', device:'PC-xxx', rows:[...] }
 *   { action:'pull', table:'equity_daily' }
 * 返回：{ ok:true, count:n } / { ok:true, rows:[...], pushed_at:1700000000000 }
 */
const cloud = require('wx-server-sdk')

cloud.init({ env: cloud.DYNAMIC_CURRENT_ENV })
const db = cloud.database()

const COLL = 'oc_snapshots'
// 白名单：只允许同步这几张表（防止误传别的表上来）
const ALLOWED = ['equity_daily', 'records']
const MAX_BYTES = 900 * 1024   // 留足余量（event/文档都有大小限制）

let _collReady = false
async function ensureColl() {
  if (_collReady) return
  try {
    await db.createCollection(COLL)
  } catch (e) {
    // 已存在会抛错，忽略即可
  }
  _collReady = true
}

exports.main = async (event) => {
  const action = String((event && event.action) || '')
  const table = String((event && event.table) || '')
  if (ALLOWED.indexOf(table) < 0) {
    return { ok: false, error: 'table not allowed: ' + table }
  }
  try {
    await ensureColl()

    if (action === 'push') {
      const rows = Array.isArray(event.rows) ? event.rows : []
      const payload = {
        rows: rows,
        count: rows.length,
        device: String(event.device || ''),
        pushed_at: Date.now(),
      }
      const size = JSON.stringify(payload).length
      if (size > MAX_BYTES) {
        return { ok: false, error: 'snapshot too large: ' + size }
      }
      await db.collection(COLL).doc(table).set({ data: payload })
      return { ok: true, count: rows.length, bytes: size }
    }

    if (action === 'pull') {
      try {
        const r = await db.collection(COLL).doc(table).get()
        const d = r.data || {}
        const rows = Array.isArray(d.rows) ? d.rows : []
        return { ok: true, rows: rows, count: rows.length,
                 pushed_at: d.pushed_at || 0, device: d.device || '' }
      } catch (e) {
        // 文档还不存在 = 第一次同步，返回空快照（不是错误）
        return { ok: true, rows: [], count: 0, note: 'empty' }
      }
    }

    return { ok: false, error: 'unknown action: ' + action }
  } catch (e) {
    return { ok: false, error: String((e && e.message) || e) }
  }
}
