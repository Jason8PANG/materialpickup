import logging

from flask import Blueprint, request, jsonify, session
from datetime import datetime
from app.models import get_db_connection, get_site_filter
from app.services.csi_interface import (
    enqueue_qty_move, enqueue_reverse_qty_move, enqueue_special_misc,
    cancel_special_misc, CsiAlreadyPostedError,
)
from app.services.csi_service import CSIClient, is_usable_source_loc
from app.services.csi_interface import is_coil_part, is_coil_managed_site
from app.services.email_service import send_special_prep_email
from app.services.special_issue_service import is_special_type, SPECIAL_CSI_API
from app.utils import WhereBuilder, is_en

warehouse_bp = Blueprint('warehouse', __name__)
logger = logging.getLogger(__name__)


def add_log(cursor, request_id, operator, action, detail, ip):
    cursor.execute(
        "INSERT INTO kr_operation_log (request_id, operator, action, detail, ip_address, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (request_id, operator, action, detail, ip, datetime.now())
    )


def check_warehouse_or_admin():
    """检查仓库或管理员权限"""
    user = session.get('user')
    if not user:
        return None, jsonify({'success': False, 'message': '未登录'}), 401
    if user['role'] not in ('warehouse', 'admin'):
        return None, jsonify({'success': False, 'message': '权限不足'}), 403
    return user, None, None


def validate_site_match(request_row, user):
    """
    校验站点匹配。
    admin 可跨站，非 admin 必须本站点。
    """
    site_filter, site_params = get_site_filter(user)
    if site_filter:
        if request_row['siteref'] != site_params[0]:
            return jsonify({'success': False, 'message': '无权操作其他站点的单据'}), 403
    return None


# 批次累计数量比较的浮点容差
LOT_QTY_TOLERANCE = 0.0001


def _fmt_qty(value):
    """数量展示：最多 4 位小数，去掉尾随零（1.2300 -> 1.23，2.0000 -> 2）"""
    try:
        s = f'{float(value):.4f}'.rstrip('0').rstrip('.')
    except (TypeError, ValueError):
        return str(value)
    return s or '0'


def validate_item_lots(cursor, request_id, request_type=''):
    """完成备料前校验非 A/B 明细的批次维护。

    规则（A/B 物料按卷标粒度维护，不要求批次表；short_reason 非空的缺料行豁免）：
      1. 每行至少 1 条 qty > 0 的 kr_request_item_lot 记录，否则视为未维护批次；
      2. 每行批次数量合计不得超过明细申请数量（浮点容差 0.0001）。

    最小包装申请（request_type='minpack'）例外：其申请数量是「包装个数」，
    与批次登记的实物件数不是同一单位（例：申请 14 包，批次登记 100 FT），
    允许批次累计超过申请数量，仅保留规则 1（未维护批次仍然拦截）。

    返回错误提示文案；校验通过返回 None。
    """
    is_minpack = str(request_type or '').strip().lower() == 'minpack'

    cursor.execute(
        "SELECT id, part_number, quantity, short_reason FROM kr_request_item "
        "WHERE request_id = %s ORDER BY id",
        (request_id,)
    )
    _all_items = cursor.fetchall()

    # 先取站点：A/B 开头物料只有在「启用卷标管理的站点」(COIL_MANAGEMENT_SITES)
    # 才走卷标（不要求批次）；非卷标管理站点（如 310/330）A/B 也按普通物料走批次。
    _siteref = ''
    try:
        cursor.execute("SELECT siteref FROM kr_material_request WHERE id = %s", (request_id,))
        _srows = cursor.fetchall() or []
        _srow = _srows[0] if _srows else {}
        _siteref = str(_srow.get('siteref') or '').strip()
    except Exception:  # 测试替身/异常场景：取不到站点就跳过 lot 跟踪判断，按原逻辑
        _siteref = ''

    items = [it for it in _all_items
             if not is_coil_part(it.get('part_number'), _siteref)
             and (it.get('short_reason') or '').strip() == '']
    if not items:
        return None

    # 非 lot 跟踪物料（CSI SLItems.LotTracked=0）不需要维护批次 → 排除出校验范围。
    # 查询失败/未知（None）按现状要求批次，不误放行。
    if _siteref and items:
        try:
            from app.services.csi_service import CSIClient
            _client = CSIClient(siteref=_siteref)
            keep = []
            for it in items:
                try:
                    if _client.is_lot_tracked(it['part_number']) is False:
                        continue
                except Exception:  # 单行查询异常 → 仍按需要批次处理
                    pass
                keep.append(it)
            items = keep
        except Exception as e:  # noqa: BLE001 - 查询组件异常不阻断校验
            logger.warning('批次校验：lot 跟踪判定异常，按原逻辑继续: %s', e)
    if not items:
        return None

    placeholders = ','.join(['%s'] * len(items))
    cursor.execute(
        f"SELECT item_id, COALESCE(SUM(qty), 0) AS total_qty, "
        f"SUM(CASE WHEN qty > 0 THEN 1 ELSE 0 END) AS positive_cnt "
        f"FROM kr_request_item_lot "
        f"WHERE request_id = %s AND item_id IN ({placeholders}) GROUP BY item_id",
        [request_id] + [it['id'] for it in items]
    )
    stats = {r['item_id']: (float(r.get('total_qty') or 0), int(r.get('positive_cnt') or 0))
             for r in cursor.fetchall()}

    en = is_en()
    row_label = 'row' if en else '行'
    missing, over = [], []
    for it in items:
        total, positive = stats.get(it['id'], (0.0, 0))
        if positive == 0:
            missing.append(f"{it['part_number']}（{row_label} {it['id']}）" if not en
                           else f"{it['part_number']}(row{it['id']})")
            continue
        item_qty = float(it.get('quantity') or 0)
        if not is_minpack and total > item_qty + LOT_QTY_TOLERANCE:
            over.append((it['part_number'], it['id'], total, item_qty))

    if not missing and not over:
        return None

    if en:
        parts = []
        if missing:
            parts.append('Materials without lot allocation: ' + ', '.join(missing)
                         + '; please maintain lots on the prep detail page')
        if over:
            parts.append('Lot total exceeds requested quantity: ' + '; '.join(
                f'{p}(row{r}) {_fmt_qty(t)} > {_fmt_qty(q)}' for p, r, t, q in over))
        return ' | '.join(parts)

    parts = []
    if missing:
        parts.append('物料 ' + '、'.join(missing) + '未维护批次，请先在备料详情页维护批次')
    if over:
        parts.append('批次累计超过申请数量：' + '；'.join(
            f'物料 {p}（行 {r}）批次累计 {_fmt_qty(t)} 超过申请数量 {_fmt_qty(q)}' for p, r, t, q in over))
    return '；'.join(parts)


@warehouse_bp.route('/api/requests/<int:request_id>/start-prep', methods=['POST'])
def start_prep(request_id):
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 站点校验
        err = validate_site_match(req, user)
        if err:
            cursor.close()
            return err

        if req['status'] != 'pending_prep':
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不允许开始备料'}), 400

        now = datetime.now()
        cursor.execute(
            "UPDATE kr_material_request SET status = 'prepping', warehouse_operator = %s WHERE id = %s",
            (user['username'], request_id)
        )
        add_log(cursor, request_id, user['username'], 'START_PREP', '开始备料', request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '开始备料'})


@warehouse_bp.route('/api/requests/<int:request_id>/complete-prep', methods=['POST'])
def complete_prep(request_id):
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 站点校验
        err = validate_site_match(req, user)
        if err:
            cursor.close()
            return err

        if req['status'] != 'prepping':
            cursor.close()
            return jsonify({'success': False,
                            'message': 'Current status does not allow completing prep' if is_en() else '当前状态不允许完成备料'}), 400

        # 卷标按行维护校验：仅最小包装（minpack）申请单 —— A/B 开头物料的每一行
        # 都必须至少录入 1 个卷标，否则阻止完成备料（卷标录入仅对 minpack 开放）
        # 例外：已按行维护缺料原因（short_reason 非空）的 A/B 行不发卷，豁免该校验
        # 非卷标管理站点（如 310/330）的 A/B 物料走批次管理，不要求卷标
        if (req.get('request_type') or '') == 'minpack' and is_coil_managed_site(req.get('siteref')):
            cursor.execute(
                "SELECT id, part_number, short_reason FROM kr_request_item WHERE request_id = %s",
                (request_id,)
            )
            # 需录卷标的 A/B 行：仅限未缺料（short_reason 为空）的行；已按行维护缺料原因的行不发卷，豁免卷标校验
            ab_items = [it for it in cursor.fetchall()
                        if (it['part_number'] or '')[:1].upper() in ('A', 'B')
                        and (it.get('short_reason') or '').strip() == '']
            if ab_items:
                placeholders = ','.join(['%s'] * len(ab_items))
                cursor.execute(
                    f"SELECT item_id FROM kr_wire_coil WHERE request_id = %s AND item_id IN ({placeholders}) "
                    f"AND is_deleted = 0 GROUP BY item_id",
                    [request_id] + [it['id'] for it in ab_items]
                )
                covered_item_ids = {r['item_id'] for r in cursor.fetchall()}
                missing = [it for it in ab_items if it['id'] not in covered_item_ids]
                if missing:
                    en = is_en()
                    row_label = 'row' if en else '行'
                    parts = ', '.join(f"{it['part_number']}({row_label}{it['id']})" for it in missing)
                    cursor.close()
                    if en:
                        return jsonify({
                            'success': False,
                            'message': f'A/B materials require coil entries: {parts}, please maintain coils on the prep detail page'
                        }), 400
                    return jsonify({
                        'success': False,
                        'message': f'A/B 开头物料必须录入卷标：{parts}，请先在备料详情页维护卷标'
                    }), 400

        # 批次维护校验：非 A/B 物料必须维护批次，且批次累计不得超过申请数量。
        # A/B 物料走卷标粒度（卷标录入不写批次表），不要求批次。
        lot_error = validate_item_lots(cursor, request_id, req.get('request_type') or '')
        if lot_error:
            cursor.close()
            return jsonify({'success': False, 'message': lot_error}), 400

        now = datetime.now()
        request_type = (req.get('request_type') or '').strip()

        # ---- 特殊领用 / 特殊退库：选 Reason Code → 入队 sl-misc-issue / sl-misc-receipt ----
        if is_special_type(request_type):
            data = request.get_json(silent=True) or {}
            reason_code = str(data.get('reason_code') or '').strip()
            if not reason_code:
                cursor.close()
                return jsonify({'success': False, 'message': '请选择 Reason Code'}), 400
            cursor.execute(
                "SELECT code, description, inventory_adjustment, unit_code_1 "
                "FROM kr_reason_code WHERE code = %s AND enabled = 1",
                (reason_code,)
            )
            reason = cursor.fetchone()
            if not reason:
                cursor.close()
                return jsonify({'success': False, 'message': f'Reason Code 无效或已停用: {reason_code}'}), 400

            try:
                inserted = enqueue_special_misc(cursor, req, reason, user['username'], now)
            except ValueError as e:
                db.rollback()
                cursor.close()
                return jsonify({'success': False, 'message': str(e)}), 400
            except Exception:
                db.rollback()
                cursor.close()
                logger.exception('完成备料：写入 CSI 杂项接口失败 request_id=%s', request_id)
                return jsonify({'success': False, 'message': '写入 CSI 杂项接口失败，备料未完成'}), 500

            api_name = SPECIAL_CSI_API.get(request_type)
            cursor.execute(
                "UPDATE kr_material_request SET status = 'completed', reason_code = %s, "
                "warehouse_operator = COALESCE(warehouse_operator, %s) WHERE id = %s",
                (reason['code'], user['username'], request_id)
            )
            add_log(
                cursor, request_id, user['username'], 'COMPLETE_PREP',
                f"完成备料（入队 {api_name} {inserted} 行，Reason Code {reason['code']} - "
                f"{reason.get('description') or ''}）",
                request.remote_addr
            )
            db.commit()
            cursor.close()

            # 邮件通知申请人：料已备好（失败不影响已完成单据）
            _notify_special_applicant(req, 'prepared', reason=reason, operator=user['username'])
            return jsonify({
                'success': True,
                'message': f"备料完成，已入队 {api_name}（{inserted} 行），Reason Code: {reason['code']}",
                'csi_rows': inserted,
                'reason_code': reason['code'],
                'api_name': api_name,
            })

        # ---- 普通 / 最小包装 / 退料：写入 qty-move / job-issue，与状态更新同事务，失败整体回滚 ----
        try:
            enqueue_qty_move(cursor, req, user['username'], now)
        except Exception:
            db.rollback()
            cursor.close()
            logger.exception('完成备料：写入 CSI 接口表失败 request_id=%s', request_id)
            return jsonify({'success': False,
                            'message': 'Failed to queue CSI location transfer, prep not completed'
                                       if is_en() else '写入 CSI 库位转移接口失败，备料未完成'}), 500

        cursor.execute(
            "UPDATE kr_material_request SET status = 'ready_pickup' WHERE id = %s",
            (request_id,)
        )
        add_log(cursor, request_id, user['username'], 'COMPLETE_PREP', '完成备料', request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '备料完成'})


def _notify_special_applicant(req, stage, reason=None, operator=None):
    """特殊领用/退库：邮件通知申请人（stage='prepared' 已备好 / 'withdrawn' 已撤回）。

    收件人邮箱取 kr_role_mapping.email（申请人账号）；查不到/发送失败只记日志不阻断主流程。
    """
    try:
        info = {
            'request_id': req.get('id'),
            'requester': req.get('requester') or '',
            'siteref': req.get('siteref') or '',
            'request_type': req.get('request_type') or '',
            'operator': operator or '',
            'remark': req.get('remark') or '',
            'reason_code': (reason or {}).get('code') or req.get('reason_code') or '',
            'reason_desc': (reason or {}).get('description') or '',
            'items': [],
            'requester_email': '',
        }
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                "SELECT email FROM kr_role_mapping WHERE domain_account = %s "
                "ORDER BY is_active DESC, id ASC LIMIT 1",
                (info['requester'],)
            )
            row = cur.fetchone()
            info['requester_email'] = str((row or {}).get('email') or '').strip()
            cur.execute(
                "SELECT part_number, quantity, reason_code FROM kr_request_item "
                "WHERE request_id = %s ORDER BY id",
                (req.get('id'),)
            )
            items = cur.fetchall() or []
            codes = sorted({(it.get('reason_code') or '').strip() for it in items if it.get('reason_code')})
            name_map = {}
            if codes:
                ph = ','.join(['%s'] * len(codes))
                cur.execute(
                    f"SELECT code, name_zh FROM kr_special_reason WHERE code IN ({ph})", codes
                )
                name_map = {r['code']: r['name_zh'] for r in (cur.fetchall() or [])}
            info['items'] = [
                {
                    'part_number': it.get('part_number'),
                    'quantity': it.get('quantity'),
                    'reason_name': name_map.get(it.get('reason_code'), it.get('reason_code') or ''),
                }
                for it in items
            ]
            if not info['reason_desc'] and info['reason_code']:
                cur.execute(
                    "SELECT description FROM kr_reason_code WHERE code = %s",
                    (info['reason_code'],)
                )
                rr = cur.fetchone()
                info['reason_desc'] = str((rr or {}).get('description') or '')
            cur.close()
        if not info['requester_email']:
            logger.warning('特殊备料通知：申请人 %s 无邮箱，跳过邮件 request_id=%s',
                           info['requester'], req.get('id'))
            return False
        return send_special_prep_email(info, stage=stage)
    except Exception as e:  # noqa: BLE001 - 通知失败不影响主流程
        logger.warning('特殊备料通知邮件发送失败 request_id=%s: %s', req.get('id'), e)
        return False


@warehouse_bp.route('/api/requests/<int:request_id>/cancel-prep', methods=['POST'])
def cancel_prep(request_id):
    """取消备料（特殊领用/退库）：撤回未提交的杂项交易并回退到备料中 + 邮件通知申请人。

    - 已生成但未提交（PENDING/QUEUED/SUBMITTING）→ 置 CANCELLED（is_sync=2，不硬删留痕）；
    - 已过账（SUCCESS / is_sync=1）→ 400 明确错误「已过账无法撤回，请联系仓库/财务走反向单据」；
    - 主单状态回退为 prepping（与「回到备料」一致），清空 reason_code；
    - 幂等：重复取消返回成功且不重复发邮件。
    """
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        err = validate_site_match(req, user)
        if err:
            cursor.close()
            return err

        if not is_special_type(req.get('request_type')):
            cursor.close()
            return jsonify({'success': False, 'message': '仅特殊领用/退库申请支持取消备料'}), 400

        if req['status'] not in ('completed', 'prepping', 'ready_pickup', 'short'):
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不允许取消备料'}), 400

        now = datetime.now()
        try:
            cancelled = cancel_special_misc(cursor, req, user['username'], now)
        except CsiAlreadyPostedError as e:
            db.rollback()
            cursor.close()
            return jsonify({'success': False, 'message': str(e)}), 400
        except Exception:
            db.rollback()
            cursor.close()
            logger.exception('取消备料：撤回 CSI 杂项交易失败 request_id=%s', request_id)
            return jsonify({'success': False, 'message': '撤回 CSI 交易失败，请稍后重试'}), 500

        # 幂等：已在备料中且无可撤回行 → 不重复改状态、不重复发邮件
        if req['status'] == 'prepping' and cancelled == 0:
            cursor.close()
            return jsonify({
                'success': True, 'idempotent': True, 'cancelled': 0,
                'message': '备料已取消（无需重复操作）',
            })

        old_reason = req.get('reason_code') or None
        cursor.execute(
            "UPDATE kr_material_request SET status = 'prepping', reason_code = NULL WHERE id = %s",
            (request_id,)
        )
        add_log(
            cursor, request_id, user['username'], 'CANCEL_PREP',
            f"取消备料（撤回未提交 CSI 杂项交易 {cancelled} 行），状态回退为备料中",
            request.remote_addr
        )
        db.commit()
        cursor.close()

    _notify_special_applicant(req, 'withdrawn', reason={'code': old_reason} if old_reason else None,
                              operator=user['username'])
    return jsonify({
        'success': True, 'cancelled': cancelled,
        'message': f"已取消备料（撤回未提交 CSI 交易 {cancelled} 行），状态回退为备料中，已通知申请人",
    })


@warehouse_bp.route('/api/requests/<int:request_id>/restore-from-short', methods=['POST'])
def restore_from_short(request_id):
    """缺料恢复：缺料 → 待取料"""
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        err = validate_site_match(req, user)
        if err:
            cursor.close()
            return err

        if req['status'] != 'short':
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不允许转为待取料'}), 400

        now = datetime.now()
        cursor.execute(
            "UPDATE kr_material_request SET status = 'ready_pickup', short_reason = NULL, short_time = NULL WHERE id = %s",
            (request_id,)
        )
        add_log(cursor, request_id, user['username'], 'RESTORE_FROM_SHORT', '缺料恢复→待取料', request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '已转为待取料'})


@warehouse_bp.route('/api/requests/<int:request_id>/back-to-prepping', methods=['POST'])
def back_to_prepping(request_id):
    """待取料退回备料中：用于补录/修正卷标、出库登记等。

    已成功过账的库位转移需生成反向交易（from/to 对调）写回接口表，
    由同步器提交，否则物料在 CSI 里会停留在车间库位。
    """
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 站点校验
        err = validate_site_match(req, user)
        if err:
            cursor.close()
            return err

        if req['status'] != 'ready_pickup':
            cursor.close()
            return jsonify({'success': False,
                            'message': '仅待取料（ready_pickup）状态的申请单可回到备料中'}), 400

        now = datetime.now()
        # 反向库位转移与状态更新同事务，失败整体回滚（状态不流转）
        try:
            rev = enqueue_reverse_qty_move(cursor, req, user['username'], now)
        except Exception:
            db.rollback()
            cursor.close()
            logger.exception('回到备料：生成反向 CSI 库位转移失败 request_id=%s', request_id)
            return jsonify({'success': False,
                            'message': 'Failed to queue reverse CSI location transfer, status unchanged'
                                       if is_en() else '回到备料失败，请稍后重试'}), 500

        cursor.execute(
            "UPDATE kr_material_request SET status = 'prepping' WHERE id = %s",
            (request_id,)
        )
        # 日志明细：反向笔数 + 作废的未过账记录数
        notes = []
        if rev['inserted']:
            notes.append(f"生成反向库位转移 {rev['inserted']} 笔")
        else:
            notes.append('无已过账记录，未生成反向交易')
        if rev['cancelled']:
            notes.append(f"作废未过账记录 {rev['cancelled']} 笔")
        add_log(cursor, request_id, user['username'], 'BACK_TO_PREPPING',
                f"待取料退回备料中（{'，'.join(notes)}）", request.remote_addr)
        db.commit()
        cursor.close()

    message = '已回到备料中，可继续维护卷标/出库登记'
    if rev['inserted']:
        message = f"已回到备料中（已生成 {rev['inserted']} 笔反向库位转移），可继续维护卷标/出库登记"
    elif rev['forward_count'] == 0:
        message = '已回到备料中（无已过账记录，未生成反向交易），可继续维护卷标/出库登记'
    return jsonify({'success': True, 'message': message})


@warehouse_bp.route('/api/requests/<int:request_id>/short', methods=['POST'])
def short_material(request_id):
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    data = request.get_json() or {}
    short_reason = data.get('short_reason', '').strip()
    if not short_reason:
        return jsonify({'success': False, 'message': '请填写缺料原因'}), 400

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 站点校验
        err = validate_site_match(req, user)
        if err:
            cursor.close()
            return err

        if req['status'] not in ('prepping', 'pending_prep'):
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不允许登记缺料'}), 400

        now = datetime.now()
        cursor.execute(
            "UPDATE kr_material_request SET status = 'short', short_reason = %s, short_time = %s WHERE id = %s",
            (short_reason, now, request_id)
        )
        add_log(cursor, request_id, user['username'], 'SHORT', f"缺料: {short_reason}", request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '缺料登记成功'})


@warehouse_bp.route('/api/requests/<int:request_id>/sign', methods=['POST'])
def sign_request(request_id):
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    if user['role'] not in ('requester', 'warehouse', 'admin'):
        return jsonify({'success': False, 'message': '权限不足'}), 403

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 站点校验
        site_filter, site_params = get_site_filter(user)
        if site_filter and req['siteref'] != site_params[0]:
            cursor.close()
            return jsonify({'success': False, 'message': '无权操作其他站点的单据'}), 403

        if req['status'] not in ('ready_pickup', 'short'):
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不允许签字确认'}), 400

        now = datetime.now()
        data = request.get_json() or {}
        signature_data = data.get('signature_data', '')

        cursor.execute(
            "UPDATE kr_material_request SET status = 'completed', signer = %s, sign_time = %s, signature_data = %s WHERE id = %s",
            (user['username'], now, signature_data, request_id)
        )
        # 取料完成（sign）：该申请单关联的在库卷标 → 在车间（已转移至车间库位，脱离仓库库存）
        cursor.execute(
            "UPDATE kr_wire_coil SET status = 'in_shop' "
            "WHERE request_id = %s AND status = 'in_stock'",
            (request_id,)
        )
        moved = cursor.rowcount
        add_log(cursor, request_id, user['username'], 'SIGN',
                f'签字确认完成，{moved} 卷标转入车间' if moved else '签字确认完成',
                request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '签字确认成功'})


@warehouse_bp.route('/api/requests/<int:request_id>/assign-worker', methods=['PUT'])
def assign_worker(request_id):
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    data = request.get_json() or {}
    worker = data.get('warehouse_operator', '').strip()
    if not worker:
        return jsonify({'success': False, 'message': '请指定备料员'}), 400

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 站点校验
        err = validate_site_match(req, user)
        if err:
            cursor.close()
            return err

        if req['status'] not in ('pending_prep', 'prepping'):
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不能指定备料员'}), 400

        cursor.execute(
            "UPDATE kr_material_request SET warehouse_operator = %s WHERE id = %s",
            (worker, request_id)
        )
        add_log(cursor, request_id, user['username'], 'ASSIGN_WORKER',
                f"指定备料员: {worker}", request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '已指定备料员'})


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/short', methods=['PUT'])
def update_item_short_reason(request_id, item_id):
    """按行更新缺料原因"""
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    if user['role'] not in ('warehouse', 'admin'):
        return jsonify({'success': False, 'message': '权限不足'}), 403

    data = request.get_json() or {}
    short_reason = (data.get('short_reason') or '').strip()
    if not short_reason:
        return jsonify({'success': False, 'message': '请输入缺料原因'}), 400

    with get_db_connection() as db:
        cursor = db.cursor()
        # 校验申请单
        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (request_id,)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 校验申请单状态
        if req['status'] not in ('prepping', 'short'):
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不能维护缺料原因'}), 400

        # 更新明细行缺料原因
        cursor.execute(
            "UPDATE kr_request_item SET short_reason = %s WHERE id = %s AND request_id = %s",
            (short_reason, item_id, request_id)
        )
        if cursor.rowcount == 0:
            cursor.close()
            return jsonify({'success': False, 'message': '明细行不存在'}), 404

        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '缺料原因已保存'})


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/batch', methods=['PUT'])
def update_item_batch_no(request_id, item_id):
    """保存物料行批次号"""
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    if user['role'] not in ('warehouse', 'admin'):
        return jsonify({'success': False, 'message': '权限不足'}), 403

    data = request.get_json() or {}
    batch_no = (data.get('batch_no') or '').strip()

    with get_db_connection() as db:
        cursor = db.cursor()
        # 先校验明细行存在性：MySQL 的 rowcount 是「实际变更行数」，
        # 写入值与现有值相同时为 0，不能据此判断行是否存在。
        _req, _item, err = _check_request_item(cursor, request_id, item_id, user)
        if err:
            cursor.close()
            return err[0], err[1]

        err_ro = _completed_lot_readonly(_req)
        if err_ro:
            cursor.close()
            return err_ro, 400

        cursor.execute(
            "UPDATE kr_request_item SET batch_no = %s WHERE id = %s AND request_id = %s",
            (batch_no if batch_no else None, item_id, request_id)
        )
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '批次号已保存'})


# ========== 明细行批次分配（非 A/B 料：多条「批号 + 数量」） ==========

def _check_request_item(cursor, request_id, item_id, user):
    """校验单据存在 + 站点匹配 + 明细行归属；返回 (req, item, err)。

    err 为 (Response, status) 元组，调用方直接 `return err[0], err[1]`。
    """
    cursor.execute(
        "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
        (request_id,)
    )
    req = cursor.fetchone()
    if not req:
        return None, None, (jsonify({'success': False, 'message': '单据不存在'}), 404)

    site_filter, site_params = get_site_filter(user)
    if site_filter and req['siteref'] != site_params[0]:
        return None, None, (jsonify({'success': False, 'message': '无权操作其他站点的单据'}), 403)

    cursor.execute(
        "SELECT id, request_id, part_number, quantity FROM kr_request_item "
        "WHERE id = %s AND request_id = %s",
        (item_id, request_id)
    )
    item = cursor.fetchone()
    if not item:
        return None, None, (jsonify({'success': False, 'message': '明细行不存在'}), 404)
    return req, item, None


def _completed_lot_readonly(req):
    """已完成（completed）申请单：批次/发放信息只读，禁止新增/修改/删除。

    返回 400 响应（已 jsonify），可继续则返回 None。
    """
    if str((req or {}).get('status') or '').strip() == 'completed':
        if is_en():
            return jsonify({'success': False,
                            'message': 'Completed request: lot information is read-only (view only)'})
        return jsonify({'success': False, 'message': '申请单已完成，批次信息只能查看，不能修改或新增'})
    return None


def _parse_lot_payload(data):
    """校验批号/数量，返回 (lot_no, qty, err_response)"""
    lot_no = (data.get('lot_no') or '').strip()
    if not lot_no:
        return None, None, jsonify({'success': False, 'message': '批号不能为空'})
    if len(lot_no) > 64:
        return None, None, jsonify({'success': False, 'message': '批号长度不能超过 64 个字符'})

    raw_qty = data.get('qty')
    if raw_qty is None or str(raw_qty).strip() == '':
        return None, None, jsonify({'success': False, 'message': '数量不能为空'})
    try:
        qty = float(raw_qty)
    except (TypeError, ValueError):
        return None, None, jsonify({'success': False, 'message': '数量必须为数字'})
    if qty <= 0:
        return None, None, jsonify({'success': False, 'message': '数量必须大于 0'})
    if qty > 9999999999.99:
        return None, None, jsonify({'success': False, 'message': '数量超出允许范围'})
    return lot_no, round(qty, 4), None


def _resolve_lot_loc(siteref, part_number, lot_no):
    """查询 Lot 所在库位（CSI）；查询失败或无可用库位返回 None，不阻断批次维护

    「可用」= 非 floor* 车间在制库位、非 Non-Nettable —— 判定见
    csi_service.is_usable_source_loc。返回 None 时不写库位（保留空），
    由人工确认，绝不回落到车间库位。
    """
    if not part_number or not lot_no:
        return None
    try:
        loc = CSIClient(siteref or '410').get_lot_location(part_number, lot_no)
        loc = (loc or '').strip()
        if not loc:
            logger.warning(
                '批次维护：Lot 无可用源库位（floor*/Non-Nettable 已排除，不写入库位）'
                ' item=%s lot=%s siteref=%s', part_number, lot_no, siteref
            )
            return None
        return loc
    except Exception as e:
        logger.warning('批次维护：查询 Lot 库位失败 item=%s lot=%s siteref=%s: %s',
                       part_number, lot_no, siteref, e)
        return None


def _lots_payload(cursor, request_id, item_id, item):
    """读取某明细行的批次列表并计算合计/缺量提示"""
    cursor.execute(
        "SELECT id, lot_no, qty, loc FROM kr_request_item_lot "
        "WHERE request_id = %s AND item_id = %s AND lot_no IS NOT NULL ORDER BY id",
        (request_id, item_id)
    )
    rows = cursor.fetchall()
    data = [{'id': r['id'], 'lot_no': r['lot_no'], 'qty': float(r['qty']),
             'loc': r.get('loc')} for r in rows]
    total_qty = round(sum(r['qty'] for r in data), 4)
    item_quantity = float(item['quantity'] or 0)
    return {
        'success': True,
        'data': data,
        'total_qty': total_qty,
        'item_quantity': item_quantity,
        # 数量合计不足仅提示，不阻断保存
        'short': total_qty < item_quantity,
    }


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/lots', methods=['GET'])
def list_item_lots(request_id, item_id):
    """查询明细行批次分配列表"""
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        req, item, err = _check_request_item(cursor, request_id, item_id, user)
        if err:
            cursor.close()
            return err[0], err[1]
        payload = _lots_payload(cursor, request_id, item_id, item)
        cursor.close()
    return jsonify(payload)


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/lots', methods=['POST'])
def create_item_lot(request_id, item_id):
    """新增一条批次分配"""
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    data = request.get_json() or {}
    lot_no, qty, bad = _parse_lot_payload(data)
    if bad:
        return bad, 400
    # Lot 所在库位：请求可显式传；未传则由 CSI 兜底
    loc = str(data.get('loc') or '').strip() or None

    with get_db_connection() as db:
        cursor = db.cursor()
        req, item, err = _check_request_item(cursor, request_id, item_id, user)
        if err:
            cursor.close()
            return err[0], err[1]

        err_ro = _completed_lot_readonly(req)
        if err_ro:
            cursor.close()
            return err_ro, 400

        if not loc:
            loc = _resolve_lot_loc(req['siteref'], item['part_number'], lot_no)

        cursor.execute(
            "INSERT INTO kr_request_item_lot (request_id, item_id, lot_no, qty, siteref, loc) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (request_id, item_id, lot_no, qty, req['siteref'], loc)
        )
        new_id = cursor.lastrowid
        add_log(cursor, request_id, user['username'], 'ITEM_LOT_ADD',
                f"明细行 {item_id} 批次 {lot_no} 数量 {qty}", request.remote_addr)
        db.commit()

        payload = _lots_payload(cursor, request_id, item_id, item)
        cursor.close()
    payload['message'] = '批次已添加'
    payload['id'] = new_id
    return jsonify(payload)


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/lots/<int:lot_id>',
                    methods=['PUT'])
def update_item_lot(request_id, item_id, lot_id):
    """修改一条批次分配（批号/数量均可选）"""
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    data = request.get_json() or {}
    lot_no, qty, bad = _parse_lot_payload(data)
    if bad:
        return bad, 400
    # loc：可显式传（空串=清空）；未传且批号非空时自动补查
    has_loc = data.get('loc') is not None
    loc_new = (str(data.get('loc')).strip() or None) if has_loc else None

    with get_db_connection() as db:
        cursor = db.cursor()
        req, item, err = _check_request_item(cursor, request_id, item_id, user)
        if err:
            cursor.close()
            return err[0], err[1]

        err_ro = _completed_lot_readonly(req)
        if err_ro:
            cursor.close()
            return err_ro, 400

        cursor.execute(
            "SELECT id, lot_no, loc FROM kr_request_item_lot "
            "WHERE id = %s AND request_id = %s AND item_id = %s",
            (lot_id, request_id, item_id)
        )
        lot_row = cursor.fetchone()
        if not lot_row:
            cursor.close()
            return jsonify({'success': False, 'message': '批次记录不存在'}), 404

        if not has_loc:
            old_lot = (lot_row.get('lot_no') or '').strip() or None
            lot_changed = lot_no != old_lot
            if lot_no and (lot_changed or not (lot_row.get('loc') or '').strip()):
                loc_new = _resolve_lot_loc(req['siteref'], item['part_number'], lot_no)

        cursor.execute(
            "UPDATE kr_request_item_lot SET lot_no = %s, qty = %s, loc = %s "
            "WHERE id = %s AND request_id = %s AND item_id = %s",
            (lot_no, qty, loc_new, lot_id, request_id, item_id)
        )

        add_log(cursor, request_id, user['username'], 'ITEM_LOT_EDIT',
                f"明细行 {item_id} 批次 #{lot_id} 改为 {lot_no} 数量 {qty}",
                request.remote_addr)
        db.commit()

        payload = _lots_payload(cursor, request_id, item_id, item)
        cursor.close()
    payload['message'] = '批次已更新'
    return jsonify(payload)


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/lots/<int:lot_id>',
                    methods=['DELETE'])
def delete_item_lot(request_id, item_id, lot_id):
    """删除一条批次分配"""
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        req, item, err = _check_request_item(cursor, request_id, item_id, user)
        if err:
            cursor.close()
            return err[0], err[1]

        err_ro = _completed_lot_readonly(req)
        if err_ro:
            cursor.close()
            return err_ro, 400

        cursor.execute(
            "SELECT lot_no, qty FROM kr_request_item_lot "
            "WHERE id = %s AND request_id = %s AND item_id = %s",
            (lot_id, request_id, item_id)
        )
        row = cursor.fetchone()
        if not row:
            cursor.close()
            return jsonify({'success': False, 'message': '批次记录不存在'}), 404

        cursor.execute(
            "DELETE FROM kr_request_item_lot "
            "WHERE id = %s AND request_id = %s AND item_id = %s",
            (lot_id, request_id, item_id)
        )
        add_log(cursor, request_id, user['username'], 'ITEM_LOT_DEL',
                f"明细行 {item_id} 删除批次 {row['lot_no']} 数量 {row['qty']}",
                request.remote_addr)
        db.commit()

        payload = _lots_payload(cursor, request_id, item_id, item)
        cursor.close()
    payload['message'] = '批次已删除'
    return jsonify(payload)


# ========== 非 lot 跟踪物料：实际发放维护（库位 + 数量） ==========
# 复用 kr_request_item_lot 存一行 lot_no=NULL, loc=所选库位, qty=发放数量；
# 完成备料时 csi_interface._lot_rows 将其生成 sl-qty-move（lot=NULL，
# from_location=所选库位 → Floor-Core）。

NON_LOT_MAX_QTY = 9999999999.99


def _parse_dispatch_payload(data):
    """校验库位/发放数量，返回 (loc, qty, err_msg)。"""
    loc = str(data.get('loc') or '').strip()
    if not loc:
        return None, None, ('请选择发放库位' if not is_en() else 'Please select a location')
    if len(loc) > 128:
        return None, None, ('库位长度不能超过 128 个字符' if not is_en() else 'Location is too long')
    if not is_usable_source_loc(loc):
        return None, None, (
            f'库位 {loc} 不可作为发放源库位（车间在制/非净值库位）' if not is_en()
            else f'Location {loc} cannot be used as dispatch source'
        )

    raw_qty = data.get('qty')
    if raw_qty is None or str(raw_qty).strip() == '':
        return None, None, ('发放数量不能为空' if not is_en() else 'Quantity is required')
    try:
        qty = float(raw_qty)
    except (TypeError, ValueError):
        return None, None, ('发放数量必须为数字' if not is_en() else 'Quantity must be a number')
    if qty <= 0:
        return None, None, ('发放数量必须大于 0' if not is_en() else 'Quantity must be greater than 0')
    if qty > NON_LOT_MAX_QTY:
        return None, None, ('发放数量超出允许范围' if not is_en() else 'Quantity out of range')
    return loc, round(qty, 4), None


def _dispatch_row_dict(row):
    return {
        'id': row['id'],
        'loc': row.get('loc'),
        'qty': float(row['qty']) if row.get('qty') is not None else None,
    }


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/non-lot-dispatch',
                   methods=['GET'])
def get_non_lot_dispatch(request_id, item_id):
    """查询明细行的 lot 跟踪标记 + 已维护的实际发放（库位/数量）。"""
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    with get_db_connection() as db:
        cursor = db.cursor()
        req, item, err = _check_request_item(cursor, request_id, item_id, user)
        if err:
            cursor.close()
            return err[0], err[1]
        try:
            tracked = CSIClient(
                siteref=str(req.get('siteref') or '').strip() or '310'
            ).is_lot_tracked(item['part_number'])
        except Exception:  # noqa: BLE001 - 判定失败按未知处理（前端保持批次维护入口）
            tracked = None
        cursor.execute(
            "SELECT id, qty, loc FROM kr_request_item_lot "
            "WHERE request_id = %s AND item_id = %s AND lot_no IS NULL ORDER BY id",
            (request_id, item_id)
        )
        rows = cursor.fetchall() or []
        cursor.close()

    data = _dispatch_row_dict(rows[0]) if rows else None
    return jsonify({'success': True, 'lot_tracked': tracked, 'data': data})


@warehouse_bp.route('/api/requests/<int:request_id>/items/<int:item_id>/non-lot-dispatch',
                   methods=['POST'])
def save_non_lot_dispatch(request_id, item_id):
    """非 lot 跟踪物料维护实际发放：所选库位 + 发放数量（upsert 一行 lot_no=NULL）。"""
    user, err_resp, err_code = check_warehouse_or_admin()
    if err_resp:
        return err_resp, err_code

    data = request.get_json(silent=True) or {}
    loc, qty, err_msg = _parse_dispatch_payload(data)
    if err_msg:
        return jsonify({'success': False, 'message': err_msg}), 400

    with get_db_connection() as db:
        cursor = db.cursor()
        req, item, err = _check_request_item(cursor, request_id, item_id, user)
        if err:
            cursor.close()
            return err[0], err[1]

        err_ro = _completed_lot_readonly(req)
        if err_ro:
            cursor.close()
            return err_ro, 400

        part_number = item['part_number']
        siteref = str(req.get('siteref') or '').strip() or '310'
        if is_coil_part(part_number, siteref):
            cursor.close()
            return jsonify({'success': False, 'message': (
                f'物料 {part_number} 为 A/B 卷标物料，请维护卷标' if not is_en()
                else f'{part_number} is an A/B coil material, please maintain coils'
            )}), 400

        client = CSIClient(siteref=siteref)
        try:
            tracked = client.is_lot_tracked(part_number)
        except Exception:  # noqa: BLE001
            tracked = None
        if tracked is True:
            cursor.close()
            return jsonify({'success': False, 'message': (
                f'物料 {part_number} 为批次(Lot)跟踪物料，请使用批次维护' if not is_en()
                else f'{part_number} is lot-tracked, please use lot maintenance'
            )}), 400
        if tracked is not False:
            cursor.close()
            return jsonify({'success': False, 'message': (
                f'无法确认物料 {part_number} 是否批次跟踪（CSI 查询失败），请稍后重试' if not is_en()
                else f'Unable to confirm lot tracking for {part_number} (CSI query failed)'
            )}), 400

        # 发放数量不得超过该库位可用库存（CSI SLItemLocs，口径同 /api/validate/part-stock）
        try:
            inventory = client.get_inventory(part_number) or []
        except Exception:  # noqa: BLE001
            inventory = []
        avail = 0.0
        for inv in inventory:
            inv_loc = str(inv.get('Loc') or '').strip()
            if inv_loc.lower() != loc.lower() or not is_usable_source_loc(inv_loc):
                continue
            try:
                avail += float(inv.get('QtyOnHand') or 0)
            except (TypeError, ValueError):
                pass
        avail = round(avail, 4)
        if avail <= 0:
            cursor.close()
            return jsonify({'success': False, 'message': (
                f'库位 {loc} 无可用库存（物料 {part_number}）' if not is_en()
                else f'Location {loc} has no available stock for {part_number}'
            )}), 400
        if qty > avail + 1e-9:
            cursor.close()
            return jsonify({'success': False, 'message': (
                f'发放数量 {_fmt_qty(qty)} 超过库位 {loc} 可用库存 {_fmt_qty(avail)}' if not is_en()
                else f'Quantity {_fmt_qty(qty)} exceeds available stock {_fmt_qty(avail)} at {loc}'
            )}), 400

        cursor.execute(
            "SELECT id FROM kr_request_item_lot "
            "WHERE request_id = %s AND item_id = %s AND lot_no IS NULL ORDER BY id",
            (request_id, item_id)
        )
        existing = cursor.fetchall() or []
        if existing:
            dispatch_id = existing[0]['id']
            cursor.execute(
                "UPDATE kr_request_item_lot SET qty = %s, loc = %s, siteref = %s "
                "WHERE id = %s",
                (qty, loc, req.get('siteref'), dispatch_id)
            )
        else:
            cursor.execute(
                "INSERT INTO kr_request_item_lot (request_id, item_id, lot_no, qty, siteref, loc) "
                "VALUES (%s, %s, NULL, %s, %s, %s)",
                (request_id, item_id, qty, req.get('siteref'), loc)
            )
            dispatch_id = cursor.lastrowid

        add_log(cursor, request_id, user['username'], 'NON_LOT_DISPATCH',
                f"明细行 {item_id} 非 lot 物料实际发放：库位 {loc} 数量 {_fmt_qty(qty)}",
                request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({
        'success': True,
        'id': dispatch_id,
        'data': {'id': dispatch_id, 'loc': loc, 'qty': qty},
        'message': '实际发放已保存' if not is_en() else 'Dispatch saved',
    })


@warehouse_bp.route('/api/requests/pending', methods=['GET'])
def pending_requests():
    """查询未完成单据（仓库用）"""
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401

    status = request.args.get('status')
    job_order = request.args.get('job_order')
    page = int(request.args.get('page', 1))
    size = int(request.args.get('size', 20))

    wb = WhereBuilder(["r.is_deleted = 0", "r.status NOT IN ('completed', 'rejected')"])

    # 站点过滤
    site_filter, site_params = get_site_filter(user)
    if site_filter:
        wb.add(f"r.{site_filter}", *site_params)

    if status:
        wb.add("r.status = %s", status)
    if job_order:
        wb.add("EXISTS (SELECT 1 FROM kr_request_item WHERE request_id = r.id AND job_order LIKE %s)", f"%{job_order}%")

    where_clause, params = wb.build()

    with get_db_connection() as db:
        cursor = db.cursor()

        cursor.execute(f"SELECT COUNT(*) as total FROM kr_material_request r WHERE {where_clause}", params)
        total = cursor.fetchone()['total']

        offset = (page - 1) * size
        cursor.execute(
            f"""SELECT r.*,
                (SELECT COUNT(*) FROM kr_request_item WHERE request_id = r.id) as item_count,
                (SELECT job_order FROM kr_request_item WHERE request_id = r.id ORDER BY id LIMIT 1) as primary_job_order
                FROM kr_material_request r 
                WHERE {where_clause} 
                ORDER BY r.request_time DESC LIMIT %s OFFSET %s""",
            params + [size, offset]
        )
        rows = cursor.fetchall()
        cursor.close()

    STATUS_LABELS = {
        'rejected': '已驳回',
        'pending_prep': '待备料', 'prepping': '备料中',
        'short': '缺料', 'ready_pickup': '待取料', 'completed': '已完成'
    }
    result = []
    for row in rows:
        r = dict(row)
        r['status_label'] = STATUS_LABELS.get(row['status'], row['status'])
        result.append(r)

    return jsonify({
        'success': True,
        'data': result,
        'total': total,
        'page': page,
        'size': size,
        'total_pages': (total + size - 1) // size
    })
