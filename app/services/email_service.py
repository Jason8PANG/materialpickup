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
