"""
外部系统集成 API（naiwiptrack 等调用）：
  替代其他系统直接读写 materialpickup 库，统一走本服务 API。

认证：请求头 X-API-Key: <EXTERNAL_API_KEY>（Config.EXTERNAL_API_KEY）
站点：除 confirm-user 外，所有接口须携带 X-Site-Ref（310/410 或公司码 NAIGROUP_PRD_XXX，兼容 NAIGROUP_PROD_XXX），
      看板强制校验并按站点过滤/落库（见 _resolve_site）。
Base：/api/external/

接口：
  GET  /api/external/coils/<coil_id>            卷标查询（含剩余）
  GET  /api/external/consumption?coil_id=&job_order=   消耗查询
  POST /api/external/consumption                消耗登记（stage=complete，强制剩余长度校验）
  POST /api/external/consumption/scrap          报废登记（强制剩余长度校验）
  GET  /api/external/cutting-check?job_order=   首末件检查查询
  POST /api/external/cutting-check              首末件检查登记（公差校验+force）
  GET  /api/external/cutting-ref?job_order=&part_number=  裁剪参数查询
  GET  /api/external/item-stock/<part>          按库位实时库存（含批次明细，默认排除 Non-Nettable）
  POST /api/external/minpack-request            创建最小包装申请单（X-API-Key + X-Site-Ref）
  GET  /api/external/minpack-request/<id>       查询最小包装申请单状态（仅 minpack，站点隔离）
  POST /api/external/job-issue                  工单发料（写 kr_csi_interface，由同步器提交 sl-job-issue）
  POST /api/external/count-gain                 卷标盘盈（自动建盘盈盘点单 IS+年份+5位流水 → 自动录入 → 自动调整）
"""
import logging
import re
import time
import uuid
from datetime import datetime

from flask import Blueprint, jsonify, request

from app.config import Config
from app.models import STATUS_LABELS, get_db_connection
from app.routes.wire import (_calc_item_metrics, _execute_count_adjust,
                             _gen_gain_count_no)
from app.services.coil_length import get_base_length_mm
from app.services.coil_status import refresh_coil_status
from app.services.csi_service import CSIClient
from app.services.operation_log import log_operation
from app.services.unit_convert import convert_from_mm
from app.utils.normalize import norm_part

external_bp = Blueprint('external', __name__)

logger = logging.getLogger(__name__)

EXTERNAL_KEY = getattr(Config, 'EXTERNAL_API_KEY', '') or ''

COIL_STATUS_LABELS = {
    'in_stock': '在库', 'in_shop': '在车间',
    'issued': '已出库', 'scrapped': '报废',
    'used_up': '已耗完',
}


def _check_api_key():
    key = (request.headers.get('X-API-Key') or '').strip()
    if not EXTERNAL_KEY or key != EXTERNAL_KEY:
        return jsonify({'success': False, 'error': 'API Key 无效'}), 401
    return None


def _normalize_site(raw_val):
    """站点标识规范化：'310'/'410' 或公司码 NAIGROUP_PRD_XXX → 站点号，无法识别返回 None"""
    raw = (raw_val or '').strip().upper().replace(' ', '')
    if raw in Config.SITE_CONFIG:
        return raw
    # 公司码匹配：NAIGROUP_PRD_XXX / NAIGROUP_PROD_XXX（容错 PRD/PROD、单/双下划线）
    compact = raw.replace('_', '')
    if compact:
        for code, snum in Config.SITE_CSI_COMPANY.items():
            if compact.replace('PROD', 'PRD') == code.upper().replace('_', ''):
                return snum
        # 去掉 'NAIGROUP_PRD_'/'NAIGROUP_PROD_' 前缀后的纯站点号（如 '410'）
        if compact.startswith('NAIGROUP'):
            rest = compact[len('NAIGROUP'):]
            for pre in ('PRD', 'PROD'):
                if rest.startswith(pre):
                    rest = rest[len(pre):].lstrip('_')
                    break
            if rest in Config.SITE_CONFIG:
                return rest
    return None


def _resolve_site():
    """解析站点标识，返回 (site_or_None, error_or_None)。

    取值优先级：请求头 X-Site-Ref > query 参数 site > JSON body 的 site（仅 POST/DELETE）。
    规范化：strip 空白；接受两种格式：
      ① 站点号 '310'/'410'（必须是 Config.SITE_CONFIG 的 key）；
      ② 公司码 'NAIGROUP_PRD_XXX' / 'NAIGROUP_PROD_XXX'（容错 PRD/PROD、单/双下划线），
         通过 Config.SITE_CSI_COMPANY 的 value 匹配反查站点号，也兼容去掉
         'NAIGROUP_PRD_' / 'NAIGROUP_PROD_' 前缀后的值（如 '410'）。
    """
    site_val = (request.headers.get('X-Site-Ref') or '').strip()
    if not site_val:
        site_val = (request.args.get('site') or '').strip()
    if not site_val and request.method in ('POST', 'DELETE'):
        b = request.get_json(silent=True) or {}
        site_val = str(b.get('site') or '').strip()
    site = _normalize_site(site_val)
    if site:
        return site, None
    return None, '缺少或无效的站点标识（X-Site-Ref），可选站点: ' + ', '.join(Config.SITE_CONFIG.keys())


def _require_site():
    """强制要求站点标识：调用 _resolve_site，失败返回 (jsonify 响应, 400)；成功返回站点号字符串"""
    site, err = _resolve_site()
    if err:
        return jsonify({'success': False, 'error': err}), 400
    return site


def _factor(unit):
    u = (unit or '').strip().upper()
    return Config.UNIT_CONVERT_FACTOR.get(u) if u else None


def _parse_tol(val):
    """公差解析：±0.5 / 0.5 → 0.5"""
    if val is None or val == '':
        return None
    try:
        return float(str(val).replace('±', '').replace('±', '').strip())
    except (TypeError, ValueError):
        return None


def _check_tol(target, actual, tol):
    """公差校验，返回 (ok, diff, tol)"""
    try:
        t = float(target)
        a = float(actual)
    except (TypeError, ValueError):
        return True, 0.0, None
    tol_n = _parse_tol(tol)
    if tol_n is None:
        return True, abs(a - t), None
    return abs(a - t) <= tol_n, abs(a - t), tol_n


def _num(v, default=None):
    try:
        if v is None or v == '':
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


# ================================================================== #
#  卷标查询
# ================================================================== #
@external_bp.route('/api/external/coils/<coil_id>', methods=['GET'])
def ext_coil_lookup(coil_id):
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT * FROM kr_wire_coil WHERE coil_id = %s AND is_deleted = 0 AND siteref = %s",
            (coil_id, site)
        )
        coil = cur.fetchone()
        if not coil:
            cur.close()
            return jsonify({'success': False, 'error': '卷标不存在'}), 404
        cur.execute(
            "SELECT COALESCE(SUM(out_length), 0) AS used FROM kr_wire_coil_consumption "
            "WHERE coil_id = %s AND consume_type IN ('consumption','count_adjust','split_out')",
            (coil_id,)
        )
        used = float(cur.fetchone()['used'] or 0)
        # 盘点中派生状态检查：卷标在活跃盘点单（counting）中则视为「盘点中」
        cur.execute(
            "SELECT COUNT(*) AS n FROM kr_inventory_count_item i "
            "JOIN kr_inventory_count c ON c.id = i.count_id "
            "WHERE i.coil_id = %s AND c.status = 'counting'",
            (coil_id,)
        )
        counting = cur.fetchone()['n'] > 0
    # 剩余长度基准 = 初始长度(initial_length) × 系数：
    # coil_length 会被退料流程回写成剩余长度，直接用它会把剩余量重复扣减。
    total_mm = get_base_length_mm(coil)
    remain_mm = round(total_mm - used, 4) if total_mm is not None else None
    return jsonify({
        'success': True,
        'data': {
            'coil_id': coil['coil_id'],
            'part_number': coil.get('part_number') or '',
            'lot_no': coil.get('lot_no') or '',
            'unit': coil.get('unit') or '',
            # coil_length 是**登记长度**（入库登记值，可能被退料流程回写），不随消耗变化，
            # 直接当剩余量/移库量用会取到脏值（261102001 事故：登记 1000，实际剩余 217.7822）。
            # 取剩余数量请用 suggest_qty（或等价的 remain_orig）。
            'coil_length': float(coil['coil_length']) if coil.get('coil_length') is not None else None,
            'initial_length': float(coil['initial_length']) if coil.get('initial_length') is not None else None,
            'status': coil.get('status'),
            'status_label': '盘点中' if counting else COIL_STATUS_LABELS.get(coil.get('status'), coil.get('status') or ''),
            'counting': counting,
            'siteref': coil.get('siteref'),
            'request_id': coil.get('request_id'),
            'used_mm': used,
            'remain_mm': remain_mm,
            'remain_orig': convert_from_mm(remain_mm, coil.get('unit')) if remain_mm is not None else None,
            # 语义明确的「建议移库/发料数量」：与 remain_orig 同值，供外部系统直接取用，避免误用 coil_length
            'suggest_qty': convert_from_mm(remain_mm, coil.get('unit')) if remain_mm is not None else None,
        }
    })


# ================================================================== #
#  消耗登记（裁剪消耗，stage=complete）
# ================================================================== #
@external_bp.route('/api/external/consumption', methods=['POST'])
def ext_create_consumption():
    err = _check_api_key()
    if err:
        return err
    b = request.get_json() or {}
    site = _require_site()
    if isinstance(site, tuple):
        return site
    coil_id = str(b.get('coil_id') or '').strip()
    part_number = norm_part(b.get('part_number'))
    job_order = (b.get('job_order') or '').strip() or None
    job_part_number = (b.get('job_part_number') or '').strip() or None

    if not coil_id or not part_number:
        return jsonify({'success': False, 'error': 'coil_id、part_number 为必填项'}), 400
    qty = _num(b.get('shear_qty'))
    act_len = _num(b.get('actual_shear_length'))
    scrap = _num(b.get('scrap_length_actual'), 0) or 0
    if scrap < 0:
        return jsonify({'success': False, 'error': '报废长度格式不正确'}), 400
    # 报废型消耗：数量/剪长可空（视为 0），报废长度 > 0 → 仍落 consume_type='consumption'
    is_scrap_only = qty is None or qty <= 0 or act_len is None or act_len <= 0
    if is_scrap_only:
        if not scrap or scrap <= 0:
            return jsonify({'success': False, 'error': '报废登记需提供报废长度（scrap_length_actual > 0）'}), 400
        qty = qty or 0
        act_len = act_len or 0
    else:
        if qty is None or qty <= 0:
            return jsonify({'success': False, 'error': '消耗数量必须大于0'}), 400
        if act_len is None or act_len <= 0:
            return jsonify({'success': False, 'error': '实际剪切长度必须大于0'}), 400
    out_length = qty * act_len + scrap
    if out_length <= 0:
        return jsonify({'success': False, 'error': '长度必须大于0'}), 400

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT * FROM kr_wire_coil WHERE coil_id = %s AND is_deleted = 0 AND siteref = %s",
            (coil_id, site)
        )
        coil = cur.fetchone()
        if not coil:
            cur.close()
            return jsonify({'success': False, 'error': '卷标不存在'}), 404
        if coil.get('status') != 'in_shop':
            cur.close()
            return jsonify({'success': False, 'error': '卷标ID的状态不正确'}), 400
        # 盘点锁定检查：卷标在活跃盘点中（盘点单 counting）不允许消耗
        cur.execute(
            "SELECT COUNT(*) AS n FROM kr_inventory_count_item i "
            "JOIN kr_inventory_count c ON c.id = i.count_id "
            "WHERE i.coil_id = %s AND c.status = 'counting'",
            (coil_id,)
        )
        if cur.fetchone()['n'] > 0:
            cur.close()
            return jsonify({'success': False, 'error': f'卷标 {coil_id} 正在盘点中（已锁定），不允许消耗'}), 400
        cur.execute(
            "SELECT COALESCE(SUM(out_length), 0) AS used FROM kr_wire_coil_consumption "
            "WHERE coil_id = %s AND consume_type IN ('consumption','count_adjust','split_out')",
            (coil_id,)
        )
        used = float(cur.fetchone()['used'] or 0)
        factor = _factor(coil.get('unit'))
        # 超限校验基准 = 初始长度(initial_length) × 系数：
        # coil_length 会被退料流程回写成剩余长度，用它会把上限压低 → 合法消耗被误判超限。
        total_mm = get_base_length_mm(coil)
        if total_mm is not None:
            if out_length + used > total_mm + 0.0001:
                cur.close()
                return jsonify({
                    'success': False,
                    'error': f'消耗超限：卷标 {coil_id} 本次消耗 {out_length:g}mm，'
                             f'累计 {used + out_length:g}mm 已超过剩余长度 {total_mm - used:g}mm',
                }), 400

        # 换算值一次算好：out_length 已含报废长度，报废型消耗同样有值
        converted_length = convert_from_mm(out_length, coil.get('unit')) if factor else None
        converted_unit = factor and coil.get('unit') or None
        operator = (b.get('operator') or '').strip() or 'unknown'

        cur.execute(
            """INSERT INTO kr_wire_coil_consumption
               (coil_id, job_order, job_part_number, part_number, consume_type, out_length, unit,
                converted_length, converted_unit, shear_qty, shear_length,
                actual_shear_length, length_tolerance, shear_equipment, shear_device_no,
                actual_shear_equipment, scrap_length_actual, operator, checker, is_manual, remark, stage,
                siteref)
               VALUES (%s, %s, %s, %s, 'consumption', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'complete', %s)""",
            (coil_id, job_order, job_part_number, part_number, out_length,
             coil.get('unit') or None,
             converted_length,
             converted_unit,
             int(qty),
             _num(b.get('cut_length_mm')),
             (act_len or None),
             _parse_tol(b.get('length_tolerance')),
             (b.get('shear_equipment') or '').strip() or None,
             (b.get('shear_device_no') or '').strip() or None,
             (b.get('actual_shear_equipment') or '').strip() or None,
             scrap or None,
             operator,
             (b.get('checker') or '').strip() or None,
             1 if b.get('is_manual') else 0,
             (b.get('remark') or '').strip() or None,
             coil.get('siteref'))
        )
        new_id = cur.lastrowid
        # 同事务写 sl-job-issue 工单发料（由同步器在 ERP 完成工单扣料）；
        # 与消耗记录一起 commit，任何一侧失败整体回滚
        csi_job_issue_id = _enqueue_job_issue_for_consumption(
            cur,
            site=site,
            coil=coil,
            part_number=part_number,
            job_order=job_order,
            converted_length=converted_length,
            converted_unit=converted_unit,
            consumption_id=new_id,
            operator=operator,
            now=datetime.now(),
        )
        # 消耗写入后重算卷标状态：剩余 ≤ 0 → used_up（已耗完）。
        # 内部吞异常（只 warning），状态维护失败不影响消耗登记本身。
        refresh_coil_status(cur, coil_id, operator or 'SYSTEM')
        db.commit()
    return jsonify({
        'success': True,
        'message': '消耗记录已保存',
        'id': new_id,
        'consume_type': 'consumption',
        'out_length': out_length,
        'converted_length': converted_length,
        'converted_unit': converted_unit,
        'csi_job_issue_id': csi_job_issue_id,
        'remaining_mm': round(max(total_mm - used - out_length, 0), 4) if total_mm is not None else None,
    })


# ================================================================== #
#  报废登记
# ================================================================== #
@external_bp.route('/api/external/consumption/scrap', methods=['POST'])
def ext_create_scrap():
    err = _check_api_key()
    if err:
        return err
    b = request.get_json() or {}
    site = _require_site()
    if isinstance(site, tuple):
        return site
    coil_id = str(b.get('coil_id') or '').strip()
    part_number = norm_part(b.get('part_number'))
    job_order = (b.get('job_order') or '').strip() or None
    if not coil_id or not part_number:
        return jsonify({'success': False, 'error': 'coil_id、part_number 为必填项'}), 400
    scrap_len = _num(b.get('out_length'))
    if scrap_len is None or scrap_len <= 0:
        return jsonify({'success': False, 'error': '报废长度必须大于0'}), 400

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT * FROM kr_wire_coil WHERE coil_id = %s AND is_deleted = 0 AND siteref = %s",
            (coil_id, site)
        )
        coil = cur.fetchone()
        if not coil:
            cur.close()
            return jsonify({'success': False, 'error': '卷标不存在'}), 404
        if coil.get('status') != 'in_shop':
            cur.close()
            return jsonify({'success': False, 'error': '卷标ID的状态不正确'}), 400
        # 盘点锁定检查：卷标在活跃盘点中（盘点单 counting）不允许报废
        cur.execute(
            "SELECT COUNT(*) AS n FROM kr_inventory_count_item i "
            "JOIN kr_inventory_count c ON c.id = i.count_id "
            "WHERE i.coil_id = %s AND c.status = 'counting'",
            (coil_id,)
        )
        if cur.fetchone()['n'] > 0:
            cur.close()
            return jsonify({'success': False, 'error': f'卷标 {coil_id} 正在盘点中（已锁定），不允许报废'}), 400
        factor = _factor(coil.get('unit'))
        # 剩余扣减口径 consumption+count_adjust+split_out；报废(scrap)本身不入 used，
        # 但校验用「本次 scrap + used ≤ total_mm」判断本次报废是否超剩余
        cur.execute(
            "SELECT COALESCE(SUM(out_length), 0) AS used FROM kr_wire_coil_consumption "
            "WHERE coil_id = %s AND consume_type IN ('consumption','count_adjust','split_out')",
            (coil_id,)
        )
        used = float(cur.fetchone()['used'] or 0)
        # 超限校验基准 = 初始长度(initial_length) × 系数（同消耗登记）
        total_mm = get_base_length_mm(coil)
        if total_mm is not None:
            if scrap_len + used > total_mm + 0.0001:
                cur.close()
                return jsonify({
                    'success': False,
                    'error': f'报废超限：卷标 {coil_id} 本次报废 {scrap_len:g}mm，'
                             f'累计 {used + scrap_len:g}mm 已超过剩余长度 {total_mm - used:g}mm',
                }), 400

        converted_length = convert_from_mm(scrap_len, coil.get('unit')) if factor else None
        converted_unit = factor and coil.get('unit') or None
        operator = (b.get('operator') or '').strip() or 'unknown'

        cur.execute(
            """INSERT INTO kr_wire_coil_consumption
               (coil_id, job_order, part_number, consume_type, out_length, unit,
                converted_length, converted_unit, operator, remark, siteref)
               VALUES (%s, %s, %s, 'scrap', %s, %s, %s, %s, %s, %s, %s)""",
            (coil_id, job_order, part_number, scrap_len, coil.get('unit') or None,
             converted_length, converted_unit, operator,
             (b.get('remark') or '').strip() or None,
             coil.get('siteref'))
        )
        new_id = cur.lastrowid
        # 同事务写 sl-job-issue 工单发料（与耗用接口一致，报废也需冲减工单物料）；
        # helper 抛异常则报废记录一并回滚
        csi_job_issue_id = _enqueue_job_issue_for_consumption(
            cur,
            site=site,
            coil=coil,
            part_number=part_number,
            job_order=job_order,
            converted_length=converted_length,
            converted_unit=converted_unit,
            consumption_id=new_id,
            operator=operator,
            now=datetime.now(),
        )
        # 报废(scrap)不扣剩余，状态本不应变化；仍调一次保持幂等
        # （例如该卷已被判 used_up，报废后无需回退）。全异常吞掉不影响报废登记。
        refresh_coil_status(cur, coil_id, operator or 'SYSTEM')
        db.commit()
    return jsonify({
        'success': True, 'message': '报废记录已保存', 'id': new_id,
        'consume_type': 'scrap', 'out_length': scrap_len,
        'converted_length': converted_length, 'converted_unit': converted_unit,
        'csi_job_issue_id': csi_job_issue_id,
    })


# ================================================================== #
#  首件/末件检查登记
# ================================================================== #
@external_bp.route('/api/external/cutting-check', methods=['POST'])
def ext_create_check():
    err = _check_api_key()
    if err:
        return err
    b = request.get_json() or {}
    site = _require_site()
    if isinstance(site, tuple):
        return site
    job_order = (b.get('job_order') or '').strip()
    part_number = norm_part(b.get('part_number'))
    if not job_order or not part_number:
        return jsonify({'success': False, 'error': 'job_order、part_number 为必填项'}), 400
    ctype = 'last' if b.get('check_type') == 'last' else 'first'
    if _num(b.get('shear_actual_length')) is None or _num(b.get('shear_actual_length')) <= 0:
        return jsonify({'success': False, 'error': '剪线实际长度必须大于0'}), 400
    if not (b.get('shear_checker') or '').strip():
        return jsonify({'success': False, 'error': '剪线确认人必填'}), 400
    force = bool(b.get('force'))

    tol_errors = []
    ok, _d, _t = _check_tol(b.get('shear_std_length'), b.get('shear_actual_length'), b.get('shear_std_tol'))
    if not ok and not force:
        tol_errors.append('剪线长度超出公差，需确认人授权')
    for key, label in [('strip_a_', '去皮A'), ('strip_b_', '去皮B')]:
        actual = b.get(f'{key}actual_length')
        if actual is not None and actual != '':
            ok, _d, _t = _check_tol(b.get(f'{key}std_length'), actual, b.get(f'{key}std_tol'))
            if not ok and not force:
                tol_errors.append(f'{label}长度超出公差，需确认人授权')
    if tol_errors:
        return jsonify({'success': False, 'error': '；'.join(tol_errors), 'needForce': True}), 400

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """INSERT INTO kr_cutting_check
               (job_order, job_part_number, part_number, cut_length_mm, check_type, is_manual,
                shear_std_length, shear_std_tol, shear_std_device, shear_actual_device, shear_actual_length,
                shear_operator, shear_checker,
                strip_a_std_length, strip_a_std_tol, strip_a_std_device, strip_a_actual_device, strip_a_actual_length,
                strip_a_operator, strip_a_checker,
                strip_b_std_length, strip_b_std_tol, strip_b_std_device, strip_b_actual_device, strip_b_actual_length,
                strip_b_operator, strip_b_checker, scrap_length, siteref)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (job_order, (b.get('job_part_number') or '').strip() or part_number, part_number,
             _num(b.get('cut_length_mm')), ctype, 1 if b.get('is_manual') else 0,
             _num(b.get('shear_std_length')), str(b.get('shear_std_tol') or '') or None,
             (b.get('shear_std_device') or '').strip() or None,
             (b.get('shear_actual_device') or '').strip() or None,
             _num(b.get('shear_actual_length')),
             (b.get('shear_operator') or '').strip() or None,
             (b.get('shear_checker') or '').strip() or None,
             _num(b.get('strip_a_std_length')), str(b.get('strip_a_std_tol') or '') or None,
             (b.get('strip_a_std_device') or '').strip() or None,
             (b.get('strip_a_actual_device') or '').strip() or None,
             _num(b.get('strip_a_actual_length')),
             (b.get('strip_a_operator') or '').strip() or None,
             (b.get('strip_a_checker') or '').strip() or None,
             _num(b.get('strip_b_std_length')), str(b.get('strip_b_std_tol') or '') or None,
             (b.get('strip_b_std_device') or '').strip() or None,
             (b.get('strip_b_actual_device') or '').strip() or None,
             _num(b.get('strip_b_actual_length')),
             (b.get('strip_b_operator') or '').strip() or None,
             (b.get('strip_b_checker') or '').strip() or None,
             _num(b.get('scrap_length')), site)
        )
        new_id = cur.lastrowid
        db.commit()
    return jsonify({
        'success': True,
        'message': '首件检查已保存' if ctype == 'first' else '末件检查已保存',
        'id': new_id,
        'check_type': ctype,
    })


# ================================================================== #
#  确认人密码校验（cutting_confirm_user，回退 env）
# ================================================================== #
@external_bp.route('/api/external/confirm-user', methods=['POST'])
def ext_confirm_user():
    err = _check_api_key()
    if err:
        return err
    # 不要求站点标识：cutting_confirm_user 表无站点概念（确认人跨站点共用），仅校验 API Key。
    b = request.get_json() or {}
    pwd = str(b.get('password') or '').strip()
    if not pwd:
        return jsonify({'success': False, 'error': '确认密码必填'}), 400
    name = None
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT name FROM cutting_confirm_user WHERE password = %s LIMIT 1",
            (pwd,)
        )
        row = cur.fetchone()
    if row:
        name = row['name']
    else:
        expected = getattr(Config, 'CUTTING_CONFIRM_PASSWORD', '') or ''
        if expected and pwd == expected:
            name = getattr(Config, 'CUTTING_CONFIRM_NAME', '') or '线长'
    if not name:
        return jsonify({'success': False, 'error': '确认密码错误'}), 400
    return jsonify({'success': True, 'name': name})


# ================================================================== #
#  删除消耗记录（需确认人密码）
# ================================================================== #
@external_bp.route('/api/external/consumption/<int:record_id>', methods=['DELETE'])
def ext_delete_consumption(record_id):
    err = _check_api_key()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    site = _require_site()
    if isinstance(site, tuple):
        return site
    pwd = str(b.get('password') or '').strip()
    if not pwd:
        return jsonify({'success': False, 'error': '确认密码必填'}), 400
    name = None
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT name FROM cutting_confirm_user WHERE password = %s LIMIT 1",
            (pwd,)
        )
        row = cur.fetchone()
        if row:
            name = row['name']
        else:
            expected = getattr(Config, 'CUTTING_CONFIRM_PASSWORD', '') or ''
            if expected and pwd == expected:
                name = getattr(Config, 'CUTTING_CONFIRM_NAME', '') or '线长'
        if not name:
            cur.close()
            return jsonify({'success': False, 'error': '确认密码错误'}), 400
        cur.execute(
            "SELECT id, coil_id FROM kr_wire_coil_consumption WHERE id = %s AND siteref = %s",
            (record_id, site)
        )
        rec = cur.fetchone()
        if not rec:
            cur.close()
            return jsonify({'success': False, 'error': '记录不存在'}), 404
        deleted_coil_id = rec.get('coil_id')
        # 纵深防御：SELECT 已校验站点，DELETE 同样带 siteref 约束（防止并发下误删其它站点记录）
        cur.execute(
            "DELETE FROM kr_wire_coil_consumption WHERE id = %s AND siteref = %s",
            (record_id, site)
        )
        # 删除后重算：累计消耗回落后剩余可能回正 → used_up 回退 in_shop
        if deleted_coil_id:
            refresh_coil_status(cur, deleted_coil_id, name or 'SYSTEM')
        db.commit()
    return jsonify({'success': True, 'message': '记录已删除', 'id': record_id})


# ================================================================== #
#  消耗记录分页列表
# ================================================================== #
@external_bp.route('/api/external/consumption/list', methods=['GET'])
def ext_consumption_list():
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    try:
        page = max(int(request.args.get('page', 1)), 1)
        page_size = min(max(int(request.args.get('pageSize', 20)), 1), 200)
    except (TypeError, ValueError):
        page, page_size = 1, 20
    wb_where, wb_params = [], []
    wb_where.append('siteref = %s')
    wb_params.append(site)
    job = (request.args.get('job') or '').strip()
    part = (request.args.get('part') or '').strip()
    coil_id = (request.args.get('coilId') or '').strip()
    start_date = (request.args.get('startDate') or '').strip()
    end_date = (request.args.get('endDate') or '').strip()
    if job:
        wb_where.append('job_order LIKE %s')
        wb_params.append(f'%{job}%')
    if part:
        wb_where.append('part_number LIKE %s')
        wb_params.append(f'%{part}%')
    if coil_id:
        wb_where.append('coil_id = %s')
        wb_params.append(coil_id)
    if start_date:
        wb_where.append('created_at >= %s')
        wb_params.append(f'{start_date} 00:00:00')
    if end_date:
        wb_where.append('created_at <= %s')
        wb_params.append(f'{end_date} 23:59:59')
    where = (' WHERE ' + ' AND '.join(wb_where)) if wb_where else ''
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"SELECT COUNT(*) AS c FROM kr_wire_coil_consumption{where}",
            wb_params
        )
        total = cur.fetchone()['c']
        cur.execute(
            f"SELECT id, coil_id, siteref, job_order, job_part_number, part_number, consume_type, stage, "
            f"out_length, unit, converted_length, converted_unit, "
            f"shear_qty, shear_length, actual_shear_length, actual_shear_equipment, "
            f"scrap_length_actual, "
            f"operator, remark, created_at "
            f"FROM kr_wire_coil_consumption{where} ORDER BY id DESC LIMIT %s OFFSET %s",
            wb_params + [page_size, (page - 1) * page_size]
        )
        rows = cur.fetchall()
    data = []
    for r in rows:
        d = dict(r)
        for f in ('out_length', 'converted_length', 'shear_qty', 'shear_length', 'actual_shear_length',
                  'scrap_length_actual'):
            if d.get(f) is not None:
                d[f] = float(d[f])
        d['consume_type_label'] = 'Scrap' if d.get('consume_type') == 'scrap' else 'consumption'
        d['stage'] = d.get('stage') or 'first'
        data.append(d)
    return jsonify({'success': True, 'data': data, 'total': total, 'page': page, 'pageSize': page_size})


# ================================================================== #
#  卷标信息分页列表
# ================================================================== #
@external_bp.route('/api/external/coils/list', methods=['GET'])
def ext_coils_list():
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    try:
        page = max(int(request.args.get('page', 1)), 1)
        page_size = min(max(int(request.args.get('pageSize', 20)), 1), 200)
    except (TypeError, ValueError):
        page, page_size = 1, 20
    wb_where, wb_params = [], []
    wb_where.append('c.siteref = %s')
    wb_params.append(site)
    coil_id = (request.args.get('coilId') or '').strip()
    part = (request.args.get('part') or '').strip()
    status = (request.args.get('status') or '').strip()
    if coil_id:
        wb_where.append('c.coil_id = %s')
        wb_params.append(coil_id)
    if part:
        wb_where.append('c.part_number LIKE %s')
        wb_params.append(f'%{part}%')
    if status:
        wb_where.append('c.status = %s')
        wb_params.append(status)
    where = (' WHERE ' + ' AND '.join(wb_where)) if wb_where else ''
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"SELECT COUNT(*) AS c FROM kr_wire_coil c{where}",
            wb_params
        )
        total = cur.fetchone()['c']
        cur.execute(
            f"SELECT c.coil_id, c.part_number, c.status, c.coil_length, c.initial_length, c.unit, c.siteref, "
            f"COALESCE(SUM(CASE WHEN x.consume_type = 'consumption' THEN x.out_length ELSE 0 END), 0) AS used_mm, "
            f"COALESCE(SUM(CASE WHEN x.consume_type = 'scrap' THEN x.out_length ELSE 0 END), 0) AS scrapped_mm, "
            f"COALESCE(SUM(x.out_length), 0) AS total_used_mm, "
            f"MAX(c.created_at) AS created_at, "
            f"MAX(c.updated_at) AS updated_at "
            f"FROM kr_wire_coil c "
            f"LEFT JOIN kr_wire_coil_consumption x ON x.coil_id = c.coil_id "
            f"{where} GROUP BY c.coil_id, c.part_number, c.status, c.coil_length, c.initial_length, c.unit, c.siteref "
            f"ORDER BY c.created_at DESC LIMIT %s OFFSET %s",
            wb_params + [page_size, (page - 1) * page_size]
        )
        rows = cur.fetchall()
    data = []
    for r in rows:
        d = dict(r)
        for f in ('coil_length', 'initial_length', 'used_mm', 'scrapped_mm', 'total_used_mm'):
            if d.get(f) is not None:
                d[f] = float(d[f])
        d['status_label'] = COIL_STATUS_LABELS.get(d.get('status'), d.get('status') or '')
        # 剩余长度基准 = 初始长度(initial_length) × 系数：
        # coil_length 会被退料流程回写成剩余长度，直接用它会把剩余量重复扣减。
        # 注意 coil_length 对外是**登记长度**，不随消耗变化；剩余量看 suggest_qty / remain_orig。
        base_mm = get_base_length_mm(d)
        if base_mm is not None:
            remain_mm = round(base_mm - d.get('total_used_mm', 0), 4)
            d['remain_mm'] = remain_mm
            d['remain_orig'] = convert_from_mm(remain_mm, d.get('unit'))
            # 语义明确的「建议移库/发料数量」（与 remain_orig 同值）
            d['suggest_qty'] = convert_from_mm(remain_mm, d.get('unit'))
        else:
            d['remain_mm'] = None
            d['remain_orig'] = None
            d['suggest_qty'] = None
        data.append(d)
    return jsonify({'success': True, 'data': data, 'total': total, 'page': page, 'pageSize': page_size})


# ================================================================== #
#  消耗查询
# ================================================================== #
@external_bp.route('/api/external/consumption', methods=['GET'])
def ext_consumption_query():
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    wb_where, wb_params = [], []
    wb_where.append('siteref = %s')
    wb_params.append(site)
    coil_id = (request.args.get('coil_id') or '').strip()
    job_order = (request.args.get('job_order') or '').strip()
    if coil_id:
        wb_where.append('coil_id = %s')
        wb_params.append(coil_id)
    if job_order:
        wb_where.append('job_order = %s')
        wb_params.append(job_order)
    where = (' WHERE ' + ' AND '.join(wb_where)) if wb_where else ''
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"SELECT id, coil_id, siteref, job_order, job_part_number, part_number, consume_type, stage, "
            f"out_length, unit, converted_length, converted_unit, "
            f"shear_qty, shear_length, actual_shear_length, "
            f"shear_equipment, shear_device_no, actual_shear_equipment, "
            f"scrap_length_actual, "
            f"operator, remark, created_at "
            f"FROM kr_wire_coil_consumption{where} ORDER BY id DESC LIMIT 200",
            wb_params
        )
        rows = cur.fetchall()
    data = []
    for r in rows:
        d = dict(r)
        for f in ('out_length', 'converted_length', 'shear_qty', 'shear_length', 'actual_shear_length',
                  'scrap_length_actual'):
            if d.get(f) is not None:
                d[f] = float(d[f])
        d['consume_type_label'] = 'Scrap' if d.get('consume_type') == 'scrap' else 'consumption'
        d['stage'] = d.get('stage') or 'first'
        data.append(d)
    return jsonify({'success': True, 'data': data})


# ================================================================== #
#  首末件检查查询
# ================================================================== #
@external_bp.route('/api/external/cutting-check', methods=['GET'])
def ext_check_query():
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    wb_where, wb_params = [], []
    wb_where.append('siteref = %s')
    wb_params.append(site)
    # 软删除过滤：页面删除的记录（is_deleted=1）不再对生产端可见
    wb_where.append('is_deleted = 0')
    job_order = (request.args.get('job_order') or '').strip()
    part_number = norm_part(request.args.get('part_number'))
    check_type = (request.args.get('check_type') or '').strip()
    if job_order:
        wb_where.append('job_order = %s')
        wb_params.append(job_order)
    if part_number:
        wb_where.append('part_number = %s')
        wb_params.append(part_number)
    if check_type:
        wb_where.append('check_type = %s')
        wb_params.append(check_type)
    where = (' WHERE ' + ' AND '.join(wb_where)) if wb_where else ''
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"SELECT * FROM kr_cutting_check{where} ORDER BY id DESC LIMIT 200",
            wb_params
        )
        rows = cur.fetchall()
    data = []
    for r in rows:
        d = dict(r)
        for f in ('cut_length_mm', 'shear_std_length', 'shear_actual_length',
                  'strip_a_std_length', 'strip_a_actual_length',
                  'strip_b_std_length', 'strip_b_actual_length', 'scrap_length'):
            if d.get(f) is not None:
                d[f] = float(d[f])
        data.append(d)
    return jsonify({'success': True, 'data': data})


# ================================================================== #
#  裁剪参数查询
# ================================================================== #
@external_bp.route('/api/external/cutting-ref', methods=['GET'])
def ext_cutting_ref():
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    # kr_cutting_ref 已站点化（各站点独立规格）：按解析站点过滤数据
    wb_where, wb_params = [], []
    wb_where.append('siteref = %s')
    wb_params.append(site)
    finished_part = (request.args.get('finished_part') or '').strip()
    wire_part = (request.args.get('wire_part') or '').strip()
    if finished_part:
        wb_where.append('finished_part = %s')
        wb_params.append(finished_part)
    if wire_part:
        wb_where.append('wire_part = %s')
        wb_params.append(wire_part)
    if not wb_where:
        return jsonify({'success': False, 'error': '请提供 finished_part 过滤'}), 400
    where = ' WHERE ' + ' AND '.join(wb_where)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"SELECT id, finished_part, wire_part, qty_per_group, cut_length_mm, "
            f"length_tol, cut_device, device_no, strip_len_a, strip_tol_a, strip_len_b, "
            f"strip_tol_b, term_a, term_b "
            f"FROM kr_cutting_ref{where} ORDER BY wire_part, cut_length_mm",
            wb_params
        )
        rows = cur.fetchall()
    data = []
    for r in rows:
        d = dict(r)
        for f in ('qty_per_group', 'cut_length_mm', 'strip_len_a', 'strip_len_b'):
            if d.get(f) is not None:
                d[f] = float(d[f])
        data.append(d)
    return jsonify({'success': True, 'data': data})


# ================================================================== #
#  库位库存查询（实时 CSI IDO，非本地下载表）
# ================================================================== #
@external_bp.route('/api/external/part-stock/<part>', methods=['GET'])
def ext_part_stock(part):
    """物料库位库存查询（Floor / Other / Total On Hand）。

    数据源：**实时调用 Infor CSI IDO `SLItemLocs`**（CSIClient.get_inventory，
    QtyOnHand>0），**不是** csi_datawarehouse 下载表 SLITEMLOC。
    单位换算：Config.UNIT_CONVERT_FACTOR（FT=304.8 / M=1000 / ...）。
    归类：库位名含 'floor'（不区分大小写）→ Floor；其余 → Other。
    响应 data 结构与旧 CSI 直连返回保持一致（前端无需改动）：
      item/unit/floor_qty/other_qty/total_on_hand + *_mm + *_locations
    """
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    part = (part or '').strip()
    if not part:
        return jsonify({'success': False, 'error': '物料号必填'}), 400

    from app.services.csi_service import CSIClient

    try:
        client = CSIClient(siteref=site)
        # 实时 IDO SLItemLocs（按站点公司上下文 X-Infor-MongooseConfig）
        records = client.get_inventory(part)
        unit = client.get_item_unit(part) or None
    except Exception as e:
        return jsonify({'success': False, 'error': f'CSI 实时库存查询失败: {e}'}), 502

    factor = _factor(unit) if unit else None
    floor_locations, other_locations = [], []
    for r in records:
        loc = (r.get('Loc') or '').strip()
        qty = _num(r.get('QtyOnHand'), 0) or 0
        if qty <= 0:
            continue
        item = {
            'location': loc,
            'qty': qty,
            'unit': unit,
            'qty_mm': round(qty * factor, 4) if factor else None,
        }
        if 'floor' in loc.lower():
            floor_locations.append(item)
        else:
            other_locations.append(item)

    floor_qty = round(sum(x['qty'] for x in floor_locations), 4)
    other_qty = round(sum(x['qty'] for x in other_locations), 4)
    total_on_hand = round(floor_qty + other_qty, 4)
    data = {
        'item': part,
        'unit': unit,
        'floor_qty': floor_qty,
        'floor_qty_mm': round(floor_qty * factor, 4) if factor else None,
        'other_qty': other_qty,
        'other_qty_mm': round(other_qty * factor, 4) if factor else None,
        'total_on_hand': total_on_hand,
        'total_on_hand_mm': round(total_on_hand * factor, 4) if factor else None,
        'floor_locations': floor_locations,
        'other_locations': other_locations,
    }
    return jsonify({'success': True, 'data': data})


# ================================================================== #
#  按库位实时库存查询（逐库位 + 批次明细，可排除 Non-Nettable）
# ================================================================== #
@external_bp.route('/api/external/item-stock', methods=['GET'])
def ext_item_stock_all():
    """不传 item：列出该站点 Floor-Core 库位所有物料的库存（每物料一行）。

    数据源（实时 IDO）：SLLotLocs（lot 跟踪，批级）+ SLItemLocs（非 lot 跟踪）合并。
    query：`exclude_non_netable` 默认 1（排除 MrbFlag=1 的 non-netable）。
    返回：{location:'Floor-Core', item_count, total_qty, items:[{item,unit,qty,lots}]}
    """
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    raw_flag = (request.args.get('exclude_non_netable') or '1').strip().lower()
    exclude_non_netable = raw_flag not in ('0', 'false', 'no', 'n')
    try:
        data = CSIClient(siteref=site).get_floor_core_items(exclude_non_netable=exclude_non_netable)
    except Exception as e:
        logger.error('[ext] item-stock(全量) 查询失败 site=%s: %s', site, e)
        return jsonify({'success': False, 'error': f'CSI Floor-Core 库存查询失败: {e}'}), 502
    logger.info('[ext] item-stock(全量) site=%s item_count=%d total_qty=%s',
                site, data.get('item_count'), data.get('total_qty'))
    return jsonify({'success': True, 'data': {'site': site, **data}})


# 仓库库存全量查询（排除 floor/non-nettable）结果缓存：IDO 全量约 40~70s，缓存 10 分钟
_WAREHOUSE_CACHE = {}
_WAREHOUSE_CACHE_TTL = 600


@external_bp.route('/api/external/warehouse-stock', methods=['GET'])
def ext_warehouse_stock():
    """仓库所有物料库存（**排除 Floor 库位与 Non-Nettable 库位**）。

    数据源：实时 IDO `SLItemLocs`（QtyOnHand>0 且 MrbFlag<>1），本地再排除 loc 含 floor。
    返回：{site, scope:'warehouse', item_count, total_qty, items:[{item,unit,qty,locations}]}
    query：`refresh=1` 强制跳过缓存重新拉（默认缓存 10 分钟）。
    注：全量 IDO 查询约 40~70 秒，首次请求较慢；之后 10 分钟内走缓存秒回（全量返回，不分页）。
    """
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    import time as _t
    force = (request.args.get('refresh') or '').strip().lower() in ('1', 'true', 'yes')
    now = _t.time()
    cached = _WAREHOUSE_CACHE.get(site)
    if not force and cached and now - cached[1] < _WAREHOUSE_CACHE_TTL:
        data = cached[0]
        logger.info('[ext] warehouse-stock site=%s 缓存命中 item_count=%d', site, data.get('item_count'))
    else:
        try:
            data = CSIClient(siteref=site).get_warehouse_items()
        except Exception as e:
            logger.error('[ext] warehouse-stock 查询失败 site=%s: %s', site, e)
            return jsonify({'success': False, 'error': f'CSI 仓库库存查询失败: {e}'}), 502
        _WAREHOUSE_CACHE[site] = (data, now)
        logger.info('[ext] warehouse-stock site=%s 刷新 item_count=%d total_qty=%s',
                    site, data.get('item_count'), data.get('total_qty'))
    return jsonify({'success': True, 'data': {'site': site, **data}})


@external_bp.route('/api/external/job-materials', methods=['GET'])
def ext_job_materials():
    """按工单号 + Suffix 查 SLJobMatls（工单物料行）。

    query：job 必填；suffix 选填（缺省 0，'0000' 自动归一成 0）。
    返回按 Sequence 升序的物料行：
      Sequence / Item / ue_GDLDerQtyNeeded / QtyIssued / ue_GDLQtyRemaining /
      Units / UM / Revision / Backflush / BflushLoc
    鉴权与站点：同其它外部接口（X-API-Key + X-Site-Ref）。
    """
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    job = (request.args.get('job') or '').strip()
    suffix = (request.args.get('suffix') or '0').strip()
    if job and not re.match(r'^[A-Za-z0-9_.-]+$', job):
        return jsonify({'success': False, 'error': 'job 格式无效（仅允许字母/数字/._-）'}), 400
    if job and suffix and not re.match(r'^\d+$', suffix):
        return jsonify({'success': False, 'error': 'suffix 格式无效（应为数字）'}), 400
    try:
        rows = CSIClient(siteref=site).get_job_materials(job, suffix)
    except Exception as e:
        logger.error('[ext] job-materials 查询失败 job=%s suffix=%s site=%s: %s', job, suffix, site, e)
        return jsonify({'success': False, 'error': f'CSI 工单物料查询失败: {e}'}), 502
    return jsonify({'success': True, 'data': {
        'job': job or None, 'suffix': suffix if job else None,
        'mode': ('job' if job else 'pending_remaining'),
        'count': len(rows), 'materials': rows,
    }})


@external_bp.route('/api/external/item-stock/<part>', methods=['GET'])
def ext_item_stock(part):
    """按库位返回物料实时库存（每个库位一行 + 该库位的批次明细）。

    与 `ext_part_stock`（§12.12）的区别：
      - 不把库位粗分成 floor/other，而是**逐库位**返回，qty 按库位聚合；
      - 排除 **Non-Nettable** 库位（CSI 的 `MrbFlag=1`），被排除的量单列在 `excluded`；
      - **floor* 车间库位保留**在 `locations`（与 `is_usable_source_loc` 不同）。

    数据源：实时 IDO `ue_NAI_SLLotLocs`（CSIClient.get_item_locations）。
    query：`exclude_non_netable` 默认 1；传 0 则包含 non-netable，`excluded` 为空。
    """
    err = _check_api_key()
    if err:
        return err
    site = _require_site()
    if isinstance(site, tuple):
        return site
    part = (part or '').strip()
    if not part:
        return jsonify({'success': False, 'error': '物料号必填'}), 400

    raw_flag = (request.args.get('exclude_non_netable') or '1').strip().lower()
    exclude_non_netable = raw_flag not in ('0', 'false', 'no', 'n')

    try:
        client = CSIClient(siteref=site)
        data = client.get_item_locations(part, exclude_non_netable=exclude_non_netable)
    except Exception as e:
        logger.error('[ext] item-stock 查询失败 item=%s site=%s: %s', part, site, e)
        return jsonify({'success': False, 'error': f'CSI 实时库存查询失败: {e}'}), 502

    logger.info(
        '[ext] item-stock item=%s site=%s exclude_non_netable=%s 库位数=%d 排除库位数=%d 合计=%s',
        part, site, exclude_non_netable,
        len(data.get('locations') or []), len(data.get('excluded') or []),
        data.get('total_qty'),
    )
    return jsonify({'success': True, 'data': data})


# ================================================================== #
#  创建最小包装申请单（外部系统免登录，MES / 服务机器人调用）
# ================================================================== #
def _enrich_minpack_items(site, items, max_workers=8):
    """为 minpack 明细补全 price / stock_qty / stock_loc（并发查 CSI）。

    - 每个 item 用独立 CSIClient（避免共享实例的线程安全问题；token 有进程级缓存）
    - 失败/查不到：price=0、stock_qty=None、stock_loc=None，绝不抛错
    - 返回新的 items 列表（不改入参对象）
    """
    from concurrent.futures import ThreadPoolExecutor

    items = list(items or [])
    if not items:
        return []

    started = time.monotonic()

    def _query_one(part_number):
        """线程内纯 CSI 查询，不碰 session / request / Flask g。"""
        defaults = {'price': 0, 'stock_qty': None, 'stock_loc': None}
        try:
            client = CSIClient(siteref=site)
            inventory = client.get_inventory(part_number)
            unit_cost = client.get_item_cost(part_number)
        except Exception as e:
            logger.warning('minpack 补全失败 item=%s: %s（price=0, stock=NULL）', part_number, e)
            return defaults
        try:
            # 口径与 /api/validate/part-stock 一致：
            # 排除 floor 库位 → 逐库位累加数量（不取整）→ 位置串 'Loc(qty), Loc(qty)'
            valid_locs, stock_qty = [], 0.0
            for inv in (inventory or []):
                loc_name = (inv.get('Loc') or '').lower()
                if 'floor' in loc_name:
                    continue
                qty = float(inv.get('QtyOnHand', 0) or 0)
                valid_locs.append({'loc': inv.get('Loc'), 'qty': qty})
                stock_qty += qty
            loc_str = ', '.join([f"{l['loc']}({l['qty']})" for l in valid_locs]) if valid_locs else None
            return {
                'price': unit_cost if unit_cost else 0,
                'stock_qty': stock_qty if valid_locs else None,
                'stock_loc': loc_str,
            }
        except Exception as e:
            logger.warning('minpack 补全失败 item=%s: %s（price=0, stock=NULL）', part_number, e)
            return defaults

    # 同一物料（大小写不敏感）只查一次
    uniq = {}
    for it in items:
        pn = str(it.get('part_number') or '').strip()
        if pn:
            uniq.setdefault(pn.upper(), pn)

    results = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(uniq) or 1)) as pool:
        futures = {pool.submit(_query_one, pn): key for key, pn in uniq.items()}
        for fut, key in futures.items():
            try:
                results[key] = fut.result()
            except Exception as e:  # _query_one 已吞异常，这里兜底
                logger.warning('minpack 补全失败 item=%s: %s（price=0, stock=NULL）', uniq[key], e)
                results[key] = {'price': 0, 'stock_qty': None, 'stock_loc': None}

    enriched = []
    for it in items:
        pn = str(it.get('part_number') or '').strip()
        enriched.append(dict(it, **results.get(pn.upper(), {'price': 0, 'stock_qty': None, 'stock_loc': None})))

    logger.info('minpack 补全 %d 项物料（CSI 并发查询，耗时 %.2fs）', len(uniq), time.monotonic() - started)
    return enriched


@external_bp.route('/api/external/minpack-request', methods=['POST'])
def ext_create_minpack_request():
    """外部系统免登录创建最小包装申请单。

    鉴权：X-API-Key + X-Site-Ref（与其它 external 接口一致）。
    入参 JSON：items(必填非空，每行仅需 part_number、quantity>0)、
              is_urgent 可选、requester 可选（默认 'system'，超 64 字符截断）、remark 可选（可为空串）。
              price/stock_qty/stock_loc 由服务端实时查 CSI 补全（调用方传了也会被覆盖）。
    行为：与 internal /api/requests/minpack 一致（复用 create_minpack_request_core），
          不做工单 R 状态校验（minpack 无工单），落库后写 SUBMIT_MINPACK 操作日志。
    """
    err = _check_api_key()
    if err:
        return err

    b = request.get_json(silent=True) or {}
    site = _require_site()
    if isinstance(site, tuple):
        return site

    items = b.get('items') or []
    if not isinstance(items, list) or not items:
        return jsonify({'success': False, 'error': 'items 不能为空'}), 400

    # 逐行校验并规范化
    norm_items = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            return jsonify({'success': False, 'error': f'第{i+1}行格式错误'}), 400
        part_number = norm_part(item.get('part_number')) or ''
        if not part_number:
            return jsonify({'success': False, 'error': f'第{i+1}行缺少 part_number'}), 400
        qty_raw = item.get('quantity')
        if qty_raw is None or qty_raw == '':
            return jsonify({'success': False, 'error': f'第{i+1}行缺少 quantity'}), 400
        try:
            quantity = round(float(qty_raw), 4)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': f'第{i+1}行 quantity 必须为数字'}), 400
        if quantity <= 0:
            return jsonify({'success': False, 'error': f'第{i+1}行 quantity 必须大于0'}), 400
        # price/stock_qty/stock_loc 一律服务端查 CSI 补全，忽略调用方传值
        norm_items.append({
            'part_number': part_number,
            'quantity': round(quantity, 4),
        })

    # 并发查 CSI 补全 price / stock_qty / stock_loc（查不到不阻断，失败用默认值）
    norm_items = _enrich_minpack_items(site, norm_items)

    # requester 可选，默认 'system'；varchar(64) 超长截断并记日志
    requester = str(b.get('requester') or '').strip() or 'system'
    if len(requester) > 64:
        print(f"[EXTERNAL MINPACK] requester 超长({len(requester)})已截断为64: {requester}")
        requester = requester[:64]
    remark = b.get('remark') or ''
    try:
        is_urgent = int(b.get('is_urgent') or 0)
    except (TypeError, ValueError):
        is_urgent = 0

    from app.services.minpack_service import create_minpack_request_core

    now = datetime.now()
    try:
        with get_db_connection() as db:
            cursor = db.cursor()
            request_id = create_minpack_request_core(
                cursor, site, requester, norm_items, remark, is_urgent, now=now
            )
            cursor.execute(
                "INSERT INTO kr_operation_log (request_id, operator, action, detail, ip_address, created_at) "
                "VALUES (%s, %s, 'SUBMIT_MINPACK', %s, %s, %s)",
                (request_id, requester,
                 f"外部接口创建最小包装申请：{len(items)}项物料（requester={requester}）",
                 request.remote_addr, now)
            )
            db.commit()
            cursor.close()
    except Exception as e:
        return jsonify({'success': False, 'error': f'创建最小包装申请失败: {e}'}), 500

    return jsonify({
        'success': True,
        'id': request_id,
        'message': '最小包装申请已创建，仓库将开始备料',
    })


MINPACK_QUERY_MAX_ITEMS = 200     # 明细不分页，超限截断并置 items_truncated


@external_bp.route('/api/external/minpack-request/<int:request_id>', methods=['GET'])
def ext_get_minpack_request(request_id):
    """外部系统查询最小包装申请单状态（免登录，X-API-Key + X-Site-Ref）。

    只允许查 request_type='minpack' 的单；站点强制隔离：
      非 minpack / 跨站点 / 不存在 / 已逻辑删除 → 统一 404（不区分，避免泄露单据是否存在）。
    明细不分页（minpack 单行少），超过 200 行截断并在 data 中置 items_truncated=true。
    只读接口，成功查询不写 kr_operation_log。
    """
    err = _check_api_key()
    if err:
        logger.warning('外部 minpack 查询鉴权失败 id=%s ip=%s', request_id, request.remote_addr)
        return err

    site, site_err = _resolve_site()
    if site_err:
        logger.warning('外部 minpack 查询站点非法 id=%s ip=%s: %s', request_id, request.remote_addr, site_err)
        return jsonify({'success': False, 'error': site_err}), 400

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT id, siteref, request_type, status, requester, remark, is_urgent, "
            "       created_at, confirm_time "
            "FROM kr_material_request "
            "WHERE id = %s AND siteref = %s AND request_type = 'minpack' AND is_deleted = 0",
            (request_id, site)
        )
        row = cursor.fetchone()
        if not row:
            cursor.close()
            return jsonify({'success': False, 'error': '申请单不存在'}), 404

        cursor.execute(
            "SELECT part_number, quantity, unit, price, total_amount, stock_qty, stock_loc "
            "FROM kr_request_item WHERE request_id = %s ORDER BY id LIMIT %s",
            (request_id, MINPACK_QUERY_MAX_ITEMS + 1)
        )
        rows = cursor.fetchall()
        cursor.close()

    truncated = len(rows) > MINPACK_QUERY_MAX_ITEMS
    rows = rows[:MINPACK_QUERY_MAX_ITEMS]
    items = [{
        'part_number': it['part_number'],
        'quantity': _num(it['quantity']),
        'unit': it['unit'],
        'price': _num(it['price']),
        'total': _num(it['total_amount']),
        'stock_qty': _num(it['stock_qty']),
        'stock_loc': it['stock_loc'],
    } for it in rows]

    data = {
        'id': row['id'],
        'request_type': row['request_type'],
        'status': row['status'],
        'status_label': STATUS_LABELS.get(row['status'], row['status']),
        'siteref': row['siteref'],
        'requester': row['requester'],
        'remark': row['remark'] or '',
        'is_urgent': int(row['is_urgent'] or 0),
        'created_at': str(row['created_at']) if row['created_at'] else None,
        'confirmed_at': str(row['confirm_time']) if row['confirm_time'] else None,
        'items': items,
    }
    if truncated:
        data['items_truncated'] = True
    return jsonify({'success': True, 'data': data})


# ================================================================== #
#  工单发料（sl-job-issue，外部系统免登录，写 CSI 接口表）
# ================================================================== #
JOB_ISSUE_API = 'sl-job-issue'
MAX_DOC_LEN = 12                      # documentnumber 列 VARCHAR(12)，CSI 硬限制
JOB_ISSUE_ACTIVE_STATUS = ('PENDING', 'QUEUED', 'SUBMITTING', 'SUCCESS')


def _split_job_ref(job):
    """工单号拆 job + suffix，与同步器 app.csi_sync_worker._split_job 同一套规则：

    'J000005296-0000' → ('J000005296', '0000')；不符合「-后 1~4 位纯数字」时原样返回 job、
    suffix=None（由 CSI 平台判定）。
    """
    from app.csi_sync_worker import _split_job
    return _split_job(job)


def _job_issue_traceid(job, item):
    """JI{job}-{item}-{uuid12}，整体不超过 128（超长时截断物料号，保留唯一后缀）"""
    tail = '-' + uuid.uuid4().hex[:12]
    head = f'JI{job}-{item}'
    return head[:128 - len(tail)] + tail


def _consumption_job_issue_traceid(job, item, consumption_id):
    """JI{job}-{item}-{消耗记录id}-{uuid12}，≤128（超长截断 job/item 段，保留唯一后缀）

    带消耗记录 id 便于从 ERP 单据反查本地耗用记录。
    """
    tail = f'-{consumption_id}-{uuid.uuid4().hex[:12]}'
    head = f'JI{job}-{item}'
    return head[:128 - len(tail)] + tail


def _enqueue_job_issue_for_consumption(cur, *, site, coil, part_number, job_order,
                                       converted_length, converted_unit,
                                       consumption_id, operator, now):
    """卷标耗用 → sl-job-issue 工单发料入队（须与消耗记录同一事务，由调用方 commit）。

    字段口径：
      item=卷标物料号、lot=卷标 lot_no、quantity=换算长度（已含报废，必须 >0）、
      um=换算单位、job=完整工单号（可带 -0005 后缀，同步器负责拆后缀）、
      warehouse=站点仓库映射、to_location=Floor-Core、from_location=NULL、
      documentnumber=工单主号（job_order 首段，须 ≤12 位）。
    跳过场景（返回 None，只记日志不阻断耗用）：无 job_order / 换算长度非正 /
    主号超长 / 站点无仓库映射。
    """
    if not job_order:
        print(f'[EXTERNAL CONSUMPTION] 消耗记录 {consumption_id} 无 job_order，跳过 sl-job-issue 入队')
        return None
    if not converted_length or float(converted_length) <= 0:
        print(f'[EXTERNAL CONSUMPTION] 消耗记录 {consumption_id} 换算长度为 0/空，跳过 sl-job-issue 入队')
        return None
    doc_no = (job_order.split('-')[0] or '').strip()
    if not doc_no or len(doc_no) > MAX_DOC_LEN:
        print(f'[EXTERNAL CONSUMPTION] 消耗记录 {consumption_id} 工单主号 "{doc_no}" '
              f'长度不合规（须 1~{MAX_DOC_LEN} 位），跳过 sl-job-issue 入队')
        return None
    warehouse = Config.CSI_WAREHOUSE_MAP.get(site)
    if not warehouse:
        print(f'[EXTERNAL CONSUMPTION] 站点 {site} 未配置 CSI 仓库映射，跳过 sl-job-issue 入队')
        return None

    traceid = _consumption_job_issue_traceid(job_order, part_number, consumption_id)
    cur.execute(
        "INSERT INTO kr_csi_interface "
        "(api_name, siteRef, item, lot, quantity, um, job, warehouse, from_location, to_location, "
        " reasoncode, account, unitcode1, unitcode2, documentnumber, line_seq, direction, "
        " is_sync, status, retry_count, traceid, request_id, item_id, coil_id, lot_id, "
        " createdate, createby) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, "
        " NULL, NULL, NULL, NULL, %s, NULL, 'F', 0, 'PENDING', 0, %s, "
        " NULL, NULL, %s, NULL, %s, %s)",
        (JOB_ISSUE_API, int(site), part_number, (coil.get('lot_no') or '').strip() or None,
         float(converted_length), converted_unit, job_order, warehouse,
         Config.CSI_TO_LOCATION, doc_no, traceid, coil.get('coil_id'),
         now, operator)
    )
    return cur.lastrowid


@external_bp.route('/api/external/job-issue', methods=['POST'])
def ext_create_job_issue():
    """外部系统提交工单发料：按 Floor-Core 批次自动分配后写入 kr_csi_interface。

    鉴权：X-API-Key + X-Site-Ref（310/410，复用 _resolve_site）。
    入参 JSON：job/item/unit/submitter 必填，quantity 必须为数字且 > 0，
              documentNumber 可选（≤12 位；为空取工单号前 12 位）。
              **lot 一律忽略**：批次由系统按 Floor-Core 库存自动分配（仅「是否批号跟踪未知」
              时才兜底沿用调用方传的 lot，避免查不到物料主档时把真实批次清掉）。

    分配规则（详见 app/services/job_issue_alloc.py）：
      - 非批号跟踪物料 → lot=NULL，单行入队（现状不变）；
      - 批号跟踪物料 → 取该物料 Floor-Core 库位（库位名含 floor）的批次，
        按 CreateDate 升序依次扣减，一个批次一条接口行（documentnumber 直接用工单号，
        line_seq 区分）；全部批次用尽仍不足时，缺口单独一条 lot=NULL 行（注定 CSI 失败），
        等仓库转移库存后点「重发」。
    幂等：同 站点+job+item 在 5 分钟内已「成功入队」（allocated/partial/succeeded）→
          200 duplicated，不重复入队；失败记录不挡，允许立即重试。人工重发不受此限制。
    BOM 校验：入参校验通过后、防重窗口与批次分配之前，先查 SLJobMatls 确认 item 属于该工单
          BOM；不属于 → 400 拒绝（不写 kr_csi_interface / kr_job_issue_batch）；
          查询异常 → warning 后放行（不误挡）。结论缓存 300 秒。
    落库：warehouse 按站点映射（Config.CSI_WAREHOUSE_MAP），
          to_location 取该 lot 在 CSI 的**实际库位**（同一 lot 分散在多个库位时按库位
          拆成多条，每条不超过该库位可用量）；查不到库位（CSI 查询失败/无库存）或
          非批号跟踪物料（无 lot）时回落 Config.CSI_TO_LOCATION。
          ！！！注意：按库位拆分会让 line_count 变大（可能比批次层再拆一层），
          allocated_qty / shortage_qty 仍按分段数量合计，语义不变。
    """
    err = _check_api_key()
    if err:
        return jsonify({'success': False, 'message': 'API Key 无效'}), 401

    site, site_err = _resolve_site()
    if site_err:
        return jsonify({'success': False, 'message': site_err}), 400
    warehouse = Config.CSI_WAREHOUSE_MAP.get(site)
    if not warehouse:
        return jsonify({'success': False, 'message': f'站点 {site} 未配置 CSI 仓库映射'}), 400

    b = request.get_json(silent=True) or {}
    job = str(b.get('job') or '').strip()
    item = norm_part(b.get('item')) or ''
    lot = str(b.get('lot') or '').strip()
    unit = str(b.get('unit') or '').strip()
    submitter = str(b.get('submitter') or '').strip()

    # lot 可选：非 lot 跟踪物料无批号，允许不传（落库 NULL）
    missing = [k for k, v in (('job', job), ('item', item),
                              ('unit', unit), ('submitter', submitter)) if not v]
    if missing:
        return jsonify({'success': False, 'message': '缺少必填项：' + '、'.join(missing)}), 400

    qty_raw = b.get('quantity')
    if isinstance(qty_raw, bool) or qty_raw is None or qty_raw == '':
        return jsonify({'success': False, 'message': 'quantity 必须为数字且大于0'}), 400
    try:
        quantity = round(float(qty_raw), 4)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'quantity 必须为数字且大于0'}), 400
    if quantity <= 0:
        return jsonify({'success': False, 'message': 'quantity 必须为数字且大于0'}), 400
    quantity = int(quantity) if quantity.is_integer() else quantity

    doc_no = str(b.get('documentNumber') or '').strip()
    if doc_no and len(doc_no) > MAX_DOC_LEN:
        return jsonify({'success': False,
                        'message': f'documentNumber 超过 CSI 长度 {MAX_DOC_LEN}'}), 400
    if not doc_no:
        doc_no = job[:MAX_DOC_LEN]

    now = datetime.now()
    # 外部传入的 lot 一律忽略（规则 1）：批次由 Floor-Core 自动分配。
    # 唯一例外见 job_issue_alloc.enqueue_request 的 tracked=None 分支（CSI 查不到物料主档）。
    caller_lot = lot or None

    from app.services import job_issue_alloc as alloc
    from app.services.csi_service import CSIClient

    try:
        site_client = CSIClient(site)
        # 入队前置校验：物料必须属于该工单 BOM（SLJobMatls）。
        # 非 BOM 物料在 CSI 提交时必然失败（「未找到工单物料」），故入队前直接 400 拒绝；
        # 查询异常则放行（宽松原则：宁可不误挡），仅留 warning 痕迹。
        job_base, job_suffix = _split_job_ref(job)
        try:
            is_bom_matl = site_client.is_job_matl(job_base, job_suffix, item)
        except Exception as e:          # 兜底：校验本身异常一律放行
            logger.warning('job-issue BOM 校验异常 job=%s item=%s，放行: %s', job, item, e)
            is_bom_matl = None
        if is_bom_matl is False:
            logger.warning('job-issue 拒绝入队：物料 %s 不属于工单 %s 的 BOM', item, job)
            return jsonify({
                'success': False,
                'error': f'物料 {item} 不属于工单 {job} 的 BOM，拒绝发料',
            }), 400
        if is_bom_matl is None:
            logger.warning('job-issue 无法确认物料 %s 是否属于工单 %s 的 BOM（查询失败），'
                           '本次放行', item, job)

        # Floor-Core 可用量校验：外部提交量 >= 车间线边库可用总量时拒绝，
        # 避免一次把线边库吃空（应走物料看板向仓库申请补料）。
        # 查询失败 → 无法确认，放行（不误挡正常发料）。
        try:
            floor_qty = site_client.get_floor_core_total_qty(item)
        except Exception as e:
            logger.warning('job-issue Floor-Core 可用量查询异常 item=%s，放行: %s', item, e)
            floor_qty = None
        if floor_qty is not None:
            try:
                req_qty = float(quantity)
            except (TypeError, ValueError):
                req_qty = None
            # 等于可用量放行（刚好用完是允许的），只有「超过」才拒绝
            if req_qty is not None and req_qty > floor_qty:
                logger.warning('job-issue 拒绝入队：Floor-Core 可用量不足 item=%s 申请=%s 可用=%s',
                               item, req_qty, floor_qty)
                return jsonify({
                    'success': False,
                    'error': (f'Floor-Core 可用数量 {floor_qty:g} 不足（本次提交 {req_qty:g}），'
                              f'请通过物料看板向仓库提交申请'),
                    'floor_core_qty': floor_qty,
                }), 400

        tracked = site_client.is_lot_tracked(item)
        if tracked is None:
            logger.warning('job-issue 无法确认 item=%s 是否批号跟踪（CSI 查询失败），'
                           '退化为单行入队（lot=%s）', item, caller_lot)

        with get_db_connection() as db:
            cur = db.cursor()
            # 5 分钟防重复窗口：失败/缺料批次不算，允许立即重试
            recent_id = alloc.find_recent_batch(cur, site, job, item, minutes=5)
            if recent_id:
                cur.close()
                return jsonify({
                    'success': True,
                    'duplicated': True,
                    'id': recent_id,
                    'batch_id': recent_id,
                    'message': '5 分钟内已提交过同工单同物料，请勿重复提交',
                }), 200

            result = alloc.enqueue_request(
                cur, site=site, job=job, item=item, requested_qty=quantity,
                unit=unit, submitter=submitter, documentnumber=doc_no,
                warehouse=warehouse, tracked=tracked, fallback_lot=caller_lot,
                raw_request=b, now=now, client=site_client,
            )
            if result is None:
                db.rollback()
                cur.close()
                return jsonify({
                    'success': False,
                    'message': 'CSI 批次库存查询失败，请稍后重试（未入队，未占用防重窗口）',
                }), 503
            db.commit()
            cur.close()
    except Exception as e:
        logger.exception('job-issue 入队失败 job=%s item=%s', job, item)
        return jsonify({'success': False, 'message': f'写入 CSI 接口表失败: {e}'}), 500

    shortage = result['shortage_qty']
    message = '已入队'
    if shortage:
        message = (f"已入队（已分配 {alloc._fmt_qty(result['allocated_qty'])} {unit}，"
                   f"缺口 {alloc._fmt_qty(shortage)} {unit} 待仓库转移库存）")
    return jsonify({
        'success': True,
        'id': result['line_ids'][0] if result['line_ids'] else None,
        'ids': result['line_ids'],
        'batch_id': result['batch_id'],
        'documentnumber': doc_no,
        'requested_qty': alloc._fmt_qty(quantity),
        'allocated_qty': result['allocated_qty'],
        'shortage_qty': shortage,
        'line_count': result['line_count'],
        'status': result['status'],
        'message': message,
    }), 201


# ================================================================== #
#  卷标盘盈（自动建盘点单 + 自动录入 + 自动执行差异调整）
# ================================================================== #
@external_bp.route('/api/external/count-gain', methods=['POST'])
def ext_count_gain():
    """外部系统提交卷标盘盈：自动建盘点单 → 落明细 → 执行差异调整（同一事务）。

    鉴权：X-API-Key + X-Site-Ref（复用 _check_api_key / _resolve_site）。
    入参 JSON：coil_id 必填；gain_mm 必填且 > 0（盘盈增量 mm，最多 4 位小数）；
              operator 建议必填（写 created_by / measured_by，缺省 apiuser）；note 可选。
    语义：actual_mm = 当前剩余 remain_mm + gain_mm，diff_mm = +gain_mm。
    落库：kr_inventory_count（IS + 年份后两位 + 5 位年度流水，终态 completed）、
          kr_inventory_count_item、kr_wire_coil_consumption（count_adjust，-gain_mm）、
          kr_csi_interface（sl-misc-receipt，单号 = count_no + 3 位行号）。
    幂等：不做拦截（同一卷允许多次盘盈），返回 count_no 便于追溯。
    """
    err = _check_api_key()
    if err:
        return err

    site, site_err = _resolve_site()
    if site_err:
        return jsonify({'success': False, 'message': site_err}), 400

    b = request.get_json(silent=True) or {}
    body_site_raw = str(b.get('site') or '').strip()
    if body_site_raw:
        body_site = _normalize_site(body_site_raw)
        if not body_site or body_site != site:
            return jsonify({'success': False,
                            'message': f'body.site（{body_site_raw}）与 X-Site-Ref（{site}）不一致'}), 400

    coil_id = str(b.get('coil_id') or '').strip()
    if not coil_id:
        return jsonify({'success': False, 'message': '缺少必填项：coil_id'}), 400

    gain_raw = b.get('gain_mm')
    if isinstance(gain_raw, bool) or gain_raw is None or gain_raw == '':
        return jsonify({'success': False, 'message': 'gain_mm 必须为数字且大于0'}), 400
    try:
        gain_mm = round(float(gain_raw), 4)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'gain_mm 必须为数字且大于0'}), 400
    if gain_mm <= 0:
        return jsonify({'success': False, 'message': 'gain_mm 必须为数字且大于0'}), 400

    operator = str(b.get('operator') or '').strip() or 'apiuser'
    note = str(b.get('note') or '').strip()
    now = datetime.now()

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT * FROM kr_wire_coil WHERE coil_id = %s AND is_deleted = 0",
            (coil_id,)
        )
        coil = cur.fetchone()
        if not coil:
            cur.close()
            return jsonify({'success': False, 'message': f'卷标 {coil_id} 不存在或已删除'}), 404
        if str(coil.get('status') or '') == 'scrapped':
            cur.close()
            return jsonify({'success': False, 'message': f'卷标 {coil_id} 已报废，不能盘盈'}), 400
        if str(coil.get('siteref') or '') != site:
            cur.close()
            return jsonify({'success': False,
                            'message': f'卷标 {coil_id} 属于站点 {coil.get("siteref")}，'
                                       f'与请求站点 {site} 不一致'}), 400
        factor = _factor(coil.get('unit'))
        if not factor:
            cur.close()
            return jsonify({'success': False,
                            'message': f'卷标 {coil_id} 计量单位 {coil.get("unit")} 无换算系数，无法盘盈'}), 400
        if not Config.CSI_WAREHOUSE_MAP.get(site):
            cur.close()
            return jsonify({'success': False,
                            'message': f'站点 {site} 未配置 CSI 仓库映射，无法生成杂项交易'}), 400

        try:
            count_no = _gen_gain_count_no(cur)
            cur.execute(
                "INSERT INTO kr_inventory_count "
                "(count_no, status, siteref, created_by, note, started_at) "
                "VALUES (%s, 'pending_adjust', %s, %s, %s, %s)",
                (count_no, site, operator, note or None, now)
            )
            count_id = cur.lastrowid

            # 与建盘点单一致：已用长度含正常消耗与历史盘点调整
            cur.execute(
                "SELECT COALESCE(SUM(out_length), 0) AS used FROM kr_wire_coil_consumption "
                "WHERE coil_id = %s AND consume_type IN ('consumption','count_adjust','split_out')",
                (coil_id,)
            )
            used_mm = float(cur.fetchone()['used'] or 0)
            m = _calc_item_metrics(coil, used_mm)
            remain_mm = m['remain_mm']
            actual_mm = round(remain_mm + gain_mm, 4)
            diff_converted = convert_from_mm(gain_mm, coil.get('unit'))

            cur.execute(
                "INSERT INTO kr_inventory_count_item "
                "(count_id, coil_id, part_number, lot_no, unit, original_qty, used_mm, remain_mm, "
                " actual_mm, diff_mm, diff_converted, measured_by, measured_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (count_id, coil_id, coil.get('part_number'), coil.get('lot_no'),
                 m['unit'], m['original_qty'], m['used_mm'], remain_mm,
                 actual_mm, gain_mm, diff_converted, operator, now)
            )
            item_id = cur.lastrowid

            _execute_count_adjust(
                cur,
                {'id': count_id, 'count_no': count_no, 'siteref': site},
                [{'id': item_id, 'coil_id': coil_id,
                  'part_number': coil.get('part_number'), 'lot_no': coil.get('lot_no'),
                  'unit': m['unit'], 'diff_mm': gain_mm, 'diff_converted': diff_converted}],
                operator, site, now
            )
            cur.execute(
                "UPDATE kr_inventory_count SET status = 'completed', completed_at = %s WHERE id = %s",
                (now, count_id)
            )
            cur.execute(
                "SELECT id, api_name, documentnumber FROM kr_csi_interface "
                "WHERE documentnumber LIKE %s ORDER BY id LIMIT 1",
                (count_no + '%',)
            )
            csi_row = cur.fetchone() or {}
            db.commit()
        except ValueError as e:
            db.rollback()
            cur.close()
            return jsonify({'success': False, 'message': str(e)}), 400
        except Exception as e:
            db.rollback()
            cur.close()
            return jsonify({'success': False, 'message': f'盘盈处理失败，已回滚：{e}'}), 500
        cur.close()

    # 审计：外部系统盘盈已入账（operator 取请求体 operator，缺省 apiuser；IP 由请求上下文自动取）
    log_operation(
        'external', 'count_gain',
        siteref=site, target_type='inventory_count', target_id=count_id,
        target_key=count_no, operator=operator, result='ok',
        detail={'items': 1, 'csi': 1 if csi_row else 0,
                'coil_id': coil_id, 'gain_mm': gain_mm},
    )
    return jsonify({
        'success': True,
        'count_no': count_no,
        'count_id': count_id,
        'coil_id': coil_id,
        'remain_mm': remain_mm,
        'gain_mm': gain_mm,
        'actual_mm': actual_mm,
        'diff_converted': diff_converted,
        'csi': {
            'documentnumber': csi_row.get('documentnumber'),
            'api_name': csi_row.get('api_name'),
            'id': csi_row.get('id'),
        } if csi_row else None,
        'message': '盘盈已入账',
    })
