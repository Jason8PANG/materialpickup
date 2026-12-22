"""
邮件服务 - SMTP 方式发送邮件

每封外发邮件都带上「发信节点」标识（hostname/pid/环境/代码版本），
便于收到告警邮件时一眼定位是哪台机器、哪个版本、哪个进程发的。
"""
import os
import socket
import re
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import Header

from app.config import Config
from app.services.email_log import log_email

# 代码版本缓存（None = 还没取过；取不到时为 'unknown'）
_CODE_VERSION = None


def _code_version():
    """当前代码版本（git short sha），取不到返回 'unknown'。结果缓存在模块级。"""
    global _CODE_VERSION
    if _CODE_VERSION is not None:
        return _CODE_VERSION
    try:
        import subprocess
        out = subprocess.run(
            ['git', 'rev-parse', '--short', 'HEAD'],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True, text=True, timeout=3
        )
        _CODE_VERSION = out.stdout.strip() or 'unknown'
    except Exception:
        _CODE_VERSION = 'unknown'
    return _CODE_VERSION


def send_email(to_email, subject, html_content, *,
               module='', siteref='', related_type='', related_id=None, related_key=''):
    """发送邮件（每一次调用都会写 kr_email_log：ok / fail / skip）。

    Args:
        module: 来源模块 csi_alert/request_notify/approval/csi_alert_scheduler/manual
        siteref: 站点 310/410
        related_type/related_id/related_key: 关联对象（csi_interface/material_request）
    日志写入失败不影响发信：log_email 内部吞掉所有异常。
    """
    sender_node = f'{socket.gethostname()}/{os.getpid()}'
    app_env = str(getattr(Config, 'APP_ENV', 'production'))

    log_kw = dict(module=module, subject=subject, to_emails=to_email, siteref=siteref,
                  related_type=related_type, related_id=related_id,
                  related_key=related_key, html_content=html_content,
                  sender_node=sender_node)

    # 收件人支持逗号/分号/空白分隔的多地址（配置与规则表都可能给多个）
    recipients = [a.strip() for a in re.split(r'[,;\s，；、]+', str(to_email or '')) if a.strip()]
    recipients = list(dict.fromkeys(recipients))  # 去重保序
    if not recipients:
        print(f"[邮件] 收件人为空，跳过发送: {subject}")
        log_email(result='skip', errormessage='收件人为空', **log_kw)
        return False

    if not Config.SMTP_USER or not Config.SMTP_PASSWORD:
        print(f"[邮件] SMTP 未配置，跳过发送: {subject} -> {to_email}")
        print(f"[邮件] 内容预览: {html_content[:200]}...")
        log_email(result='skip', errormessage='SMTP 未配置', **log_kw)
        return False

    try:
        msg = MIMEMultipart('alternative')
        msg['From'] = f"{Header(Config.MAIL_FROM_NAME, 'utf-8').encode()} <{Config.MAIL_FROM}>"
        msg['To'] = ', '.join(recipients)
        msg['Subject'] = Header(subject, 'utf-8').encode()
        msg['X-Sender-Node'] = sender_node
        msg['X-App-Env'] = app_env

        footer = (f'<div style="margin-top:16px;padding-top:8px;border-top:1px solid #eee;'
                  f'color:#999;font-size:11px;font-family:monospace">'
                  f'发送节点 {socket.gethostname()} · 进程 {os.getpid()} · 环境 {app_env}'
                  f' · 代码 {_code_version()}'
                  f'</div>')
        html_content = (html_content or '') + footer

        part = MIMEText(html_content, 'html', 'utf-8')
        msg.attach(part)

        server = smtplib.SMTP(Config.SMTP_SERVER, Config.SMTP_PORT)
        if Config.SMTP_USE_TLS:
            server.starttls()
        server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
        server.sendmail(Config.MAIL_FROM, recipients, msg.as_string())
        server.quit()

        print(f"[EMAIL] Sent OK: {subject} -> {', '.join(recipients)}")
        log_email(result='ok', **log_kw)
        return True
    except Exception as e:
        print(f"[EMAIL] Send failed: {e}")
        log_email(result='fail', errormessage=str(e)[:500], **log_kw)
        return False


def send_approval_email(request_info, approve_url, reject_url):
    """
    发送审批通知邮件（含所有物料明细）
    """
    items = request_info.get('items', [])
    total_amount = request_info.get('total_amount', 0)
    site_name = {'310': '苏州工厂', '410': '槟城工厂'}.get(request_info.get('siteref', ''), request_info.get('siteref', ''))
    
    subject = f"[领料审批] {site_name} - {request_info['requester']} #{request_info['request_id']} 总金额:{total_amount}"
    
    # 生成明细表格行
    item_rows = ''
    for i, it in enumerate(items):
        item_rows += f"""
        <tr>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:center;">{i+1}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;">{it.get('job_order', '')}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;">{it.get('part_number', '')}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:right;">{it.get('quantity', '')}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:right;">{it.get('price', '-')}</td>
        </tr>"""
    
    html = f"""
    <div style="max-width:640px;margin:0 auto;font-family:Arial,sans-serif;padding:20px;">
        <div style="background:#fff;padding:24px;">
            <p style="margin:0 0 16px;color:#333;">您好，<strong>{request_info['requester']}</strong> 提交了一笔领料申请，共 <strong>{len(items)} 项</strong>物料，请审批：</p>
            
            <table style="width:100%;border-collapse:collapse;margin:0 0 16px;font-size:13px;">
                <thead>
                    <tr style="background:#f5f7fa;">
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:center;width:32px;">#</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:left;">工单号</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:left;">Part Number</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:right;">数量</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:right;">单价</th>
                    </tr>
                </thead>
                <tbody>
                    {item_rows}
                </tbody>
            </table>
            
            <p style="color:#999;font-size:12px;margin:0 0 20px;">
                <strong>备注：</strong>{request_info.get('remark', '无')}
            </p>
            
            <div style="text-align:center;margin:24px 0;">
                <a href="{approve_url}" style="display:inline-block;background:#67c23a;color:#fff;padding:12px 36px;border-radius:6px;text-decoration:none;font-size:15px;margin:0 6px;font-weight:600;">批准通过</a>
                <a href="{reject_url}" style="display:inline-block;background:#f56c6c;color:#fff;padding:12px 36px;border-radius:6px;text-decoration:none;font-size:15px;margin:0 6px;font-weight:600;">驳回</a>
        </div>
            <p style="color:#bbb;font-size:11px;text-align:center;margin:0;">此链接72小时内有效，请及时处理 | 物料领取看板系统</p>
        </div>
    </div>
    """
    
    return send_email(
        request_info.get('supervisor_email', ''), subject, html,
        module='approval',
        siteref=str(request_info.get('siteref', '') or ''),
        related_type='material_request',
        related_id=request_info.get('request_id'),
        related_key=str(request_info.get('request_id', '') or ''),
    )


def send_special_approval_email(approver, request_info):
    """特殊领用申请 - 3 级并行审批邮件（每个审批人一封，含通过/驳回链接）。

    Args:
        approver: {role_name, approver_name, email, token}
        request_info: {request_id, requester, request_time, siteref, remark,
                       items: [{part_number, quantity, price, total_amount, reason_name}], total_amount}
    """
    import html as _html

    def esc(v):
        return _html.escape(str(v if v is not None else ''), quote=True)

    items = request_info.get('items', [])
    total_amount = request_info.get('total_amount', 0)
    site_name = {'310': '苏州工厂', '330': '苏州二厂', '410': '槟城工厂'}.get(
        str(request_info.get('siteref', '') or ''), str(request_info.get('siteref', '') or ''))

    role_name = approver.get('role_name', '')
    approver_name = approver.get('approver_name', '')
    is_return = str(request_info.get('request_type') or '').strip() == 'special_return'
    type_label = '特殊领用物料退库申请' if is_return else '特殊领用物料申请'
    short_label = '特殊退库' if is_return else '特殊领用'
    reason_label = '退库原因' if is_return else '领用原因'
    subject = (f"[{short_label}审批-{role_name}] {site_name} - {request_info.get('requester', '')} "
               f"#{request_info.get('request_id', '')} 总金额:{total_amount}")

    item_rows = ''
    for i, it in enumerate(items):
        qty = it.get('quantity', '')
        price = it.get('price')
        total = it.get('total_amount')
        item_rows += f"""
        <tr>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:center;">{i + 1}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;">{esc(it.get('part_number', ''))}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:right;">{esc(qty)}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:right;">{esc(price if price is not None else '-')}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:right;">{esc(total if total is not None else '-')}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;">{esc(it.get('reason_name') or it.get('reason_code') or '-')}</td>
        </tr>"""

    approve_url = f"{Config.BASE_URL.rstrip('/')}/approve/{approver.get('token', '')}"
    reject_url = approve_url

    html = f"""
    <div style="max-width:720px;margin:0 auto;font-family:Arial,sans-serif;padding:20px;">
        <div style="background:#fff;padding:24px;">
            <p style="margin:0 0 8px;color:#333;">{esc(approver_name)} 您好：</p>
            <p style="margin:0 0 16px;color:#333;">
                <strong>{esc(request_info.get('requester', ''))}</strong> 提交了一笔<strong>{type_label}</strong>，
                您作为该申请的 <strong style="color:#e6a23c;">{esc(role_name)}</strong> 需要审批。
                （制造主管 / 计划员 / 成本会计 3 级并行审批，任意顺序，全部同意后进入仓库备料）
            </p>

            <table style="width:100%;border-collapse:collapse;margin:0 0 16px;font-size:13px;">
                <thead>
                    <tr style="background:#f5f7fa;">
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:center;width:32px;">#</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:left;">Part Number</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:right;">数量</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:right;">单价</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:right;">总金额</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:left;">{reason_label}</th>
                    </tr>
                </thead>
                <tbody>{item_rows}</tbody>
            </table>

            <p style="color:#666;font-size:12px;margin:0 0 4px;">
                申请单号：#{esc(request_info.get('request_id', ''))} &nbsp;|&nbsp;
                申请人：{esc(request_info.get('requester', ''))} &nbsp;|&nbsp;
                站点：{esc(request_info.get('siteref', '') or '-')} &nbsp;|&nbsp;
                申请时间：{esc(request_info.get('request_time', '') or '-')}
            </p>
            <p style="color:#999;font-size:12px;margin:0 0 20px;">
                <strong>备注：</strong>{esc(request_info.get('remark') or '无')}
            </p>

            <div style="text-align:center;margin:24px 0;">
                <a href="{approve_url}" style="display:inline-block;background:#67c23a;color:#fff;padding:12px 36px;border-radius:6px;text-decoration:none;font-size:15px;margin:0 6px;font-weight:600;">进入审批 / 批准通过</a>
                <a href="{reject_url}" style="display:inline-block;background:#f56c6c;color:#fff;padding:12px 36px;border-radius:6px;text-decoration:none;font-size:15px;margin:0 6px;font-weight:600;">进入审批 / 驳回</a>
            </div>
            <p style="color:#bbb;font-size:11px;text-align:center;margin:0;">请点击链接进入审批页面处理 | 物料领取看板系统</p>
        </div>
    </div>
    """
    return send_email(
        approver.get('email', ''), subject, html,
        module='approval',
        siteref=str(request_info.get('siteref', '') or ''),
        related_type='material_request',
        related_id=request_info.get('request_id'),
        related_key=str(request_info.get('request_id', '') or ''),
    )



def send_special_prep_email(request_info, stage='prepared'):
    """特殊领用/退库申请 - 备料结果通知申请人（料已备好 / 料已撤回）。

    Args:
        request_info: {request_id, requester, requester_email, siteref, request_type,
                       items:[{part_number, quantity, reason_name}], reason_code,
                       reason_desc, operator, remark}
        stage: 'prepared'（料已备好）/ 'withdrawn'（取消备料，料已撤回）
    返回 send_email 的布尔结果（收件人为空/失败返回 False，不抛异常）。
    """
    import html as _html

    def esc(v):
        return _html.escape(str(v if v is not None else ''), quote=True)

    email = str(request_info.get('requester_email') or '').strip()
    if not email:
        print(f"[特殊备料通知] 申请人 {request_info.get('requester')} 无邮箱，跳过发送")
        return False

    is_return = str(request_info.get('request_type') or '').strip() == 'special_return'
    short_label = '特殊退库' if is_return else '特殊领用'
    site_name = {'310': '苏州工厂', '330': '苏州二厂', '410': '槟城工厂'}.get(
        str(request_info.get('siteref') or ''), str(request_info.get('siteref') or ''))
    request_id = request_info.get('request_id', '')
    withdrawn = stage == 'withdrawn'

    subject = (f"[{short_label}] {site_name} - #{request_id} "
               + ('备料已撤回（料已撤回）' if withdrawn else '物料已备好'))

    item_rows = ''
    for i, it in enumerate(request_info.get('items', []) or []):
        item_rows += f"""
        <tr>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:center;">{i + 1}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;">{esc(it.get('part_number', ''))}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;text-align:right;">{esc(it.get('quantity', ''))}</td>
            <td style="padding:8px;border:1px solid #e8e8e8;">{esc(it.get('reason_name') or '-')}</td>
        </tr>"""

    reason_code = request_info.get('reason_code') or ''
    reason_desc = request_info.get('reason_desc') or ''
    reason_text = f"{reason_code} - {reason_desc}" if reason_desc else reason_code
    reason_line = (f'<p style="color:#666;font-size:12px;margin:0 0 4px;">'
                   f'<strong>Reason Code：</strong>{esc(reason_text or "-")}</p>')

    if withdrawn:
        headline = ('<strong style="color:#f56c6c;">您的特殊申请备料已取消，物料已撤回仓库</strong>，'
                    '如需重新领用/退库，请联系仓库重新备料。')
    else:
        headline = ('<strong style="color:#67c23a;">您的特殊申请物料已备好</strong>，'
                    '请按仓库通知办理后续手续。')

    html = f"""
    <div style="max-width:720px;margin:0 auto;font-family:Arial,sans-serif;padding:20px;">
        <div style="background:#fff;padding:24px;">
            <p style="margin:0 0 8px;color:#333;">{esc(request_info.get('requester', ''))} 您好：</p>
            <p style="margin:0 0 16px;color:#333;">{headline}</p>
            <table style="width:100%;border-collapse:collapse;margin:0 0 12px;font-size:13px;">
                <thead>
                    <tr style="background:#f5f7fa;">
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:center;width:32px;">#</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:left;">Part Number</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:right;">数量</th>
                        <th style="padding:8px;border:1px solid #e8e8e8;text-align:left;">{"退库原因" if is_return else "领用原因"}</th>
                    </tr>
                </thead>
                <tbody>{item_rows}</tbody>
            </table>
            {reason_line}
            <p style="color:#666;font-size:12px;margin:0 0 4px;">
                申请单号：#{esc(request_id)} &nbsp;|&nbsp;
                申请类型：{esc(short_label)} &nbsp;|&nbsp;
                申请人：{esc(request_info.get('requester', ''))} &nbsp;|&nbsp;
                站点：{esc(request_info.get('siteref', '') or '-')} &nbsp;|&nbsp;
                操作人：{esc(request_info.get('operator', '') or '-')}
            </p>
            <p style="color:#999;font-size:12px;margin:0;">{esc(request_info.get('remark') or '')}</p>
        </div>
    </div>
    """
    return send_email(
        email, subject, html,
        module='special_prep',
        siteref=str(request_info.get('siteref', '') or ''),
        related_type='material_request',
        related_id=request_id,
        related_key=str(request_id or ''),
    )
