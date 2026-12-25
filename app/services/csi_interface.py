"""CSI 库位转移接口表（kr_csi_interface）入队

四个入口：
  - 完成备料 enqueue_qty_move()：仓库库位 → Floor-Core（正向）
  - 回到备料 enqueue_reverse_qty_move()：Floor-Core → 仓库库位（反向，from/to 对调）
  - 退料复核 enqueue_return_qty_move()：Floor-Core → 退回库位（正向，单卷一条，
    单号 = 退料单号 + 单内行号）
  - 卷标拆分 enqueue_split_qty_move()：车间卷标库位 → 目标库位（正向，默认 STOCK，
    单号 = SPL{split_id}）

完成备料时把需同步给宝鼎 Syteline（Infor CSI）的数据写入接口表，由常驻同步器
（另一进程）每分钟提交。接口类型按申请单明细逐行判断：
  - 明细 job_order 非空 → sl-job-issue（工单发料：物料从仓库发到工单/车间库位）
  - 明细 job_order 为空 → sl-qty-move（库位转移：仓库库位 → Floor-Core）
同一申请单允许混合（部分明细带工单、部分不带）。

粒度：按「卷标 / 批次」拆行
  - A/B 料：kr_wire_coil 每个未软删卷标一行（coil_id 有值、lot_id 为 NULL）
  - 非 A/B 料：kr_request_item_lot 每条批次一行（lot_id 有值、coil_id 为 NULL）
  - 非 lot 跟踪物料的实际发放记录（lot_no 为 NULL 的 kr_request_item_lot 行）：
    同样一行，lot 传 NULL（from_location 取所选库位 → Floor-Core）
  - 非 A/B 料既无卷标也无批次：只记 warning，不阻断完成备料（批次为可选维护）

单号规则（平台按 traceId + site + documentNumber 幂等，同单多行必须不同号）：
  - 正向：MP{request_id}{line_seq:02d}   例 MP297301 / MP297302（qty-move 与 job-issue 共用）
  - 反向：MP{request_id}B{line_seq:02d}  例 MP2973B01，line_seq 取被反向正向行的序号
  - line_seq 为该申请单内的永久递增行序号（1..N），任何状态占用后都不复用；
    单号超过 12 位（接口硬限制）的行直接抛错，不产生非法单号。

状态流转（接口表 status，is_sync 见同步器）：
  PENDING → QUEUED|SUBMITTING → SUCCESS（已过账）/ FAILED_MANUAL（失败转人工）
  PENDING|QUEUED|SUBMITTING --回到备料--> CANCELLED（作废，不再提交）
  SUCCESS --回到备料生成反向--> REVERSED（is_sync 保持 1，保留过账历史）
  完成备料去重只认 PENDING/QUEUED/SUBMITTING/SUCCESS，其余状态允许补发新正向。

调用方须在自己的事务内调用：写入与本函数使用同一 cursor，随业务操作一起 commit；
异常由调用方 rollback。
"""
import logging
import uuid
from datetime import datetime

from app.config import Config
from app.services.csi_service import is_usable_source_loc

logger = logging.getLogger(__name__)

API_QTY_MOVE = 'sl-qty-move'
API_JOB_ISSUE = 'sl-job-issue'   # 明细带工单号时按工单发料提交
API_MISC_ISSUE = 'sl-misc-issue'      # 杂项发出（特殊领用备料完成）
API_MISC_RECEIPT = 'sl-misc-receipt'  # 杂项收入（特殊退库备料完成）
MISC_APIS = (API_MISC_ISSUE, API_MISC_RECEIPT)
MAX_DOC_LEN = 12   # documentnumber 列 VARCHAR(12)，接口硬限制

# 取消备料撤回未提交杂项交易时写入的说明
CANCEL_PREP_MESSAGE = '取消备料，撤回未提交的杂项交易'


class CsiAlreadyPostedError(Exception):
    """已过账（SUCCESS / is_sync=1）的交易不允许撤回。"""

# 尚未过账（同步器仍会扫描）的中间态：回到备料时须作废，避免退回后仍继续过账
INFLIGHT_STATUS = ('PENDING', 'QUEUED', 'SUBMITTING')
CANCEL_MESSAGE = '已回到备料，取消同步'

# 仍然生效的正向记录（完成备料去重用）。
# REVERSED（已反向）/ CANCELLED（退回时作废）/ FAILED_MANUAL（未过账、转人工）
# 都不算生效，不应阻止再次完成备料生成新的正向记录。
ACTIVE_FORWARD_STATUS = ('PENDING', 'QUEUED', 'SUBMITTING', 'SUCCESS')

# 反向记录生成后，被反向的正向行置为该状态（is_sync 保持 1，保留过账历史）
REVERSED_STATUS = 'REVERSED'


def _is_ab_part(part_number):
    """A/B 开头物料（是否走卷标还要看站点：见 is_coil_part）"""
    return (part_number or '')[:1].upper() in ('A', 'B')


def is_coil_managed_site(siteref):
    """该站点是否启用 A/B 卷标管理（Config.COIL_MANAGEMENT_SITES，默认 410）。

    siteref 为空（旧调用/测试未传）→ 按历史行为处理（True），不影响既有逻辑。
    """
    s = str(siteref or '').strip()
    if not s:
        return True
    return s in tuple(getattr(Config, 'COIL_MANAGEMENT_SITES', ('410',)))


def is_coil_part(part_number, siteref):
    """该物料在该站点是否按卷标管理：A/B 开头 且 站点启用卷标管理。"""
    return _is_ab_part(part_number) and is_coil_managed_site(siteref)


def _job_order(item):
    """明细工单号（去空白；空串视为无工单 → 走 qty-move）"""
    return str(item.get('job_order') or '').strip() or None


def _num(value):
    """DECIMAL -> float（保留 NULL）"""
    return None if value is None else float(value)


def _traceid(request_id, key):
    """唯一追踪号：MP{request_id}-{coil_id 或 L{lot_id}}-{uuid12}，长度 < 128"""
    return f'MP{request_id}-{key}-{uuid.uuid4().hex[:12]}'


def _job_issue_traceid(job, item):
    """工单发料追踪号：JI{job}-{item}-{uuid12}，长度 < 128（超长截断前半段）"""
    tail = f'-{uuid.uuid4().hex[:12]}'
    head = f'JI{job}-{item}'
    return head[:128 - len(tail)] + tail


def _next_line_seq(cursor, request_id):
    """该申请单已用到的最大行序号（含所有状态，保证序号永不复用）。

    反向行的 line_seq 与被反向的正向行相同，不改变 MAX 结果。
    """
    cursor.execute(
        "SELECT COALESCE(MAX(line_seq), 0) AS max_seq FROM kr_csi_interface "
        "WHERE request_id = %s",
        (request_id,)
    )
    row = cursor.fetchone() or {}
    return int(row.get('max_seq') or 0)


def _document_number(request_id, seq, direction='F'):
    """单据号：正向 MP{request_id}{seq:02d} / 反向 MP{request_id}B{seq:02d}"""
    if direction == 'B':
        return f'MP{request_id}B{seq:02d}'
    return f'MP{request_id}{seq:02d}'


def _not_reverse_clause(request_id):
    """排除反向记录的 SQL 片段与参数。

    反向单号为 MP{request_id}B{seq:02d}（见 _document_number），正向为 MP{request_id}{seq:02d}。
    反向行过账后同样是 is_sync=1 / SUCCESS，若不排除会被当成正向行再次反向。
    """
    return "(documentnumber IS NULL OR documentnumber NOT LIKE %s)", f'MP{request_id}B%'


def _usable_loc_or_none(loc, coil_id, part_number, lot_no, source):
    """本地快照库位 → 可作为源库位的值（不合格一律 None + warning）

    车间在制库位（Floor-Core / FLoor-Core / FLOOR-X000）与非净值库位不能作为
    仓库发料/移库的源库位。历史卷标/批次里已存有这类脏值，写入接口表前必须挡住，
    否则会出现「从车间库位往车间库位移库」的空转记录（kr_csi_interface 已有多条）。
    """
    code = str(loc or '').strip()
    if not code:
        return None
    if is_usable_source_loc(code):
        return code
    logger.warning(
        '完成备料：%s 库位不可用作源库位（floor*/Non-Nettable），已置空待人工处理 '
        'coil_id=%s item=%s lot=%s loc=%s', source, coil_id, part_number, lot_no, code
    )
    return None


def _coil_rows(cursor, request_id, item):
    """A/B 料：每个卷标一行"""
    cursor.execute(
        "SELECT coil_id, lot_no, coil_length, unit, loc FROM kr_wire_coil "
        "WHERE request_id = %s AND item_id = %s AND is_deleted = 0 ORDER BY id",
        (request_id, item['id'])
    )
    rows = []
    for coil in cursor.fetchall():
        coil_id = coil.get('coil_id')
        if not coil_id:
            continue
        # 库位只写本地快照（不在此查 CSI，避免完成备料被远程查询拖慢）。
        # 但快照可能是历史脏值（车间 Floor-Core / FLOOR-X000）：这类库位不能作为
        # 仓库发料/移库的源库位，写入前统一过 is_usable_source_loc，不合格则留空，
        # 由同步器判「缺少源库位」转人工，绝不把车间库位当仓库源库位发去 CSI。
        from_loc = _usable_loc_or_none(coil.get('loc'), coil_id, item.get('part_number'),
                                       coil.get('lot_no'), 'kr_wire_coil')
        rows.append({
            'item': item.get('part_number'),
            'lot': coil.get('lot_no'),
            'quantity': coil.get('coil_length'),
            # um 才是计量单位；unitcode1/unitcode2 是 account 的 unit code，保持 NULL
            'um': coil.get('unit') or item.get('unit'),
            'coil_id': coil_id,
            'lot_id': None,
            'item_id': item['id'],
            'job_order': _job_order(item),
            'from_location': from_loc,
        })
    return rows


def _lot_rows(cursor, request_id, item):
    """非 A/B 料：每个批次分配一行"""
    cursor.execute(
        "SELECT id, lot_no, qty, loc FROM kr_request_item_lot "
        "WHERE request_id = %s AND item_id = %s ORDER BY id",
        (request_id, item['id'])
    )
    lot_records = cursor.fetchall()
    rows = []
    for lot in lot_records:
        lot_id = lot.get('id')
        if lot_id is None:
            # 兜底：无主键的行不写
            continue
        # 批号为空 = 非 lot 跟踪物料的实际发放记录（lot_no=NULL）→ 同样生成
        # sl-qty-move，lot 传 NULL（CSI 按非批号跟踪物料处理）
        lot_no = (lot.get('lot_no') or '').strip() or None
        rows.append({
            'item': item.get('part_number'),
            'lot': lot_no,
            'quantity': lot.get('qty'),
            'um': item.get('unit'),
            'coil_id': None,
            'lot_id': lot_id,
            'item_id': item['id'],
            'job_order': _job_order(item),
            # 同上：本地批次库位仅作快照，且必须过 is_usable_source_loc（拒绝 floor*/非净值）
            'from_location': _usable_loc_or_none(lot.get('loc'), None, item.get('part_number'),
                                                 lot_no, 'kr_request_item_lot'),
        })
    if not lot_records:
        logger.warning(
            '完成备料：非 A/B 物料无批次记录，跳过 CSI 同步 request_id=%s item_id=%s part=%s',
            request_id, item['id'], item.get('part_number')
        )
    return rows


def _collect_rows(cursor, request_id, siteref=None):
    """按卷标/批次拆行，返回待写入的行（不含单据级公共字段）。

    A/B 开头物料是否走卷标由站点决定：站点启用卷标管理（COIL_MANAGEMENT_SITES）→ 卷标粒度；
    否则（如 310/330）→ 与普通物料一样走批次（kr_request_item_lot）。
    """
    cursor.execute(
        "SELECT id, part_number, unit, job_order FROM kr_request_item "
        "WHERE request_id = %s ORDER BY id",
        (request_id,)
    )
    rows = []
    for item in cursor.fetchall():
        if is_coil_part(item.get('part_number'), siteref):
            rows.extend(_coil_rows(cursor, request_id, item))
        else:
            rows.extend(_lot_rows(cursor, request_id, item))
    return rows


def enqueue_qty_move(cursor, req, username, now=None):
    """把一张申请单的库位转移/工单发料数据写入 kr_csi_interface。

    逐明细判断接口类型：明细 job_order 非空 → sl-job-issue（工单发料），
    为空 → sl-qty-move（仓库库位 → Floor-Core）。同一申请单允许混合。

    参数：
      cursor  - 完成备料事务内的游标（不在此提交/回滚）
      req     - kr_material_request 行（需 id / siteref）
      username- 操作人（createby）
    返回：本次新写入行数。
    """
    request_id = req['id']
    siteref = str(req.get('siteref') or '').strip()
    if siteref not in Config.CSI_WAREHOUSE_MAP:
        logger.warning('完成备料：站点 %s 未配置 CSI 仓库映射，跳过接口表写入 request_id=%s',
                       siteref, request_id)
        return 0

    rows = _collect_rows(cursor, request_id, siteref)
    if not rows:
        logger.warning('完成备料：无可同步的卷标/批次，request_id=%s', request_id)
        return 0

    # 幂等：仅当同一单据已存在「仍然生效」的正向记录时跳过该 (coil_id, lot_id)。
    # 只认 ACTIVE_FORWARD_STATUS：已反向（REVERSED）、退回作废（CANCELLED）、
    # 转人工未过账（FAILED_MANUAL）都不阻止再次完成备料补发新的正向记录。
    # qty-move 与 job-issue 共用同一 key 去重（同一卷标/批次只发一次）。
    # （uk_row 唯一键已改为普通索引 idx_row，去重完全由这里的状态判断负责）
    active_ph = ','.join(['%s'] * len(ACTIVE_FORWARD_STATUS))
    not_rev_sql, not_rev_param = _not_reverse_clause(request_id)
    cursor.execute(
        "SELECT coil_id, lot_id FROM kr_csi_interface "
        "WHERE request_id = %s AND api_name IN (%s, %s) "
        f"AND status IN ({active_ph}) AND {not_rev_sql}",
        (request_id, API_QTY_MOVE, API_JOB_ISSUE) + ACTIVE_FORWARD_STATUS + (not_rev_param,)
    )
    existing = {(r.get('coil_id'), r.get('lot_id')) for r in cursor.fetchall()}

    now = now or datetime.now()
    # 行序号从该单已用的最大值续起（含 REVERSED/CANCELLED/FAILED_MANUAL 占用的号，
    # 平台可能锁死失败单号，因此任何状态下用过的 seq 都不复用）
    seq = _next_line_seq(cursor, request_id)
    inserted = 0
    job_issue_rows = 0
    for row in rows:
        key = (row['coil_id'], row['lot_id'])
        if key in existing:
            continue
        seq += 1
        documentnumber = _document_number(request_id, seq)
        if len(documentnumber) > MAX_DOC_LEN:
            # 不能静默跳过：否则会出现「实物已领用、ERP 未记账」的账实不符。
            # 直接抛错，由调用方回滚整个完成备料操作。
            raise ValueError(
                f'CSI 单据号 {documentnumber} 长度 {len(documentnumber)} 位，'
                f'超过接口上限 {MAX_DOC_LEN} 位（request_id={request_id}）'
            )

        job_order = row.get('job_order')
        if job_order:
            # 工单发料：job 为完整工单号（同步器负责拆 -0000 后缀）。
            # 契约里 location = 发料（扣减库存）库位 → 取批次/卷标所在库位，
            # 不是车间线边的 Floor-Core；无 from/to 之分。
            api_name = API_JOB_ISSUE
            job = job_order
            from_location = None
            to_location = row['from_location']
            reasoncode = None
            traceid = _job_issue_traceid(job_order, row['item'])
            job_issue_rows += 1
        else:
            api_name = API_QTY_MOVE
            job = None
            from_location = row['from_location']
            to_location = Config.CSI_TO_LOCATION
            reasoncode = Config.CSI_REASON_CODE
            trace_key = row['coil_id'] or f"L{row['lot_id']}"
            traceid = _traceid(request_id, trace_key)

        cursor.execute(
            "INSERT INTO kr_csi_interface "
            "(request_id, item_id, coil_id, lot_id, api_name, siteRef, item, lot, quantity, um, job, "
            " warehouse, from_location, to_location, reasoncode, account, unitcode1, unitcode2, documentnumber, "
            " line_seq, direction, "
            " is_sync, status, retry_count, traceid, createdate, createby) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            " %s, 'F', "
            " 0, 'PENDING', 0, %s, %s, %s)",
            (
                request_id, row['item_id'], row['coil_id'], row['lot_id'],
                api_name, int(siteref), row['item'], row['lot'], _num(row['quantity']), row['um'], job,
                Config.CSI_WAREHOUSE_MAP[siteref], from_location, to_location,
                reasoncode, None, None, None, documentnumber, seq,
                traceid, now, username,
            )
        )
        existing.add(key)
        inserted += 1

    logger.info('完成备料：CSI 接口表写入 %s 行（request_id=%s, sl-job-issue %s 行, '
                'sl-qty-move %s 行, 跳过已存在 %s 行）',
                inserted, request_id, job_issue_rows, inserted - job_issue_rows,
                len(rows) - inserted)
    return inserted


# ====================================================================== #
#  反向交易（回到备料）
# ====================================================================== #
def _reverse_document_number(request_id, seq):
    """反向单号：MP{request_id}B{seq:02d}（seq 取被反向正向行的 line_seq）"""
    return _document_number(request_id, seq, 'B')


def _reverse_traceid(request_id, seq, key):
    """反向 traceId：MP{request_id}B{seq:02d}-{coil_id 或 L{lot_id}}-{uuid12}，长度 < 128"""
    return f'MP{request_id}B{seq:02d}-{key}-{uuid.uuid4().hex[:12]}'


def _cancel_inflight(cursor, request_id, now):
    """作废该单尚未过账的正向记录：is_sync=2 / CANCELLED。

    完成备料可能同时写入 sl-qty-move 与 sl-job-issue（明细是否带工单），
    两者都是正向记录，回到备料时必须一并作废，避免退回后仍在提交。
    同步器只扫描 is_sync=0，标记后不会再被选中；已成功的（is_sync=1）与
    已转人工的（is_sync=2 / FAILED_MANUAL）都不受影响。
    返回作废行数。
    """
    placeholders = ','.join(['%s'] * len(INFLIGHT_STATUS))
    cursor.execute(
        f"UPDATE kr_csi_interface SET is_sync = 2, status = 'CANCELLED', errormessage = %s, "
        f"updatedate = %s "
        f"WHERE request_id = %s AND api_name IN (%s, %s) AND is_sync = 0 "
        f"AND status IN ({placeholders})",
        (CANCEL_MESSAGE, now, request_id, API_QTY_MOVE, API_JOB_ISSUE) + INFLIGHT_STATUS
    )
    return cursor.rowcount or 0


def enqueue_reverse_qty_move(cursor, req, username, now=None):
    """回到备料：为已成功过账的正向库位转移生成反向记录（from/to 对调）。

    规则：
      - 每条 is_sync=1 / SUCCESS 的正向记录 → 插入一条反向记录，
        from_location = 原 to_location、to_location = 原 from_location，其余字段照抄；
        单号沿用正向行的行序号 MP{request_id}B{seq:02d}，与正向单号一一对应；
      - 被反向的正向记录同事务置 status='REVERSED'（is_sync 保持 1），
        之后不再参与反向查询，防止同一正向行被重复反向；
      - 未过账的中间态（is_sync=0 / PENDING|QUEUED|SUBMITTING）→ 置 CANCELLED；
      - FAILED_MANUAL 本来未过账 → 不动；
      - 原记录 from_location 为空 → 无法构造反向，跳过并 warning（不影响主流程）。

    参数：
      cursor  - 回到备料事务内的游标（不在此提交/回滚）
      req     - kr_material_request 行（需 id）
      username- 操作人（createby）
    返回：{'forward_count': 已成功正向记录数, 'inserted': 新插入反向行数,
           'cancelled': 作废未过账行数}
    """
    request_id = req['id']
    now = now or datetime.now()

    # 1) 先作废未过账的正向记录（必须在插入反向行之前，否则会把新反向行一起作废）
    cancelled = _cancel_inflight(cursor, request_id, now)

    # 2) 取已成功过账、且尚未被反向的正向记录（反向行 MP{rid}B* 排除在外）
    not_rev_sql, not_rev_param = _not_reverse_clause(request_id)
    cursor.execute(
        "SELECT id, item_id, coil_id, lot_id, line_seq, siteRef, item, lot, quantity, um, job, "
        "       warehouse, from_location, to_location, reasoncode, account, unitcode1, unitcode2 "
        "FROM kr_csi_interface "
        "WHERE request_id = %s AND api_name = %s AND is_sync = 1 AND status = 'SUCCESS' "
        f"AND {not_rev_sql} "
        "ORDER BY id",
        (request_id, API_QTY_MOVE, not_rev_param)
    )
    forwards = cursor.fetchall()
    if not forwards:
        logger.info('回到备料：无已过账记录，未生成反向交易 request_id=%s（作废 %s 行）',
                    request_id, cancelled)
        return {'forward_count': 0, 'inserted': 0, 'cancelled': cancelled}

    # 3) 反向单号：优先沿用被反向正向行的 line_seq（一一对应）；
    #    历史行为空时按该单已有反向号顺延兜底，避免重号。
    cursor.execute(
        "SELECT documentnumber FROM kr_csi_interface "
        "WHERE request_id = %s AND api_name = %s AND documentnumber LIKE %s",
        (request_id, API_QTY_MOVE, f'MP{request_id}B%')
    )
    used_docs = {(r.get('documentnumber') or '') for r in cursor.fetchall()}

    inserted = 0
    fallback_seq = 0
    for row in forwards:
        from_loc = (row.get('from_location') or '').strip()
        if not from_loc:
            logger.warning('回到备料：正向记录缺少 from_location，跳过反向 request_id=%s csi_id=%s',
                           request_id, row.get('id'))
            continue

        key = row.get('coil_id') or f"L{row.get('lot_id')}"

        seq = row.get('line_seq')
        if seq is None:
            # 兜底：历史正向行无 line_seq，顺延该单已有反向单号
            while True:
                fallback_seq += 1
                candidate = _reverse_document_number(request_id, fallback_seq)
                if candidate not in used_docs:
                    break
            seq = fallback_seq
        else:
            seq = int(seq)

        documentnumber = _reverse_document_number(request_id, seq)
        if documentnumber in used_docs:
            # 极端情况（历史数据行序号重复）：顺延兜底，保证同单不重号
            logger.warning('回到备料：反向单号 %s 已占用，按反向序号顺延 request_id=%s csi_id=%s',
                           documentnumber, request_id, row.get('id'))
            fallback_seq = max(fallback_seq, seq)
            while True:
                fallback_seq += 1
                documentnumber = _reverse_document_number(request_id, fallback_seq)
                if documentnumber not in used_docs:
                    break
            seq = fallback_seq

        if len(documentnumber) > MAX_DOC_LEN:
            logger.warning('回到备料：反向单号超长（%s 位），跳过该行 request_id=%s csi_id=%s doc=%s',
                           len(documentnumber), request_id, row.get('id'), documentnumber)
            continue
        used_docs.add(documentnumber)

        # 先按状态抢占该正向行（REVERSED 后不会再被任何一轮反向选中），
        # 同事务内标记；rowcount=0 说明已被并发操作反向，跳过，避免重复反向。
        cursor.execute(
            "UPDATE kr_csi_interface SET status = %s, updatedate = %s, updateby = %s "
            "WHERE id = %s AND is_sync = 1 AND status = 'SUCCESS'",
            (REVERSED_STATUS, now, username, row.get('id'))
        )
        if not cursor.rowcount:
            logger.warning('回到备料：正向记录已被反向或状态已变更，跳过 request_id=%s csi_id=%s',
                           request_id, row.get('id'))
            continue

        cursor.execute(
            "INSERT INTO kr_csi_interface "
            "(request_id, item_id, coil_id, lot_id, api_name, siteRef, item, lot, quantity, um, job, "
            " warehouse, from_location, to_location, reasoncode, account, unitcode1, unitcode2, "
            " documentnumber, line_seq, direction, is_sync, status, retry_count, traceid, errormessage, "
            " createdate, createby, submitted_at, last_poll_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            " %s, 'B', 0, 'PENDING', 0, %s, NULL, %s, %s, NULL, NULL)",
            (
                request_id, row.get('item_id'), row.get('coil_id'), row.get('lot_id'),
                API_QTY_MOVE, row.get('siteRef'), row.get('item'), row.get('lot'),
                _num(row.get('quantity')), row.get('um'), row.get('job'),
                row.get('warehouse'),
                # from/to 对调：Floor-Core → 原仓库库位
                (row.get('to_location') or Config.CSI_TO_LOCATION), from_loc,
                row.get('reasoncode'), row.get('account'),
                row.get('unitcode1'), row.get('unitcode2'), documentnumber, seq,
                _reverse_traceid(request_id, seq, key), now, username,
            )
        )
        inserted += 1

    logger.info('回到备料：生成反向库位转移 %s 笔（request_id=%s, 作废未过账 %s 行）',
                inserted, request_id, cancelled)
    return {'forward_count': len(forwards), 'inserted': inserted, 'cancelled': cancelled}


# ====================================================================== #
#  退料移库（退料复核确认）
# ====================================================================== #
def enqueue_return_qty_move(cursor, req, coil_id, remain_length, to_location, username, now=None):
    """退料复核确认：写入一条「车间 → 退回库位」的正向移库交易。

    与完成备料的方向相反（完成备料是 仓库 → Floor-Core），退料是物料从车间
    退回仓库库位，故 from_location 固定为 Config.CSI_TO_LOCATION（Floor-Core），
    to_location 为界面所选退回库位。

    单号规则：{退料单号}{单内行号:02d}，例如 1000000005 → 100000000501。
    行号 = 该卷标明细行在本退料单内的序号（按 id 升序计数，1..N），
    同一退料单多卷标依次 1、2、3…；接口表列宽 VARCHAR(12)，超长直接抛错。

    参数：
      cursor       - 退料复核事务内的游标（不在此提交/回滚）
      req          - kr_material_request 行（需 id）
      coil_id      - 卷标号
      remain_length- 已算出的剩余长度（quantity）
      to_location  - 界面所选退回库位
      username     - 操作人（createby）
      now          - 操作时间
    返回：写入行数（恒为 1；失败抛异常，由调用方 rollback）
    """
    return_id = req['id']
    now = now or datetime.now()

    # 卷标主数据：siteref/part_number/lot_no/unit 均以卷标为准
    cursor.execute(
        "SELECT siteref, part_number, lot_no, unit FROM kr_wire_coil "
        "WHERE coil_id = %s AND is_deleted = 0",
        (coil_id,)
    )
    coil = cursor.fetchone()
    if not coil:
        raise ValueError(f'卷标 {coil_id} 不存在，无法写入移库交易')

    siteref = str(coil.get('siteref') or '').strip()
    warehouse = Config.CSI_WAREHOUSE_MAP.get(siteref)
    if not warehouse:
        raise ValueError(f'站点 {siteref or "(空)"} 未配置 CSI 仓库映射，无法写入移库交易')

    # 单内行号：先定位本卷标的明细行 id，再数该单内 id <= 它的明细条数
    cursor.execute(
        "SELECT id FROM kr_return_item WHERE request_id = %s AND coil_id = %s",
        (return_id, coil_id)
    )
    item = cursor.fetchone()
    if not item:
        raise ValueError(f'卷标 {coil_id} 不在退料单 {return_id} 清单中')
    item_id = item['id']
    cursor.execute(
        "SELECT COUNT(*) AS n FROM kr_return_item WHERE request_id = %s AND id <= %s",
        (return_id, item_id)
    )
    line_no = int((cursor.fetchone() or {}).get('n') or 0)
    if line_no <= 0:
        raise ValueError(f'无法确定卷标 {coil_id} 在退料单 {return_id} 中的行号')

    documentnumber = f'{return_id}{line_no:02d}'
    if len(documentnumber) > MAX_DOC_LEN:
        raise ValueError(
            f'移库单号 {documentnumber} 长度 {len(documentnumber)} 位，'
            f'超过接口上限 {MAX_DOC_LEN} 位（退料单号过长）'
        )
    traceid = f'RT{return_id}{line_no:02d}-{coil_id}-{uuid.uuid4().hex[:12]}'

    cursor.execute(
        "INSERT INTO kr_csi_interface "
        "(request_id, item_id, coil_id, lot_id, api_name, siteRef, item, lot, quantity, um, job, "
        " warehouse, from_location, to_location, reasoncode, account, unitcode1, unitcode2, "
        " documentnumber, line_seq, direction, is_sync, status, retry_count, traceid, "
        " createdate, createby) "
        "VALUES (%s, %s, %s, NULL, %s, %s, %s, %s, %s, %s, NULL, "
        " %s, %s, %s, %s, NULL, NULL, NULL, "
        " %s, %s, 'F', 0, 'PENDING', 0, %s, "
        " %s, %s)",
        (
            return_id, item_id, coil_id,
            API_QTY_MOVE, int(siteref), coil.get('part_number'), coil.get('lot_no'),
            _num(remain_length), coil.get('unit'),
            warehouse, Config.CSI_TO_LOCATION, to_location, Config.CSI_REASON_CODE,
            documentnumber, line_no, traceid, now, username,
        )
    )
    logger.info('退料复核：写入移库交易 request_id=%s coil_id=%s doc=%s %s→%s qty=%s',
                return_id, coil_id, documentnumber,
                Config.CSI_TO_LOCATION, to_location, remain_length)
    return 1


# ====================================================================== #
#  卷标拆分移库（车间 → 目标库位，默认 STOCK）
# ====================================================================== #
def enqueue_split_qty_move(cursor, split_id, coil, split_qty, to_location,
                           username, now=None):
    """卷标拆分：写入一条「车间 → 目标库位」的正向移库交易（sl-qty-move）。

    业务背景：卷标领到车间后，因尾数调整 / MRB 料处理 / 品质问题等，把**部分数量**
    退回仓库（默认 STOCK）。方案 C：不生成新卷标，原卷标扣减，退回量只记流水。

    库位方向（与退料复核一致）：物料实物在车间，故
      from_location = 卷标自身库位 loc（为 NULL 时回退 Config.CSI_TO_LOCATION 车间库位）
      to_location   = 界面所选目标库位（默认 STOCK）
    注意：车间库位（Floor-Core / FLOOR-X0xx）在这里是**合法源库位**，
    不能套用 is_usable_source_loc（那是仓库发料口径），否则拆分永远拿不到源库位。

    单号规则：SPL{split_id}（例如 SPL12），接口表 documentnumber 列 VARCHAR(12)。
    traceId：SPL{split_id}-{coil_id}-{uuid12}。

    参数：
      cursor     - 拆分事务内的游标（不在此提交/回滚）
      split_id   - kr_coil_split.id（拆分单主键，用于单号与去重）
      coil       - kr_wire_coil 行（需 coil_id / siteref / part_number / lot_no / unit / loc）
      split_qty  - 拆分数量（原始单位，如 FT）
      to_location- 目标库位
      username   - 操作人（createby）
      now        - 操作时间
    返回：写入的 kr_csi_interface.id（失败抛异常，由调用方 rollback）
    """
    now = now or datetime.now()
    coil_id = coil.get('coil_id')
    siteref = str(coil.get('siteref') or '').strip()
    warehouse = Config.CSI_WAREHOUSE_MAP.get(siteref)
    if not warehouse:
        raise ValueError(f'站点 {siteref or "(空)"} 未配置 CSI 仓库映射，无法写入移库交易')

    from_loc = str(coil.get('loc') or '').strip() or Config.CSI_TO_LOCATION
    to_loc = str(to_location or '').strip() or 'STOCK'
    if not from_loc:
        raise ValueError(f'卷标 {coil_id} 无源库位（loc 为空且未配置 CSI_TO_LOCATION）')
    if from_loc.upper() == to_loc.upper():
        raise ValueError(f'卷标 {coil_id} 源库位与目标库位相同（{from_loc}），无需移库')

    documentnumber = f'SPL{split_id}'
    if len(documentnumber) > MAX_DOC_LEN:
        raise ValueError(
            f'移库单号 {documentnumber} 长度 {len(documentnumber)} 位，'
            f'超过接口上限 {MAX_DOC_LEN} 位（拆分单号过长）'
        )
    traceid = f'SPL{split_id}-{coil_id}-{uuid.uuid4().hex[:12]}'

    cursor.execute(
        "INSERT INTO kr_csi_interface "
        "(request_id, item_id, coil_id, lot_id, api_name, siteRef, item, lot, quantity, um, job, "
        " warehouse, from_location, to_location, reasoncode, account, unitcode1, unitcode2, "
        " documentnumber, line_seq, direction, is_sync, status, retry_count, traceid, "
        " createdate, createby) "
        "VALUES (NULL, NULL, %s, NULL, %s, %s, %s, %s, %s, %s, NULL, "
        " %s, %s, %s, %s, NULL, NULL, NULL, "
        " %s, 1, 'F', 0, 'PENDING', 0, %s, "
        " %s, %s)",
        (
            coil_id, API_QTY_MOVE, int(siteref), coil.get('part_number'), coil.get('lot_no'),
            _num(split_qty), coil.get('unit'),
            warehouse, from_loc, to_loc, Config.CSI_REASON_CODE,
            documentnumber, traceid, now, username,
        )
    )
    csi_row_id = cursor.lastrowid
    logger.info('卷标拆分：写入移库交易 split_id=%s coil_id=%s doc=%s %s→%s qty=%s %s',
                split_id, coil_id, documentnumber, from_loc, to_loc,
                split_qty, coil.get('unit'))
    return csi_row_id


# ====================================================================== #
#  特殊领用 / 特殊退库：杂项发出（sl-misc-issue）/ 杂项收入（sl-misc-receipt）
# ====================================================================== #
def _collect_misc_rows(cursor, request_id, siteref=None):
    """特殊单按「批次」拆行（不做卷标强制录入，A/B 料无批次时回退卷标）。

    返回 [{item_id, item, lot, quantity, um, loc, lot_id, coil_id}]。
    """
    cursor.execute(
        "SELECT id, part_number, unit FROM kr_request_item WHERE request_id = %s ORDER BY id",
        (request_id,)
    )
    rows = []
    for item in cursor.fetchall() or []:
        cursor.execute(
            "SELECT id, lot_no, qty, loc FROM kr_request_item_lot "
            "WHERE request_id = %s AND item_id = %s ORDER BY id",
            (request_id, item['id'])
        )
        lots = cursor.fetchall() or []
        if lots:
            for lot in lots:
                lot_no = (lot.get('lot_no') or '').strip()
                if not lot_no:
                    continue
                rows.append({
                    'item_id': item['id'],
                    'item': item.get('part_number'),
                    'lot': lot_no,
                    'quantity': lot.get('qty'),
                    'um': item.get('unit'),
                    'loc': (lot.get('loc') or '').strip() or None,
                    'lot_id': lot.get('id'),
                    'coil_id': None,
                })
            continue
        if is_coil_part(item.get('part_number'), siteref):
            cursor.execute(
                "SELECT coil_id, lot_no, coil_length, unit, loc FROM kr_wire_coil "
                "WHERE request_id = %s AND item_id = %s AND is_deleted = 0 ORDER BY id",
                (request_id, item['id'])
            )
            for coil in cursor.fetchall() or []:
                lot_no = (coil.get('lot_no') or '').strip()
                if not lot_no:
                    continue
                rows.append({
                    'item_id': item['id'],
                    'item': item.get('part_number'),
                    'lot': lot_no,
                    'quantity': coil.get('coil_length'),
                    'um': coil.get('unit') or item.get('unit'),
                    'loc': (coil.get('loc') or '').strip() or None,
                    'lot_id': None,
                    'coil_id': coil.get('coil_id'),
                })
    return rows


def enqueue_special_misc(cursor, req, reason, username, now=None):
    """特殊领用/退库「备料完成」：按批次写入杂项收发交易（kr_csi_interface）。

    字段口径（与同步器 MISC_APIS 契约一致）：
      api_name   = 'sl-misc-issue'（special_issue）/ 'sl-misc-receipt'（special_return）
      item/lot/quantity/um = 明细物料 / 批次号 / 批次数量 / 明细单位
      to_location = location（批次/卷标所在库位）
      warehouse  = Config.CSI_WAREHOUSE_MAP[站点]
      reasoncode = kr_reason_code.code
      account    = kr_reason_code.inventory_adjustment（必填，同步器要求）
      unitcode1  = kr_reason_code.unit_code_1（可为空）
      documentnumber = 复用 _document_number（MP{request_id}{seq:02d}，全单永久递增不复用）

    幂等：同一 (item_id, lot) 已有生效的正向杂项行 → 跳过。
    异常：ValueError 为业务性错误（由路由转 400 并回滚）；返回本次新写入行数。
    """
    from app.services.special_issue_service import SPECIAL_CSI_API

    request_id = req['id']
    request_type = str(req.get('request_type') or '').strip()
    api_name = SPECIAL_CSI_API.get(request_type)
    if not api_name:
        raise ValueError(f'不支持的特殊申请类型: {request_type}')

    siteref = str(req.get('siteref') or '').strip()
    warehouse = Config.CSI_WAREHOUSE_MAP.get(siteref)
    if not warehouse:
        raise ValueError(f'站点 {siteref or "(空)"} 未配置 CSI 仓库映射，无法生成杂项交易')

    reason = reason or {}
    reason_code = str(reason.get('code') or '').strip()
    account = str(reason.get('inventory_adjustment') or '').strip()
    unitcode1 = str(reason.get('unit_code_1') or '').strip() or None
    if not reason_code:
        raise ValueError('请选择 Reason Code')
    if not account:
        raise ValueError(f'Reason Code {reason_code} 未配置科目（inventory_adjustment），无法入队')

    rows = _collect_misc_rows(cursor, request_id, siteref)
    if not rows:
        raise ValueError('未维护批次，无法生成 CSI 杂项交易，请先在备料详情页维护批次')

    # 幂等：已存在生效的正向杂项行（PENDING/QUEUED/SUBMITTING/SUCCESS）的 (item_id, lot) 跳过
    active_ph = ','.join(['%s'] * len(ACTIVE_FORWARD_STATUS))
    cursor.execute(
        "SELECT item_id, lot FROM kr_csi_interface "
        "WHERE request_id = %s AND api_name = %s "
        f"AND status IN ({active_ph})",
        (request_id, api_name) + ACTIVE_FORWARD_STATUS
    )
    existing = {(r.get('item_id'), (r.get('lot') or '').strip()) for r in (cursor.fetchall() or [])}

    now = now or datetime.now()
    seq = _next_line_seq(cursor, request_id)
    inserted = 0
    for row in rows:
        key = (row['item_id'], row['lot'])
        if key in existing:
            continue
        qty = row.get('quantity')
        try:
            qty = float(qty) if qty is not None else 0.0
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            raise ValueError(f"物料 {row['item']} 批次 {row['lot']} 数量无效（{row.get('quantity')}）")
        loc = (row.get('loc') or '').strip()
        if not loc:
            raise ValueError(f"物料 {row['item']} 批次 {row['lot']} 缺少库位，请先在备料详情页维护批次库位")

        seq += 1
        documentnumber = _document_number(request_id, seq)
        if len(documentnumber) > MAX_DOC_LEN:
            raise ValueError(
                f'CSI 单据号 {documentnumber} 长度 {len(documentnumber)} 位，'
                f'超过接口上限 {MAX_DOC_LEN} 位（request_id={request_id}）'
            )
        traceid = f'SP{request_id}-{seq:02d}-{uuid.uuid4().hex[:12]}'
        cursor.execute(
            "INSERT INTO kr_csi_interface "
            "(request_id, item_id, coil_id, lot_id, api_name, siteRef, item, lot, quantity, um, job, "
            " warehouse, from_location, to_location, reasoncode, account, unitcode1, unitcode2, "
            " documentnumber, line_seq, direction, is_sync, status, retry_count, traceid, "
            " createdate, createby) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, "
            " %s, NULL, %s, %s, %s, %s, NULL, "
            " %s, %s, 'F', 0, 'PENDING', 0, %s, "
            " %s, %s)",
            (
                request_id, row['item_id'], row.get('coil_id'), row.get('lot_id'),
                api_name, int(siteref), row['item'], row['lot'], _num(qty), row.get('um'),
                warehouse, loc, reason_code, account, unitcode1,
                documentnumber, seq, traceid, now, username,
            )
        )
        existing.add(key)
        inserted += 1

    logger.info('特殊备料完成：写入 %s 杂项交易 %s 行（request_id=%s, reasoncode=%s, account=%s, 跳过已存在 %s 行）',
                api_name, inserted, request_id, reason_code, account, len(rows) - inserted)
    return inserted


def cancel_special_misc(cursor, req, username, now=None):
    """特殊单「取消备料」：撤回该单尚未提交的杂项交易（CANCELLED，不硬删留痕）。

    - 已过账（is_sync=1 或 status 为 SUCCESS/REVERSED）→ 抛 CsiAlreadyPostedError，
      由路由返回明确错误（不修改任何记录）；
    - 未过账（is_sync=0 且 status 为 PENDING/QUEUED/SUBMITTING）→ 置 CANCELLED / is_sync=2，
      同步器不再捞取；
    - 幂等：无未过账行时返回 0，不报错。
    返回本次作废行数。
    """
    request_id = req['id']
    now = now or datetime.now()
    cursor.execute(
        "SELECT id, status, is_sync FROM kr_csi_interface "
        "WHERE request_id = %s AND api_name IN (%s, %s) ORDER BY id",
        (request_id, API_MISC_ISSUE, API_MISC_RECEIPT)
    )
    rows = cursor.fetchall() or []
    if not rows:
        return 0

    posted = [r for r in rows
              if str(r.get('status') or '').upper() in ('SUCCESS', 'REVERSED') or r.get('is_sync') == 1]
    if posted:
        raise CsiAlreadyPostedError('已过账无法撤回，请联系仓库/财务走反向单据')

    inflight_status = ('PENDING', 'QUEUED', 'SUBMITTING')
    ph = ','.join(['%s'] * len(inflight_status))
    cursor.execute(
        "UPDATE kr_csi_interface SET status = 'CANCELLED', is_sync = 2, errormessage = %s, "
        "last_poll_at = NULL, updatedate = %s, updateby = %s "
        f"WHERE request_id = %s AND api_name IN (%s, %s) AND is_sync = 0 AND status IN ({ph})",
        (CANCEL_PREP_MESSAGE, now, username, request_id, API_MISC_ISSUE, API_MISC_RECEIPT) + inflight_status
    )
    cancelled = cursor.rowcount or 0
    logger.info('取消备料：作废未过账杂项交易 %s 行（request_id=%s）', cancelled, request_id)
    return cancelled
