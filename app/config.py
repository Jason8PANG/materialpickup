import os
import secrets
from dotenv import load_dotenv

# 加载 .env 文件（项目根目录）
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env'))


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', secrets.token_hex(32))
    
    # MySQL
    MYSQL_HOST = os.environ.get('MYSQL_HOST', '10.0.6.86')
    MYSQL_PORT = int(os.environ.get('MYSQL_PORT', 33306))
    MYSQL_USER = os.environ.get('MYSQL_USER', 'root')
    MYSQL_PASSWORD = os.environ.get('MYSQL_PASSWORD', 'root07')
    MYSQL_DB = os.environ.get('MYSQL_DB', 'materialpickup')

    # 外部系统集成 API Key（naiwiptrack 等调用 /api/external/* 时须带 X-API-Key 请求头）
    EXTERNAL_API_KEY = os.environ.get('EXTERNAL_API_KEY', 'NAI-WIPTRACK-2026')

    # 确认人密码回退（cutting_confirm_user 表未命中时使用）
    CUTTING_CONFIRM_PASSWORD = os.environ.get('CUTTING_CONFIRM_PASSWORD', '')
    CUTTING_CONFIRM_NAME = os.environ.get('CUTTING_CONFIRM_NAME', '')

    # 连接 URI
    SQLALCHEMY_DATABASE_URI = f'mysql+pymysql://{MYSQL_USER}:{MYSQL_PASSWORD}@{MYSQL_HOST}:{MYSQL_PORT}/{MYSQL_DB}?charset=utf8mb4'
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    
    # Session 安全配置（Flask 原生 signed-cookie session，无服务端文件存储）
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_PERMANENT = True
    PERMANENT_SESSION_LIFETIME = 28800  # 8小时
    
    # LDAP / AD 认证配置
    LDAP_URL = os.environ.get('LDAP_URL', 'ldap://10.0.6.43:389')
    LDAP_BASE_DN = os.environ.get('LDAP_BASE_DN', 'DC=nai-group,DC=com')
    LDAP_BIND_DN = os.environ.get('LDAP_BIND_DN', 'jasonadmin@nai-group.com')
    LDAP_BIND_CREDENTIALS = os.environ.get('LDAP_BIND_CREDENTIALS', 'CHNX#000')
    LDAP_SEARCH_FILTER_TEMPLATE = os.environ.get('LDAP_SEARCH_FILTER', '(sAMAccountName={{username}})')
    
    # SMTP 邮件配置
    SMTP_SERVER = os.environ.get('SMTP_SERVER', 'mail.smtp2go.com')
    SMTP_PORT = int(os.environ.get('SMTP_PORT', 2525))
    SMTP_USE_TLS = os.environ.get('SMTP_USE_TLS', 'true').lower() == 'true'
    SMTP_USER = os.environ.get('SMTP_USER', 'smtp@nai-group.com')
    SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD', 'R3UURg7LQ6A01UrZ')
    MAIL_FROM = os.environ.get('MAIL_FROM', 'materialkanban@nai-group.com')
    MAIL_FROM_NAME = os.environ.get('MAIL_FROM_NAME', '物料领取看板系统')
    
    # 系统基础 URL（用于邮件审批链接）
    BASE_URL = os.environ.get('BASE_URL', 'http://localhost:5000')

    # Infor CSI / IDO API - 工单验证等实时查询
    CSI_TENANT = 'NAIGROUP_PRD'
    CSI_USERNAME = os.environ.get('CSI_USERNAME', '')
    CSI_PASSWORD = os.environ.get('CSI_PASSWORD', '')
    CSI_AUTH_BASIC = os.environ.get('CSI_AUTH_BASIC', '')
    CSI_TOKEN_URL = os.environ.get(
        'CSI_TOKEN_URL',
        f'https://mingle-sso.inforcloudsuite.com:443/{CSI_TENANT}/as/token.oauth2'
    )
    CSI_API_BASE = os.environ.get(
        'CSI_API_BASE',
        f'https://mingle-ionapi.inforcloudsuite.com/{CSI_TENANT}/api'
    )
    CSI_IDO_BASE = os.environ.get(
        'CSI_IDO_BASE',
        f'https://mingle-ionapi.inforcloudsuite.com/{CSI_TENANT}/CSI/IDORequestService'
    )

    # ============================================================ #
    #  CSI 库位转移同步（完成备料 → kr_csi_interface → 宝鼎 Syteline）
    # ============================================================ #
    # 说明：上面的 CSI_API_BASE 属于 Infor CSI REST（工单/库存实时查询），
    #       宝鼎 Syteline 走独立网关，故单列 CSI_SYTELINE_API_BASE，避免覆盖。
    CSI_SYNC_ENABLED = os.environ.get('CSI_SYNC_ENABLED', 'false').lower() == 'true'
    CSI_SYTELINE_API_BASE = os.environ.get('CSI_SYTELINE_API_BASE', 'http://bdsytelineapi/api/cmd/')
    CSI_SYTELINE_TOKEN = os.environ.get('CSI_SYTELINE_TOKEN', '')      # slt_xxx
    CSI_TO_LOCATION = os.environ.get('CSI_TO_LOCATION', 'Floor-Core')
    CSI_REASON_CODE = os.environ.get('CSI_REASON_CODE', 'C1N')
    CSI_WAREHOUSE_MAP = {'310': os.environ.get('CSI_WAREHOUSE_310', 'C1M1'),
                         '410': os.environ.get('CSI_WAREHOUSE_410', 'M1M1'),
                         '330': os.environ.get('CSI_WAREHOUSE_330', 'C2M1')}
    CSI_ALERT_EMAIL = os.environ.get('CSI_ALERT_EMAIL', 'jason.pang@nai-group.com')
    CSI_SYNC_INTERVAL = int(os.environ.get('CSI_SYNC_INTERVAL', '60'))
    # SLItems.LotTracked 查询结果进程内缓存秒数（job-issue 判断物料是否批号跟踪）
    # 卷标剩余 ≤ 该值(mm) 视为耗尽：吸收 FT↔mm 换算取整产生的零头（实测最大 0.28mm）
    COIL_EXHAUST_MM = float(os.environ.get('COIL_EXHAUST_MM', '1.0'))
    # 启用「A/B 卷标管理」的站点（逗号分隔，默认只有 410）。
    # 不在列表中的站点（如 310/330）：A/B 开头物料也按普通物料走批次管理，不要求卷标。
    COIL_MANAGEMENT_SITES = tuple(
        s.strip() for s in (os.environ.get('COIL_MANAGEMENT_SITES', '410') or '410').split(',') if s.strip()
    )
    CSI_LOT_TRACKED_TTL_SECONDS = int(os.environ.get('CSI_LOT_TRACKED_TTL_SECONDS', '300') or 300)

    # CSI 失败记录定时邮件（每天 09:00/12:00/15:00/17:00，收件人按「站点+接口」配置在
    # kr_csi_alert_rule 表，由 /admin/csi-alert 维护）
    # 环境标识：production=生产（不设即生产，保持既有行为不变）/ local|dev|test=非生产
    APP_ENV = (os.environ.get('APP_ENV') or 'production').strip().lower()
    IS_PRODUCTION = APP_ENV == 'production'

    # CSI 失败告警邮件开关：显式开关 AND 生产环境。
    # 非生产环境（APP_ENV=local）即使 .env 写了 true 也强制关闭 ——
    # 本地连的是共用生产库，误发会向真实收件人发信，并抢占生产环境的
    # kr_csi_alert_log 幂等锁（导致生产该发的批次被跳过）。
    CSI_ALERT_ENABLED = (
        os.environ.get('CSI_ALERT_ENABLED', 'true').lower() == 'true'
        and IS_PRODUCTION
    )
    CSI_ALERT_WINDOW_MINUTES = int(os.environ.get('CSI_ALERT_WINDOW_MINUTES', '5'))  # 命中窗口（分钟）
    CSI_ALERT_MAX_ROWS = int(os.environ.get('CSI_ALERT_MAX_ROWS', '100'))           # 单封邮件最多行数
    CSI_ALERT_CHECK_SECONDS = int(os.environ.get('CSI_ALERT_CHECK_SECONDS', '30'))  # 主循环检查间隔
    # 同步器调优（一般无需改动）
    CSI_SYNC_BATCH_SIZE = int(os.environ.get('CSI_SYNC_BATCH_SIZE', '20'))       # 单轮最多处理行数
    CSI_SYNC_STALE_SECONDS = int(os.environ.get('CSI_SYNC_STALE_SECONDS', '45'))  # 行被判定为「轮询超时」的秒数
    CSI_SYNC_POLL_INTERVAL = int(os.environ.get('CSI_SYNC_POLL_INTERVAL', '5'))   # 平台异步队列轮询间隔
    CSI_SYNC_POLL_ATTEMPTS = int(os.environ.get('CSI_SYNC_POLL_ATTEMPTS', '4'))   # 单轮最多轮询次数
    # 已废弃：失败即转人工、不再自动重试；保留读取只为兼容 .env 里已有的该项配置
    CSI_SYNC_MAX_RETRY = int(os.environ.get('CSI_SYNC_MAX_RETRY', '3'))
    CSI_SYNC_HTTP_TIMEOUT = int(os.environ.get('CSI_SYNC_HTTP_TIMEOUT', '20'))    # 单次 HTTP 超时
    CSI_SYNC_MAX_TRANSIENT = int(os.environ.get('CSI_SYNC_MAX_TRANSIENT', '3'))   # 网络类错误同 traceId 最多重试次数

    # CSI 同步前按 lot 对齐 Floor-Core 剩余库存：
    # 消耗类发料提交前查 CSI 该 item+lot 在 Floor-Core 的实时余量，
    # 与本笔消耗量差异 ≤ 阈值时把本笔数量改成实际剩余量；超过阈值照常提交（失败转人工）。
    CSI_FLOOR_STOCK_ALIGN = os.environ.get('CSI_FLOOR_STOCK_ALIGN', 'true').lower() == 'true'
    CSI_FLOOR_ALIGN_TOLERANCE = float(os.environ.get('CSI_FLOOR_ALIGN_TOLERANCE', '0.1'))  # 阈值（原始单位，通常 FT）

    # CSI 同步前按批次/货位存货对齐（差异 < 0.01 视为换算取整误差）：
    # 覆盖 sl-job-issue 与 sl-qty-move，本笔数量与存货差异小于阈值时（略大略小都算）
    # 直接改成批次存货量，避免 CSI 报「发料/转移数量 X 大于批次/货位存货 Y」拒收。
    # 差异更大照常提交（失败转人工）。
    CSI_BATCH_STOCK_ALIGN = os.environ.get('CSI_BATCH_STOCK_ALIGN', 'true').lower() == 'true'
    CSI_BATCH_ALIGN_TOLERANCE = float(os.environ.get('CSI_BATCH_ALIGN_TOLERANCE', '0.01') or 0.01)

    # 站点配置
    SITE_CONFIG = {
        '310': '苏州工厂 (Suzhou Plant 1)',
        '330': '苏州二厂 (Suzhou Plant 2)',
        '410': '槟城工厂 (Penang Plant)'
    }

    # 根据站点映射 CSI Company
    SITE_CSI_COMPANY = {
        '310': 'NAIGROUP_PRD_310',
        '330': 'NAIGROUP_PRD_330',
        '410': 'NAIGROUP_PRD_410',
    }

    # 站点对应的主仓库（WHLO），用于库存查询时按仓库过滤
    # 可通过环境变量 CSI_WHSE_310、CSI_WHSE_410 覆盖
    SITE_CSI_WHSE = {
        '310': os.environ.get('CSI_WHSE_310', 'S301'),
        '330': os.environ.get('CSI_WHSE_330', 'S330'),
        '410': os.environ.get('CSI_WHSE_410', 'S401'),
    }

    # ============================================================ #
    #  线卷标签打印配置（线卷全库存管理）
    # ============================================================ #
    # 目标打印机名称；空则取系统默认打印机
    LABEL_PRINTER_NAME = os.environ.get('LABEL_PRINTER_NAME', '')
    # Bartender 触发文件（.dd）输出目录：默认打印服务器共享目录，可用环境变量覆盖
    LABEL_PRINT_BTW_DIR = os.environ.get('LABEL_PRINT_BTW_DIR', r'\\172.26.1.7\Coil_Label_Scanned')
    # 打印通道：gdi（GDI 驱动打印，通用）/ raw_zpl（ZPL 指令直发，Zebra）/
    #           raw_tspl（TSPL 指令直发，TSC）/ gateway（Windows 打印网关代理）
    LABEL_PRINT_CHANNEL = os.environ.get('LABEL_PRINT_CHANNEL', 'gdi')
    # 打印机型号（raw 通道选择指令模板用，如 'Zebra'/'TSC'），当前未强制使用
    LABEL_PRINTER_MODEL = os.environ.get('LABEL_PRINTER_MODEL', '')
    # Windows 打印网关（方案 C）：主后端跑 Linux 时，转发打印请求到装有驱动+pywin32 的 Windows 服务
    LABEL_PRINT_GATEWAY_URL = os.environ.get('LABEL_PRINT_GATEWAY_URL', '')
    LABEL_PRINT_GATEWAY_TOKEN = os.environ.get('LABEL_PRINT_GATEWAY_TOKEN', '')

    # ============================================================ #
    #  线卷单位换算系数表（线卷全库存管理，文档 2.3.1）
    # ============================================================ #
    # 换算公式：converted_length = out_length(mm) ÷ 系数
    # out_length 为出库登记的原始录入值（单位固定 mm）；
    # 系数按物料在 CSI 中的单位（kr_wire_coil.unit）确定。
    # 未收录 / CSI 单位为空时 converted_length / converted_unit 置 NULL 并给出警告（不阻断登记）。
    UNIT_CONVERT_FACTOR = {
        'M': 1000,     # 米：1 m = 1000 mm
        'FT': 304.8,   # 英尺：1 ft = 304.8 mm
        'CM': 10,      # 厘米：1 cm = 10 mm
        'IN': 25.4,    # 英寸：1 in = 25.4 mm
    }
