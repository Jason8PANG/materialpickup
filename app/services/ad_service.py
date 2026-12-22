"""AD / LDAP 用户查询服务（特殊领用申请审批人查人用）。

复用登录认证的 LDAP 连接配置（app.config.Config.LDAP_*，见 app/routes/auth.py）：
  - LDAP_URL / LDAP_BIND_DN / LDAP_BIND_CREDENTIALS / LDAP_BASE_DN

只读查询，按 cn / displayName / sAMAccountName 任一模糊匹配（AD 匹配默认大小写不敏感），
最多返回 20 条 [{display_name, account, email}]。LDAP 异常向上抛出，由路由转 500 明确提示。
"""
import logging

from ldap3 import Server, Connection, ALL, SUBTREE
from ldap3.utils.conv import escape_filter_chars

from app.config import Config

logger = logging.getLogger(__name__)

MAX_RESULTS = 20
SEARCH_ATTRS = ['displayName', 'sAMAccountName', 'mail', 'cn']


def build_search_filter(query):
    """按名字/账号模糊匹配（cn / displayName / sAMAccountName 任一命中）。"""
    esc = escape_filter_chars(str(query or '').strip())
    return (
        "(&(objectClass=user)(|(cn=*{q}*)(displayName=*{q}*)(sAMAccountName=*{q}*)))"
    ).format(q=esc)


def _attr(entry, name):
    """安全读取 ldap3 条目属性值（属性不存在/为空返回 ''）。"""
    try:
        attr = getattr(entry, name, None)
        if attr is None:
            return ''
        val = attr.value
        if val is None:
            return ''
        if isinstance(val, (list, tuple)):
            val = val[0] if val else ''
        return str(val).strip()
    except Exception:  # noqa: BLE001 - 单条属性解析失败不拖垮整个查询
        return ''


def search_ad_users(query, limit=MAX_RESULTS):
    """模糊查询 AD 用户；返回 [{display_name, account, email}]（按 account 去重，最多 limit 条）。"""
    q = str(query or '').strip()
    if not q:
        return []
    limit = max(1, min(int(limit or MAX_RESULTS), MAX_RESULTS))

    server = Server(Config.LDAP_URL, get_info=ALL, connect_timeout=5)
    conn = Connection(
        server,
        user=Config.LDAP_BIND_DN,
        password=Config.LDAP_BIND_CREDENTIALS,
        auto_bind=True,
        receive_timeout=10,
    )
    try:
        conn.search(
            search_base=Config.LDAP_BASE_DN,
            search_filter=build_search_filter(q),
            search_scope=SUBTREE,
            attributes=SEARCH_ATTRS,
            size_limit=limit,
        )
        users = []
        seen = set()
        for entry in conn.entries:
            account = _attr(entry, 'sAMAccountName')
            if not account:
                continue
            key = account.lower()
            if key in seen:
                continue
            seen.add(key)
            display_name = _attr(entry, 'displayName') or _attr(entry, 'cn') or account
            users.append({
                'display_name': display_name,
                'account': account,
                'email': _attr(entry, 'mail'),
            })
            if len(users) >= limit:
                break
        return users
    finally:
        try:
            conn.unbind()
        except Exception:  # noqa: BLE001
            pass
