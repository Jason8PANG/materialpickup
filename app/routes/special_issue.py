"""特殊领用物料申请（special_issue）路由：

  - GET  /api/special-reasons                  领用原因下拉（登录可用）
  - POST /api/requests/special                 创建特殊领用申请（3 级并行审批 + AD 查人 + 邮件）
  - GET/POST/PUT/DELETE /api/admin/special-reasons[/<id>]  领用原因字典 CRUD（admin）
  - GET/POST/PUT/DELETE /api/admin/reason-codes[/<id>]     Infor Reason Code CRUD（admin）
"""
import re
from datetime import datetime

from flask import Blueprint, request, jsonify, session

from app.models import get_db_connection
from app.utils.normalize import norm_part
from app.services.special_issue_service import (
    REQUEST_TYPE_SPECIAL, REQUEST_TYPE_SPECIAL_RETURN, APPROVAL_ROLES,
    resolve_approvers, generate_approval_token,
)
from app.services.email_service import send_special_approval_email

special_bp = Blueprint('special_issue', __name__)

_REASON_CODE_RE = re.compile(r'^[a-z0-9_]{1,32}$')
_INFOR_CODE_RE = re.compile(r'^[A-Z0-9_]{1,16}$')


def _admin_guard():
    user = session.get('user')
    if not user:
        return None, (jsonify({'success': False, 'message': '未登录'}), 401)
    if user.get('role') != 'admin':
        return None, (jsonify({'success': False, 'message': '权限不足'}), 403)
    return user, None


def _to_float(v):
    if v is None or v == '':
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _to_bool_int(v):
    if isinstance(v, str):
        return 1 if v.strip().lower() in ('1', 'true', 'yes', 'on') else 0
    return 1 if v else 0


# ============================================================
#  领用原因下拉（申请表用）
# ============================================================
@special_bp.route('/api/special-reasons', methods=['GET'])
def list_special_reasons_for_form():
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT id, code, name_zh, name_en, sort_no FROM kr_special_reason "
            "WHERE enabled = 1 ORDER BY sort_no, id"
        )
        rows = cursor.fetchall() or []
        cursor.close()
    return jsonify({'success': True, 'data': rows})


# ============================================================
#  Reason Code 下拉（仓库备料完成弹窗用，只列 enabled=1）
# ============================================================
@special_bp.route('/api/reason-codes', methods=['GET'])
def list_reason_codes_for_prep():
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT id, code, description, inventory_adjustment, unit_code_1 "
            "FROM kr_reason_code WHERE enabled = 1 ORDER BY sort_no, code"
        )
        rows = cursor.fetchall() or []
        cursor.close()
    return jsonify({'success': True, 'data': rows})


# ============================================================
#  创建特殊领用 / 特殊退库申请 → 3 级并行审批（邮件令牌）
# ============================================================
def _create_special_request_impl(request_type):
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    if user.get('role') not in ('requester', 'admin'):
        return jsonify({'success': False, 'message': '权限不足'}), 403

    is_return = request_type == REQUEST_TYPE_SPECIAL_RETURN
    reason_label = '退库原因' if is_return else '领用原因'
    type_label = '特殊领用物料退库申请' if is_return else '特殊领用物料申请'

    data = request.get_json(silent=True) or {}
    items = data.get('items')
    if not isinstance(items, list) or not items:
        return jsonify({'success': False, 'message': '请至少添加一行物料明细'}), 400

    siteref = str(user.get('siteref') or '').strip()
    if not siteref:
        return jsonify({'success': False, 'message': '站点信息缺失'}), 400

    # 1. 明细基础校验
    clean_items = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            return jsonify({'success': False, 'message': f'第{i + 1}行明细格式无效'}), 400
        pn = norm_part(it.get('part_number') or '')
        if not pn:
            return jsonify({'success': False, 'message': f'第{i + 1}行缺少 Part Number'}), 400
        qty = _to_float(it.get('quantity'))
        if qty is None or qty <= 0:
            return jsonify({'success': False, 'message': f'第{i + 1}行数量必须大于 0'}), 400
        qty = round(qty, 4)
        reason_code = str(it.get('reason_code') or '').strip()
        if not reason_code:
            return jsonify({'success': False, 'message': f'第{i + 1}行请选择{reason_label}'}), 400
        price = _to_float(it.get('price'))
        stock_qty = _to_float(it.get('stock_qty'))
        stock_loc = str(it.get('stock_loc') or '').strip()[:128] or None
        total = round(qty * price, 2) if price is not None else None
        clean_items.append({
            'part_number': pn,
            'quantity': qty,
            'price': price,
            'total_amount': total,
            'stock_qty': stock_qty,
            'stock_loc': stock_loc,
            'reason_code': reason_code,
        })

    # 2. 三个审批人：AD 查人（输入名字 → 账号 + 邮箱；查不到 400 明确指出角色）
    from app.services.ad_service import search_ad_users
    resolved, errors = resolve_approvers(data.get('approvers'), search_ad_users)
    if errors:
        # 前端 toast 为纯文本，用中文分号拼接多个角色的错误
        return jsonify({'success': False, 'message': '；'.join(errors)}), 400

    remark = str(data.get('remark') or '').strip()
    is_urgent = _to_bool_int(data.get('is_urgent', 0))

    # 3. 入库（主表 pending_approval + 明细 reason_code + 3 行审批）
    now = datetime.now()
    try:
        with get_db_connection() as db:
            cursor = db.cursor()

            # 原因合法性 + 名称
            cursor.execute("SELECT code, name_zh, enabled FROM kr_special_reason")
            reason_map = {r['code']: r for r in (cursor.fetchall() or [])}
            for i, it in enumerate(clean_items):
                r = reason_map.get(it['reason_code'])
                if not r or not int(r.get('enabled', 0)):
                    cursor.close()
                    return jsonify({
                        'success': False,
                        'message': f"第{i + 1}行{reason_label}无效: {it['reason_code']}",
                    }), 400
                it['reason_name'] = r['name_zh']

            cursor.execute(
                "INSERT INTO kr_material_request "
                "(siteref, request_type, is_urgent, requester, request_time, status, remark) "
                "VALUES (%s, %s, %s, %s, %s, 'pending_approval', %s)",
                (siteref, request_type, is_urgent, user['username'], now, remark)
            )
            request_id = cursor.lastrowid

            cursor.executemany(
                "INSERT INTO kr_request_item "
                "(request_id, job_order, part_number, quantity, price, total_amount, "
                " stock_qty, stock_loc, reason_code) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (request_id, None, it['part_number'], it['quantity'], it['price'],
                     it['total_amount'], it['stock_qty'], it['stock_loc'], it['reason_code'])
                    for it in clean_items
                ]
            )

            # 2.1 自动获取物料单位（CSI）写入 kr_request_item.unit，备料入队时作为 um
            try:
                from app.routes.coil import _get_unit_cached
                from concurrent.futures import ThreadPoolExecutor
                unique_parts = list(dict.fromkeys(it['part_number'] for it in clean_items))
                unit_map = {}
                with ThreadPoolExecutor(max_workers=8) as pool:
                    futures = {pool.submit(_get_unit_cached, siteref, p): p for p in unique_parts}
                    for fut in futures:
                        try:
                            unit_map[futures[fut]] = fut.result() or None
                        except Exception:
                            pass
                for p, u in unit_map.items():
                    if u:
                        cursor.execute(
                            "UPDATE kr_request_item SET unit = %s WHERE request_id = %s "
                            "AND part_number = %s AND (unit IS NULL OR unit = '')",
                            (u, request_id, p)
                        )
            except Exception as e:
                # 单位获取失败不阻断申请创建
                print(f"[SPECIAL] 发起时获取单位失败: {e}")

            for a in resolved:
                a['token'] = generate_approval_token()
                cursor.execute(
                    "INSERT INTO kr_request_approval "
                    "(request_id, role_code, role_name, approver_name, ad_account, email, "
                    " status, token) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s)",
                    (request_id, a['role_code'], a['role_name'], a['approver_name'],
                     a['ad_account'], a['email'], a['token'])
                )

            summary = f"{clean_items[0]['part_number']} x {clean_items[0]['quantity']}"
            if len(clean_items) > 1:
                summary += f" 等{len(clean_items)}项"
            cursor.execute(
                "INSERT INTO kr_operation_log "
                "(request_id, operator, action, detail, ip_address, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (request_id, user['username'],
                 'SUBMIT_SPECIAL_RETURN' if is_return else 'SUBMIT_SPECIAL',
                 f"提交{type_label}: {summary}；审批人: "
                 + '、'.join(f"{a['role_name']}={a['approver_name']}" for a in resolved),
                 request.remote_addr, now)
            )
            db.commit()
            cursor.close()
    except Exception as e:
        return jsonify({'success': False, 'message': f'创建失败: {e}'}), 500

    # 4. 给 3 个审批人各发一封审批邮件（失败不影响已创建的单据）
    total_amount = round(sum((it['total_amount'] or 0) for it in clean_items), 2)
    request_info = {
        'request_id': request_id,
        'requester': user['username'],
        'request_time': now.strftime('%Y-%m-%d %H:%M:%S'),
        'siteref': siteref,
        'remark': remark,
        'request_type': request_type,
        'items': clean_items,
        'total_amount': total_amount,
    }
    mail_sent = 0
    for a in resolved:
        try:
            ok = send_special_approval_email(a, request_info)
            if ok:
                mail_sent += 1
        except Exception as e:  # noqa: BLE001 - 单封失败不影响其他审批人 / 已落库单据
            print(f"[SPECIAL] 审批邮件发送异常 {a.get('email')}: {e}")

    names = '、'.join(a['approver_name'] for a in resolved)
    return jsonify({
        'success': True,
        'id': request_id,
        'request_id': request_id,
        'request_type': request_type,
        'mail_sent': mail_sent,
        'message': f'{type_label}已提交（待审批），已通知审批人：{names}',
    })


@special_bp.route('/api/requests/special', methods=['POST'])
def create_special_request():
    return _create_special_request_impl(REQUEST_TYPE_SPECIAL)


@special_bp.route('/api/requests/special-return', methods=['POST'])
def create_special_return_request():
    return _create_special_request_impl(REQUEST_TYPE_SPECIAL_RETURN)


# ============================================================
#  领用原因字典 CRUD（admin）
# ============================================================
@special_bp.route('/api/admin/special-reasons', methods=['GET'])
def admin_list_special_reasons():
    _, err = _admin_guard()
    if err:
        return err
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT id, code, name_zh, name_en, sort_no, enabled, created_at, updated_at "
            "FROM kr_special_reason ORDER BY sort_no, id"
        )
        rows = cursor.fetchall() or []
        cursor.close()
    return jsonify({'success': True, 'data': rows})


@special_bp.route('/api/admin/special-reasons', methods=['POST'])
def admin_create_special_reason():
    _, err = _admin_guard()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    code = str(data.get('code') or '').strip().lower()
    name_zh = str(data.get('name_zh') or '').strip()
    name_en = str(data.get('name_en') or '').strip() or None
    sort_no = _to_int(data.get('sort_no'), 0)
    enabled = _to_bool_int(data.get('enabled', 1))

    if not _REASON_CODE_RE.match(code):
        return jsonify({'success': False, 'message': '编码只能为小写字母/数字/下划线（1-32位）'}), 400
    if not name_zh:
        return jsonify({'success': False, 'message': '中文名称不能为空'}), 400
    if len(name_zh) > 64 or (name_en and len(name_en) > 64):
        return jsonify({'success': False, 'message': '名称过长（最多 64 字符）'}), 400

    try:
        with get_db_connection() as db:
            cursor = db.cursor()
            cursor.execute(
                "INSERT INTO kr_special_reason (code, name_zh, name_en, sort_no, enabled) "
                "VALUES (%s, %s, %s, %s, %s)",
                (code, name_zh, name_en, sort_no, enabled)
            )
            db.commit()
            new_id = cursor.lastrowid
            cursor.close()
        return jsonify({'success': True, 'id': new_id, 'message': '新增成功'}), 201
    except Exception as e:
        msg = '编码已存在' if 'Duplicate' in str(e) else f'新增失败: {e}'
        return jsonify({'success': False, 'message': msg}), 400


@special_bp.route('/api/admin/special-reasons/<int:reason_id>', methods=['PUT'])
def admin_update_special_reason(reason_id):
    _, err = _admin_guard()
    if err:
        return err
    data = request.get_json(silent=True) or {}

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute("SELECT * FROM kr_special_reason WHERE id = %s", (reason_id,))
        existing = cursor.fetchone()
        if not existing:
            cursor.close()
            return jsonify({'success': False, 'message': '记录不存在'}), 404

        fields, params = [], []
        if 'code' in data:
            code = str(data.get('code') or '').strip().lower()
            if not _REASON_CODE_RE.match(code):
                cursor.close()
                return jsonify({'success': False, 'message': '编码只能为小写字母/数字/下划线（1-32位）'}), 400
            if code != existing['code']:
                cursor.execute(
                    "SELECT COUNT(*) AS c FROM kr_request_item WHERE reason_code = %s",
                    (existing['code'],)
                )
                if int(cursor.fetchone()['c']) > 0:
                    cursor.close()
                    return jsonify({'success': False, 'message': '该编码已被申请单引用，不能修改编码'}), 400
            fields.append("code = %s")
            params.append(code)
        if 'name_zh' in data:
            v = str(data.get('name_zh') or '').strip()
            if not v:
                cursor.close()
                return jsonify({'success': False, 'message': '中文名称不能为空'}), 400
            fields.append("name_zh = %s")
            params.append(v[:64])
        if 'name_en' in data:
            v = str(data.get('name_en') or '').strip() or None
            fields.append("name_en = %s")
            params.append(v[:64] if v else None)
        if 'sort_no' in data:
            fields.append("sort_no = %s")
            params.append(_to_int(data.get('sort_no'), 0))
        if 'enabled' in data:
            fields.append("enabled = %s")
            params.append(_to_bool_int(data.get('enabled')))

        if not fields:
            cursor.close()
            return jsonify({'success': False, 'message': '没有需要更新的字段'}), 400

        fields.append("updated_at = %s")
        params.append(datetime.now())
        params.append(reason_id)
        try:
            cursor.execute(
                f"UPDATE kr_special_reason SET {', '.join(fields)} WHERE id = %s", params
            )
            db.commit()
        except Exception as e:
            db.rollback()
            cursor.close()
            msg = '编码已存在' if 'Duplicate' in str(e) else f'更新失败: {e}'
            return jsonify({'success': False, 'message': msg}), 400
        cursor.close()
    return jsonify({'success': True, 'message': '更新成功'})


@special_bp.route('/api/admin/special-reasons/<int:reason_id>', methods=['DELETE'])
def admin_delete_special_reason(reason_id):
    _, err = _admin_guard()
    if err:
        return err
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute("SELECT * FROM kr_special_reason WHERE id = %s", (reason_id,))
        row = cursor.fetchone()
        if not row:
            cursor.close()
            return jsonify({'success': False, 'message': '记录不存在'}), 404
        cursor.execute(
            "SELECT COUNT(*) AS c FROM kr_request_item WHERE reason_code = %s",
            (row['code'],)
        )
        if int(cursor.fetchone()['c']) > 0:
            cursor.close()
            return jsonify({'success': False, 'message': '该原因已被申请单引用，不能删除（可改为停用）'}), 400
        cursor.execute("DELETE FROM kr_special_reason WHERE id = %s", (reason_id,))
        db.commit()
        cursor.close()
    return jsonify({'success': True, 'message': '删除成功'})


# ============================================================
#  Infor Reason Code CRUD（admin）
# ============================================================
@special_bp.route('/api/admin/reason-codes', methods=['GET'])
def admin_list_reason_codes():
    _, err = _admin_guard()
    if err:
        return err
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT id, code, description, inventory_adjustment, unit_code_1, sort_no, "
            "enabled, created_at, updated_at FROM kr_reason_code ORDER BY sort_no, code"
        )
        rows = cursor.fetchall() or []
        cursor.close()
    return jsonify({'success': True, 'data': rows})


@special_bp.route('/api/admin/reason-codes', methods=['POST'])
def admin_create_reason_code():
    _, err = _admin_guard()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    code = str(data.get('code') or '').strip().upper()
    description = str(data.get('description') or '').strip()
    inv_adj = str(data.get('inventory_adjustment') or '').strip()[:16] or None
    unit1 = str(data.get('unit_code_1') or '').strip()[:16] or None
    sort_no = _to_int(data.get('sort_no'), 0)
    enabled = _to_bool_int(data.get('enabled', 1))

    if not _INFOR_CODE_RE.match(code):
        return jsonify({'success': False, 'message': 'Code 只能为大写字母/数字/下划线（1-16位）'}), 400
    if not description:
        return jsonify({'success': False, 'message': 'Description 不能为空'}), 400
    if len(description) > 128:
        return jsonify({'success': False, 'message': 'Description 过长（最多 128 字符）'}), 400

    try:
        with get_db_connection() as db:
            cursor = db.cursor()
            cursor.execute(
                "INSERT INTO kr_reason_code "
                "(code, description, inventory_adjustment, unit_code_1, sort_no, enabled) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (code, description, inv_adj, unit1, sort_no, enabled)
            )
            db.commit()
            new_id = cursor.lastrowid
            cursor.close()
        return jsonify({'success': True, 'id': new_id, 'message': '新增成功'}), 201
    except Exception as e:
        msg = 'Code 已存在' if 'Duplicate' in str(e) else f'新增失败: {e}'
        return jsonify({'success': False, 'message': msg}), 400


@special_bp.route('/api/admin/reason-codes/<int:code_id>', methods=['PUT'])
def admin_update_reason_code(code_id):
    _, err = _admin_guard()
    if err:
        return err
    data = request.get_json(silent=True) or {}

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute("SELECT * FROM kr_reason_code WHERE id = %s", (code_id,))
        existing = cursor.fetchone()
        if not existing:
            cursor.close()
            return jsonify({'success': False, 'message': '记录不存在'}), 404

        fields, params = [], []
        if 'code' in data:
            code = str(data.get('code') or '').strip().upper()
            if not _INFOR_CODE_RE.match(code):
                cursor.close()
                return jsonify({'success': False, 'message': 'Code 只能为大写字母/数字/下划线（1-16位）'}), 400
            fields.append("code = %s")
            params.append(code)
        if 'description' in data:
            v = str(data.get('description') or '').strip()
            if not v:
                cursor.close()
                return jsonify({'success': False, 'message': 'Description 不能为空'}), 400
            fields.append("description = %s")
            params.append(v[:128])
        if 'inventory_adjustment' in data:
            fields.append("inventory_adjustment = %s")
            params.append(str(data.get('inventory_adjustment') or '').strip()[:16] or None)
        if 'unit_code_1' in data:
            fields.append("unit_code_1 = %s")
            params.append(str(data.get('unit_code_1') or '').strip()[:16] or None)
        if 'sort_no' in data:
            fields.append("sort_no = %s")
            params.append(_to_int(data.get('sort_no'), 0))
        if 'enabled' in data:
            fields.append("enabled = %s")
            params.append(_to_bool_int(data.get('enabled')))

        if not fields:
            cursor.close()
            return jsonify({'success': False, 'message': '没有需要更新的字段'}), 400

        fields.append("updated_at = %s")
        params.append(datetime.now())
        params.append(code_id)
        try:
            cursor.execute(
                f"UPDATE kr_reason_code SET {', '.join(fields)} WHERE id = %s", params
            )
            db.commit()
        except Exception as e:
            db.rollback()
            cursor.close()
            msg = 'Code 已存在' if 'Duplicate' in str(e) else f'更新失败: {e}'
            return jsonify({'success': False, 'message': msg}), 400
        cursor.close()
    return jsonify({'success': True, 'message': '更新成功'})


@special_bp.route('/api/admin/reason-codes/<int:code_id>', methods=['DELETE'])
def admin_delete_reason_code(code_id):
    _, err = _admin_guard()
    if err:
        return err
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute("SELECT * FROM kr_reason_code WHERE id = %s", (code_id,))
        if not cursor.fetchone():
            cursor.close()
            return jsonify({'success': False, 'message': '记录不存在'}), 404
        cursor.execute("DELETE FROM kr_reason_code WHERE id = %s", (code_id,))
        db.commit()
        cursor.close()
    return jsonify({'success': True, 'message': '删除成功'})
