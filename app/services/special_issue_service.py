"""特殊领用物料申请 - 业务常量与纯函数（3 级并行审批 + AD 查人）。

审批角色固定 3 个、任意顺序并行，全部通过 → 主单 pending_approval → pending_prep；
任意一人驳回 → 主单 rejected（其余审批行保持 pending 不动）。
"""
import secrets

# (role_code, role_name) 顺序即展示顺序
APPROVAL_ROLES = [
    ('manufacturing_supervisor', '制造主管'),
    ('planner', '计划员'),
    ('cost_accountant', '成本会计'),
]
APPROVAL_ROLE_NAMES = dict(APPROVAL_ROLES)

REQUEST_TYPE_SPECIAL = 'special_issue'

# 领用原因「其他」的 code（kr_special_reason 预置）
REASON_OTHER = 'other'

TOKEN_BYTES = 32          # token_urlsafe(32) → 43 字符（< VARCHAR(64)）


def generate_approval_token():
    """生成单行审批的邮件令牌。"""
    return secrets.token_urlsafe(TOKEN_BYTES)


def match_ad_user(results, name, account=None):
    """从 AD 查询结果里挑出与输入名字/账号对应的唯一用户。

    优先级：指定 account 精确匹配（忽略大小写）> display_name 精确匹配
            > account 精确匹配 > 唯一结果（仅 1 条时）。
    多条且无法精确命中 → None（要求申请人从候选中选择）。
    """
    if not results:
        return None
    name_l = str(name or '').strip().lower()
    acct_l = str(account or '').strip().lower()

    if acct_l:
        for r in results:
            if str(r.get('account') or '').lower() == acct_l:
                return r
        return None

    if name_l:
        exact = [r for r in results
                 if str(r.get('display_name') or '').strip().lower() == name_l]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            return None                     # 同名多人，要求从候选中选择
        exact_acct = [r for r in results
                      if str(r.get('account') or '').strip().lower() == name_l]
        if len(exact_acct) == 1:
            return exact_acct[0]
        if len(exact_acct) > 1:
            return None
    if len(results) == 1:
        return results[0]
    return None


def resolve_approvers(approvers, search_func):
    """解析并校验三个审批人（向 AD 查人拿账号 + 邮箱）。

    Args:
        approvers: {
            'manufacturing_supervisor': {'name': '张三', 'account': 'zhangsan'(可选)},
            'planner': ..., 'cost_accountant': ...
        }
        search_func: 可注入的 AD 查询函数 search_ad_users(q)

    Returns:
        (resolved, errors)
        resolved: [{role_code, role_name, approver_name, ad_account, email}]（按 APPROVAL_ROLES 顺序）
        errors:   [str]（如 '计划员（李四）在 AD 中未找到'）
    """
    approvers = approvers if isinstance(approvers, dict) else {}
    resolved = []
    errors = []
    for role_code, role_name in APPROVAL_ROLES:
        raw = approvers.get(role_code)
        if isinstance(raw, dict):
            name = str(raw.get('name') or '').strip()
            account = str(raw.get('account') or '').strip() or None
        else:
            name = str(raw or '').strip()
            account = None

        if not name:
            errors.append(f'{role_name}：请输入审批人姓名')
            continue

        try:
            results = search_func(name)
        except Exception as e:  # noqa: BLE001 - AD 异常转成明确错误信息
            logger_msg = f'AD 查询失败（{role_name} {name}）: {e}'
            errors.append(logger_msg)
            continue

        user = match_ad_user(results, name, account)
        if not user:
            if len(results) > 1 and not account:
                errors.append(f'{role_name}（{name}）在 AD 中匹配到多个用户，请从候选中选择')
            else:
                errors.append(f'{role_name}（{name}）在 AD 中未找到')
            continue

        email = str(user.get('email') or '').strip()
        if not email:
            errors.append(f'{role_name}（{name}）在 AD 中未配置邮箱（{user.get("account")}）')
            continue

        resolved.append({
            'role_code': role_code,
            'role_name': role_name,
            'approver_name': name,
            'ad_account': user.get('account'),
            'email': email,
        })
    return resolved, errors
