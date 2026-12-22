from flask import Blueprint, request, jsonify, session
from datetime import datetime, timedelta
import secrets
from app.models import get_db_connection, get_site_filter, STATUS_LABELS

approval_bp = Blueprint('approval', __name__)


def add_log(cursor, request_id, operator, action, detail, ip):
    cursor.execute(
        "INSERT INTO kr_operation_log (request_id, operator, action, detail, ip_address, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (request_id, operator, action, detail, ip, datetime.now())
    )


def validate_site_match(request_row, user):
    """校验站点匹配"""
    site_filter, site_params = get_site_filter(user)
    if site_filter:
        if request_row['siteref'] != site_params[0]:
            return jsonify({'success': False, 'message': '无权操作其他站点的单据'}), 403
    return None


@approval_bp.route('/api/requests/<int:request_id>/approve', methods=['POST'])
def approve_request(request_id):
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    if user['role'] not in ('supervisor', 'admin'):
        return jsonify({'success': False, 'message': '权限不足'}), 403

    data = request.get_json() or {}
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

        if req['status'] != 'pending_approval':
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不允许审批'}), 400

        now = datetime.now()
        cursor.execute(
            "UPDATE kr_material_request SET status = 'pending_prep', supervisor = %s, "
            "approve_time = %s, approve_comment = %s WHERE id = %s",
            (user['username'], now, data.get('comment', ''), request_id)
        )
        add_log(cursor, request_id, user['username'], 'APPROVE',
                f"审批通过: {data.get('comment', '')}", request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '审批通过'})


@approval_bp.route('/api/requests/<int:request_id>/reject', methods=['POST'])
def reject_request(request_id):
    user = session.get('user')
    if not user:
        return jsonify({'success': False, 'message': '未登录'}), 401
    if user['role'] not in ('supervisor', 'admin'):
        return jsonify({'success': False, 'message': '权限不足'}), 403

    data = request.get_json() or {}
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

        if req['status'] != 'pending_approval':
            cursor.close()
            return jsonify({'success': False, 'message': '当前状态不允许驳回'}), 400

        if not data.get('comment'):
            cursor.close()
            return jsonify({'success': False, 'message': '驳回时必须填写批注意见'}), 400

        now = datetime.now()
        cursor.execute(
            "UPDATE kr_material_request SET status = 'rejected', supervisor = %s, "
            "approve_time = %s, approve_comment = %s WHERE id = %s",
            (user['username'], now, data['comment'], request_id)
        )
        add_log(cursor, request_id, user['username'], 'REJECT',
                f"驳回: {data['comment']}", request.remote_addr)
        db.commit()
        cursor.close()

    return jsonify({'success': True, 'message': '已驳回'})


def _attach_reason_names(cursor, items):
    """特殊领用明细：按 reason_code 批量补 reason_name（领用原因中文名，缺失时回落 code）。"""
    codes = sorted({it.get('reason_code') for it in (items or []) if it.get('reason_code')})
    if not codes:
        return
    ph = ','.join(['%s'] * len(codes))
    cursor.execute(
        f"SELECT code, name_zh FROM kr_special_reason WHERE code IN ({ph})", codes
    )
    name_map = {r['code']: r['name_zh'] for r in (cursor.fetchall() or [])}
    for it in items:
        code = it.get('reason_code')
        if code:
            it['reason_name'] = name_map.get(code, code)


@approval_bp.route('/api/approve/token/<token>', methods=['GET'])
def get_approval_by_token(token):
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT t.*, r.* FROM kr_approval_token t "
            "JOIN kr_material_request r ON t.request_id = r.id "
            "WHERE t.token = %s AND t.is_used = 0 AND t.expires_at > NOW()",
            (token,)
        )
        row = cursor.fetchone()
        if row:
            # 明细
            cursor.execute(
                "SELECT * FROM kr_request_item WHERE request_id = %s ORDER BY id",
                (row['request_id'],)
            )
            items = cursor.fetchall()
            cursor.close()
            result = dict(row)
            result['status_label'] = STATUS_LABELS.get(row['status'], row['status'])
            result['items'] = items
            result['item_count'] = len(items)
            return jsonify({'success': True, 'request': result})

        # 特殊领用：3 级并行审批令牌（kr_request_approval.token）
        cursor.execute("SELECT * FROM kr_request_approval WHERE token = %s", (token,))
        appr = cursor.fetchone()
        if not appr:
            cursor.close()
            return jsonify({'success': False, 'message': '令牌无效或已过期'}), 404

        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (appr['request_id'],)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        cursor.execute(
            "SELECT * FROM kr_request_item WHERE request_id = %s ORDER BY id",
            (req['id'],)
        )
        items = cursor.fetchall() or []
        _attach_reason_names(cursor, items)
        cursor.close()

    result = dict(req)
    result['status_label'] = STATUS_LABELS.get(req['status'], req['status'])
    result['items'] = items
    result['item_count'] = len(items)
    total_amount = 0.0
    for it in items:
        if it.get('total_amount'):
            total_amount += float(it['total_amount'])
    result['total_amount'] = round(total_amount, 2)
    # 当前令牌对应审批行（不暴露 token 本身）
    result['approval'] = {
        'id': appr.get('id'),
        'role_code': appr.get('role_code'),
        'role_name': appr.get('role_name'),
        'approver_name': appr.get('approver_name'),
        'ad_account': appr.get('ad_account'),
        'status': appr.get('status'),
        'approve_time': appr.get('approve_time'),
        'comment': appr.get('comment'),
    }
    result['already_processed'] = appr.get('status') != 'pending'
    result['can_action'] = (req.get('status') == 'pending_approval'
                            and appr.get('status') == 'pending')
    return jsonify({'success': True, 'request': result, 'mode': 'special'})


@approval_bp.route('/api/approve/token/<token>/action', methods=['POST'])
def token_approve_action(token):
    data = request.get_json() or {}
    action = data.get('action')
    comment = data.get('comment', '')

    if action not in ('approve', 'reject'):
        return jsonify({'success': False, 'message': '无效操作'}), 400

    if action == 'reject' and not comment:
        return jsonify({'success': False, 'message': '驳回时必须填写批注意见'}), 400

    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "SELECT t.*, r.status as req_status, r.siteref FROM kr_approval_token t "
            "JOIN kr_material_request r ON t.request_id = r.id "
            "WHERE t.token = %s AND t.is_used = 0 AND t.expires_at > NOW()",
            (token,)
        )
        row = cursor.fetchone()
        if row:
            if row['req_status'] != 'pending_approval':
                cursor.close()
                return jsonify({'success': False, 'message': '单据状态已变更，不能操作'}), 400

            now = datetime.now()
            request_id = row['request_id']
            supervisor = row['supervisor']

            # 标记令牌已使用
            cursor.execute("UPDATE kr_approval_token SET is_used = 1 WHERE token = %s", (token,))

            if action == 'approve':
                cursor.execute(
                    "UPDATE kr_material_request SET status = 'pending_prep', supervisor = %s, "
                    "approve_time = %s, approve_comment = %s WHERE id = %s",
                    (supervisor, now, comment, request_id)
                )
                add_log(cursor, request_id, supervisor, 'APPROVE', f"邮件审批通过: {comment}", '0.0.0.0')
            else:
                cursor.execute(
                    "UPDATE kr_material_request SET status = 'rejected', supervisor = %s, "
                    "approve_time = %s, approve_comment = %s WHERE id = %s",
                    (supervisor, now, comment, request_id)
                )
                add_log(cursor, request_id, supervisor, 'REJECT', f"邮件审批驳回: {comment}", '0.0.0.0')

            db.commit()
            cursor.close()
            return jsonify({'success': True, 'message': '操作成功'})

        # ---- 特殊领用：3 级并行审批（kr_request_approval.token） ----
        cursor.execute("SELECT * FROM kr_request_approval WHERE token = %s", (token,))
        appr = cursor.fetchone()
        if not appr:
            cursor.close()
            return jsonify({'success': False, 'message': '令牌无效或已过期'}), 404

        cursor.execute(
            "SELECT * FROM kr_material_request WHERE id = %s AND is_deleted = 0",
            (appr['request_id'],)
        )
        req = cursor.fetchone()
        if not req:
            cursor.close()
            return jsonify({'success': False, 'message': '单据不存在'}), 404

        # 幂等：该审批行已处理过 → 返回「已审批」
        if appr['status'] != 'pending':
            cursor.close()
            return jsonify({
                'success': True, 'already_processed': True,
                'approval_status': appr['status'],
                'message': '该审批已处理（已审批），无需重复操作',
            })

        if req['status'] != 'pending_approval':
            cursor.close()
            label = STATUS_LABELS.get(req['status'], req['status'])
            return jsonify({
                'success': False,
                'message': f'单据当前状态为「{label}」，无需再审批',
            }), 400

        now = datetime.now()
        new_status = 'approved' if action == 'approve' else 'rejected'
        # 条件更新占位（并发重复点击时只有一个请求能抢到）
        cursor.execute(
            "UPDATE kr_request_approval SET status = %s, approve_time = %s, "
            "comment = %s, updated_at = %s WHERE id = %s AND status = 'pending'",
            (new_status, now, (comment or None), now, appr['id'])
        )
        if cursor.rowcount == 0:
            cursor.close()
            return jsonify({
                'success': True, 'already_processed': True,
                'message': '该审批已处理（已审批），无需重复操作',
            })

        request_id = req['id']
        role_name = appr['role_name']
        approver_name = appr['approver_name']
        operator = f"{approver_name}({role_name})"

        if action == 'approve':
            cursor.execute(
                "SELECT role_code, status FROM kr_request_approval WHERE request_id = %s",
                (request_id,)
            )
            rows = cursor.fetchall() or []
            pending = [r for r in rows if r.get('status') == 'pending']
            if pending:
                add_log(cursor, request_id, operator, 'APPROVE',
                        f"特殊领用并行审批通过[{role_name}]: {comment}", '0.0.0.0')
                db.commit()
                cursor.close()
                return jsonify({
                    'success': True, 'all_approved': False, 'pending_count': len(pending),
                    'message': f'{role_name}已通过，还需 {len(pending)} 位审批人处理',
                })

            # 3 级全部同意 → 进入看板（待备料）
            cursor.execute(
                "UPDATE kr_material_request SET status = 'pending_prep', approve_time = %s "
                "WHERE id = %s AND status = 'pending_approval'",
                (now, request_id)
            )
            add_log(cursor, request_id, operator, 'APPROVE',
                    f"特殊领用并行审批通过[{role_name}]，3 级全部同意，转入待备料: {comment}", '0.0.0.0')
            db.commit()
            cursor.close()
            return jsonify({
                'success': True, 'all_approved': True, 'pending_count': 0,
                'message': '审批通过，3 级审批全部完成，单据已进入待备料',
            })

        # 驳回：整单 rejected，其余审批行保持 pending
        reject_comment = f'{role_name}({approver_name}) 驳回: {comment}'
        cursor.execute(
            "UPDATE kr_material_request SET status = 'rejected', approve_time = %s, "
            "approve_comment = %s, reject_reason = %s WHERE id = %s",
            (now, reject_comment[:500], comment[:256], request_id)
        )
        add_log(cursor, request_id, operator, 'REJECT',
                f"特殊领用并行审批驳回[{role_name}]: {comment}", '0.0.0.0')
        db.commit()
        cursor.close()
        return jsonify({'success': True, 'all_approved': False, 'message': '已驳回，单据状态更新为已驳回'})



def generate_approval_token(request_id, supervisor):
    """生成邮件审批令牌（供 email_service 调用）"""
    token = secrets.token_urlsafe(48)
    now = datetime.now()
    expires = now + timedelta(hours=72)  # 72小时有效
    with get_db_connection() as db:
        cursor = db.cursor()
        cursor.execute(
            "INSERT INTO kr_approval_token (request_id, token, supervisor, expires_at) "
            "VALUES (%s, %s, %s, %s)",
            (request_id, token, supervisor, expires)
        )
        db.commit()
        cursor.close()
    return token
