#!/usr/bin/env python3
"""Read-only production checks; persistent, deduplicated operational alerts.

Root is used only to read system status/logs, then privileges are permanently
removed. Business writes are limited to health documents via the storage layer.
No account, plan, order, signal or execution setting is changed.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[1]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import argparse
from collections import Counter
from datetime import datetime,timedelta
import json
import logging
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import urllib.request
import uuid
from zoneinfo import ZoneInfo

try:
    import service_logging
except ImportError:  # ops release may load service_logging from the business tree
    service_logging = None

CN=ZoneInfo('Asia/Shanghai')
VERSION='production-log-guard-v1'
UNITS=('ai-invest-web','ai-invest-intraday','nginx','ai-invest-analysis','ai-invest-review','ai-invest-review-backup','ai-invest-web-tls','ai-invest-intraday-replan')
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
            if name in UNITS[:3] and fields.get('ActiveState')!='active':
                issues.append(issue('unit:'+name,name+'未正常运行','状态：'+fields.get('ActiveState','unknown'),60,'critical'))
            elif name not in UNITS[:3] and fields.get('Result') not in ('success',None):
                issues.append(issue('task:'+name,name+'上次任务失败','Result='+fields.get('Result','unknown'),0,'critical'))
    except Exception as exc:issues.append(issue('system_status','无法读取系统服务状态',type(exc).__name__,60))
    try:
        raw=command(['journalctl',*[v for name in (*UNITS,'ai-invest-production-guard') for v in ('-u',name)],'--since','3 minutes ago','--no-pager','-n','600','-o','json'])
        errors,http=parse_journal(raw);evidence.update(log_error_categories=errors,http_5xx=http)
        for unit,categories in errors.items():
            issues.append(issue('log:'+unit,unit+'检测到程序异常','最近三分钟异常类型：'+json.dumps(categories,ensure_ascii=False),0,'critical'))
        for unit,count in http.items():issues.append(issue('http5xx:'+unit,unit+'返回服务端错误','最近三分钟5xx次数：'+str(count)))
    except Exception as exc:issues.append(issue('log_access','生产日志读取失败',type(exc).__name__,60,'critical'))
    for url,label in (('http://127.0.0.1:8766/healthz','本机后端'),('https://8.133.225.219/healthz','公网HTTPS')):
        try:
            with urllib.request.urlopen(url,timeout=4) as response:
                value=json.loads(response.read(256));assert response.status==200 and value.get('ok') is True
            evidence[label]='ok'
        except Exception as exc:issues.append(issue('health:'+label,label+'健康检查失败',type(exc).__name__,60,'critical'))
    try:
        stat=os.statvfs('/var/lib/ai-invest-intraday');used=(1-stat.f_bavail/stat.f_blocks)*100
        evidence['disk_used_percent']=round(used,1)
        if used>=85:issues.append(issue('disk','服务器磁盘空间不足',f'已使用{used:.1f}%',60,'critical' if used>=95 else 'warning'))
    except OSError as exc:issues.append(issue('disk_access','磁盘检查失败',type(exc).__name__,60))
    return issues,evidence

def app_checks(now,workspace,report,review,snapshots,trading_day,market_open):
    issues=[]
    if not trading_day:return issues
    today=now.date().isoformat()
    if '09:10'<=now.strftime('%H:%M') and (report.get('status')!='complete' or report.get('plan_date')!=today):
        issues.append(issue('preopen:'+today,'当日盘前计划未按时完成','09:10后仍无当日完整计划；状态：'+str(report.get('status','missing')),0,'critical'))
    if now.strftime('%H:%M')>='15:20' and review.get('status') not in ('complete',):
        issues.append(issue('review:'+today,'当日收盘复盘未完成','状态：'+str(review.get('status','missing')),120))
    if not market_open:return issues
    plans=[p for p in workspace['plans'] if p['config']['plan_date']==today and p['status']=='published']
    if report.get('status')=='complete' and not plans:issues.append(issue('plans_missing','盘前分析完成但没有当日监控计划','计划索引与当日报告不一致',0,'critical'))
    for plan in plans:
        cfg=plan['config'];snap=snapshots.get(plan['id'],{});symbol=cfg['symbol'];at=snap.get('at')
        try:age=(now-datetime.fromisoformat(at)).total_seconds() if at else 999999
        except (ValueError,TypeError):age=999999
        if age>180:
            issues.append(issue('heartbeat:'+symbol,cfg.get('name',symbol)+'监控结果未更新',f'最近采样年龄{age:.0f}秒，门槛180秒',60,'critical'));continue
        # Expected opening/lunch warmup does not count as a data outage.
        clock=now.strftime('%H:%M')
        if clock<'09:55' or '13:00'<=clock<'13:10':continue
        status=snap.get('underlying_status',snap.get('status'))
        if status in ('unavailable','etf_bars_unavailable','etf_bars_unaligned'):
            issues.append(issue('feed:'+symbol,cfg.get('name',symbol)+'标的行情持续不可用','状态：'+status+'；缺少完整证据，继续暂停新增入场',300))
        for role,health in snap.get('reference_health',{}).items():
            code=health.get('code')
            if code=='ready' or (code=='advisory_excluded' and health.get('required') is False):continue
            ref=cfg.get('reference_ids',{}).get(role,role) if role!='etf' else symbol
            key='feed:'+str(ref)
            reason=health.get('reason','行情证据不足')
            # No raw server log text, URLs or model input is used in notices.
            issues.append(issue(key,health.get('name',ref)+'行情持续不可用于新增入场',reason+'；可能为停牌、源延迟或数据缺口，尚未归因',300))
    return list({i['key']:i for i in issues}.values())

def backup_issues(runtime, now, review, receipt):
    from modules.etf_workspace.review_backup import current_receipt
    if now.strftime('%H:%M') < '16:45' or current_receipt(runtime, now.date(), review, receipt):
        return []
    if receipt.get('status') == 'running' and receipt.get('date') == str(now.date()):
        try:
            if timedelta() <= now - datetime.fromisoformat(receipt['at']) < timedelta(minutes=30):
                return []
        except (KeyError, TypeError, ValueError):
            pass
    return [issue('review-backup:'+str(now.date()), '收盘备份缺失、过期或失败',
                  '状态：'+str(receipt.get('status','missing')), 120, 'critical')]


def collect_app(runtime,now):
    import modules.etf_workspace.storage as storage
    import modules.etf_workspace.daily_plan_data as data
    import modules.etf_workspace.intraday_t_monitor as monitor
    if not (runtime/storage.DB_NAME).is_file():raise FileNotFoundError('production_database_missing')
    repo=storage.open_repository(runtime);workspace=repo.workspace();day=str(now.date())
    report=repo.read_document(runtime/'analysis'/day/'report.json',{})
    review=repo.read_document(runtime/'reviews'/f'{day}.json',{})
    snapshots={p['id']:repo.read_document((runtime if p.get('legacy_runtime') else runtime/'plan-runs'/p['id'])/'snapshot.json',{}) for p in workspace['plans'] if p['config']['plan_date']==day}
    trading = data.trading_day(now.date())
    issues=app_checks(now,workspace,report,review,snapshots,trading,monitor.market_open(now))
    if trading:
        issues.extend(backup_issues(runtime, now, review, repo.read_document(runtime/'health/backup.json',{})))
    return repo,issues,{'plan_status':report.get('status'),'review_status':review.get('status'),'today_plans':len(snapshots)}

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
    # Read privileged system logs first; all DB/state/network writes run as the
    # existing unprivileged service account, keeping SQLite WAL ownership valid.
    if os.geteuid()==0:
        user=pwd.getpwnam('ai-invest-monitor');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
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
    repo=None;app={}
    try:
        repo,app_issues,app=collect_app(runtime,now);system_issues.extend(app_issues)
        repo.write_document(runtime/'health/production-monitor.json',{'version':VERSION,'at':now.isoformat(),'phase':'checking'})
    except Exception as exc:system_issues.append(issue('database','生产数据库或应用证据无法读写',type(exc).__name__,0,'critical'))
    dbp_issues,system['dbp']=collect_dbp(now)
    system_issues.extend(dbp_issues)
    advance(state,system_issues,now,_notifier().send_text)
    # The operational state file is a separate alarm dedup fallback if DB is
    # unavailable. It never substitutes for account/plan/signal business data.
    atomic_file(state_path,state)
    health={'version':VERSION,'at':now.isoformat(),'status':'issues' if system_issues else 'ok','issues':system_issues,
            'incidents':state['incidents'],'system':system,'app':app,'interval_seconds':60,'automatic_remediation':False}
    if repo:
        try:
            repo.write_document(runtime/'health/production-monitor.json',health)
            pending=state['pending_events']
            for event in pending:repo.write_document(runtime/'health/production-monitor-events'/f"{event['id']}.json",event)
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
    parser.add_argument('--runtime',default='/var/lib/ai-invest-intraday')
    parser.add_argument('--state',default='/var/lib/ai-invest-ops/guard-state.json')
    args=parser.parse_args()
    started=datetime.now(CN)
    try:run(args)
    except BaseException as exc:
        text='%s: %s'%(type(exc).__name__,exc)
        if service_logging is not None:text=service_logging.exception_text(exc)
        logging.getLogger('ai_invest.production-guard').exception('failed error=%s',text)
        raise
    logging.getLogger('ai_invest.production-guard').info('exit elapsed=%.2fs',(datetime.now(CN)-started).total_seconds())


if __name__=='__main__':main()
