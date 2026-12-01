"""卷标「已耗完(used_up)」状态计算与落库。

背景
----
历史上 `kr_wire_coil.status` 只有 in_stock / in_shop / issued / scrapped / counting，
「已耗完」只是前端按剩余量临时算出来的展示态（且文案还写成「已消完」），
导致：页面显示已耗完、CSV 导出仍显示「在车间」，库内数据永远不更新。

现在把「已耗完」作为真实状态落库，口径统一为：

    剩余量(mm) = 期初长度(原始单位) × 换算系数 - 累计消耗(mm)
    累计消耗口径 = kr_wire_coil_consumption.consume_type IN ('consumption','count_adjust','split_out')
                   （scrap 报废不扣剩余，与既有剩余计算保持一致；
                    split_out 卷标拆分退回仓库：料确实从车间卷标减掉，计入剩余）

  - 剩余 ≤ 0：status → used_up（仅当当前是 in_stock / in_shop / used_up 时）
  - 剩余 > 0 且当前是 used_up：回退 status → in_shop（退料 / 冲销场景）
  - issued（已出库）/ scrapped（报废）/ counting（盘点中）：一律不动

期初优先 initial_length（登记初始值，永不修改），历史行回退 coil_length
（注意 coil_length 会被退料流程回写成剩余长度，仅作兜底，见 services/coil_length.py）。
单位未收录换算系数（Config.UNIT_CONVERT_FACTOR）→ 返回 None，不判断、不改状态。
"""
import logging

from app.config import Config

logger = logging.getLogger(__name__)

USED_UP = 'used_up'
# 允许本模块在「已耗尽 / 未耗尽」之间切换的状态；其它状态（已出库/报废/盘点中）不动
SWITCHABLE_STATUSES = ('in_stock', 'in_shop', USED_UP)
# 计入剩余扣减的消耗类型（scrap 不扣剩余）
# split_out：卷标拆分（车间 → 仓库 STOCK，拆分出去的量不能再领用），料已离开车间卷标，扣剩余
CONSUME_TYPES = ('consumption', 'count_adjust', 'split_out')
# 供 SQL IN (...) 复用的字面量片段，避免各处手写枚举漏掉 split_out
CONSUME_TYPES_SQL = "('consumption','count_adjust','split_out')"


def _factor(unit):
    """换算系数（大小写不敏感）；空或未收录返回 None。"""
    u = (unit or '').strip().upper()
    return Config.UNIT_CONVERT_FACTOR.get(u) if u else None


def compute_remain_mm(initial_length, unit, used_mm):
    """剩余量(mm)；期初长度按 unit 换算成 mm 后减去累计消耗。

    参数
    ----
    initial_length : 期初长度（原始单位）。调用方负责回退：initial_length 缺失时传 coil_length。
    unit           : 原始单位（FT/M/CM/IN）。
    used_mm        : 累计消耗（mm），None 视为 0。

    返回
    ----
    float 剩余量(mm)；期初缺失 / 单位未收录换算系数 / 数值非法 → None（不判断、不改状态）。
    """
    if initial_length is None or initial_length == '':
        return None
    factor = _factor(unit)
    if not factor:
        return None
    try:
        base = float(initial_length)
        used = float(used_mm or 0)
    except (TypeError, ValueError):
        return None
    return round(base * factor - used, 4)


def coil_remain_mm(coil, used_mm):
    """按卷标行（dict）算剩余量(mm)：期初优先 initial_length，回退 coil_length。"""
    if not coil:
        return None
    base = coil.get('initial_length')
    if base is None:
        base = coil.get('coil_length')
    return compute_remain_mm(base, coil.get('unit'), used_mm)


def refresh_coil_status(cursor, coil_id, operator='SYSTEM'):
    """按当前累计消耗重算并落库 status（仅在「已耗尽 / 未耗尽」之间切换）。

    只处理 status IN ('in_stock','in_shop','used_up') 的卷标；
    issued/scrapped/counting 一律跳过（返回 None）。

    内部 try/except：任何异常只 logger.warning，**不抛出**，不影响调用方主流程
    （消耗登记 / 报废 / 盘点调整 / 退料回写都不能因为状态维护失败而失败）。

    调用方须在自己已有的事务内调用（不 commit / 不 rollback），同一请求对同一卷标
    只调一次即可（状态已是目标值时不会再发 UPDATE）。

    返回 dict：{'coil_id','from','to','remain_mm','changed'}；跳过或异常 → None。
    """
    try:
        return _refresh(cursor, coil_id, operator)
    except Exception as e:  # noqa: BLE001 —— 状态维护失败绝不能影响主流程
        logger.warning('[卷标状态] 重算失败(已忽略) coil_id=%s operator=%s err=%s',
                       coil_id, operator, e)
        return None


def _refresh(cursor, coil_id, operator):
    cursor.execute(
        "SELECT coil_id, coil_length, initial_length, unit, status "
        "FROM kr_wire_coil WHERE coil_id = %s AND is_deleted = 0",
        (coil_id,)
    )
    coil = cursor.fetchone()
    if not coil:
        return None
    current = coil.get('status')
    if current not in SWITCHABLE_STATUSES:
        # 已出库 / 报废 / 盘点中：不动
        return None

    cursor.execute(
        "SELECT COALESCE(SUM(out_length), 0) AS used FROM kr_wire_coil_consumption "
        f"WHERE coil_id = %s AND consume_type IN {CONSUME_TYPES_SQL}",
        (coil_id,)
    )
    used = cursor.fetchone()['used']
    remain_mm = coil_remain_mm(coil, used)
    if remain_mm is None:
        # 单位未收录换算系数 / 期初缺失 → 不判断
        return None

    # 剩余 ≤ COIL_EXHAUST_MM（默认 1mm）即视为耗尽：吸收 FT↔mm 换算取整产生的零头。
    # 回退条件用同一阈值取反，避免「刚标 used_up 又因零点几毫米判回未耗尽」的抖动。
    if remain_mm <= Config.COIL_EXHAUST_MM:
        target = USED_UP
    elif current == USED_UP:
        target = 'in_shop'   # 退料 / 冲销后剩余回正 → 回退
    else:
        target = current     # 未耗尽且本来就正常 → 无需变更

    result = {'coil_id': coil_id, 'from': current, 'to': target,
              'remain_mm': remain_mm, 'changed': False}
    if target == current:
        return result

    # 条件更新（AND status = 原状态）防并发覆盖
    cursor.execute(
        "UPDATE kr_wire_coil SET status = %s, updated_at = NOW() "
        "WHERE coil_id = %s AND status = %s AND is_deleted = 0",
        (target, coil_id, current)
    )
    result['changed'] = cursor.rowcount > 0
    if result['changed']:
        logger.info('[卷标状态] %s: %s → %s (剩余 %smm, operator=%s)',
                    coil_id, current, target, remain_mm, operator)
    return result
