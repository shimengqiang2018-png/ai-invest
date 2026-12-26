#!/usr/bin/env python3
"""Read-only production checks; persistent, deduplicated operational alerts.

Root is used only to read system status/logs, then privileges are permanently
removed. Business writes are limited to health documents under the operations
runtime. No account, plan, order, signal or execution setting is changed.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[1]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import argparse
from collections import Counter
from contextlib import closing
import http.client
from datetime import datetime,timedelta
import json
import logging
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import uuid
from zoneinfo import ZoneInfo

try:
    import service_logging
except ImportError:  # ops release may load service_logging from the business tree
    service_logging = None

CN=ZoneInfo('Asia/Shanghai')
VERSION='production-log-guard-v1'
UNITS=('ai-invest-web','nginx','ai-invest-web-tls')
REQUIRED_ACTIVE=('ai-invest-web','nginx')
ERROR=re.compile(r'^(Traceback \(most recent call last\):|(?:[A-Za-z_][\w]*\.)?(?:OperationalError|DatabaseError|IntegrityError|PermissionError|ModuleNotFoundError|SyntaxError|MemoryError|OSError|ValueError|RuntimeError|KeyError|TypeError):)')

def issue(key,title,details,delay=0,level='warning'):
    return {'key':key,'title':title,'details':details,'delay_seconds':delay,'level':level}

def command(args):
    result=subprocess.run(args,capture_output=True,text=True,timeout=8)
    if result.returncode:raise RuntimeError('command_exit_'+str(result.returncode))
    return result.stdout

def parse_journal(raw):
    counts={};http={}
    for line in raw.splitlines():
        try:row=json.loads(line)
        except (ValueError,TypeError):continue
        unit=row.get('_SYSTEMD_UNIT','unknown');message=row.get('MESSAGE','')
        if not isinstance(message,str):continue
        for text in message.splitlines():
            match=ERROR.match(text)
            if match:
                # Never retain arbitrary log text that could contain credentials.
                category='Traceback' if text.startswith('Traceback') else text.split(':',1)[0]
                counts.setdefault(unit,Counter())[category]+=1
        if re.search(r'^web \w+ \S+ 5\d\d\b',message):http[unit]=http.get(unit,0)+1
    return {u:dict(v) for u,v in counts.items()},http

PUBLIC_HOST = "8.133.225.219"


def check_route(path, *, local=False):
    """Probe the first response without credentials, proxies or redirect following."""
    connection = (http.client.HTTPConnection("127.0.0.1", 8766, timeout=4) if local
                  else http.client.HTTPSConnection(PUBLIC_HOST, timeout=4))
    with closing(connection) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        if path == "/workspace":
            # Nginx may expand a relative Location to the same HTTPS origin.
            if response.status != 302 or response.getheader("Location") not in ("/", f"https://{PUBLIC_HOST}/"):
                raise ValueError("Expected anonymous workspace redirect to /")
            return
        if response.status != 200:
            raise ValueError("Unexpected status for " + path)
        body = response.read(32768)
        if path == "/healthz":
            value = json.loads(body)
            if value.get("ok") is not True or value.get("service") != "workspace":
                raise ValueError("Unexpected login service")
        else:
            marker = {"/": b'src="/landing.js"', "/dbp/": "<title>DBP策略台".encode()}[path]
            if marker not in body or b'id="login-form"' not in body:
                raise ValueError("Unexpected page for " + path)


def public_routes(dbp=True):
    return ("/healthz", "/", "/workspace") + (("/dbp/",) if dbp else ())


def collect_system(now):
    issues=[];evidence={}
    try:
        raw=command(['systemctl','show',*UNITS,'--no-pager','--property=Id,ActiveState,Result,NRestarts,ExecMainStatus'])
        units={}
        for block in raw.strip().split('\n\n'):
            fields=dict(l.split('=',1) for l in block.splitlines() if '=' in l)
            if fields.get('Id'):units[fields['Id']]=fields
        evidence['units']=units
        for name in UNITS:
            fields=units.get(name+'.service',{})
            if not fields:issues.append(issue('unit:'+name,name+'状态不可读取','systemctl未返回该服务',60));continue
            if name in REQUIRED_ACTIVE and fields.get('ActiveState')!='active':
                issues.append(issue('unit:'+name,name+'未正常运行','状态：'+fields.get('ActiveState','unknown'),60,'critical'))
            elif name not in REQUIRED_ACTIVE and fields.get('Result') not in ('success',None):
                issues.append(issue('task:'+name,name+'上次任务失败','Result='+fields.get('Result','unknown'),0,'critical'))
    except Exception as exc:issues.append(issue('system_status','无法读取系统服务状态',type(exc).__name__,60))
    try:
        raw=command(['journalctl',*[v for name in (*UNITS,'ai-invest-production-guard') for v in ('-u',name)],'--since','3 minutes ago','--no-pager','-n','600','-o','json'])
        errors,http=parse_journal(raw);evidence.update(log_error_categories=errors,http_5xx=http)
        for unit,categories in errors.items():
            issues.append(issue('log:'+unit,unit+'检测到程序异常','最近三分钟异常类型：'+json.dumps(categories,ensure_ascii=False),0,'critical'))
        for unit,count in http.items():issues.append(issue('http5xx:'+unit,unit+'返回服务端错误','最近三分钟5xx次数：'+str(count)))
    except Exception as exc:issues.append(issue('log_access','生产日志读取失败',type(exc).__name__,60,'critical'))
    for path, local in [("/healthz", True)] + [(p, False) for p in public_routes()]:
        label = "本机后端" if local else "公网HTTPS" + path
        try:
            check_route(path, local=local)
            evidence[label] = "ok"
        except Exception as exc:
            issues.append(issue("health:" + label, label + " 路由检查失败", type(exc).__name__, 60, "critical"))
    try:
        stat=os.statvfs(os.getenv("ETF_DBP_RUNTIME", "/var/lib/ai-invest-dbp"));used=(1-stat.f_bavail/stat.f_blocks)*100
        evidence['disk_used_percent']=round(used,1)
        if used>=85:issues.append(issue('disk','服务器磁盘空间不足',f'已使用{used:.1f}%',60,'critical' if used>=95 else 'warning'))
    except OSError as exc:issues.append(issue('disk_access','磁盘检查失败',type(exc).__name__,60))
    return issues,evidence

def collect_dbp(now):
    """After dropping root, inspect the DBP installation independently of the main DB."""
    try:
        runtime = Path(os.getenv("ETF_DBP_RUNTIME", "/var/lib/ai-invest-dbp"))
        if not runtime.exists() and not Path("/etc/systemd/system/ai-invest-dbp-web.service").exists():
            return [], {"disabled": True}
        from modules.etf_workspace.dbp.production_checks import collect
        return collect(now, command, issue, runtime)
    except Exception as exc:
        return [issue("dbp:guard", "DBP 巡检无法运行", type(exc).__name__, 60, "critical")], {}


def atomic_file(path,value):
    path=Path(path);tmp=path.with_name(path.name+'.tmp')
    with tmp.open('w') as file:json.dump(value,file,ensure_ascii=False);file.flush();os.fsync(file.fileno())
    os.chmod(tmp,0o600);os.replace(tmp,path)

def _notifier():
    # The ops script loads the business tree only after dropping privileges.
    if __package__:
        from . import feishu_notify
    else:
        import feishu_notify
    return feishu_notify


def advance(state,issues,now,send):
    """At most one alert batch and one recovery batch per poll, safe on outages."""
    epoch=now.timestamp();state.setdefault('incidents',{});state.setdefault('pending_events',[])
    current={i['key']:i for i in issues};due=[];cleared=[]
    for key,value in current.items():
        record=state['incidents'].setdefault(key,{'first_seen':epoch,'last_sent':None})
        if record.get('clear_since') is not None:
            if key.startswith('dbp:') and epoch-record['clear_since']>=120:
                record['last_sent']=None
                record.pop('delivery_unknown_at', None)
            record['first_seen']=epoch
        record.update(issue=value,last_seen=epoch,clear_since=None)
        # Stage failures are already announced by DBP itself. Its independent
        # guard sends each incident once, without overnight repeat messages.
        if record.get('delivery_unknown_at'):
            continue
        repeat = not key.startswith('dbp:') and record['last_sent'] is not None and epoch-record['last_sent']>=1800
        if epoch-record['first_seen']>=value['delay_seconds'] and (record['last_sent'] is None or repeat):due.append(key)
    for key,record in list(state['incidents'].items()):
        if key in current:continue
        if record.get('clear_since') is None:record['clear_since']=epoch
        if epoch-record['clear_since']<120:continue
        if record['last_sent'] is None:del state['incidents'][key]
        else:cleared.append(key)
    for kind,keys in (('alert',due),('recovery',cleared)):
        if not keys:continue
        message=('生产巡检告警' if kind=='alert' else '生产巡检恢复')+f"\n{now:%m-%d %H:%M:%S}\n"
        included=[]
        for key in keys[:8]:
            record=state['incidents'][key];value=record['issue']
            line=(f"[{value['level']}] {value['title']}\n{value['details'][:100]}；持续约{int(epoch-record['first_seen'])}秒\n" if kind=='alert' else value['title']+'：连续两分钟未再检测到此项异常\n')
            if len((message+line).encode())>1700:break
            message+=line;included.append(key)
        message+=('只检测报告，未自动改动交易或重启服务。' if kind=='alert' else '仅表示检查窗口恢复，不证明根因已永久修复。')
        try:
            response=send(message)
            if response.get('errcode')!=0:raise RuntimeError('notification_not_accepted')
            for key in included:
                record=state['incidents'][key]
                state['pending_events'].append({'id':uuid.uuid4().hex,'at':now.isoformat(),'event':kind,'key':key,'issue':record['issue']})
                if kind=='alert':record['last_sent']=epoch;record.pop('send_error',None)
                else:del state['incidents'][key]
        except Exception as exc:
            for key in included:
                record = state['incidents'][key]
                record['send_error'] = type(exc).__name__
                if key.startswith('dbp:') and isinstance(exc, _notifier().DeliveryUnknown):
                    # An absent receipt is neither a rejection nor an acknowledgement.
                    state['pending_events'].append(dict(id=uuid.uuid4().hex, at=now.isoformat(),
                        event=kind + '_unknown', key=key, issue=record['issue']))
                    if kind == 'alert':
                        record['delivery_unknown_at'] = now.isoformat()
                    else:
                        del state['incidents'][key]
    state.update(version=VERSION,last_check_at=now.isoformat())
    return state


def run(args):
    global service_logging
    now=datetime.now(CN)
    system_issues,system=collect_system(now)
    # Read privileged system logs first; all state and network writes run as the
    # existing unprivileged service account.
    if os.geteuid()==0:
        user=pwd.getpwnam('ai-invest-monitor');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
        # ProtectHome can hide root's private config after the uid switch.
        # Preserve an explicit private-file override from an installed drop-in.
        os.environ.setdefault('AI_INVEST_NOTIFICATION_ENV',
                              str(Path(args.state).parent / '.config/ai-invest/notifications.env'))
    sys.path[:0]=[str(Path(args.app_root).resolve()),str(Path(args.app_root).resolve()/'tools')]
    if service_logging is None:
        try:import service_logging
        except ImportError:pass
    log=logging.getLogger('ai_invest.production-guard')
    if service_logging is not None:
        log=service_logging.setup('production-guard',console=False)
    log.info('start version=%s runtime=%s',VERSION,args.runtime)
    state_path=Path(args.state);runtime=Path(args.runtime)
    try:state=json.loads(state_path.read_text())
    except FileNotFoundError:state={}
    except (ValueError,OSError):state={};system_issues.append(issue('guard_state','巡检去重状态读取失败','将重新建立巡检状态，未改业务数据',0,'critical'))
    previous_restarts=state.get('restart_counts',{})
    current_restarts={unit:int(fields.get('NRestarts','0')) for unit,fields in system.get('units',{}).items()}
    for unit,count in current_restarts.items():
        if unit in previous_restarts and count>previous_restarts[unit]:system_issues.append(issue('restart:'+unit,unit+'发生进程自动重启',f'本轮新增重启{count-previous_restarts[unit]}次',0))
    state['restart_counts']=current_restarts
    dbp_issues,system['dbp']=collect_dbp(now)
    system_issues.extend(dbp_issues)
    notifier = _notifier()
    try:
        configured = notifier.is_configured()
    except (OSError, ValueError):
        configured = False
    if not configured:
        system_issues.append(issue("notification_config", "巡检飞书通知未配置",
                                   "请检查共享通知环境文件，告警将保留在本机", 0, "critical"))
    advance(state,system_issues,now,notifier.send_text)
    atomic_file(state_path,state)
    health={'version':VERSION,'at':now.isoformat(),'status':'issues' if system_issues else 'ok','issues':system_issues,
            'incidents':state['incidents'],'system':system,'interval_seconds':60,'automatic_remediation':False}
    try:
        health_dir=runtime/'health'
        health_dir.mkdir(parents=True,exist_ok=True)
        atomic_file(health_dir/'production-monitor.json',health)
        events=health_dir/'production-monitor-events'
        events.mkdir(parents=True,exist_ok=True)
        pending=state['pending_events']
        for event in pending:atomic_file(events/f"{event['id']}.json",event)
        state['pending_events']=[];atomic_file(state_path,state)
    except Exception as exc:
        log.warning('health persistence failed error=%s',type(exc).__name__)
        print(json.dumps({'health_persistence_error':type(exc).__name__}),flush=True)
    summary={'at':now.isoformat(),'version':VERSION,'status':health['status'],'issue_keys':[i['key'] for i in system_issues],
             'pending_notifications':sum(bool(i.get('send_error')) for i in state['incidents'].values())}
    log.info('done status=%s issues=%s pending_notifications=%s',health['status'],len(system_issues),
             summary['pending_notifications'])
    print(json.dumps(summary),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app-root',default='/opt/ai-invest-intraday/current')
    parser.add_argument('--runtime', default='/var/lib/ai-invest-ops')
    parser.add_argument('--check-routes', choices=('workspace', 'dbp'),
                        help='check HTTPS routing only, without state updates or notifications')
    parser.add_argument('--state',default='/var/lib/ai-invest-ops/guard-state.json')
    args=parser.parse_args()
    if args.check_routes:
        for path in public_routes(dbp=args.check_routes == 'dbp'):
            check_route(path)
        return
    started=datetime.now(CN)
    try:run(args)
    except BaseException as exc:
        text='%s: %s'%(type(exc).__name__,exc)
        if service_logging is not None:text=service_logging.exception_text(exc)
        logging.getLogger('ai_invest.production-guard').exception('failed error=%s',text)
        raise
    logging.getLogger('ai_invest.production-guard').info('exit elapsed=%.2fs',(datetime.now(CN)-started).total_seconds())


if __name__=='__main__':main()
