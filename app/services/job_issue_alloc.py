# -*- coding: utf-8 -*-
"""sl-job-issue 工单发料：按 Floor-Core 批次自动分配（公共逻辑）

一条外部工单发料申请（job + item + 申请量）会被拆成 N 条 kr_csi_interface 行：

  - 只取该物料在 **Floor-Core 库位**（库位名含 `floor`）的批次库存；
  - 批次按 **CreateDate 升序**（不是 lot 字符串序）依次扣减，能分多少分多少；
  - 每个批次一段，`documentnumber` 直接用工单号（同单号多行，靠 `line_seq` 区分）；
  - 全部批次用尽仍不足时，缺口单独生成一条 `lot=NULL` 的行（注定 CSI 失败），
    待仓库把库存转到 Floor-Core 后由人工「重发」重新分配。

批次头信息落 `kr_job_issue_batch`，行通过 `kr_csi_interface.batch_id` 关联。

这里只做「算 + 写」，不做 HTTP：入队由 routes/external.py 调用，
重发由 routes/csi_interface.py 调用，同步器提交前用 aggregate_floor_batches
做一次库存快照校验，三处共用同一套口径。
"""
import json
import logging
import uuid
from datetime import datetime

logger = logging.getLogger(__name__)

# 分配/缺口的数量容差：小于它视为 0（DECIMAL(18,4) 的精度在 1e-4）
EPS = 1e-6

API_JOB_ISSUE = 'sl-job-issue'

# kr_job_issue_batch.status
STATUS_ALLOCATED = 'allocated'      # 申请量已全部分配到批次（无缺口）
STATUS_PARTIAL = 'partial'          # 有缺口（缺口行 lot=NULL）
STATUS_SUCCEEDED = 'succeeded'      # 全部行过账成功
STATUS_FAILED = 'failed'            # 有行失败转人工

# 5 分钟窗口里算「成功入队」的批次状态：失败批次不算，允许立即重试
DUPLICATE_STATUSES = (STATUS_ALLOCATED, STATUS_PARTIAL, STATUS_SUCCEEDED)

# CSI 成功/反向状态（重发时保留，不删）
LINE_SUCCESS_STATUSES = ('SUCCESS', 'SUCCEEDED', 'REVERSED')

SHORTAGE_MSG = 'Floor-Core 可用批次已耗尽，缺 {qty} {unit}，请仓库转移库存后重发'


# ===================================================================== #
#  Floor-Core 批次快照（lot 聚合 + floor 过滤）
# ===================================================================== #
def _date_key(value):
    """CreateDate 归一化成可比较的 YYYYMMDDHHMMSS，缺失排最后（未知创建时间）。

    CSI 的 WBLotCreateDate 实测是 `20260618 00:00:00.000`（无分隔符），
    而 IDO/其它来源可能是 `2026-06-18 00:00:00`。直接比字符串会因为 `-`(0x2D)
    小于 `0`(0x30) 把两种格式的先后顺序搞反，所以先抽掉非数字再补齐到 14 位。
    """
    if value is None or value == '':
        return (1, '')
    if isinstance(value, datetime):
        return (0, value.strftime('%Y%m%d%H%M%S'))
    digits = ''.join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return (1, '')
    if len(digits) >= 14:
        key = digits[:14]
    elif len(digits) >= 8:
        key = digits[:8] + digits[8:].ljust(6, '0')
    else:
        key = digits.ljust(14, '0')
    return (0, key)


def is_floor_loc(loc):
    """Floor-Core 库位判定：库位名含 floor（floor-core 也含 floor，一并覆盖）"""
    return 'floor' in str(loc or '').strip().lower()


def aggregate_floor_batches(rows):
    """把 get_item_lots 的「每个 loc 一行」聚合成「每个 lot 一行」。

    过滤：只保留 floor 库位；同一 lot 分散在多个 floor 库位时数量相加，
    CreateDate 取最早的一条（FIFO 口径）。
    返回按 CreateDate 升序的 [{lot, qty, create_date, locs}]。
    """
    agg = {}
    for r in rows or []:
        loc = str(r.get('loc') or '').strip()
        if not is_floor_loc(loc):
            continue
        lot = str(r.get('lot') or '').strip()
        if not lot:
            continue
        try:
            qty = float(r.get('qty_on_hand') or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        entry = agg.get(lot)
        if entry is None:
            agg[lot] = {
                'lot': lot,
                'qty': qty,
                'create_date': r.get('create_date') or '',
                'locs': [loc],
            }
        else:
            entry['qty'] += qty
            entry['locs'].append(loc)
            if _date_key(r.get('create_date')) < _date_key(entry['create_date']):
                entry['create_date'] = r.get('create_date') or ''

    batches = list(agg.values())
    batches.sort(key=lambda b: (_date_key(b['create_date']), b['lot']))
    return batches


def fetch_floor_batches(client, item):
    """实时查 Floor-Core 批次；**查询失败返回 None**（区别于「无批次」= []）"""
    if client is None:
        return None
    rows = client.get_item_lots_strict(item)
    # None 或非列表（异常实现/替身）都视为「查不到」，交给调用方决定降级方式
    if not isinstance(rows, list):
        return None
    return aggregate_floor_batches(rows)


def allocate(batches, need):
    """按批次顺序尽量满足需求。

    返回 (segments, shortage)：
      segments = [{'lot': lot, 'quantity': 该段数量}, ...]（数量合计 = need - shortage）
      shortage = 缺口量（0 表示已全部分配）
    """
    need = float(need or 0)
    remaining = need
    segments = []
    for b in batches or []:
        if remaining <= EPS:
            break
        take = min(float(b.get('qty') or 0), remaining)
        if take <= EPS:
            continue
        segments.append({'lot': b['lot'], 'quantity': round(take, 4)})
        remaining -= take
    shortage = round(max(0.0, remaining), 4)
    if shortage <= EPS:
        shortage = 0.0
    return segments, shortage


# ===================================================================== #
#  5 分钟防重复窗口
# ===================================================================== #
def find_recent_batch(cur, site, job, item, minutes=5):
    """同站点 + 同 job + 同 item 在 N 分钟内「成功入队」的批次（防 AI/网络重试重复提交）

    只认 allocated/partial/succeeded；失败批次不挡，允许立即重试。
    """
    ph = ', '.join(['%s'] * len(DUPLICATE_STATUSES))
    cur.execute(
        "SELECT id FROM kr_job_issue_batch "
        "WHERE siteref = %s AND job = %s AND item = %s "
        "  AND created_at > NOW() - INTERVAL %s MINUTE "
        f"  AND status IN ({ph}) "
        "ORDER BY id DESC LIMIT 1",
        (str(site), job, item, int(minutes)) + DUPLICATE_STATUSES,
    )
    rec = cur.fetchone()
    if not rec:
        return None
    return rec.get('id') if isinstance(rec, dict) else rec[0]


# ===================================================================== #
#  写入
# ===================================================================== #
LINE_INSERT_SQL = (
    "INSERT INTO kr_csi_interface "
    "(api_name, siteRef, item, lot, quantity, um, job, warehouse, from_location, to_location, "
    " reasoncode, account, unitcode1, unitcode2, documentnumber, line_seq, direction, "
    " is_sync, status, retry_count, traceid, request_id, item_id, coil_id, lot_id, "
    " createdate, createby, batch_id, errormessage) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, "
    " NULL, NULL, NULL, NULL, %s, %s, 'F', 0, 'PENDING', 0, %s, "
    " NULL, NULL, NULL, NULL, %s, %s, %s, %s)"
)


def _line_traceid(job, item, seq):
    """JI{job}-{item}-{seq}-{uuid12}，整体 ≤128"""
    tail = f'-{seq}-{uuid.uuid4().hex[:12]}'
    head = f'JI{job}-{item}'
    return head[:128 - len(tail)] + tail


def _fmt_qty(qty):
    qty = float(qty or 0)
    return int(qty) if qty.is_integer() else round(qty, 4)


def write_lines(cur, *, site, job, item, segments, shortage, unit, submitter,
                documentnumber, warehouse, batch_id, now=None):
    """按 segments（+ 可选的缺口行）写 kr_csi_interface，返回行 id 列表"""
    now = now or datetime.now()
    ids = []
    seq = 0
    to_location = _to_location()
    for seg in segments:
        seq += 1
        cur.execute(LINE_INSERT_SQL, (
            API_JOB_ISSUE, int(site), item, seg['lot'], seg['quantity'], unit, job, warehouse,
            to_location, documentnumber, seq, _line_traceid(job, item, seq),
            now, submitter, batch_id, None,
        ))
        ids.append(cur.lastrowid)
    if shortage and shortage > EPS:
        seq += 1
        cur.execute(LINE_INSERT_SQL, (
            API_JOB_ISSUE, int(site), item, None, _fmt_qty(shortage), unit, job, warehouse,
            to_location, documentnumber, seq, _line_traceid(job, item, seq),
            now, submitter, batch_id,
            SHORTAGE_MSG.format(qty=_fmt_qty(shortage), unit=unit or ''),
        ))
        ids.append(cur.lastrowid)
    return ids


def _to_location():
    from app.config import Config
    return Config.CSI_TO_LOCATION


def create_batch(cur, *, site, documentnumber, job, item, requested_qty, allocated_qty,
                 shortage_qty, line_count, status, submitter, raw_request=None, now=None):
    """写批次头，返回 batch_id"""
    now = now or datetime.now()
    payload = json.dumps(raw_request, ensure_ascii=False) if raw_request is not None else None
    cur.execute(
        "INSERT INTO kr_job_issue_batch "
        "(siteref, documentnumber, job, item, requested_qty, allocated_qty, shortage_qty, "
        " line_count, status, createby, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (str(site), documentnumber, job, item, float(requested_qty), float(allocated_qty),
         float(shortage_qty), int(line_count), status, submitter, now, now),
    )
    return cur.lastrowid


def update_batch(cur, batch_id, **fields):
    if not fields:
        return
    fields = dict(fields)
    fields['updated_at'] = datetime.now()
    cols = ', '.join(f'`{k}` = %s' for k in fields)
    cur.execute(
        f"UPDATE kr_job_issue_batch SET {cols} WHERE id = %s",
        tuple(fields.values()) + (batch_id,),
    )


# ===================================================================== #
#  入队 / 重发（供路由复用）
# ===================================================================== #
def enqueue_request(cur, *, site, job, item, requested_qty, unit, submitter,
                    documentnumber, warehouse, tracked, fallback_lot=None,
                    raw_request=None, now=None, client=None):
    """外部工单发料入队：算分配 → 写批次头 → 写 N 条接口行。

    tracked：
      True  → 批号跟踪，走 Floor-Core 自动分配；查询失败返回 None（调用方回 503）
      False → 非批号跟踪，lot 恒为 NULL，单行（现状不变）
      None  → 是否跟踪未知（CSI 查询失败），退化为单行 + 调用方传入的 lot

    返回 dict(batch_id, line_ids, allocated_qty, shortage_qty, line_count, status)；
    批号跟踪但 CSI 查询失败时返回 None。
    """
    now = now or datetime.now()

    if tracked is False:
        segments, shortage = [{'lot': None, 'quantity': _fmt_qty(requested_qty)}], 0.0
    elif tracked is None:
        segments, shortage = [{'lot': (fallback_lot or None),
                               'quantity': _fmt_qty(requested_qty)}], 0.0
    else:
        batches = fetch_floor_batches(client, item)
        if batches is None:
            logger.warning('job-issue 分配失败：item=%s Floor-Core 批次查询异常', item)
            return None
        segments, shortage = allocate(batches, requested_qty)
        logger.info('job-issue 批次分配 item=%s 申请=%s Floor-Core 批次=%s 分段=%s 缺口=%s',
                    item, _fmt_qty(requested_qty),
                    [(b['lot'], b['qty']) for b in batches], segments, shortage)

    allocated = round(sum(float(s['quantity']) for s in segments), 4)
    status = STATUS_PARTIAL if shortage > EPS else STATUS_ALLOCATED
    batch_id = create_batch(
        cur, site=site, documentnumber=documentnumber, job=job, item=item,
        requested_qty=requested_qty,
        allocated_qty=allocated, shortage_qty=shortage,
        line_count=len(segments) + (1 if shortage > EPS else 0),
        status=status, submitter=submitter, raw_request=raw_request, now=now,
    )
    line_ids = write_lines(
        cur, site=site, job=job, item=item, segments=segments, shortage=shortage,
        unit=unit, submitter=submitter, documentnumber=documentnumber,
        warehouse=warehouse, batch_id=batch_id, now=now,
    )
    return {
        'batch_id': batch_id,
        'line_ids': line_ids,
        'allocated_qty': allocated,
        'shortage_qty': shortage,
        'line_count': len(line_ids),
        'status': status,
    }


def _batch_line_attrs(cur, batch_id):
    """从该批次已有行里取 um / warehouse（批次头不存这两列）"""
    cur.execute(
        "SELECT um, warehouse FROM kr_csi_interface "
        "WHERE batch_id = %s ORDER BY id LIMIT 1", (batch_id,)
    )
    rec = cur.fetchone()
    if not rec:
        return None, None
    if isinstance(rec, dict):
        return (rec.get('um'), rec.get('warehouse'))
    return (rec[0], rec[1])


def reallocate_batch(cur, batch, *, unit=None, client=None, now=None):
    """重发：删掉该批次下未成功的行 → 实时重查 Floor-Core 重新分配。

    新行 id 自然递增（排到队列末尾），批次头的 allocated/shortage/line_count/status
    按新分配结果整体刷新。**不受 5 分钟窗口限制**（人工重发是显式操作）。
    """
    now = now or datetime.now()
    batch_id = batch['id']
    site = batch['siteref']
    job = batch['job']
    item = batch['item']
    requested = float(batch.get('requested_qty') or 0)

    old_um, old_warehouse = _batch_line_attrs(cur, batch_id)
    unit = unit or old_um
    warehouse = old_warehouse or _batch_warehouse(site)

    ph = ', '.join(['%s'] * len(LINE_SUCCESS_STATUSES))
    cur.execute(
        "DELETE FROM kr_csi_interface "
        f"WHERE batch_id = %s AND COALESCE(status, '') NOT IN ({ph}) "
        "  AND (is_sync IS NULL OR is_sync <> 1)",
        (batch_id,) + LINE_SUCCESS_STATUSES,
    )
    deleted = int(getattr(cur, 'rowcount', 0) or 0)

    result = {
        'batch_id': batch_id, 'deleted': deleted,
        'line_ids': [], 'allocated_qty': 0.0, 'shortage_qty': requested,
        'line_count': 0, 'status': STATUS_PARTIAL, 'error': None,
    }

    if requested <= EPS:
        return result

    batches = fetch_floor_batches(client, item)
    if batches is None:
        result['error'] = 'CSI 批次库存查询失败，请稍后重试'
        return result

    segments, shortage = allocate(batches, requested)
    allocated = round(sum(float(s['quantity']) for s in segments), 4)
    status = STATUS_PARTIAL if shortage > EPS else STATUS_ALLOCATED
    line_ids = write_lines(
        cur, site=site, job=job, item=item, segments=segments, shortage=shortage,
        unit=unit, submitter=batch.get('createby'), documentnumber=batch.get('documentnumber'),
        warehouse=warehouse, batch_id=batch_id, now=now,
    )
    update_batch(
        cur, batch_id, allocated_qty=allocated, shortage_qty=shortage,
        line_count=len(line_ids), status=status,
    )
    result.update({
        'line_ids': line_ids, 'allocated_qty': allocated,
        'shortage_qty': shortage, 'line_count': len(line_ids), 'status': status,
    })
    return result


def _batch_warehouse(site):
    from app.config import Config
    try:
        return Config.CSI_WAREHOUSE_MAP.get(int(site)) or Config.CSI_WAREHOUSE_MAP.get(str(site))
    except (TypeError, ValueError):
        return None


def fetch_batch(conn, batch_id):
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM kr_job_issue_batch WHERE id = %s", (batch_id,))
        return cur.fetchone()
    finally:
        cur.close()
