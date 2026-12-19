"""
Infor CSI IDO API 轻量客户端
用于工单验证、物料验证和库存查询
"""
import os
import time
import threading
import httpx
import logging
from urllib.parse import urlencode
from app.config import Config

logger = logging.getLogger(__name__)

# clear_job_matl_backflush 的返回说明（同步器据 BF_MSG_CLEARED 判定「本次确实把 1 写成了 0」）
BF_MSG_CLEARED = 'Backflush 已置为 0'
BF_MSG_ALREADY_ZERO = 'Backflush 已为 0，无需修改'

# 所有 CSI / IDO 请求共用的 httpx 参数。
# trust_env=False：忽略 HTTP_PROXY/HTTPS_PROXY/NO_PROXY 等环境代理——
# 宝鼎/CSI 都是内网主机，被塞进本机代理（如已关闭的 127.0.0.1:58229）
# 会直接 ProxyError，整条链路不可用。verify=False 维持现状（内网自签证书）。
_HTTPX_KW = {'verify': False, 'trust_env': False}

# ---------------------------------------------------------------------- #
#  进程级 token 缓存（跨 CSIClient 实例共享）
#  背景：每次请求都新建 CSIClient，实例级缓存形同虚设，导致每个请求都走一次
#  OAuth2 password grant（实测 1-3 秒）。改为模块级缓存后只有首个请求付这笔开销。
#  key = (token_url, username, company)：company 参与 key，使不同 siteref 各持一份，
#  互不影响（token 本身是租户级，company 通过 X-Infor-MongooseConfig 头传递）。
# ---------------------------------------------------------------------- #
_TOKEN_CACHE: dict = {}
_TOKEN_LOCK = threading.Lock()
_TOKEN_REFRESH_MARGIN = 60  # 提前 60 秒视为过期，避免用到临界 token

# ---------------------------------------------------------------------- #
#  SLItems.LotTracked 进程级缓存（job-issue 判非批号跟踪物料用）
#  key = (siteref, item)，value = (is_tracked, fetched_at)。
#  只缓存成功结果（True/False）；None（查询失败/物料不存在）不入缓存，
#  避免 CSI 抖动一次就被固化成「不跟踪」，进而误清真实批次。
# ---------------------------------------------------------------------- #
_LOT_TRACKED_CACHE: dict = {}
_LOT_TRACKED_CACHE_MAX = 5000  # 超过上限直接清空（量小，不引入 LRU）

# ---------------------------------------------------------------------- #
#  SLJobMatls「物料是否属于该工单 BOM」进程级缓存（job-issue 入队前置校验用）
#  key = (siteref, job, suffix, item)，value = (is_bom_matl, fetched_at)。
#  只缓存「是/不是」结论；查询异常不入缓存（异常时调用方放行，不能固化误判）。
# ---------------------------------------------------------------------- #
# 是否把已关闭工单（JobStat='C'）的 BOM 也纳入校验。
# 默认关闭：只查 R/F/O，接口更快；若需对已关闭工单补料，设 CSI_JOB_MATL_INCLUDE_CLOSED=1。
_INCLUDE_CLOSED_JOBS = str(os.environ.get('CSI_JOB_MATL_INCLUDE_CLOSED', '0')).strip().lower() in ('1','true','yes','y')

_JOB_MATL_CACHE: dict = {}
_JOB_MATL_CACHE_MAX = 5000
_JOB_MATL_TTL_SECONDS = 300


def _clear_job_matl_cache() -> None:
    """清空工单 BOM 物料缓存（供测试使用）"""
    _JOB_MATL_CACHE.clear()


def _clear_lot_tracked_cache() -> None:
    """清空 LotTracked 缓存（供测试使用）"""
    _LOT_TRACKED_CACHE.clear()


def _clear_token_cache() -> None:
    """清空进程级 token 缓存（供测试使用）"""
    with _TOKEN_LOCK:
        _TOKEN_CACHE.clear()


def _to_bool(value) -> bool:
    """IDO 布尔字段统一判定：'1'/'0'/1/0/True/'true'/'Y' → bool"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'y', 'yes')
    return False


def is_usable_source_loc(loc, non_netable=None) -> bool:
    """判断库位能否作为卷标库位 / 移库源库位（from_location）。

    排除两类：
      1) floor* 车间在制库位（Floor-Core / FLoor-Core / FLOOR-X000 等，大小写不敏感）：
         车间的料已经从仓库领出，不能再作为仓库发料/移库的源库位；
      2) Non-Nettable 库位（不参与净值化的虚拟/过渡库位，库存不能发料）。

    CSI 侧 Non-Nettable 就是用 **MrbFlag** 表达的（业务确认：MrbFlag=1 即非净值库位）。
    ue_NAI_SLLotLocs / SLItemLocs 没有独立的 NonNetable 字段，故本函数用 non_netable
    形参接收 MrbFlag 的值；FLOOR-X000 的 MrbFlag=1，且 DerTotalNonNettableStock
    恰好等于该行 QtyOnHand。

    Args:
        loc: 库位编码，允许 None / 空串 / 带空格
        non_netable: Non-Nettable 标记，即 CSI 的 MrbFlag（1/'1'/True/'true' 视为非净值）

    Returns:
        True 才允许作为源库位；False 表示必须排除
    """
    code = str(loc or '').strip()
    if not code:
        return False
    if 'floor' in code.lower():
        return False
    if _to_bool(non_netable):
        return False
    return True


def _lots_payload(lots: dict) -> list:
    """把 {lot: qty} 转成 [{'lot','qty'}]，按数量倒序、批号升序稳定排序"""
    return [
        {'lot': lot, 'qty': round(qty, 4)}
        for lot, qty in sorted(lots.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


# ---------------------------------------------------------------------- #
#  非 Lot 跟踪物料的库存属性集（IDO SLItemLocs ↔ ue_GDL_SLItemLocs）
#  CSI 有**两套**库存 IDO，必须按 LotTracked 分流：
#    · Lot 跟踪   → ue_NAI_SLLotLocs（批次级，有 Lot / ItemUM）
#    · 非 Lot 跟踪 → SLItemLocs（物料/库位级，**没有 Lot 属性**）
#  实测（310/410 两站点）SLItemLocs 的属性差异：
#    - 没有 ItemUM（`Property ItemUM not found`），单位只有 DerUM / ItmUM
#    - **有 MrbFlag**（实测取到 '0'/'1'，语义同 SLLotLocs：1 = Non-Nettable）
#    - 没有 Lot / WBLotCreateDate（批次概念不存在）
# ---------------------------------------------------------------------- #
_ITEM_LOC_PROPS = ['Item', 'Loc', 'QtyOnHand', 'DerUM', 'ItmUM', 'Whse', 'MrbFlag']


class CSIClient:
    """
    轻量版 Infor CSI / IDO Request Service 客户端（OAuth2 认证）。
    支持：
      1. 标准 CSI API（MMS005 等）-> GET {CSI_API_BASE}/<TABLE>?CONO=...&ITNO=...
      2. IDO Request Service（ue_NAI_* 等）-> GET ido/load/<IDO_NAME>?properties=...&filter=...
    """

    def __init__(self, siteref: str = '310'):
        self._siteref = siteref
        self._tenant = Config.CSI_TENANT
        self._company = Config.SITE_CSI_COMPANY.get(siteref, f'{Config.CSI_TENANT}_{siteref}')
        self._whse = Config.SITE_CSI_WHSE.get(siteref, '')
        self._token_url = Config.CSI_TOKEN_URL
        self._api_base = Config.CSI_API_BASE.rstrip('/')
        self._ido_base = Config.CSI_IDO_BASE.rstrip('/')
        self._basic_auth = f"Basic {Config.CSI_AUTH_BASIC}"

        # Token 缓存（实例字段仅作镜像，权威缓存是模块级 _TOKEN_CACHE）
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    # ------------------------------------------------------------------ #
    #  认证
    # ------------------------------------------------------------------ #
    def _token_key(self) -> tuple:
        """进程级缓存 key：同一租户账号 + 同一 company 复用同一个 token"""
        return (self._token_url, Config.CSI_USERNAME, self._company)

    def _fetch_token(self) -> tuple[str, int]:
        """向 OAuth2 端点请求 access_token，成功后写回进程级缓存"""
        resp = httpx.post(
            self._token_url,
            headers={
                "Authorization": self._basic_auth,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "password",
                "username": Config.CSI_USERNAME,
                "password": Config.CSI_PASSWORD,
            },
            timeout=30,
            **_HTTPX_KW,
        )
        resp.raise_for_status()
        body = resp.json()
        token = body["access_token"]
        expires_in = int(body.get("expires_in", 3600))
        exp = time.monotonic() + expires_in
        _TOKEN_CACHE[self._token_key()] = {'token': token, 'exp': exp}
        # 实例字段同步，兼容其他地方直接读取 self._token 的写法
        self._token = token
        self._token_expires_at = exp
        return token, expires_in

    def _ensure_token(self, force: bool = False) -> str:
        """获取有效 token：先读进程级缓存，未命中/临期才取（加锁双重检查）

        force=True 用于 401 刷新：跳过命中判断，强制重取并回写缓存。
        """
        key = self._token_key()

        if not force:
            cached = _TOKEN_CACHE.get(key)
            if cached and cached['exp'] - time.monotonic() > _TOKEN_REFRESH_MARGIN:
                self._token = cached['token']
                return cached['token']

        with _TOKEN_LOCK:
            if not force:
                # 双重检查：等锁期间其他线程可能已经取到新 token
                cached = _TOKEN_CACHE.get(key)
                if cached and cached['exp'] - time.monotonic() > _TOKEN_REFRESH_MARGIN:
                    self._token = cached['token']
                    return cached['token']
            token, _expires_in = self._fetch_token()
            return token

    # ------------------------------------------------------------------ #
    #  IDO Request Service 调用（ue_NAI_* 等自定义 IDO）
    # ------------------------------------------------------------------ #
    def _get_ido(self, ido_name: str, properties: list[str] | None = None,
                 filter_str: str | None = None, retry_on_timeout: bool = True) -> list:
        """调用 IDO Request Service，返回记录列表"""
        url = f"{self._ido_base}/ido/load/{ido_name}"
        params = {}
        if properties:
            params["properties"] = ",".join(properties)
        if filter_str:
            params["filter"] = filter_str

        token = self._ensure_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "X-Infor-MongooseConfig": self._company,
        }

        for attempt in range(2 if retry_on_timeout else 1):
            try:
                resp = httpx.get(url, headers=headers, params=params, timeout=60, **_HTTPX_KW)
                if resp.status_code == 401:
                    logger.info(f"[IDO] 401 token expired, refreshing...")
                    token = self._ensure_token(force=True)
                    headers["Authorization"] = f"Bearer {token}"
                    resp = httpx.get(url, headers=headers, params=params, timeout=60, **_HTTPX_KW)
                resp.raise_for_status()
                body = resp.json()
                # IDO 查询失败（IDO 名不存在 / 属性名写错等）也返回 HTTP 200 + Success=false，
                # 若只看 Items 会被当成「查无数据」静默吞掉，故显式留痕。
                if body.get('Success') is False:
                    logger.warning('[IDO] %s 查询失败：%s（filter=%s）',
                                   ido_name, body.get('Message'), filter_str)
                records = body.get("Items") or body.get("value") or body.get("records") or []
                return records if isinstance(records, list) else [records]
            except (httpx.TimeoutException, httpx.ConnectError) as e:
                if attempt == 0 and retry_on_timeout:
                    logger.warning(f"[IDO] 超时/连接失败，重试一次: {e}")
                    continue
                raise
        return []

    # ------------------------------------------------------------------ #
    #  标准 CSI API 调用（MMS005 等）
    # ------------------------------------------------------------------ #
    def _get_csi(self, table: str, params: dict | None = None,
                  site: str | None = None) -> list:
        """调用标准 CSI API，返回记录列表（支持分页）
        
        site: X-Infor-MongooseConfig header 的值，用于多站点上下文
        """
        url = f"{self._api_base}/{table}"
        params = dict(params) if params else {}
        params.setdefault("returnas", "json")
        params.setdefault("maxrecs", 1000)

        results = []
        page = 1
        while True:
            p = dict(params, page=page)
            token = self._ensure_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if site:
                headers["X-Infor-MongooseConfig"] = site
            resp = httpx.get(url, headers=headers, params=p, timeout=30, **_HTTPX_KW)
            if resp.status_code == 401:
                token = self._ensure_token(force=True)
                headers["Authorization"] = f"Bearer {token}"
                resp = httpx.get(url, headers=headers, params=p, timeout=30, **_HTTPX_KW)
            resp.raise_for_status()
            data = resp.json()
            rows = data.get("rows") or data.get("MvxRecord") or []
            results.extend(rows)
            if len(rows) < params.get("maxrecs", 1000):
                break
            page += 1
        return results

    # ------------------------------------------------------------------ #
    #  公开 API：工单验证、物料验证、库存查询
    # ------------------------------------------------------------------ #
    def validate_job(self, job: str, suffix: int) -> dict | None:
        """
        工单验证 - 查询 ue_NAI_Jobs
        返回: {Job, Suffix, Item, Stat, Description} 或 None
        """
        try:
            filter_str = f"Job = N'{job}' And Suffix = {suffix}"
            # 某些环境 Suffix 需要字符串格式，尝试 N'0' 格式
            alt_filter_str = f"Job = N'{job}' And Suffix = N'{suffix}'"
            props = ["Job", "Suffix", "Item", "Stat", "Description"]
            records = self._get_ido("ue_NAI_Jobs", properties=props, filter_str=filter_str)
            if not records:
                records = self._get_ido("ue_NAI_Jobs", properties=props, filter_str=alt_filter_str)
            if records:
                return records[0]
            return None
        except Exception as e:
            logger.error(f"[CSI] validate_job error: {e}")
            return None

    def validate_material(self, job: str, suffix: int, item: str) -> dict | None:
        """
        物料验证 - 查询 ue_NAI_SLJobmatls
        确认物料在工单BOM中且 Backflush=0
        返回: dict 或 None
        """
        try:
            filter_str = (
                f"Job = N'{job}' And Suffix = {suffix} "
                f"And Item = N'{item}' And Backflush = 0"
            )
            props = ["Job", "Suffix", "Item", "Backflush"]
            records = self._get_ido("ue_NAI_SLJobmatls", properties=props, filter_str=filter_str)
            if records:
                return records[0]
            return None
        except Exception as e:
            logger.error(f"[CSI] validate_material error: {e}")
            return None

    def get_inventory(self, item: str) -> list[dict]:
        """
        库存查询 - 调用 IDO SLItemLocs（物料/库位余额表）
        通过 IDO 方式查询，按 Item 过滤，仅返回 QtyOnHand > 0 的库位
        返回: [{Item, Loc, QtyOnHand}, ...]
        """
        try:
            filter_str = f"Item = N'{item}' And QtyOnHand > 0"
            props = ["Item", "Loc", "QtyOnHand"]
            records = self._get_ido("SLItemLocs", properties=props, filter_str=filter_str)
            result = []
            for r in records:
                qty = float(r.get("QtyOnHand", 0) or 0)
                if qty <= 0:
                    continue
                result.append({
                    "Item": r.get("Item", item),
                    "Loc": r.get("Loc", ""),
                    "QtyOnHand": qty,
                })
            return result
        except Exception as e:
            logger.error(f"[CSI] get_inventory error: {e}")
            return []

    def get_item_cost(self, item: str) -> float | None:
        """
        获取物料单价 - 调用 IDO ue_GDL_SLItems
        返回 DerUnitCost（单位成本），找不到返回 None
        """
        try:
            filter_str = f"Item = N'{item}'"
            props = ["Item", "DerUnitCost"]
            records = self._get_ido("ue_GDL_SLItems", properties=props, filter_str=filter_str)
            if records:
                cost = records[0].get("DerUnitCost")
                return float(cost) if cost else None
            return None
        except Exception as e:
            logger.error(f"[CSI] get_item_cost error: {e}")
            return None

    def get_item_backflush(self, item: str) -> bool | None:
        """
        查询物料的 Backflush 标记
        返回 True=已打勾(自动发料), False=未打勾(需手动领料), None=查不到
        """
        try:
            filter_str = f"Item = N'{item}'"
            props = ["Item", "Backflush"]
            records = self._get_ido("ue_GDL_SLItems", properties=props, filter_str=filter_str)
            if records:
                bf = records[0].get("Backflush")
                return str(bf).strip() == "1"
            return None
        except Exception as e:
            logger.error(f"[CSI] get_item_backflush error: {e}")
            return None

    def is_lot_tracked(self, item):
        """该物料是否批号跟踪（CSI SLItems.LotTracked = 1）。

        返回 True / False / None（None = 查询失败或查不到物料，调用方应按"未知"处理，
        绝不能当成 False 去清 lot）。
        """
        item = str(item or '').strip()
        if not item:
            return None

        key = (self._siteref, item)
        now = time.time()
        ttl = getattr(Config, 'CSI_LOT_TRACKED_TTL_SECONDS', 300)
        hit = _LOT_TRACKED_CACHE.get(key)
        if hit and now - hit[1] < ttl:
            return hit[0]

        try:
            filter_str = "Item = N'%s'" % item.replace("'", "''")
            records = self._get_ido('SLItems', properties=['Item', 'LotTracked'],
                                    filter_str=filter_str)
            if not records:
                return None
            # LotTracked：1 → 跟踪；0 / NULL / 空串 → 不跟踪
            tracked = str(records[0].get('LotTracked')).strip() == '1'
        except Exception as e:
            logger.warning('[CSI] is_lot_tracked(%s) 查询失败，按未知处理: %s', item, e)
            return None

        if len(_LOT_TRACKED_CACHE) >= _LOT_TRACKED_CACHE_MAX:
            _LOT_TRACKED_CACHE.clear()
        _LOT_TRACKED_CACHE[key] = (tracked, now)
        return tracked

    def get_job_matl_backflush(self, job: str, suffix, item: str) -> dict | None:
        """
        查询工单物料（SLJobMatls）的 Backflush 标记——工单物料级，不是物料主档级。
        返回 {'backflush': bool, 'item_id': _ItemId} ；查不到/异常返回 None。
        """
        try:
            suffix_val = int(suffix) if suffix not in (None, '') else 0
        except (TypeError, ValueError):
            return None
        try:
            filter_str = (
                f"Job = N'{job}' And Suffix = {suffix_val} And Item = N'{item}'"
            )
            props = ["Job", "Suffix", "Item", "OperNum", "Sequence", "Backflush"]
            records = self._get_ido("SLJobMatls", properties=props, filter_str=filter_str)
            if not records:
                return None
            row = records[0]
            return {
                'backflush': _to_bool(row.get('Backflush')),
                'item_id': row.get('_ItemId'),
                # SLJobMatls 主键为 Job+Suffix+Item+OperNum+Sequence，update 必须全带
                'oper_num': row.get('OperNum'),
                'sequence': row.get('Sequence'),
            }
        except Exception as e:
            logger.error(f"[CSI] get_job_matl_backflush error job={job} suffix={suffix} item={item}: {e}")
            return None

    def get_job_materials(self, job: str | None = None, suffix=0) -> list[dict]:
        """查 SLJobMatls 的工单物料行（按 Sequence 升序）。

        两种用法：
        1) 传 job（+suffix）→ 精确查该工单的物料行（原逻辑）
        2) **job 为空** → 只查「未发完」的：`JobStat = 'R'`（已放行）且
           `ue_GDLQtyRemaining > 0`，返回所有工单的待发料行（跨工单，按 job/suffix/sequence 排）
           加 `JobStat='R'` 是为了缩小 IDO 扫描量、提速。

        数据源：IDO `SLJobMatls`（工单物料表，实时）。
        返回字段：job / suffix / job_stat / Sequence / Item / ue_GDLDerQtyNeeded / QtyIssued /
                  ue_GDLQtyRemaining / Units / UM / Revision / Backflush / BflushLoc
        - 数值字段统一转 float（原值可能为 None / 空串）；取不到时返回 None
        - 查询失败抛异常（调用方转 502），不静默返回空
        - `job` 已由调用方做字符白名单校验（防注入），此处不再二次校验
        """
        job = str(job or '').strip()
        try:
            suffix_val = int(suffix) if suffix not in (None, '') else 0
        except (TypeError, ValueError):
            suffix_val = 0
        props = ['Job', 'Suffix', 'JobStat', 'Sequence', 'Item', 'ue_GDLDerQtyNeeded', 'QtyIssued',
                 'ue_GDLQtyRemaining', 'Units', 'UM', 'Revision', 'Backflush', 'BflushLoc']
        if job:
            filter_str = f"Job = N'{job}' And Suffix = {suffix_val}"
        else:
            # 未传 job：默认带出「还没发完」的工单物料行。
            # JobStat='R'(Released) 缩小扫描范围，配合 ue_GDLQtyRemaining > 0 筛未发完。
            filter_str = "JobStat = N'R' And ue_GDLQtyRemaining > 0"
        rows = self._get_ido('SLJobMatls', properties=props, filter_str=filter_str) or []

        def _num(v):
            if v is None or v == '':
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        out = []
        for r in rows:
            out.append({
                'job': (str(r.get('Job') or '').strip() or None),
                'suffix': (str(r.get('Suffix') or '').strip() or None),
                'job_stat': (str(r.get('JobStat') or '').strip() or None),
                'sequence': _num(r.get('Sequence')),
                'item': (str(r.get('Item') or '').strip() or None),
                'qty_needed': _num(r.get('ue_GDLDerQtyNeeded')),
                'qty_issued': _num(r.get('QtyIssued')),
                'qty_remaining': _num(r.get('ue_GDLQtyRemaining')),
                'units': (str(r.get('Units') or '').strip() or None),
                'um': (str(r.get('UM') or '').strip() or None),
                'revision': (str(r.get('Revision') or '').strip() or None),
                'backflush': (str(r.get('Backflush') or '').strip() or None),
                'backflush_location': (str(r.get('BflushLoc') or '').strip() or None),
            })
        if job:
            out.sort(key=lambda x: (x['sequence'] is None, x['sequence'] or 0))
        else:
            out.sort(key=lambda x: (x['job'] or '', x['suffix'] or '', x['sequence'] is None, x['sequence'] or 0))
        return out

    def is_job_matl(self, job: str, suffix, item: str) -> bool | None:
        """校验 item 是否属于工单 job/suffix 的 BOM（IDO SLJobMatls）。

        返回 True=属于 BOM；False=不属于（调用方应拒绝发料）；None=查询失败（调用方应放行，
        沿用「宁可放过也不误挡」的宽松原则）。
        结论按 (siteref, job, suffix, item) 缓存 300 秒；异常结果不缓存。
        """
        job = str(job or '').strip()
        item = str(item or '').strip()
        if not job or not item:
            return None
        try:
            suffix_val = int(suffix) if suffix not in (None, '') else 0
        except (TypeError, ValueError):
            suffix_val = 0

        key = (self._siteref, job, suffix_val, item)
        now = time.time()
        hit = _JOB_MATL_CACHE.get(key)
        if hit and now - hit[1] < _JOB_MATL_TTL_SECONDS:
            logger.debug('[CSI] is_job_matl 缓存命中 %s → %s', key, hit[0])
            return hit[0]

        try:
            # 只查在产工单的 BOM 行。CSI 实测 JobStat 取值以 R=Released 为主
            # （F=Firm / O=Open 一并兼容），C=Closed 的行数据量大且极少需要发料。
            filter_str = (
                f"Job = N'{job}' And Suffix = {suffix_val} And Item = N'{item}' "
                f"And JobStat IN (N'R', N'F', N'O')"
            )
            records = self._get_ido('SLJobMatls',
                                    properties=['Job', 'Suffix', 'Item'],
                                    filter_str=filter_str)
            exists = bool(records)
            if not exists and _INCLUDE_CLOSED_JOBS:
                # 可选兜底（默认关闭）：已关闭工单（JobStat='C'）补料场景。
                # 开启后「非 BOM 物料」也会多查一次，接口整体变慢约 2 倍，仅在确实
                # 需要对已关闭工单发料时才打开（环境变量 CSI_JOB_MATL_INCLUDE_CLOSED=1）。
                fallback = (
                    f"Job = N'{job}' And Suffix = {suffix_val} And Item = N'{item}'"
                )
                records = self._get_ido('SLJobMatls',
                                        properties=['Job', 'Suffix', 'Item'],
                                        filter_str=fallback)
                exists = bool(records)
        except Exception as e:
            logger.warning('[CSI] is_job_matl 查询失败 job=%s suffix=%s item=%s，'
                           '本次按放行处理: %s', job, suffix_val, item, e)
            return None

        if len(_JOB_MATL_CACHE) >= _JOB_MATL_CACHE_MAX:
            _JOB_MATL_CACHE.clear()
        _JOB_MATL_CACHE[key] = (exists, now)
        return exists

    def clear_job_matl_backflush(self, job: str, suffix, item: str) -> tuple[bool, str]:
        """
        取消工单物料的 Backflush（倒冲）标记，改为手动发料。
        返回 (是否可继续发料, 说明)。已为 0 也算成功（不写库）。
        """
        try:
            suffix_val = int(suffix) if suffix not in (None, '') else 0
        except (TypeError, ValueError):
            suffix_val = 0
        tag = f"{job}-{suffix_val:04d}"

        info = self.get_job_matl_backflush(job, suffix_val, item)
        if info is None:
            msg = f'未找到工单物料 {tag} / {item}（或查询失败）'
            logger.warning(f"[CSI] 取消 Backflush 失败：{msg}")
            return False, msg

        if not info.get('backflush'):
            logger.info(f"[CSI] 工单 {tag} 物料 {item} Backflush 已为 0，无需修改")
            return True, BF_MSG_ALREADY_ZERO

        item_id = info.get('item_id')
        if not item_id:
            msg = f'工单物料 {tag} / {item} 缺少 _ItemId，无法更新'
            logger.error(f"[CSI] 取消 Backflush 失败：{msg}")
            return False, msg

        # 主键必须完整（Job+Suffix+Item+OperNum+Sequence），否则 IDO 返回 Success:false：
        # "Key property [OperNum]/[Sequence] was not included in the update request"
        oper_raw = info.get('oper_num')
        seq_raw = info.get('sequence')
        if oper_raw in (None, '') or seq_raw in (None, ''):
            msg = f'工单物料 {tag} / {item} 缺少 OperNum/Sequence，无法更新'
            logger.error(f"[CSI] 取消 Backflush 失败：{msg}")
            return False, msg

        def _as_int(v):
            try:
                return int(str(v).strip())
            except (TypeError, ValueError):
                return v

        url = f"{self._ido_base}/ido/update/SLJobMatls"
        payload = {"Changes": [{
            "Action": 2,
            "_ItemId": item_id,
            "Properties": [
                {"IsNull": False, "Modified": True, "Name": "Backflush", "Value": 0},
                {"IsNull": False, "Modified": False, "Name": "Job", "Value": job},
                {"IsNull": False, "Modified": False, "Name": "Suffix", "Value": suffix_val},
                {"IsNull": False, "Modified": False, "Name": "Item", "Value": item},
                {"IsNull": False, "Modified": False, "Name": "OperNum", "Value": _as_int(oper_raw)},
                {"IsNull": False, "Modified": False, "Name": "Sequence", "Value": _as_int(seq_raw)},
            ],
            "UpdateLocking": 1,
        }]}
        params = {"refresh": "true"}

        try:
            token = self._ensure_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Infor-MongooseConfig": self._company,
            }
            resp = httpx.post(url, headers=headers, params=params,
                              json=payload, timeout=60, **_HTTPX_KW)
            if resp.status_code == 401:
                logger.info("[CSI] 401 token expired, refreshing...")
                token = self._ensure_token(force=True)
                headers["Authorization"] = f"Bearer {token}"
                resp = httpx.post(url, headers=headers, params=params,
                                  json=payload, timeout=60, **_HTTPX_KW)
            resp.raise_for_status()
        except Exception as e:
            msg = f'更新工单物料 {tag} / {item} 失败：{e}'
            logger.error(f"[CSI] 取消 Backflush 失败：{msg}")
            return False, msg

        # IDO 常见：HTTP 200 但 body {"Success": false, "Message": "..."}，必须校验
        try:
            body = resp.json() or {}
        except Exception:
            body = {}
        if isinstance(body, dict) and body.get('Success') is False:
            msg = f'更新工单物料 {tag} / {item} 被 IDO 拒绝：{body.get("Message") or "未知原因"}'
            logger.error(f"[CSI] 取消 Backflush 失败：{msg}")
            return False, msg

        logger.info(f"[CSI] 工单 {tag} 物料 {item} Backflush 1->0（已取消倒冲）")
        return True, BF_MSG_CLEARED

    def get_item_unit(self, item: str) -> str | None:
        """
        获取物料单位 - 查询 IDO ue_GDL_SLItems 的 UM 字段
        返回单位字符串（如 'M'/'FT'/'EA'），查不到返回 None

        注意：实测带 properties 参数查询 ue_GDL_SLItems 会返回 0 条
        （IDO properties 过滤不兼容），因此这里**不带 properties 全字段查询**，
        从返回记录中取 UM/Uom/UnitOfMeasure 字段。
        """
        try:
            filter_str = f"Item = N'{item}'"
            records = self._get_ido("ue_GDL_SLItems", filter_str=filter_str)
            if records:
                for key in ("UM", "Uom", "UnitOfMeasure"):
                    um = records[0].get(key)
                    if um:
                        return str(um).strip()
            return None
        except Exception as e:
            logger.error(f"[CSI] get_item_unit error: {e}")
            return None

    def _lot_loc_from_balances(self, item: str, lot: str) -> str | None:
        """查询 ue_NAI_SLLotLocs 中该 Lot 有余额的库位（取数量最大者）

        排除 Non-Nettable / MRB 库位（MrbFlag = 1，如 FG-RMA、MRB、FLOOR-X*、RM-X*）：
        这类库位的库存不能发料，不能作为卷标带出的库位。
        MrbFlag 可能为 NULL，故用 (MrbFlag IS NULL Or MrbFlag <> 1)。

        同时排除车间线边（Floor-Core / FLoor-Xxxx 等）库位：这类库位的货已经
        从仓库领到车间，不能作为「发料来源库位」带出（卷标录入库位不得为 floor）。
        CSI 侧字面值是 'FLoor-Core'（大小写混排），故用 'floor' 子串判断，
        不能做精确比较。全部有货库位都是 floor 时返回 None。

        过滤统一走 is_usable_source_loc：floor* 与非净值（MrbFlag=1）都排除。
        ue_NAI_SLLotLocs 没有 NonNetable 字段，用 MrbFlag 作为等价标记
        （实测 FLOOR-X000 MrbFlag=1，DerTotalNonNettableStock 等于该行数量）。
        """
        try:
            filter_str = (f"Item = N'{item}' And Lot = N'{lot}' And QtyOnHand > 0 "
                          f"And (MrbFlag IS NULL Or MrbFlag <> 1)")
            records = self._get_ido("ue_NAI_SLLotLocs", filter_str=filter_str)
            best_qty, best_loc = None, None
            for r in records:
                qty = float(r.get("QtyOnHand", 0) or 0)
                loc = str(r.get("Loc", "") or "").strip()
                if qty <= 0 or not loc:
                    continue
                if not is_usable_source_loc(loc, r.get("MrbFlag")):
                    continue
                if best_qty is None or qty > best_qty:
                    best_qty, best_loc = qty, loc
            return best_loc
        except Exception as e:
            logger.error(f"[CSI] _lot_loc_from_balances error: {e}")
            return None

    def _loc_mrb_flag(self, item: str, lot: str, loc: str) -> bool | None:
        """查 ue_NAI_SLLotLocs 中 Item/Lot/Loc 该行的 MrbFlag（Non-Nettable 标记）

        返回 True=MRB 库位、False=正常库位、None=查不到该行（无法确认，调用方不应采用）。
        MrbFlag 返回值为字符串 '0'/'1'。
        """
        try:
            filter_str = f"Item = N'{item}' And Lot = N'{lot}' And Loc = N'{loc}'"
            records = self._get_ido("ue_NAI_SLLotLocs",
                                    properties=["Loc", "MrbFlag"], filter_str=filter_str)
            if not records:
                return None
            return any(str(r.get("MrbFlag") or "").strip() == "1" for r in records)
        except Exception as e:
            logger.error(f"[CSI] _loc_mrb_flag error: {e}")
            return None

    def _lot_has_mrb_stock(self, item: str, lot: str) -> bool:
        """该 Lot 是否只在 Non-Nettable/MRB 库位（MrbFlag = 1）有余额"""
        try:
            filter_str = (f"Item = N'{item}' And Lot = N'{lot}' And QtyOnHand > 0 "
                          f"And MrbFlag = 1")
            records = self._get_ido("ue_NAI_SLLotLocs",
                                    properties=["Loc", "MrbFlag"], filter_str=filter_str)
            return bool(records)
        except Exception as e:
            logger.error(f"[CSI] _lot_has_mrb_stock error: {e}")
            return False

    def get_lot_info(self, item: str, lot: str) -> dict | None:
        """
        查询 SLLots（按 Item 过滤验证 Lot 号），返回 DerQtyOnHand（衍生可用数量）。
        用于卷标录入时验证 Lot 与长度：长度（mm）不得超过 DerQtyOnHand（×换算系数 → mm）。
        注意：SLLots 与 ue_GDL_SLItems 一样，带 properties 参数查询返回 0 条，
        因此这里**不带 properties 全字段查询**，从返回记录中取 DerQtyOnHand/QtyOnHand 等字段。
        loc 取值顺序（排除 Non-Nettable / MRB 库位、排除车间线边 Floor 库位）：
          1) ue_NAI_SLLotLocs 有余额且 MrbFlag <> 1 且非 floor 的库位（取数量最大者）
          2) SLLots.Loc —— 仅当该库位在 ue_NAI_SLLotLocs 中存在、MrbFlag <> 1 且非 floor 时才采用
          3) 空字符串（SLLots.Loc 为 MRB / floor 库位或查不到该行时不采用）
        数量字段（der_qty_on_hand / qty_on_hand）与库位过滤无关，保持原逻辑。
        返回: {item, lot, der_qty_on_hand, qty_on_hand, lot_status, whse, loc,
               loc_source('lotlocs'|'slLots'|''), loc_excluded_mrb(bool)}
               或 None（Lot 不存在/查询失败）
        """
        try:
            filter_str = f"Item = N'{item}' And Lot = N'{lot}'"
            records = self._get_ido("SLLots", filter_str=filter_str)
            if not records:
                return None
            r = records[0]
            loc = self._lot_loc_from_balances(item, lot) or ''
            loc_source = 'lotlocs' if loc else ''
            loc_excluded_mrb = False
            if not loc:
                sl_loc = str(r.get('Loc', '') or '').strip()
                # SLLots.Loc 也可能是车间线边（floor）/ 非净值库位，同样不能作为发料库位带出
                if sl_loc and not is_usable_source_loc(sl_loc):
                    sl_loc = ''
                if sl_loc:
                    mrb = self._loc_mrb_flag(item, lot, sl_loc)
                    if mrb is False:
                        loc, loc_source = sl_loc, 'slLots'
                    elif mrb:
                        loc_excluded_mrb = True
            if not loc and not loc_excluded_mrb:
                # SLLots.Loc 也为空：该 Lot 若只在 MRB 库位有货，同样视为「因 MRB 被排除」
                loc_excluded_mrb = self._lot_has_mrb_stock(item, lot)
            return {
                'item': r.get('Item', item),
                'lot': r.get('Lot', lot),
                'der_qty_on_hand': float(r.get('DerQtyOnHand', 0) or 0),
                'qty_on_hand': float(r.get('QtyOnHand', 0) or 0),
                'lot_status': str(r.get('LotStatus', '') or ''),
                'whse': str(r.get('Whse', '') or ''),
                'loc': loc,
                'loc_source': loc_source,
                'loc_excluded_mrb': loc_excluded_mrb,
            }
        except Exception as e:
            logger.error(f"[CSI] get_lot_info error: {e}")
            return None

    def get_lot_location(self, item: str, lot: str) -> str | None:
        """
        查询 Lot 当前所在库位（Loc），供 CSI 库位转移同步器补 from_location。
        优先取 ue_NAI_SLLotLocs 有余额且非 MRB 的库位；无则回退 SLLots.Loc（同样校验非 MRB）。
        库位全部为 floor*（车间在制）或 Non-Nettable 时返回 None —— 绝不把这类库位
        当作仓库源库位返回，上层据此显示「未找到可用库位」，而不是拿车间库位去移库。
        """
        info = self.get_lot_info(item, lot)
        fallback = info.get('loc') if info else None
        raw_loc = fallback or self._lot_loc_from_balances(item, lot)
        loc = str(raw_loc or '').strip()
        if is_usable_source_loc(loc):
            return loc
        if loc:
            # 原始库位存在但不可用：留痕，便于排查「为什么查不到库位」
            logger.warning(
                '[CSI] Lot 无可用源库位（floor*/Non-Nettable 已排除）item=%s lot=%s '
                'raw_loc=%s loc_source=%s mrb_excluded=%s',
                item, lot, loc, (info or {}).get('loc_source') or '',
                (info or {}).get('loc_excluded_mrb')
            )
        return None

    def get_lot_floor_core_qty(self, item: str, lot: str) -> dict | None:
        """查某物料某批号在 Floor-Core（车间线边库位）的剩余库存。

        返回 {'qty': float, 'um': str|None, 'whse': str|None}；查不到返回 None。
        数据源：IDO 表 ue_NAI_SLLotLocs，
        filter: Item = N'..' And Lot = N'..' And Loc = N'Floor-Core'
        （Loc 大小写不敏感，实测可命中 CSI 侧的字面值 'FLoor-Core'）。
        异常一律 catch 返回 None（不让 CSI 查询失败阻断同步）。
        """
        try:
            item = (item or '').strip()
            lot = (lot or '').strip()
            if not item or not lot:
                return None
            filter_str = (
                f"Item = N'{item}' And Lot = N'{lot}' And Loc = N'Floor-Core' "
                f"And (MrbFlag IS NULL Or MrbFlag <> 1)"
            )
            props = ["Item", "Lot", "Loc", "QtyOnHand", "ItemUM", "Whse"]
            records = self._get_ido("ue_NAI_SLLotLocs", properties=props, filter_str=filter_str)
            for r in records:
                # CSI 里 Floor-Core 的字面值大小写与 Config.CSI_TO_LOCATION 不一致
                # （实测 'FLoor-Core'），故用子串判断归一化，不做精确字符串比较
                loc = str(r.get("Loc") or "").strip()
                if "floor" not in loc.lower():
                    continue
                qty_raw = r.get("QtyOnHand")
                try:
                    qty = float(qty_raw)
                except (TypeError, ValueError):
                    continue
                return {
                    "qty": qty,
                    "um": str(r.get("ItemUM") or "").strip() or None,
                    "whse": str(r.get("Whse") or "").strip() or None,
                }
            return None
        except Exception as e:
            logger.error(f"[CSI] get_lot_floor_core_qty error item={item} lot={lot}: {e}")
            return None

    # ------------------------------------------------------------------ #
    #  非 Lot 跟踪物料的库存（IDO SLItemLocs，物料/库位级，无 Lot 字段）
    # ------------------------------------------------------------------ #
    def _item_loc_rows(self, item: str) -> list[dict]:
        """查非 Lot 跟踪物料的物料/库位余额，归一化成 [{loc, qty, um, whse, mrb}]。

        数据源 IDO `SLItemLocs`（底层 ue_GDL_SLItemLocs）。该表按 Item+Loc 一行，
        **没有 Lot 字段**，因此非 lot 跟踪物料只能从这里取库存；之前所有查询
        都只打 ue_NAI_SLLotLocs，导致 H030166 这类 EA 物料恒为 0。

        过滤只按 `Item` + `QtyOnHand > 0`（MrbFlag 在本地判定，便于统计被排除量）。
        异常向上抛（由调用方决定返回 None / 0.0 / 502）。
        """
        filter_str = f"Item = N'{item}' And QtyOnHand > 0"
        records = self._get_ido("SLItemLocs", properties=list(_ITEM_LOC_PROPS),
                                filter_str=filter_str) or []
        rows: list[dict] = []
        for r in records:
            loc = str(r.get("Loc") or "").strip()
            if not loc:
                continue
            try:
                qty = float(r.get("QtyOnHand") or 0)
            except (TypeError, ValueError):
                continue
            if qty <= 0:
                continue
            um = str(r.get("DerUM") or r.get("ItmUM") or "").strip() or None
            rows.append({
                'loc': loc,
                'qty': qty,
                'um': um,
                'whse': str(r.get("Whse") or "").strip() or None,
                # SLItemLocs 实测有 MrbFlag（'0'/'1'），语义同 SLLotLocs；
                # 取不到（属性缺失）时按「可净值」处理，与 lot 表过滤口径保持一致
                'mrb': _to_bool(r.get("MrbFlag")),
            })
        return rows

    def _sum_floor_from_item_locs(self, item: str) -> float:
        """非 Lot 跟踪物料在所有 floor* 库位的可用总量（排除 MrbFlag=1）。

        与 lot 路径（get_item_lots(exclude_floor=False) + MrbFlag<>1）口径一致：
        FLOOR-X000 这类 floor* 但 Non-Nettable 的库位不能算「可用」。
        """
        total = 0.0
        for row in self._item_loc_rows(item):
            if 'floor' not in row['loc'].lower():
                continue
            if row['mrb']:
                continue
            total += row['qty']
        return total

    def _item_locations_from_item_locs(self, item: str,
                                       exclude_non_netable: bool = True) -> dict:
        """非 Lot 跟踪物料的按库位库存（结构同 get_item_locations）。

        `lots` 恒为空数组——该表没有批次概念；同一 loc 若返回多行则累加。
        查询异常向上抛（与 get_item_locations 契约一致）。
        """
        unit = None
        buckets: dict[str, dict] = {}
        for row in self._item_loc_rows(item):
            unit = unit or row['um']
            bucket = buckets.setdefault(row['loc'], {'net': 0.0, 'non': 0.0})
            kind = 'non' if row['mrb'] else 'net'
            bucket[kind] = round(bucket[kind] + row['qty'], 4)

        locations: list[dict] = []
        excluded: list[dict] = []
        for loc, bucket in buckets.items():
            net_qty, non_qty = bucket['net'], bucket['non']
            if net_qty > 0:
                locations.append({
                    'loc': loc,
                    'qty': net_qty,
                    'non_netable': False,
                    'lots': [],
                })
            if non_qty <= 0:
                continue
            if exclude_non_netable:
                excluded.append({'loc': loc, 'qty': non_qty, 'lots': []})
            else:
                locations.append({
                    'loc': loc,
                    'qty': round(net_qty + non_qty, 4),
                    'non_netable': net_qty <= 0,
                    'lots': [],
                })

        locations.sort(key=lambda x: (-x['qty'], x['loc']))
        excluded.sort(key=lambda x: (-x['qty'], x['loc']))

        if unit is None:
            unit = self.get_item_unit(item)

        return {
            'item': item,
            'unit': unit,
            'total_qty': round(sum(x['qty'] for x in locations), 4),
            'locations': locations,
            'excluded': excluded,
        }

    def get_floor_core_total_qty(self, item: str) -> float | None:
        """该物料在所有 Floor-* 库位的可用总量（已排除 MRB 与 QtyOnHand<=0）。

        供 job-issue 入队前校验：外部提交量 > 该值即拒绝，避免把车间线边库吃空。

        **按 LotTracked 分流**（两种库存 IDO）：
          · is_lot_tracked = True  → ue_NAI_SLLotLocs（批次级，原逻辑）
          · is_lot_tracked = False → SLItemLocs（物料/库位级，无 Lot 字段）
          · is_lot_tracked = None（查询失败）→ 双探：先 SLLotLocs，无行再试 SLItemLocs

        返回 0.0 = 确认无库存（调用方据此拒绝超量）；
        返回 None = 查询异常（调用方按「无法确认」放行，不误挡）。
        """
        try:
            item = (item or '').strip()
            if not item:
                return None

            try:
                tracked = self.is_lot_tracked(item)
            except Exception as e:
                # is_lot_tracked 内部已吞异常，这里兜底防实现变化；
                # 抛异常同样按「未知」处理，绝不直接判 0
                logger.warning('[CSI] get_floor_core_total_qty: is_lot_tracked 异常 '
                               'item=%s，按未知处理: %s', item, e)
                tracked = None

            if tracked is False:
                return round(self._sum_floor_from_item_locs(item), 4)

            total = 0.0
            lot_rows = self.get_item_lots(item, exclude_floor=False)
            for r in (lot_rows or []):
                if 'floor' not in str(r.get('loc') or '').lower():
                    continue
                try:
                    total += float(r.get('qty_on_hand') or 0)
                except (TypeError, ValueError):
                    continue

            if total <= 0 and tracked is None:
                # LotTracked 未知（CSI 抖动/查不到物料主档）：不能直接判 0，
                # 用「SLLotLocs 无行 → 再探 SLItemLocs」的双探兜底，避免误判无库存。
                try:
                    total = self._sum_floor_from_item_locs(item)
                except Exception as e:
                    logger.warning('[CSI] get_floor_core_total_qty 双探 SLItemLocs 失败 '
                                   'item=%s: %s', item, e)
                    return None

            return round(total, 4)
        except Exception as e:
            logger.warning('[CSI] get_floor_core_total_qty 查询失败 item=%s: %s', item, e)
            return None

    def get_lot_loc_qty(self, item: str, lot: str, loc: str | None = None) -> dict | None:
        """查某物料某批号在指定库位（loc 为空则汇总全部库位）的非 MRB 存货。

        数据源 ue_NAI_SLLotLocs（批次级余额表）。注意 SLLots.QtyOnHand 在该 IDO 里
        根本不返回（实测 get_lot_info 的 qty_on_hand 恒为 0），DerQtyOnHand 又是含
        MRB/非合格库位的合计，都不能用来判断「本笔提交会不会超货位/批次存货」。

        过滤：
          - MrbFlag <> 1（Non-Nettable / MRB 库位的货不能发料）
          - 指定 loc 时只取该库位（大小写不敏感等值，CSI 侧字面值有 'FLoor-Core'）
        返回 {'qty': float, 'um': str|None, 'whse': str|None, 'loc': str|None}；
        没有匹配行返回 None；异常一律 catch 返回 None（不阻断同步）。
        """
        try:
            item = (item or '').strip()
            lot = (lot or '').strip()
            if not item or not lot:
                return None
            want_loc = (loc or '').strip().lower()
            filter_str = (f"Item = N'{item}' And Lot = N'{lot}' "
                          f"And (MrbFlag IS NULL Or MrbFlag <> 1)")
            props = ["Item", "Lot", "Loc", "QtyOnHand", "ItemUM", "Whse", "MrbFlag"]
            records = self._get_ido("ue_NAI_SLLotLocs", properties=props, filter_str=filter_str)
            total = 0.0
            um, whse, hit_loc = None, None, None
            matched = False
            for r in records:
                r_loc = str(r.get("Loc") or "").strip()
                if want_loc and r_loc.lower() != want_loc:
                    continue
                try:
                    total += float(r.get("QtyOnHand") or 0)
                except (TypeError, ValueError):
                    continue
                matched = True
                um = um or (str(r.get("ItemUM") or "").strip() or None)
                whse = whse or (str(r.get("Whse") or "").strip() or None)
                hit_loc = hit_loc or (r_loc or None)
            if not matched:
                return None
            return {'qty': total, 'um': um, 'whse': whse, 'loc': hit_loc}
        except Exception as e:
            logger.error(f"[CSI] get_lot_loc_qty error item={item} lot={lot} loc={loc}: {e}")
            return None

    def _query_item_lots(self, item: str, exclude_floor: bool = True) -> list[dict]:
        """get_item_lots 的实际查询（异常向上抛，供 strict / 宽松两种包装复用）"""
        filter_str = (f"Item = N'{item}' AND QtyOnHand > 0 "
                      f"AND (MrbFlag IS NULL OR MrbFlag <> 1)")
        props = ["Item", "Loc", "Lot", "QtyOnHand", "WBLotCreateDate", "Whse"]
        records = self._get_ido("ue_NAI_SLLotLocs", properties=props, filter_str=filter_str)
        if not records:
            return []

        result = []
        for r in records:
            loc = (r.get("Loc") or "").lower()
            if exclude_floor and ("floor" in loc or "floor-core" in loc):
                continue
            qty = float(r.get("QtyOnHand", 0))
            if qty <= 0:
                continue
            result.append({
                "lot": r.get("Lot", ""),
                "loc": r.get("Loc", ""),
                "qty_on_hand": qty,
                "create_date": r.get("WBLotCreateDate", ""),
                "whse": r.get("Whse", ""),
            })

        # FIFO: 按创建时间升序排列
        result.sort(key=lambda x: x["create_date"] or "")
        return result

    def get_item_lots(self, item: str, exclude_floor: bool = True) -> list[dict]:
        """
        查询物料批号库存（ue_NAI_SLLotLocs），按 FIFO 排序
        排除 floor/floor-core 库位，以及 Non-Nettable/MRB 库位（MrbFlag = 1）
        返回: [{lot, loc, qty_on_hand, create_date}, ...]
        注意：查询异常也返回 []（「查无批次」与「查询失败」不可区分），
        需要区分时用 get_item_lots_strict。
        """
        try:
            return self._query_item_lots(item, exclude_floor=exclude_floor)
        except Exception as e:
            logger.error(f"[CSI] get_item_lots error: {e}")
            return []

    def get_item_lots_strict(self, item: str, exclude_floor: bool = False):
        """同 get_item_lots，但**查询异常返回 None**（空列表=确实没有库存）。

        批次自动分配必须先分清「该物料 Floor-Core 没货（→ 全缺口）」和
        「CSI 查询失败（→ 不能入队，让调用方稍后重试）」，否则一次网络抖动
        就会生成一条注定失败的缺口记录。
        """
        try:
            return self._query_item_lots(item, exclude_floor=exclude_floor)
        except Exception as e:
            logger.error(f"[CSI] get_item_lots_strict error item={item}: {e}")
            return None

    def get_lot_stock(self, item: str) -> list[dict] | None:
        """按 Lot 的实时可用库存（含分库位明细），供批次号下拉框使用。

        数据源 ue_NAI_SLLotLocs（批次级余额表）：SLItemLocs(ue_GDL_SLItemLocs)
        没有 Lot 属性（实测 `Property Lot not found`），无法按批次拆分。

        过滤：只取 QtyOnHand > 0、排除 Non-Nettable / MRB 库位（MrbFlag = 1）。
        返回 [{lot, loc, qty, um}]；**查询异常返回 None**（与「查无数据 = []」区分，
        调用方据此返回 success=false，前端降级为自由输入）。
        """
        try:
            filter_str = (f"Item = N'{item}' And QtyOnHand > 0 "
                          f"And (MrbFlag IS NULL Or MrbFlag <> 1)")
            props = ["Item", "Lot", "Loc", "QtyOnHand", "ItemUM"]
            records = self._get_ido("ue_NAI_SLLotLocs", properties=props, filter_str=filter_str)
            result = []
            for r in records:
                lot = str(r.get("Lot") or "").strip()
                loc = str(r.get("Loc") or "").strip()
                try:
                    qty = float(r.get("QtyOnHand") or 0)
                except (TypeError, ValueError):
                    continue
                if not lot or qty <= 0:
                    continue
                result.append({
                    "lot": lot,
                    "loc": loc,
                    "qty": qty,
                    "um": str(r.get("ItemUM") or "").strip() or None,
                })
            return result
        except Exception as e:
            logger.error(f"[CSI] get_lot_stock error item={item}: {e}")
            return None

    def get_warehouse_items(self) -> dict:
        """仓库库位所有物料的库存汇总（**排除 Floor 库位与 Non-Nettable 库位**）。

        数据源：IDO `SLItemLocs`（物料/库位余额表，覆盖全部物料——含 lot 跟踪；
        它本身不含批次维度，故本接口只给物料×库位汇总，不带 lots 明细）。

        过滤：
          - IDO 侧：`QtyOnHand > 0 And (MrbFlag IS NULL Or MrbFlag <> 1)`（排除 non-nettable）
          - 本地：`loc` 含 'floor'（大小写不敏感）一律排除（车间在制库位）

        返回:
          {'scope': 'warehouse', 'item_count': N, 'total_qty': X,
           'items': [{item, unit, qty, locations: [{loc, qty}]}]}（按 qty 倒序）
        查询失败抛异常（调用方转 502）。
        """
        cols = ['Item', 'Loc', 'QtyOnHand', 'DerUM', 'ItmUM', 'MrbFlag']
        rows = self._get_ido(
            'SLItemLocs', properties=cols,
            filter_str="QtyOnHand > 0 And (MrbFlag IS NULL Or MrbFlag <> 1)") or []

        def _num(v):
            try:
                return float(v or 0)
            except (TypeError, ValueError):
                return 0.0

        agg: dict[str, dict] = {}
        for r in rows:
            loc = str(r.get('Loc') or '').strip()
            if not loc or 'floor' in loc.lower():
                continue
            item = str(r.get('Item') or '').strip()
            if not item:
                continue
            qty = _num(r.get('QtyOnHand'))
            if qty <= 0:
                continue
            rec = agg.setdefault(item, {'item': item, 'unit': None, 'qty': 0.0, 'locations': []})
            if not rec['unit']:
                rec['unit'] = (str(r.get('DerUM') or '').strip()
                               or str(r.get('ItmUM') or '').strip() or None)
            rec['qty'] += qty
            rec['locations'].append({'loc': loc, 'qty': round(qty, 4)})

        items = sorted(agg.values(), key=lambda x: -x['qty'])
        for it in items:
            it['qty'] = round(it['qty'], 4)
            it['locations'].sort(key=lambda x: -x['qty'])
        return {
            'scope': 'warehouse',
            'item_count': len(items),
            'total_qty': round(sum(x['qty'] for x in items), 4),
            'items': items,
        }

    def get_floor_core_items(self, exclude_non_netable: bool = True) -> dict:
        """Floor-Core 库位所有物料的库存汇总（一次查全部，不指定 item）。

        数据源（实时 IDO）：
          - ue_NAI_SLLotLocs（批次级）：lot 跟踪物料 → 按 (item, lot) 汇总
          - SLItemLocs（物料/库位级）：非 lot 跟踪物料 → 按 item 汇总（无批次）
        合并规则：同一 item 两个源都有时以 SLLotLocs 的批次明细为准（它更细）。

        返回: {'location': 'Floor-Core', 'item_count': N, 'total_qty': X,
               'items': [{item, unit, qty, lots: [{lot, qty}]}, ...]}（按 qty 倒序）
        查询失败抛异常（路由层转 502）。
        """
        props_lot = ['Item', 'Lot', 'Loc', 'QtyOnHand', 'ItemUM', 'MrbFlag']
        props_item = ['Item', 'Loc', 'QtyOnHand', 'DerUM', 'ItmUM', 'MrbFlag']

        def _num(v):
            try:
                return float(v or 0)
            except (TypeError, ValueError):
                return 0.0

        def _non_netable(v):
            if isinstance(v, bool):
                return v
            if isinstance(v, (int, float)):
                return v == 1
            return str(v or '').strip().lower() in ('1', 'true', 'y', 'yes')

        lot_rows = self._get_ido('ue_NAI_SLLotLocs', properties=props_lot,
                                 filter_str="Loc = N'Floor-Core' And QtyOnHand > 0") or []
        item_rows = self._get_ido('SLItemLocs', properties=props_item,
                                  filter_str="Loc = N'Floor-Core' And QtyOnHand > 0") or []

        agg: dict[str, dict] = {}

        def _put(item, qty, lot=None, unit=None):
            if not item:
                return
            rec = agg.setdefault(str(item), {'item': str(item), 'unit': unit, 'qty': 0.0, 'lots': []})
            if unit and not rec['unit']:
                rec['unit'] = unit
            rec['qty'] += qty
            if lot:
                rec['lots'].append({'lot': str(lot), 'qty': round(qty, 4)})

        for r in lot_rows:
            if exclude_non_netable and _non_netable(r.get('MrbFlag')):
                continue
            if 'floor' not in str(r.get('Loc') or '').lower():
                continue
            _put(str(r.get('Item') or '').strip(), _num(r.get('QtyOnHand')),
                 lot=str(r.get('Lot') or '').strip() or None,
                 unit=str(r.get('ItemUM') or '').strip() or None)

        # 非 lot 跟踪物料（SLLotLocs 没有批次的）从 SLItemLocs 补
        for r in item_rows:
            if exclude_non_netable and _non_netable(r.get('MrbFlag')):
                continue
            if 'floor' not in str(r.get('Loc') or '').lower():
                continue
            it = str(r.get('Item') or '').strip()
            if it in agg:
                continue          # SLLotLocs 已有更细粒度，不重复计
            _put(it, _num(r.get('QtyOnHand')),
                 unit=(str(r.get('DerUM') or '').strip() or str(r.get('ItmUM') or '').strip() or None))

        items = sorted(agg.values(), key=lambda x: -x['qty'])
        for it in items:
            it['qty'] = round(it['qty'], 4)
            it['lots'].sort(key=lambda x: -x['qty'])
        return {
            'location': 'Floor-Core',
            'item_count': len(items),
            'total_qty': round(sum(x['qty'] for x in items), 4),
            'items': items,
        }

    def get_item_locations(self, item: str, exclude_non_netable: bool = True) -> dict:
        """按库位聚合的实时库存（含每个库位的批次明细）。

        数据源**按 LotTracked 分流**：
          · Lot 跟踪   → IDO `ue_NAI_SLLotLocs`（批次级余额表，有 Lot）
          · 非 Lot 跟踪 → IDO `SLItemLocs`（物料/库位级，无 Lot 字段；`lots` 恒为 []）
          · LotTracked 未知 → 先 SLLotLocs，无行再探 SLItemLocs
        之前只查 ue_NAI_SLLotLocs，导致 H030166 这类非 lot 物料恒返回 0、locations 为空。

        properties 含 MrbFlag：CSI 侧 Non-Nettable 就是用 MrbFlag 表达的
        （业务确认，见 `is_usable_source_loc` 注释；SLItemLocs 实测同样有该字段）。
        filter 只做 `Item = N'..' And QtyOnHand > 0`，**不在服务端过滤 MrbFlag**，
        以便把被排除的量也统计出来给调用方对账。

        与 `is_usable_source_loc` 的关键区别：**floor* 车间库位照样返回**
        （用户要看车间在制库存），只有 MrbFlag=1 的库位被排除。

        Args:
            item: 物料号
            exclude_non_netable: True（默认）把 MrbFlag=1 的库位放进 `excluded`；
                False 则全部并入 `locations`，`excluded` 为空。

        Returns:
            {
              'item': str, 'unit': str|None, 'total_qty': float,
              'locations': [{'loc','qty','non_netable','lots':[{'lot','qty'}]}],  # qty 倒序
              'excluded':  [{'loc','qty','lots':[...]}],                          # qty 倒序
            }
            同一 (loc, lot) 的多行会合并累加。

        Raises:
            Exception: 查询异常一律向上抛（由路由层转 502），不静默返回空结构。
        """
        item = (item or '').strip()
        if not item:
            raise ValueError('物料号必填')

        # 按 LotTracked 分流：非 lot 跟踪物料在 ue_NAI_SLLotLocs 里**永远查不到行**
        # （该表只登记批次），必须改查 SLItemLocs，否则恒返回 0。
        try:
            tracked = self.is_lot_tracked(item)
        except Exception as e:
            # 判定失败按「未知」处理 → 走下面的双探（先批次表、无行再探物料表）
            logger.warning('[CSI] get_item_locations: is_lot_tracked 异常 item=%s，'
                           '按未知处理: %s', item, e)
            tracked = None
        if tracked is False:
            return self._item_locations_from_item_locs(
                item, exclude_non_netable=exclude_non_netable)

        filter_str = f"Item = N'{item}' And QtyOnHand > 0"
        props = ["Item", "Lot", "Loc", "QtyOnHand", "ItemUM", "Whse", "MrbFlag"]
        records = self._get_ido("ue_NAI_SLLotLocs", properties=props, filter_str=filter_str)

        if not records and tracked is None:
            # LotTracked 未知 + 批次表无行 → 双探 SLItemLocs（可能是非 lot 物料），
            # 查得到就按非 lot 结构返回；两表都空则继续走下面的空结构（total=0）。
            non_lot = self._item_locations_from_item_locs(
                item, exclude_non_netable=exclude_non_netable)
            if non_lot['locations'] or non_lot['excluded']:
                return non_lot

        unit = None
        # loc -> {'net': {lot: qty}, 'non': {lot: qty}}
        buckets: dict[str, dict] = {}
        for r in records:
            loc = str(r.get("Loc") or "").strip()
            if not loc:
                continue
            try:
                qty = float(r.get("QtyOnHand") or 0)
            except (TypeError, ValueError):
                continue
            if qty <= 0:
                continue
            unit = unit or (str(r.get("ItemUM") or "").strip() or None)
            kind = 'non' if _to_bool(r.get("MrbFlag")) else 'net'
            bucket = buckets.setdefault(loc, {'net': {}, 'non': {}})
            lot = str(r.get("Lot") or "").strip()
            bucket[kind][lot] = round(bucket[kind].get(lot, 0.0) + qty, 4)

        locations: list[dict] = []
        excluded: list[dict] = []
        for loc, bucket in buckets.items():
            net_lots, non_lots = bucket['net'], bucket['non']
            net_qty = round(sum(net_lots.values()), 4)
            non_qty = round(sum(non_lots.values()), 4)

            if net_qty > 0:
                locations.append({
                    'loc': loc,
                    'qty': net_qty,
                    'non_netable': False,
                    'lots': _lots_payload(net_lots),
                })

            if non_qty <= 0:
                continue
            if exclude_non_netable:
                excluded.append({
                    'loc': loc,
                    'qty': non_qty,
                    'lots': _lots_payload(non_lots),
                })
            else:
                # 不排除：同一库位的净值/非净值批次合并成一条
                merged = dict(non_lots)
                for lot, q in net_lots.items():
                    merged[lot] = round(merged.get(lot, 0.0) + q, 4)
                locations.append({
                    'loc': loc,
                    'qty': round(net_qty + non_qty, 4),
                    # 整条库位都是 non-netable 时才标记（混合库位以净值部分为准）
                    'non_netable': net_qty <= 0,
                    'lots': _lots_payload(merged),
                })

        locations.sort(key=lambda x: (-x['qty'], x['loc']))
        excluded.sort(key=lambda x: (-x['qty'], x['loc']))

        if unit is None:
            # 无库存行时也尽量给出单位，便于调用方展示（不阻断，失败即 None）
            unit = self.get_item_unit(item)

        return {
            'item': item,
            'unit': unit,
            'total_qty': round(sum(x['qty'] for x in locations), 4),
            'locations': locations,
            'excluded': excluded,
        }

    def get_locations(self) -> list[str]:
        """实时库位列表（供卷标拆分的目标库位下拉）。

        数据源 IDO SLItemLocs（物料/库位余额表），只取 Loc 一列并按 QtyOnHand > 0
        过滤（无库存的库位没必要出现在退回目标里），再去重升序。
        单次查询量较大（实测 310 约 1400 / 410 约 850 个库位），故不重试、报错即返回空：
        调用方（GET /api/wire/coil-split/options）失败时降级为 ['STOCK']，不阻断页面。
        """
        try:
            records = self._get_ido("SLItemLocs", properties=["Loc"],
                                    filter_str="QtyOnHand > 0", retry_on_timeout=False)
            locs = {(str(r.get("Loc") or "")).strip() for r in records}
            locs.discard("")
            return sorted(locs)
        except Exception as e:
            logger.warning(f"[CSI] get_locations error siteref={self._siteref}: {e}")
            return []


def parse_job(job_full: str) -> tuple:
    """
    解析完整工单号 J000002124-0004 或 ENG0002124-0001
    返回 (job, suffix) 元组
    """
    import re
    pattern = r'^([A-Za-z]+\d+)-(\d+)$'
    m = re.match(pattern, job_full.strip())
    if not m:
        return None, None
    job = m.group(1)
    suffix = int(m.group(2))
    return job, suffix
