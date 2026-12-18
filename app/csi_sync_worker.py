"""CSI（宝鼎 Syteline）交易同步器

职责：扫描接口表 kr_csi_interface 的待处理行 → 按行的 api_name 提交对应接口 → 轮询终态；
平台判定失败即转人工（不再自动重试），并发邮件告警；
只有用户在看板点「重新发送」（重置为 PENDING / is_sync=0）后，同步器才会再次提交。

支持的接口（按行 api_name 分派，payload 契约不同）：
  sl-qty-move      库位转移（领用/退料），字段 fromLocation/toLocation/reasonCode
  sl-misc-receipt  杂项收入（盘盈），字段 location/reasonCode/account/lot
  sl-misc-issue    杂项发出（盘亏），字段同上
  sl-job-issue     工单发料（外部系统提交），字段 job/suffix/location，无 reasonCode/account

工单发料前置条件：工单物料若勾了 Backflush（倒冲=1），先经 IDO 改成 0 再提交，
清不掉则按失败流程重试/转人工（不清 0 手工发料会与倒冲冲突）。

运行方式：
  - 常驻：CSI_SYNC_ENABLED=true 时由 create_app() 启动后台守护线程（见 app/__init__.py）
  - 单轮调试：python -m app.csi_sync_worker
  - 常驻调试：docker exec <container> python -c "from app.csi_sync_worker import main; main()"

状态机（is_sync / status）：
  0 / PENDING       待提交（新入队或重试待重投）
  0 / SUBMITTING    本进程已抢占、正在提交/轮询
  0 / QUEUED|PENDING 平台已入队、未到终态（下一轮同 traceId 继续轮询）
  1 / SUCCESS       成功（不再处理）
  2 / FAILED_MANUAL 提交失败，已发邮件转人工（不再自动重试；仅「重新发送」可复活）
  2 / NOOP          物料已在目标库位（fromLocation == toLocation），不发请求、不告警

库位口径：库位一律取接口表行内值（生成时写入的批次/卷标库位），不做实时校正。
  同步器不再调用 CSI 实时库位查询（get_lot_location）纠正或兜底库位：行内
  from_location / to_location 为空即判失败转人工，由人工核对接口表数据后重投。
  原因：同一 Lot 可能同时在车间与仓库两个库位有量，实时查询只返回其中一处，
  覆盖行内值会把 from 改成 to 从而误判 NOOP（id=51 的失败原因），也会与生成端
  「以批次库位为准」的判定口径不一致。

并发安全：多进程/多线程可能同时扫描到同一行，靠 claim() 的条件 UPDATE
（WHERE status IN (...) AND is_sync=0）保证只有 rowcount==1 的一方处理。
"""
import html
import logging
import time
import uuid
from datetime import datetime

import requests

from app.config import Config
from app.models import get_db
from app.services.csi_floor_align import (
    CSI_BATCH_ALIGN_TOLERANCE,
    CSI_FLOOR_ALIGN_TOLERANCE,
    align_batch_stock_quantity,
    align_floor_stock_quantity,
)
from app.services.csi_service import BF_MSG_CLEARED, CSIClient
from app.services.email_service import send_email
from app.services.job_issue_alloc import aggregate_floor_batches
from app.services.operation_log import log_operation

logger = logging.getLogger(__name__)

API_QTY_MOVE = 'sl-qty-move'
API_MISC_RECEIPT = 'sl-misc-receipt'   # 杂项收入（盘盈）
API_MISC_ISSUE = 'sl-misc-issue'       # 杂项发出（盘亏）
API_JOB_ISSUE = 'sl-job-issue'         # 工单发料
MISC_APIS = (API_MISC_RECEIPT, API_MISC_ISSUE)
SUPPORTED_APIS = (API_QTY_MOVE, API_MISC_RECEIPT, API_MISC_ISSUE, API_JOB_ISSUE)

# 可被抢占处理的状态（PENDING=新行/待重试，QUEUED=平台已入队，SUBMITTING=上次中断）
CLAIMABLE_STATUS = ('PENDING', 'QUEUED', 'SUBMITTING')
MAX_ERR_LEN = 255  # errormessage 列 VARCHAR(255)

# 物料已在目标库位：不发请求、不发邮件（is_sync=2 已排除在扫描之外）
NOOP_STATUS = 'NOOP'
NOOP_MESSAGE = '物料已在目标库位，无需移库'
# 单轮最多查询的不重复 (item, lot) 数（与批量上限一致，避免一轮内大量实时查询拖慢同步）
MAX_LOCATION_LOOKUPS = 20


# ====================================================================== #
#  配置读取（运行期读取，便于测试覆盖 Config 属性）
# ====================================================================== #
def _cfg_int(name, default):
    try:
        return int(getattr(Config, name, default))
    except (TypeError, ValueError):
        return default


def _cfg_float(name, default):
    try:
        return float(getattr(Config, name, default))
    except (TypeError, ValueError):
        return default


def _batch_limit():
    return _cfg_int('CSI_SYNC_BATCH_SIZE', 20)


def _stale_seconds():
    return _cfg_int('CSI_SYNC_STALE_SECONDS', 45)


def _poll_interval():
    return _cfg_int('CSI_SYNC_POLL_INTERVAL', 5)


def _poll_attempts():
    return max(1, _cfg_int('CSI_SYNC_POLL_ATTEMPTS', 4))


def _max_retry():
    """已废弃：失败即转人工，不再按次数重试。

    仅为兼容 .env 中已有的 CSI_SYNC_MAX_RETRY 配置而保留（不再参与任何决策）。
    """
    return max(1, _cfg_int('CSI_SYNC_MAX_RETRY', 3))


def _max_transient():
    """网络类错误（transient）在同一 traceId 下的最大重试次数"""
    return max(1, _cfg_int('CSI_SYNC_MAX_TRANSIENT', 3))


def _http_timeout():
    return _cfg_int('CSI_SYNC_HTTP_TIMEOUT', 20)


def _http_post(url, **kwargs):
    """POST 到宝鼎：每次新建独立 Session 并禁用环境代理。

    trust_env=False 让 requests 忽略 HTTP_PROXY/HTTPS_PROXY/NO_PROXY 环境变量
    与注册表代理设置。宝鼎是内网主机，若被塞进本机代理（如已关闭的
    127.0.0.1:58229），会直接 ProxyError 导致整条过账链路失败。
    """
    with requests.Session() as sess:
        sess.trust_env = False
        return sess.post(url, **kwargs)


# ====================================================================== #
#  数据访问（独立成类，便于单测注入替身）
# ====================================================================== #
class _Repo:
    """kr_csi_interface 的最小数据访问封装（每次写操作即时 commit）"""

    def __init__(self, conn):
        self.conn = conn

    def _cursor(self):
        return self.conn.cursor()

    def fetch_candidates(self, limit=None):
        """取本轮待处理行。

        两类：
          1. is_sync=0 的新入队 / 重试待重投行
          2. 上次轮询超时未推进的行（QUEUED/PENDING/SUBMITTING）
        两者合并为 is_sync=0 + last_poll_at 超时（新行 last_poll_at 为 NULL，天然满足），
        既覆盖两类的语义，又避免刚被别的线程抢占（last_poll_at=NOW()）的行被重复取出。
        """
        limit = limit or _batch_limit()
        placeholders = ', '.join(['%s'] * len(SUPPORTED_APIS))
        sql = (
            "SELECT id, request_id, item_id, coil_id, lot_id, api_name, siteRef, item, lot, quantity, um, "
            "       job, warehouse, from_location, to_location, reasoncode, account, unitcode1, "
            "       documentnumber, status, retry_count, transient_count, traceid "
            "FROM kr_csi_interface "
            f"WHERE api_name IN ({placeholders}) AND is_sync = 0 "
            "  AND status IN ('PENDING','QUEUED','SUBMITTING') "
            "  AND (last_poll_at IS NULL OR last_poll_at < NOW() - INTERVAL %s SECOND) "
            "ORDER BY id LIMIT %s"
        )
        cur = self._cursor()
        try:
            cur.execute(sql, tuple(SUPPORTED_APIS) + (_stale_seconds(), limit))
            return list(cur.fetchall())
        finally:
            cur.close()

    def claim(self, row_id):
        """抢占一行：仅当仍可处理时 succeed（rowcount==1）。

        SUBMITTING 只有在 last_poll_at 超过 stale 阈值时才允许再抢占（崩溃恢复），
        否则同一行被两个 worker 同时取出时会重复提交。
        """
        sql = (
            "UPDATE kr_csi_interface "
            "SET status = 'SUBMITTING', submitted_at = NOW(), last_poll_at = NOW(), updatedate = NOW() "
            "WHERE id = %s AND is_sync = 0 "
            "  AND (status IN ('PENDING','QUEUED') "
            "       OR (status = 'SUBMITTING' AND (last_poll_at IS NULL "
            "           OR last_poll_at < NOW() - INTERVAL %s SECOND)))"
        )
        cur = self._cursor()
        try:
            affected = cur.execute(sql, (row_id, _stale_seconds()))
            self.conn.commit()
            return affected == 1
        except Exception:
            self.conn.rollback()
            raise
        finally:
            cur.close()

    def update(self, row_id, **fields):
        """更新指定列（列名来自内部常量，值走参数化）"""
        if not fields:
            return
        cols = ', '.join(f'`{k}` = %s' for k in fields)
        sql = f"UPDATE kr_csi_interface SET {cols}, updatedate = NOW() WHERE id = %s"
        cur = self._cursor()
        try:
            cur.execute(sql, tuple(fields.values()) + (row_id,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            cur.close()

    def try_lock(self, name, timeout=30):
        """MySQL 命名锁（GET_LOCK）——生产 gunicorn -w 4，进程内锁无效。

        只用于 sl-job-issue 的「同站点 + 同物料串行」：避免同 lot 并发扣减出现负库存。
        锁随连接持有；连接断开（进程崩溃）由 MySQL 自动释放。
        拿不到返回 False（调用方本轮跳过该组，下一轮再试）。
        """
        cur = self._cursor()
        try:
            cur.execute("SELECT GET_LOCK(%s, %s) AS got", (name, int(timeout)))
            rec = cur.fetchone()
            got = rec.get('got') if isinstance(rec, dict) else (rec[0] if rec else None)
            return got == 1
        finally:
            cur.close()

    def release_lock(self, name):
        """释放 GET_LOCK 命名锁（异常只记日志，锁最终随连接释放）"""
        cur = self._cursor()
        try:
            cur.execute("SELECT RELEASE_LOCK(%s) AS released", (name,))
            cur.fetchone()
        except Exception as e:
            logger.warning('CSI 同步：释放串行锁 %s 失败（连接断开后自动释放）：%s', name, e)
        finally:
            cur.close()

    def reset_for_resend(self, row_id, trace, operator, statuses):
        """原子重置为待同步（CAS）：仅当记录仍处于「失败终态」时才成功。

        防并发重复重发：两个人（或双击）同时点重发时，只有一个能把行从失败态
        翻成 PENDING，另一个 rowcount=0 被拒，避免同一笔发料提交两次。

        返回受影响行数（1=抢到，0=被别人处理/状态已变）。
        """
        statuses = tuple(statuses or ())
        if not statuses:
            return 0
        ph = ', '.join(['%s'] * len(statuses))
        sql = (
            "UPDATE kr_csi_interface "
            "SET is_sync = 0, status = 'PENDING', retry_count = 0, transient_count = 0, "
            "    errormessage = NULL, submitted_at = NULL, last_poll_at = NULL, "
            "    traceid = %s, updateby = %s, updatedate = NOW() "
            f"WHERE id = %s AND is_sync <> 1 AND status IN ({ph})"
        )
        cur = self._cursor()
        try:
            affected = cur.execute(sql, (trace, operator, row_id) + statuses)
            self.conn.commit()
            return affected
        except Exception:
            self.conn.rollback()
            raise
        finally:
            cur.close()


# ====================================================================== #
#  单号 / traceId 生成
# ====================================================================== #
def _retry_trace_id(row):
    """重试只换 traceId，单据号原样沿用（长度 < 128）。

    按接口类型生成不同格式，避免工单发料（无 coil_id/lot_id）拼出 LNone：
      sl-job-issue : JI{job}-{item}-{uuid12}
      其它（移库/杂项）: {documentNumber}-{coil_id 或 lot 或 L{lot_id}}-{uuid12}
    """
    uid = uuid.uuid4().hex[:12]
    if _row_api(row) == API_JOB_ISSUE:
        job = (row.get('job') or '').strip()
        item = (row.get('item') or '').strip()
        return f'JI{job}-{item}-{uid}'
    key = (row.get('coil_id')
           or (row.get('lot') or '').strip()
           or (f"L{row.get('lot_id')}" if row.get('lot_id') else 'X'))
    base = (row.get('documentnumber') or f"MP{row.get('request_id')}").strip()
    return f'{base}-{key}-{uid}'


# ====================================================================== #
#  HTTP 提交与响应判定
# ====================================================================== #
def _row_api(row):
    """取该行的接口名；历史行未带 api_name 时按 sl-qty-move 处理（向后兼容）"""
    api = str(row.get('api_name') or '').strip()
    return api or API_QTY_MOVE


def _submit_url(api_name=API_QTY_MOVE):
    return Config.CSI_SYTELINE_API_BASE.rstrip('/') + '/' + api_name


def _headers():
    return {
        'Content-Type': 'application/json',
        'X-Syteline-Token': Config.CSI_SYTELINE_TOKEN or '',
    }


def _quantity(value):
    """DECIMAL/str -> JSON 数字；整数值转 int，避免 100.0 这类多余小数位"""
    if value is None:
        return None
    try:
        qty = float(value)
    except (TypeError, ValueError):
        return None
    return int(qty) if qty.is_integer() else qty


def _split_job(job):
    """工单号拆后缀：'J000029867-0001' → ('J000029867', '0001')。

    CSI 契约要求 job / suffix 分开传；后缀按「最后一个 - 之后的纯数字，1~4 位」识别，
    不符合该形态时原样作为 job 提交（由平台判定，失败走重试/转人工）。
    """
    job = (job or '').strip()
    if '-' in job:
        base, suffix = job.rsplit('-', 1)
        if base and suffix.isdigit() and 1 <= len(suffix) <= 4:
            return base.strip(), suffix
    return job, None


def _build_payload(row):
    """按行 api_name 组装请求体。

    sl-qty-move：库位转移契约（fromLocation/toLocation/reasonCode，无 account/location）
    sl-misc-*：杂项收发契约（location=实际库位、account、lot，无 from/to）
    sl-job-issue：工单发料契约（job/suffix + location=目标库位，无 reasonCode/account/from/to）
    """
    api = _row_api(row)
    if api == API_JOB_ISSUE:
        job, suffix = _split_job(row.get('job'))
        payload = {
            'traceId': row.get('traceid'),
            'site': str(row.get('siteRef') or '').strip(),
            'documentNumber': row.get('documentnumber'),
            'job': job,
            'item': (row.get('item') or '').strip(),
            'quantity': _quantity(row.get('quantity')),
            'warehouse': (row.get('warehouse') or '').strip(),
            'location': (row.get('to_location') or '').strip(),
        }
        # lot 可选：非 lot 跟踪物料无批号，不传该字段（CSI 接口允许为空）
        lot = (row.get('lot') or '').strip()
        if lot:
            payload['lot'] = lot
        if suffix:
            payload['suffix'] = suffix
        return payload

    payload = {
        'traceId': row.get('traceid'),
        'site': str(row.get('siteRef') or '').strip(),
        'documentNumber': row.get('documentnumber'),
        'item': (row.get('item') or '').strip(),
        'quantity': _quantity(row.get('quantity')),
        'warehouse': (row.get('warehouse') or '').strip(),
    }
    if api in MISC_APIS:
        payload['location'] = (row.get('to_location') or '').strip()
        payload['reasonCode'] = (row.get('reasoncode') or '').strip()
        payload['account'] = (row.get('account') or '').strip()
        payload['lot'] = (row.get('lot') or '').strip()
        return payload

    payload['fromLocation'] = (row.get('from_location') or '').strip()
    payload['toLocation'] = (row.get('to_location') or Config.CSI_TO_LOCATION).strip()
    payload['lot'] = (row.get('lot') or '').strip()
    payload['reasonCode'] = (row.get('reasoncode') or Config.CSI_REASON_CODE).strip()
    return payload


def _resp_json(resp):
    try:
        body = resp.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _outer_message(resp, body):
    """入队前被拒（400）时，原因在外壳 message 里"""
    if body:
        for key in ('message', 'error', 'Message', 'Error'):
            val = body.get(key)
            if val:
                return str(val)
    text = getattr(resp, 'text', '') or ''
    return text.strip() or '无响应内容'


def _truthy(value):
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'y', 'yes')
    return False


def _ion_failures(data_obj):
    """检查 ion 明细是否全部成功。ion 可能是对象或数组，必须兼容。

    返回失败明细列表（空列表 = 全部成功 / 无明细）。
    """
    if not isinstance(data_obj, dict):
        return []
    ion = data_obj.get('ion')
    if isinstance(ion, dict):
        items = [ion]
    elif isinstance(ion, list):
        items = ion
    else:
        return []
    failures = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if not _truthy(it.get('Success')):
            failures.append(str(it.get('Message') or it.get('message') or it))
    return failures


def _classify(resp):
    """按「字段」判定响应（绝不匹配 message 文本）。

    返回 {'kind': 'success'|'pending'|'failed'|'transient', 'status': str|None, 'reason': str|None}
    """
    code = getattr(resp, 'status_code', 0)
    body = _resp_json(resp)

    if code == 409:
        return {'kind': 'failed', 'status': None,
                'reason': 'HTTP 409 CONFLICT：单号被平台锁定/冲突，需人工核对'}
    if code == 400:
        return {'kind': 'failed', 'status': None,
                'reason': f'HTTP 400 入队被拒：{_outer_message(resp, body)}'}
    if code in (401, 403):
        return {'kind': 'failed', 'status': None,
                'reason': f'HTTP {code} 认证失败：请检查 CSI_SYTELINE_TOKEN'}
    if code != 200:
        return {'kind': 'transient', 'status': None,
                'reason': f'HTTP {code}：{_outer_message(resp, body)}'}

    if body is None:
        return {'kind': 'transient', 'status': None, 'reason': '响应不是合法 JSON'}

    data_obj = body.get('data')
    if not isinstance(data_obj, dict):
        return {'kind': 'transient', 'status': None,
                'reason': f'响应缺少 data 对象：{str(body)[:150]}'}

    status = str(data_obj.get('status') or '').strip().upper()

    if status == 'SUCCESS':
        failures = _ion_failures(data_obj)
        if failures:
            return {'kind': 'failed', 'status': status,
                    'reason': 'ion 明细失败：' + '; '.join(failures)}
        return {'kind': 'success', 'status': status, 'reason': None}

    if status == 'FAILED':
        reason = data_obj.get('error') or data_obj.get('message') or '无错误详情'
        if not isinstance(reason, str):
            reason = str(reason)
        return {'kind': 'failed', 'status': status, 'reason': reason}

    if status == 'UNCONFIRMED':
        return {'kind': 'failed', 'status': status,
                'reason': 'UNCONFIRMED：平台未确认，请先核对 CSI 是否已入账'}

    if status in ('QUEUED', 'PENDING'):
        return {'kind': 'pending', 'status': status, 'reason': None}

    return {'kind': 'transient', 'status': status or None,
            'reason': f'未知 data.status={status!r}'}


def _submit_and_poll(payload, api_name=API_QTY_MOVE, sleep_func=time.sleep):
    """提交并按 5s 间隔用同一 traceId 轮询至终态。"""
    url = _submit_url(api_name)
    headers = _headers()
    attempts = _poll_attempts()

    for attempt in range(1, attempts + 1):
        try:
            resp = _http_post(url, json=payload, headers=headers, timeout=_http_timeout())
        except requests.RequestException as e:
            # 网络异常/超时：本轮不计 retry_count，保留状态待下一轮
            return {'kind': 'transient', 'status': None, 'reason': f'请求异常：{e}'}
        except Exception as e:  # 兜底：任何意外都不应中断整轮
            return {'kind': 'transient', 'status': None, 'reason': f'请求异常：{e}'}

        result = _classify(resp)
        if result['kind'] != 'pending':
            return result
        if attempt < attempts:
            sleep_func(_poll_interval())
            continue
        return result  # 仍未到终态：保留 QUEUED/PENDING，下一轮同 traceId 继续轮询

    return {'kind': 'transient', 'status': None, 'reason': '轮询次数耗尽'}


# ====================================================================== #
#  库位实时查询（已停用：同步器一律使用接口表行内库位，不再实时校正）
#  仅保留函数定义以兼容既有调用方签名与测试，生产路径不再调用。
# ====================================================================== #
def _lookup_lot_location(row):
    """查该 Lot 在 CSI 的实际库位；取不到返回 None（生产路径已不再调用）"""
    siteref = str(row.get('siteRef') or '').strip() or '410'
    item = (row.get('item') or '').strip()
    lot = (row.get('lot') or '').strip()
    if not item or not lot:
        return None
    try:
        loc = CSIClient(siteref).get_lot_location(item, lot)
        return (loc or '').strip() or None
    except Exception as e:
        logger.error('CSI 同步：查询 Lot 库位异常 item=%s lot=%s: %s', item, lot, e)
        return None


def _live_location(row, cache=None):
    """取该行的 CSI 实时库位，同一轮内同 (item, lot) 只查一次。

    已停用：同步器不再做实时库位校正，库位一律取接口表行内值。
    保留本函数仅为兼容既有调用方签名（含 loc_cache 参数）与历史测试。

    cache 为 {(item, lot): loc|None}：查询结果（含失败）都缓存，
    单轮最多查 MAX_LOCATION_LOOKUPS 个不重复 lot。
    """
    item = (row.get('item') or '').strip()
    lot = (row.get('lot') or '').strip()
    if not item or not lot:
        return None
    key = (item, lot)
    if cache is not None:
        if key in cache:
            return cache[key]
        if len(cache) >= MAX_LOCATION_LOOKUPS:
            # 超出单轮查询上限：本轮不再查，交给行内值兜底
            cache[key] = None
            return None
    loc = _lookup_lot_location(row)
    if cache is not None:
        cache[key] = loc
    return loc


def _same_loc(a, b):
    """库位比较（忽略大小写/首尾空白）"""
    return (a or '').strip().lower() == (b or '').strip().lower()


def _is_return_direction(from_location, to_location):
    """是否「车间 → 仓库」的撤回/退料方向。

    判据：源为车间库位（Config.CSI_TO_LOCATION，如 Floor-Core / Floor 开头），
    且目标不是该车间库位（RM 开头的仓库库位、C1M1 等仓库代码均属此类）。
    这类行的 from 是「物料当前所在车间库位」的确定性事实，不能被 CSI 实时
    库位覆盖——同一 Lot 可能同时在车间与仓库两个库位有量，实时查询返回哪一个
    并不确定；覆盖成仓库库位后会与 to 相同，被误判 NOOP。
    """
    frm = (from_location or '').strip()
    to = (to_location or '').strip()
    if not frm or not to:
        return False
    shop = (Config.CSI_TO_LOCATION or '').strip()
    from_shop = (bool(shop) and _same_loc(frm, shop)) or frm.upper().startswith('FLOOR')
    if not from_shop:
        return False
    return to.upper().startswith('RM') or not _same_loc(to, shop)


# ====================================================================== #
#  工单物料 Backflush（倒冲）前置处理
# ====================================================================== #
def _ensure_job_backflush_cleared(row, cache=None):
    """工单发料前把工单物料的 Backflush 清 0（倒冲物料无法手工发料）。

    返回 (ok, msg)：ok=False 时调用方不得提交发料（避免和倒冲冲突）。
    同一轮内同 (job, suffix, item) 只处理一次，结果（含失败）一并缓存；
    跨轮再查一次是可接受的——届时会返回「已为 0，无需修改」，不再写库。
    """
    job_full = (row.get('job') or '').strip()
    job, suffix = _split_job(job_full)
    item = (row.get('item') or '').strip()
    try:
        suffix_val = int(suffix) if suffix else 0
    except (TypeError, ValueError):
        suffix_val = 0

    key = (job, suffix_val, item)
    if cache is not None and key in cache:
        return cache[key]

    siteref = str(row.get('siteRef') or '').strip() or '410'
    try:
        ok, msg = CSIClient(siteref).clear_job_matl_backflush(job, suffix_val, item)
    except Exception as e:                      # 任何异常都不放行，避免倒冲冲突
        ok, msg = False, f'调用 CSI 异常：{e}'
        logger.exception('CSI 同步：取消工单物料 Backflush 异常 job=%s item=%s: %s',
                         job_full, item, e)

    if ok and msg == BF_MSG_CLEARED:
        logger.info('工单 %s 物料 %s Backflush 1->0（已取消倒冲，继续发料）', job_full, item)
    elif not ok:
        logger.warning('工单 %s 物料 %s 取消 Backflush 失败：%s', job_full, item, msg)

    if cache is not None:
        cache[key] = (ok, msg)
    return ok, msg


# ====================================================================== #
#  提交前按 lot 对齐 Floor-Core 余量（差异 ≤ 阈值时改写本笔消耗量）
# ====================================================================== #
# 同 item+lot 尚未成功扣减到 CSI 的其它行：SUCCESS 已经扣过 CSI 余额，绝不能计入
_PENDING_ISSUE_SQL = (
    "SELECT COALESCE(SUM(quantity), 0) AS pending FROM kr_csi_interface "
    "WHERE api_name = 'sl-job-issue' AND item = %s AND lot = %s "
    "  AND status IN ('PENDING','QUEUED','SUBMITTING') AND id <> %s"
)


def _pending_issue_qty(repo, row_id, item, lot):
    """同 item+lot 其它待扣行的数量之和（排除本行、排除已成功行）"""
    cur = repo._cursor()
    try:
        cur.execute(_PENDING_ISSUE_SQL, (item, lot, row_id))
        rec = cur.fetchone()
    finally:
        cur.close()
    try:
        return float((rec or {}).get('pending') or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _align_floor_stock(repo, row, api, stats, floor_cache=None):
    """消耗类工单发料提交前，按 CSI Floor-Core 该 lot 的实时余量对齐本笔数量。

    只有「车间消耗」形态的 job-issue（from_location 为空、to_location 是 Floor 库位）
    才处理：完成备料的 qty-move 是「仓库 → Floor-Core 入库」，另有库存来源，绝不能改。
    差异 ≤ 阈值时把本笔 quantity 改成实际可用余量（避免 CSI 因货位存货不足拒收）；
    差异超阈值或查不到库存时原样返回，照常提交（被拒后转人工）。

    任何异常都只记日志并原样返回——对齐是「锦上添花」，绝不能阻断同步。
    同一轮内同 (site, item, lot) 只查一次 CSI（floor_cache 由调用方跨行共享）。
    """
    try:
        if not bool(getattr(Config, 'CSI_FLOOR_STOCK_ALIGN', False)):
            return row
        if api != API_JOB_ISSUE:
            return row
        # 消耗类 job-issue 无源库位；有 from_location 的是入库/移库语义，不动
        if (row.get('from_location') or '').strip():
            return row
        if 'floor' not in str(row.get('to_location') or '').lower():
            return row

        item = (row.get('item') or '').strip()
        lot = (row.get('lot') or '').strip()
        if not item or not lot:
            return row
        row_qty = row.get('quantity')
        try:
            float(row_qty)
        except (TypeError, ValueError):
            return row

        siteref = str(row.get('siteRef') or '').strip()
        if not siteref:
            return row

        if floor_cache is None:
            floor_cache = {}
        cache_key = (siteref, item, lot)
        if cache_key in floor_cache:
            info = floor_cache[cache_key]
        else:
            info = CSIClient(siteref).get_lot_floor_core_qty(item, lot)
            floor_cache[cache_key] = info
        if not info:
            # CSI 查不到 / 超时 / 异常：不阻断，照常提交
            return row

        pending = _pending_issue_qty(repo, row.get('id'), item, lot)
        new_qty, reason = align_floor_stock_quantity(
            row_qty=row_qty,
            floor_qty=info.get('qty'),
            pending_qty=pending,
            um=row.get('um') or row.get('unitcode1'),
            floor_um=info.get('um'),
            tolerance=_cfg_float('CSI_FLOOR_ALIGN_TOLERANCE', CSI_FLOOR_ALIGN_TOLERANCE),
        )
        if new_qty is None:
            return row

        row_id = row.get('id')
        cur = repo._cursor()
        try:
            cur.execute(
                "UPDATE kr_csi_interface SET quantity = %s, updatedate = NOW() WHERE id = %s",
                (new_qty, row_id),
            )
            repo.conn.commit()
        except Exception:
            repo.conn.rollback()
            raise
        finally:
            cur.close()

        # 后续 _build_payload 取 row['quantity']，必须同步改内存值
        row['quantity'] = new_qty
        stats['floor_aligned'] = stats.get('floor_aligned', 0) + 1
        logger.info('CSI 同步：按 Floor-Core 余量对齐消耗量 id=%s lot=%s item=%s %s -> %s（%s）',
                    row_id, lot, item, reason.get('row_qty'), new_qty, reason.get('reason'))
        log_operation(
            'sync_worker', 'sync_worker/floor_align',
            siteref=siteref,
            target_type='csi_interface', target_id=row_id,
            target_key=str(row.get('documentnumber') or ''),
            operator='SYSTEM', result='ok',
            detail={
                'api_name': api, 'traceid': row.get('traceid') or '',
                'lot': lot, 'item': item,
                'old_qty': reason.get('row_qty'), 'new_qty': new_qty,
                'floor_qty': reason.get('floor_qty'), 'pending_qty': reason.get('pending_qty'),
                'available': reason.get('available'), 'diff': reason.get('diff'),
                'um': reason.get('um'), 'reason': reason.get('reason'),
            },
        )
        return row
    except Exception as e:                      # 对齐失败不得中断同步
        logger.warning('CSI 同步：Floor-Core 余量对齐异常（已跳过）id=%s item=%s lot=%s: %s',
                       row.get('id'), row.get('item'), row.get('lot'), e)
        return row


# ====================================================================== #
#  提交前按批次/货位存货对齐（差异 < 0.01 视为换算取整误差，双向改成存货量）
# ====================================================================== #
# 各接口「CSI 会校验的那个库位」：数量不能超过该库位的存货
#   sl-job-issue  车间发料 → 校验目标库位（Floor-Core）存货
#   sl-qty-move   库位转移 → 校验源库位存货
_BATCH_ALIGN_LOC_FIELD = {
    API_JOB_ISSUE: 'to_location',
    API_QTY_MOVE: 'from_location',
}


def _align_batch_stock(repo, row, api, stats, batch_cache=None):
    """提交前按 CSI 批次/货位存货对齐本笔数量（差异 < 0.01 视为取整误差，双向对齐）。

    背景：FT 消耗量换算是 ceil 向上进位到 3 位（unit_convert.CEIL_UNITS），
    13.2419 FT 会被进位成 13.242，比批次实际存货多 0.0001 → CSI 报
    「发料数量 13.242 大于批次 ... 存货 13.2419」拒收 → 失败转人工 + 告警邮件。

    **双向对齐**：只要 |本笔数量 − 批次存货| < 阈值（默认 0.01），无论本笔略大还是略小，
    都直接取批次存货量作为消耗数量（向下截断到 3 位小数，保证结果 ≤ 存货）。
    略小（13.2417 vs 13.2419）同属换算取整误差，业务上应扣满批次余量；
    差异 ≥ 阈值才视为真实差异，照常提交（被拒后转人工）。

    与 _align_floor_stock 的分工：那个只管「消耗类 job-issue + Floor-Core」且用
    ceil 收敛（对 13.2419 仍是 13.242，等于没修），本函数覆盖 job-issue 与 qty-move。

    单位不一致 / 存货 ≤ 0 / 差异 ≥ 阈值 / 查不到 → 原样返回照常提交。
    任何异常都只记日志并原样返回——对齐绝不能阻断同步。
    """
    try:
        if not bool(getattr(Config, 'CSI_BATCH_STOCK_ALIGN', True)):
            return row

        loc_field = _BATCH_ALIGN_LOC_FIELD.get(api)
        if not loc_field:
            return row

        item = (row.get('item') or '').strip()
        lot = (row.get('lot') or '').strip()
        if not item or not lot:
            return row
        um = (row.get('um') or row.get('unitcode1') or '').strip()
        if not um:
            return row
        row_qty = row.get('quantity')
        try:
            if float(row_qty) <= 0:
                return row
        except (TypeError, ValueError):
            return row

        # CSI 校验的库位：job-issue 看目标库位、qty-move 看源库位
        loc = (row.get(loc_field) or '').strip()
        if not loc:
            return row

        siteref = str(row.get('siteRef') or '').strip()
        if not siteref:
            return row

        if batch_cache is None:
            batch_cache = {}
        cache_key = (siteref, item, lot, loc.lower())
        if cache_key in batch_cache:
            info = batch_cache[cache_key]
        else:
            info = CSIClient(siteref).get_lot_loc_qty(item, lot, loc)
            batch_cache[cache_key] = info
        if not info:
            # CSI 查不到该库位余额：不阻断，照常提交
            return row

        new_qty, reason = align_batch_stock_quantity(
            row_qty=row_qty,
            batch_qty=info.get('qty'),
            um=um,
            batch_um=info.get('um'),
            tolerance=_cfg_float('CSI_BATCH_ALIGN_TOLERANCE', CSI_BATCH_ALIGN_TOLERANCE),
        )
        if new_qty is None:
            return row

        row_id = row.get('id')
        cur = repo._cursor()
        try:
            cur.execute(
                "UPDATE kr_csi_interface SET quantity = %s, updatedate = NOW() WHERE id = %s",
                (new_qty, row_id),
            )
            repo.conn.commit()
        except Exception:
            repo.conn.rollback()
            raise
        finally:
            cur.close()

        # 后续 _build_payload 取 row['quantity']，必须同步改内存值
        row['quantity'] = new_qty
        stats['batch_aligned'] = stats.get('batch_aligned', 0) + 1
        logger.info('CSI 同步：按批次存货对齐数量 id=%s api=%s lot=%s item=%s loc=%s %s -> %s（%s）',
                    row_id, api, lot, item, loc, reason.get('row_qty'), new_qty, reason.get('reason'))
        log_operation(
            'sync_worker', 'sync_worker/batch_align',
            siteref=siteref,
            target_type='csi_interface', target_id=row_id,
            target_key=str(row.get('documentnumber') or ''),
            operator='SYSTEM', result='ok',
            detail={
                'api_name': api, 'traceid': row.get('traceid') or '',
                'lot': lot, 'item': item, 'loc': loc,
                'old_qty': reason.get('row_qty'), 'new_qty': new_qty,
                'batch_qty': reason.get('batch_qty'), 'diff': reason.get('diff'),
                'tolerance': reason.get('tolerance'),
                'um': reason.get('um'), 'batch_um': reason.get('batch_um'),
                'reason': reason.get('reason'),
            },
        )
        return row
    except Exception as e:                      # 对齐失败不得中断同步
        logger.warning('CSI 同步：批次存货对齐异常（已跳过）id=%s item=%s lot=%s: %s',
                       row.get('id'), row.get('item'), row.get('lot'), e)
        return row


# ====================================================================== #
#  失败处理 / 告警邮件
# ====================================================================== #
def _fail(repo, row, reason, stats):
    """失败即转人工：不再自动重试，也不更换 traceId。

    只有用户点「重新发送」（routes/csi_interface.py 的 resend，重置为
    is_sync=0 / PENDING / retry_count=0 并生成新 traceId）后，同步器才会再次提交。
    retry_count 仅作累加统计（记录这条行一共失败/被重发过多少次），不参与决策。
    """
    retry = int(row.get('retry_count') or 0) + 1
    reason = (reason or '未知错误')[:MAX_ERR_LEN]

    repo.update(
        row['id'],
        retry_count=retry,
        is_sync=2,
        status='FAILED_MANUAL',
        errormessage=reason,
        transient_count=0,
        last_poll_at=datetime.now(),
    )
    stats['manual'] += 1
    logger.error('CSI 同步失败，转人工（不自动重试）id=%s request=%s doc=%s 原因=%s',
                 row['id'], row.get('request_id'), row.get('documentnumber'), reason)
    # 审计：失败原文入库（errormessage 列只有 255，这里保留完整 reason 片段便于追查）
    log_operation(
        'sync_worker', 'fail',
        siteref=str(row.get('siteRef') or '').strip(),
        target_type='csi_interface', target_id=row['id'],
        target_key=str(row.get('documentnumber') or ''),
        operator='SYSTEM', result='fail',
        detail={'api_name': _row_api(row), 'traceid': row.get('traceid') or '',
                'errormessage': reason, 'retry': retry},
    )
    _send_failure_alert(row, retry, reason)


_API_LABELS = {
    API_QTY_MOVE: '库位转移',
    API_MISC_RECEIPT: '盘盈杂项收入',
    API_MISC_ISSUE: '盘亏杂项发出',
    API_JOB_ISSUE: '工单发料',
}


def _send_failure_alert(row, retry, reason):
    """发人工处理邮件；发送失败只记日志，不影响主流程"""
    # 非生产环境不发真实告警邮件：本地调试连的是共用生产库，误发会打扰真实收件人。
    # 只记日志便于排查（含收件人与标题），不调用 send_email。
    if not getattr(Config, 'CSI_ALERT_ENABLED', True):
        logger.warning('CSI 失败告警邮件已抑制（非生产环境或开关关闭）：id=%s %s 单号=%s %s',
                       row.get('id'), row.get('api_name'), row.get('documentnumber'), reason)
        return
    api = _row_api(row)
    api_label = _API_LABELS.get(api, '交易')
    request_id = row.get('request_id')
    doc_no = (row.get('documentnumber') or '').strip()
    # 盘点差异行的 request_id 为 NULL，用 CSI 单号标识
    subject_key = f'单号{request_id}' if request_id not in (None, '') else f'单号{doc_no}'
    subject = f'[物料看板] CSI同步失败需人工处理（{api}）- {subject_key}'
    now = time.strftime('%Y-%m-%d %H:%M:%S')

    cells = [
        ('接口', api),
        ('申请单号', request_id if request_id not in (None, '') else
         ('（外部工单发料）' if api == API_JOB_ISSUE else '（盘点差异调整）')),
        ('站点', row.get('siteRef')),
        ('物料号', row.get('item')),
        ('批号', row.get('lot')),
        ('数量', row.get('quantity')),
        ('单位', row.get('um') or row.get('unitcode1')),
        ('失败单号', doc_no),
        ('traceId', row.get('traceid')),
        ('失败次数', retry),
    ]
    if api == API_JOB_ISSUE:
        cells.append(('工单号', row.get('job')))
        cells.append(('仓库 / 库位', f"{row.get('warehouse') or ''} / {row.get('to_location') or ''}"))
    elif api in MISC_APIS:
        cells.append(('仓库 / 库位', f"{row.get('warehouse') or ''} / {row.get('to_location') or ''}"))
        cells.append(('原因码 / 科目', f"{row.get('reasoncode') or ''} / {row.get('account') or ''}"))
    else:
        cells.append(('仓库 / 库位',
                      f"{row.get('warehouse') or ''} / {row.get('from_location') or ''} → {row.get('to_location') or ''}"))
    cells.append(('时间', now))

    # 紧凑版：两个「标签|值」放一行（4 列），行数减半、字号缩小，邮件预览窗格即可看全
    pairs = [cells[i:i + 2] for i in range(0, len(cells), 2)]
    trs = []
    for pi, pair in enumerate(pairs):
        tds = []
        for idx, (k, v) in enumerate(pair):
            val = html.escape(str(v if v is not None else ''))
            # 左侧值列（表格第 2 列）固定窄宽，避免短内容把列撑得很宽
            val_w = 'width:100px;' if (pi == 0 and idx == 1) else ''
            tds.append(
                '<td style="padding:3px 8px;border:1px solid #ececec;background:#f7f7f7;'
                'color:#555;white-space:nowrap;width:72px;">' + html.escape(str(k)) + '</td>'
                '<td style="padding:3px 8px;border:1px solid #ececec;word-break:break-all;'
                + val_w + '">' + val + '</td>'
            )
        if len(pair) == 1:
            tds.append('<td style="padding:3px 8px;border:1px solid #ececec;background:#f7f7f7;"></td>'
                       '<td style="padding:3px 8px;border:1px solid #ececec;"></td>')
        trs.append('<tr>' + ''.join(tds) + '</tr>')
    rows_html = ''.join(trs)

    # 网络类错误（同 traceId 重试达上限）与业务错误的文案区分，便于运维判断处置方向
    is_network = str(reason or '').startswith('网络/服务异常重试')
    if is_network:
        intro = (f'CSI {api_label}（{api}）网络异常重试 {_max_transient()} 次仍失败，已转人工；'
                 f'请点「重新发送」或检查到宝鼎接口的网络连通性。')
        footer = (f'网络异常重试 {_max_transient()} 次仍失败，已转人工；请在「同步接口查询」页点「重新发送」，'
                  '或检查到宝鼎接口（bdsytelineapi）的网络连通性（单号与 traceId 均保持不变）。')
    else:
        intro = f'CSI {api_label}（{api}）自动同步失败，已停止自动重试，请人工处理。'
        footer = ('同步失败，已停止自动重试，请在看板「同步接口查询」页点「重新发送」'
                  '或到宝鼎平台人工处理（单号与 traceId 均保持不变）。')

    body = f"""
    <div style="max-width:700px;margin:0 auto;font-family:Arial,'Microsoft YaHei',sans-serif;
                font-size:13px;line-height:1.5;padding:6px 2px;">
      <p style="margin:6px 0;">{intro}</p>
      <table style="width:660px;max-width:100%;border-collapse:collapse;font-size:12px;line-height:1.45;margin:6px 0 10px;">{rows_html}</table>
      <p style="margin:6px 0;color:#c0392b;"><strong>错误原文：</strong>{html.escape(str(reason))}</p>
      <p style="margin:6px 0;color:#666;font-size:12px;">{footer}</p>
      <p style="margin:6px 0;color:#999;font-size:11px;">本邮件由物料领取看板系统自动发送，请勿直接回复。</p>
    </div>
    """
    try:
        send_email(
            Config.CSI_ALERT_EMAIL, subject, body,
            module='csi_alert',
            siteref=str(row.get('siteRef') or '').strip(),
            related_type='csi_interface',
            related_id=row.get('id'),
            related_key=doc_no,
        )
    except Exception as e:
        logger.error('CSI 同步：告警邮件发送失败 request=%s: %s', request_id, e)


# ====================================================================== #
#  sl-job-issue 串行锁 + 提交前按实际库位（to_location）的批次库存校验
# ====================================================================== #
# 生产是 gunicorn -w 4（多进程），进程内锁无效，必须用 MySQL 命名锁。
# 粒度：站点 + 物料——同一物料的多个批次行（同一次申请拆出来的 line_seq 1..N）
# 必须串行提交，否则并发扣减同一 lot 会出现负库存 / CSI 拒收。
JOB_ISSUE_LOCK_PREFIX = 'ji:'
JOB_ISSUE_LOCK_TIMEOUT = 30           # 秒；拿不到就本轮跳过，下一轮再试


def job_issue_lock_name(site, item):
    """GET_LOCK 锁名：ji:{site}:{item}"""
    return f'{JOB_ISSUE_LOCK_PREFIX}{str(site or "").strip()}:{str(item or "").strip()}'


def floor_core_snapshot(site, item):
    """该物料 Floor-Core 全部批次的剩余量快照 {lot: qty}（每个 item 只查一次 CSI）。

    get_item_lots 返回的是「每个 loc 一行」，这里按 lot 聚合并只统计 floor 库位。
    **查询失败返回 None**（不能把查询失败当成「没有库存」把行全部判失败）。

    注意：提交前校验已改用 location_snapshot（按 to_location 核对），
    本函数保留给仍按 Floor-Core 口径统计的场景，勿删。
    """
    if not site or not item:
        return None
    try:
        rows = CSIClient(site).get_item_lots_strict(item)
    except Exception as e:
        logger.warning('CSI 同步：查询 Floor-Core 批次异常 site=%s item=%s: %s', site, item, e)
        return None
    if not isinstance(rows, list):
        # None / 非列表（替身或异常实现）：按「查不到」处理，不阻断同步
        return None
    return {b['lot']: float(b['qty']) for b in aggregate_floor_batches(rows)}


def _qty_text(value):
    try:
        qty = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(qty)) if qty.is_integer() else str(round(qty, 6))


def location_snapshot(site, item):
    """该物料**全部库位**的批次剩余量快照（每个 item 只查一次 CSI）。

    业务事实：EA 单位的物料通常不进 Floor-Core（散放在 RM-xx 货架），
    所以提交前校验不能只认 floor 库位，必须能按行上的实际库位（to_location）核对。

    返回：
      {
        'by_lot': {lot: 该 lot 全库位合计 qty},
        'by_loc': {(lot, loc_lower): 该库位该批次 qty},
        'raw':    get_item_lots_strict 原始行,
      }
    loc 统一 strip().lower() 做 key，避免 'Floor-Core' / 'floor-core' 大小写差异。
    **查询失败返回 None**（不能把查询失败当成「没有库存」把行全部判失败）。
    """
    if not site or not item:
        return None
    try:
        rows = CSIClient(site).get_item_lots_strict(item)
    except Exception as e:
        logger.warning('CSI 同步：查询批次库存异常 site=%s item=%s: %s', site, item, e)
        return None
    if not isinstance(rows, list):
        # None / 非列表（替身或异常实现）：按「查不到」处理，不阻断同步
        return None
    by_lot, by_loc = {}, {}
    for r in rows or []:
        lot = str(r.get('lot') or '').strip()
        loc = str(r.get('loc') or '').strip()
        if not lot or not loc:
            continue
        try:
            qty = float(r.get('qty_on_hand') or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        by_lot[lot] = by_lot.get(lot, 0.0) + qty
        key = (lot, loc.lower())
        by_loc[key] = by_loc.get(key, 0.0) + qty
    return {'by_lot': by_lot, 'by_loc': by_loc, 'raw': rows}


def _deduct_snapshot(snapshot, lot, to_loc, qty):
    """校验通过后在内存快照扣减：by_lot 与（命中时）by_loc 都要扣，同组后续行看到余量"""
    # 容差 1e-4：与显示精度(6位)对齐，避免「显示相等却判定不足」的假失败
    # （如 avail=4.83599 vs qty=4.836，round(4) 后都显示 4.836）
    by_lot = snapshot.get('by_lot') or {}
    by_loc = snapshot.get('by_loc') or {}
    if by_lot.get(lot) is not None:
        by_lot[lot] = by_lot[lot] - qty
    if to_loc:
        key = (lot, to_loc.lower())
        if by_loc.get(key) is not None:
            by_loc[key] = by_loc[key] - qty


def check_location_available(repo, row, snapshot, stats):
    """提交前校验：本行 lot 在**行上库位（to_location）**的剩余量是否够。

    - 快照为 None（查询失败）→ 放行，不因查不到库存阻断同步；
    - lot 为空（缺口行）→ 放行，交给现有流程（CSI 会拒，按失败转人工）；
    - to_location 非空：先按 (lot, 库位) 精确核对；
        未命中（该库位没有这个批次）→ 退一步按该 lot 全库位合计核对，
        合计够就放行并 warn（料散放在别的库位，别把真实库存判成 0）；
    - to_location 为空：按该 lot 全库位合计核对；
    - 够 → 放行并在内存快照里扣减（同组后续行看到扣减后的余量）；
    - 不够 → 该行直接判失败（不提交），同组其他行继续。
    """
    if snapshot is None:
        return True
    lot = (row.get('lot') or '').strip()
    if not lot:
        return True
    qty = _quantity(row.get('quantity'))
    if qty is None or qty <= 0:
        return True

    by_lot = snapshot.get('by_lot') or {}
    by_loc = snapshot.get('by_loc') or {}
    to_loc = str(row.get('to_location') or '').strip()
    total = by_lot.get(lot)

    if not to_loc:
        if total is None or total + 1e-4 < qty:
            _fail(repo, row,
                  f'该批次可用量不足（需 {_qty_text(qty)}，'
                  f'可用 {_qty_text(total if total is not None else 0)}）', stats)
            return False
        _deduct_snapshot(snapshot, lot, None, qty)
        return True

    key = (lot, to_loc.lower())
    if key in by_loc:
        avail = by_loc[key]
        if avail + 1e-4 < qty:
            _fail(repo, row,
                  f'库位 {to_loc} 该批次可用量不足（需 {_qty_text(qty)}，'
                  f'可用 {_qty_text(avail)}）', stats)
            return False
        _deduct_snapshot(snapshot, lot, to_loc, qty)
        return True

    # 该库位没有这个批次：退一步看全库位合计（料可能散放在其它货架）
    if total is not None and total + 1e-4 >= qty:
        logger.warning('CSI 同步：库位 %s 无该批次 %s，但该 lot 全库位合计 %s 足够（需 %s），'
                       '放行 id=%s', to_loc, lot, _qty_text(total), _qty_text(qty),
                       row.get('id'))
        _deduct_snapshot(snapshot, lot, None, qty)
        return True
    _fail(repo, row,
          f'库位 {to_loc} 该批次可用量不足（需 {_qty_text(qty)}，'
          f'可用 {_qty_text(total if total is not None else 0)}）', stats)
    return False


def process_job_issue_group(repo, site, item, rows, stats, sleep_func, caches):
    """同 (站点, 物料) 的 sl-job-issue 行串行处理：GET_LOCK → 库存快照校验 → 逐行提交。"""
    lock_name = job_issue_lock_name(site, item)
    try_lock = getattr(repo, 'try_lock', None)
    release_lock = getattr(repo, 'release_lock', None)
    acquired = True
    if callable(try_lock):
        try:
            acquired = bool(try_lock(lock_name, JOB_ISSUE_LOCK_TIMEOUT))
        except Exception as e:
            # 锁本身不可用（如替身/只读账号）时退化为「单轮内串行」，不阻断同步
            logger.warning('CSI 同步：串行锁 %s 获取异常，退化为本轮内串行：%s', lock_name, e)
            acquired = True
    if not acquired:
        stats['lock_skipped'] = stats.get('lock_skipped', 0) + len(rows)
        logger.info('CSI 同步：%s 已被其它 worker 持有（串行锁），本轮跳过 %s 行',
                    lock_name, len(rows))
        return
    try:
        snapshot = location_snapshot(site, item)
        for row in rows:
            if not check_location_available(repo, row, snapshot, stats):
                continue
            _process_row(repo, row, stats, sleep_func, **caches)
    finally:
        if callable(release_lock):
            release_lock(lock_name)


def _job_issue_units(rows):
    """把本轮候选行切成处理单元：非 job-issue 逐行、job-issue 按 (站点,物料) 成组。

    保持首次出现的顺序——group 在其第一行出现的位置整体处理，不打乱既有节奏。
    """
    units = []
    index = {}
    for row in rows:
        if _row_api(row) != API_JOB_ISSUE:
            units.append(('row', None, [row]))
            continue
        key = (str(row.get('siteRef') or '').strip(), (row.get('item') or '').strip())
        group = index.get(key)
        if group is None:
            group = []
            index[key] = group
            units.append(('group', key, group))
        group.append(row)
    return units


# ====================================================================== #
#  单行处理
# ====================================================================== #
def _process_row(repo, row, stats, sleep_func, loc_cache=None, bf_cache=None, floor_cache=None):
    row_id = row.get('id')
    api = _row_api(row)

    if not repo.claim(row_id):
        stats['skipped'] += 1
        return
    stats['claimed'] += 1

    # 审计：抢占成功即留痕（后台进程无会话，operator=SYSTEM、IP 留空）
    log_operation(
        'sync_worker', 'submit',
        siteref=str(row.get('siteRef') or '').strip(),
        target_type='csi_interface', target_id=row_id,
        target_key=str(row.get('documentnumber') or ''),
        operator='SYSTEM', result='ok',
        detail={'api_name': api, 'traceid': row.get('traceid') or '',
                'request_id': row.get('request_id')},
    )

    # 1. 库位：一律取接口表行内值（生成时写入的批次/卷标库位），不做实时校正。
    #    三个分支都不再调用 _live_location / get_lot_location；行内为空即失败转人工。
    #    sl-qty-move  from_location = 申请单源库位（可追溯、不受实时查询单点返回影响）。
    #    sl-job-issue to_location   = 工单发料库位。
    #    sl-misc-*    to_location   = 杂项收发的实际库位（接口字段 location）。
    if api == API_JOB_ISSUE:
        loc = (row.get('to_location') or '').strip()
        if not loc:
            _fail(repo, row, '工单发料缺少库位（to_location 为空）', stats)
            return
    elif api in MISC_APIS:
        loc = (row.get('to_location') or '').strip()
        if not loc:
            _fail(repo, row, '杂项收发缺少库位（to_location 为空）', stats)
            return
    else:
        loc = (row.get('from_location') or '').strip()
        to_loc = (row.get('to_location') or Config.CSI_TO_LOCATION or '').strip()
        # 库位转移以「申请单源库位」为准：同一 lot 可能同时存在于仓库与 Floor-Core，
        # 实时查询只返回其中一处，一旦返回目标库位就会把 from 改成 to、误判 NOOP。
        if not loc:
            _fail(repo, row, '缺少源库位（from_location 为空）', stats)
            return
        row['from_location'] = loc

        # 源库位 = 目的库位：物料已在目标位置，提交必然失败，直接标记 NOOP（不发请求、不发邮件）
        if to_loc and _same_loc(loc, to_loc):
            repo.update(row_id, is_sync=2, status=NOOP_STATUS,
                        errormessage=NOOP_MESSAGE, last_poll_at=None)
            stats['noop'] = stats.get('noop', 0) + 1
            logger.info('CSI 同步：物料已在目标库位，跳过移库 id=%s request=%s doc=%s item=%s lot=%s loc=%s',
                        row_id, row.get('request_id'), row.get('documentnumber'),
                        row.get('item'), row.get('lot'), loc)
            return

    # 2. 基础数据校验（数量必须 > 0，否则必然 400，不必浪费一次请求）
    qty = _quantity(row.get('quantity'))
    if qty is None or qty <= 0:
        _fail(repo, row, f'数量无效：{row.get("quantity")}', stats)
        return
    if not (row.get('item') or '').strip():
        _fail(repo, row, '物料号为空', stats)
        return
    if not (row.get('traceid') or '').strip() or not (row.get('documentnumber') or '').strip():
        _fail(repo, row, '缺少 traceId 或 documentNumber', stats)
        return
    # misc 接口 account 必填，不做默认值猜测
    if api in MISC_APIS and not (row.get('account') or '').strip():
        _fail(repo, row, f'{api} 缺少 account（必填），请在接口表补齐后重投', stats)
        return
    # 工单发料 job 必填
    if api == API_JOB_ISSUE and not (row.get('job') or '').strip():
        _fail(repo, row, f'{api} 缺少 job（工单号，必填）', stats)
        return

    # 3. 工单发料：先把工单物料的 Backflush（倒冲）清 0，否则手工发料会被倒冲冲突挡住
    if api == API_JOB_ISSUE:
        ok, msg = _ensure_job_backflush_cleared(row, bf_cache)
        if not ok:
            _fail(repo, row, f'取消 Backflush 失败：{msg}', stats)
            return

    # 3.5 CSI Floor-Core 余量对齐（差异 ≤ 阈值时把本笔消耗量改成实际余量，避免被 CSI 拒收）
    row = _align_floor_stock(repo, row, api, stats, floor_cache)
    # 3.6 批次/货位存货对齐（差异 < 0.01 时双向对齐到批次存货量，覆盖 job-issue / qty-move）
    row = _align_batch_stock(repo, row, api, stats)

    # 4. 提交并轮询
    result = _submit_and_poll(_build_payload(row), api_name=api, sleep_func=sleep_func)
    kind = result['kind']

    if kind == 'success':
        repo.update(row_id, is_sync=1, status='SUCCESS', errormessage=None, transient_count=0,
                    last_poll_at=datetime.now())
        log_operation(
            'sync_worker', 'success',
            siteref=str(row.get('siteRef') or '').strip(),
            target_type='csi_interface', target_id=row_id,
            target_key=str(row.get('documentnumber') or ''),
            operator='SYSTEM', result='ok',
            detail={'api_name': api, 'traceid': row.get('traceid') or '',
                    'retry_count': int(row.get('retry_count') or 0),
                    'transient_count': int(row.get('transient_count') or 0)},
        )
        stats['success'] += 1
        logger.info('CSI 同步成功 id=%s api=%s request=%s doc=%s', row_id, api,
                    row.get('request_id'), row.get('documentnumber'))

    elif kind == 'pending':
        # 未到终态：保留 last_poll_at=抢占时刻，下一轮（≥45s）同 traceId 继续轮询
        repo.update(row_id, status=result.get('status') or 'QUEUED', errormessage=None)
        stats['queued'] += 1
        logger.info('CSI 同步未到终态 id=%s api=%s request=%s status=%s，下一轮继续轮询',
                    row_id, api, row.get('request_id'), result.get('status'))

    elif kind == 'transient':
        # 网络/服务端异常：同一 traceId 下轮重试（换 traceId 会导致平台重复过账），
        # 达到上限才转人工。保留 SUBMITTING 与抢占时的 last_poll_at=NOW()，
        # 45s 后下一轮会重新选中（避免短时间内高频重试）。
        tcount = int(row.get('transient_count') or 0) + 1
        if tcount >= _max_transient():
            # 网络类错误达上限：转人工（traceId 保持不变，便于幂等核对）
            _fail(repo, row, f'网络/服务异常重试 {tcount} 次仍失败：{result.get("reason") or ""}', stats)
            return
        repo.update(row_id, transient_count=tcount,
                    errormessage=(result.get('reason') or '')[:MAX_ERR_LEN])
        stats['transient'] += 1
        logger.warning('CSI 同步暂时失败（第 %s/%s 次，同 traceId 下轮重试）id=%s api=%s request=%s 原因=%s',
                       tcount, _max_transient(), row_id, api, row.get('request_id'), result.get('reason'))

    else:  # failed
        _fail(repo, row, result.get('reason'), stats)


# ====================================================================== #
#  对外入口
# ====================================================================== #
def run_once(repo=None, sleep_func=None):
    """单轮处理，返回统计 dict。

    参数（仅供测试注入，生产留空）：
      repo       - 数据访问替身；为空时自建连接（每轮短连接）
      sleep_func - 轮询等待函数；默认 time.sleep
    """
    sleep_func = sleep_func or time.sleep
    stats = {'scanned': 0, 'claimed': 0, 'success': 0, 'queued': 0,
             'retried': 0, 'manual': 0, 'transient': 0, 'skipped': 0, 'noop': 0, 'errors': 0,
             'floor_aligned': 0, 'batch_aligned': 0, 'lock_skipped': 0}
    # 同一轮内同 (item, lot) 只查一次 CSI 库位
    loc_cache = {}
    # 同一轮内同 (job, suffix, item) 只处理一次 Backflush 检查/清除
    bf_cache = {}
    # 同一轮内同 (site, item, lot) 只查一次 Floor-Core 余量（同一 lot 多笔消耗只查一次 CSI）
    floor_cache = {}

    conn = None
    own = repo is None
    if own:
        conn = get_db()
        repo = _Repo(conn)

    try:
        rows = repo.fetch_candidates(limit=_batch_limit())
        stats['scanned'] = len(rows)
        caches = dict(loc_cache=loc_cache, bf_cache=bf_cache, floor_cache=floor_cache)
        for kind, key, unit_rows in _job_issue_units(rows):
            try:
                if kind == 'group':
                    process_job_issue_group(repo, key[0], key[1], unit_rows,
                                            stats, sleep_func, caches)
                else:
                    _process_row(repo, unit_rows[0], stats, sleep_func, **caches)
            except Exception as e:
                # 单个单元异常不得中断整轮（组内某行异常只影响该组剩余行）
                stats['errors'] += 1
                logger.exception('CSI 同步：处理行异常 id=%s: %s',
                                 [r.get('id') for r in unit_rows], e)
    finally:
        if own and conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if stats['scanned']:
        logger.info('CSI 同步单轮完成 %s', stats)
    return stats


def _ensure_logging():
    """未配置日志时补一个 stderr handler，保证 INFO 级日志可见"""
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
        )


def main():
    """常驻循环：每 CSI_SYNC_INTERVAL 秒跑一轮；顶层异常不退出"""
    _ensure_logging()
    if not Config.CSI_SYNC_ENABLED:
        logger.warning('CSI_SYNC_ENABLED=false，CSI 同步器不启动')
        return

    interval = max(5, _cfg_int('CSI_SYNC_INTERVAL', 60))
    logger.info('CSI 同步器启动：interval=%ss batch=%s max_retry=%s',
                interval, _batch_limit(), _max_retry())
    while True:
        try:
            run_once()
        except Exception as e:
            logger.exception('CSI 同步单轮异常，%ss 后继续：%s', interval, e)
        try:
            time.sleep(interval)
        except Exception:
            break


if __name__ == '__main__':
    main()
