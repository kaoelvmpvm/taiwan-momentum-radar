"""Frozen D6-M + I2 research signals. No broker, no orders, no personal holdings."""
import csv, io, json, math, re, time
from datetime import datetime, time as dt_time
from pathlib import Path
import pandas as pd
import requests
import radar
from momentum_alert import is_extreme

ROOT=Path(__file__).resolve().parent
STATE=ROOT/'d6m_state.json'
DATA=ROOT/'site/data.json'
CACHE=ROOT/'.d6m-raw'
BACKUP=('1216','2881','2412','0050')
CORE=('2330',)+BACKUP
NAMES={'2330':'台積電','1216':'統一','2881':'富邦金','2412':'中華電','0050':'元大台灣50'}
VERSION='D6-M v1.0'
def read(path): return json.loads(path.read_text(encoding='utf-8'))
def write(path,data):
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    tmp.replace(path)
def core_decision(current, r12, r6):
    if current not in CORE or not all(k in r6 for k in BACKUP):
        raise ValueError('missing core input')
    relative=(1+r12['2330']/100)/(1+r12['0050']/100)-1
    ranked=sorted(BACKUP,key=lambda k:(-r6[k],BACKUP.index(k)))
    target=current
    if current=='2330' and relative<0:target=ranked[0]
    elif current!='2330' and relative>0 and r12['2330']>0:target='2330'
    return {'from':current,'target':target,'relative_12m':relative*100,'tsmc_12m':r12['2330'],'0050_12m':r12['0050'],
            'backups':[{'code':k,'name':NAMES[k],'r6':r6[k]} for k in ranked],'action':'switch' if current!=target else 'hold'}
def rank_i2(rows, prior):
    for row in rows:row.pop('i2_rank',None)
    eligible=[r for r in rows if r['r6'] is not None and r.get('price_eligible',True)]
    ordered=sorted(eligible,key=lambda r:(-r['r6'],r['code']))
    top={r['code'] for r in ordered[:math.ceil(.3*len(ordered))]}
    ranks={r['code']:i+1 for i,r in enumerate(ordered)}
    previous=set(prior['top30']) if prior is not None else None
    for r in rows:
        c=r['code'];r['rank6']=ranks.get(c);r['top30']=c in top
        r['persistent']=None if previous is None else c in top and c in previous
        r['selected']=False
    candidates=[r for r in rows if r['persistent'] and r['r6']>0 and r['t20'] is not None]
    candidates.sort(key=lambda r:(-r['t20'],r['code']))
    selected=[r['code'] for r in candidates[:10]]
    for i,r in enumerate(candidates):r['i2_rank']=i+1;r['selected']=r['code'] in selected
    return sorted(top), selected
def calendar():
    c=read(ROOT/'paper_calendar.json')
    if c['sessions']!=sorted(set(c['sessions'])):raise ValueError('invalid official calendar')
    return c
def expected_session(now,c):
    day=now.date().isoformat()
    if not c['valid_from']<=day<=c['valid_through']:raise ValueError('交易日曆需更新')
    candidates=[d for d in c['sessions'] if d<day or (d==day and now.time()>=dt_time(16,0))]
    if not candidates:raise ValueError('缺少可驗證交易日')
    return candidates[-1]
def report_dates(value):
    """Recognise explicit Gregorian/ROC exchange report dates; never infer a day."""
    dates=set()
    value=str(value or '')
    def add(y,m,d):
        try:dates.add(datetime(int(y)+(1911 if len(y)==3 else 0),int(m),int(d)).date().isoformat())
        except ValueError:pass
    for y,m,d in re.findall(r'(?<!\d)(\d{3,4})年\s*(\d{1,2})月\s*(\d{1,2})日',value):add(y,m,d)
    for y,m,d in re.findall(r'(?<!\d)(\d{3,4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)',value):add(y,m,d)
    for y,m,d in re.findall(r'(?<!\d)(\d{3,4})(\d{2})(\d{2})(?!\d)',value):add(y,m,d)
    return dates
def date_and_fields(x,day,field):
    dates=report_dates(x.get('date'))|report_dates(x.get('title'))
    if x.get('stat')!='OK' or dates!={day}:
        raise ValueError(f'日期不符或未發布 {day}（報表日期：{",".join(sorted(dates)) or "未提供"}；證交所狀態：{str(x.get("stat","未提供"))[:120]}）')
    fields={'證券代號',field};ts=[t for t in x.get('tables',[]) if fields<=set(t.get('fields',[]))]
    if fields<=set(x.get('fields',[])):ts.append(x)
    if len(ts)!=1:raise ValueError('資料欄位不符')
    t=ts[0];ci=t['fields'].index('證券代號');vi=t['fields'].index(field);out={}
    for r in t['data']:
        try:
            c=str(r[ci]).strip();v=float(str(r[vi]).replace(',','').strip())
            if not re.fullmatch(r'[0-9]{4,6}[A-Z0-9]*',c):continue
            if not math.isfinite(v) or v<0:continue
        except (ValueError,TypeError,IndexError):continue
        if c in out:raise ValueError('重複代碼')
        out[c]=v
    if len(out)<500 or out.get('2330',0)<=0:raise ValueError('市場資料不完整')
    if field=='發行股數' and not 10e9<out['2330']<40e9:raise ValueError('股數單位異常')
    return out
def parse_report_csv(content,day,field):
    """Fallback format for exactly the same official daily report."""
    try:body=content.decode('utf-8-sig')
    except UnicodeDecodeError:body=content.decode('cp950')
    rows=[[v.strip().lstrip('=') .strip('"') for v in r] for r in csv.reader(io.StringIO(body))]
    headers=[i for i,r in enumerate(rows) if {'證券代號',field}<=set(r)]
    if len(headers)!=1:raise ValueError('CSV報表欄位不符')
    i=headers[0]
    # Reports can contain multiple sections. Match the dated heading of this table.
    title=next((' '.join(r) for r in reversed(rows[:i]) if report_dates(' '.join(r))), '')
    data=[]
    for r in rows[i+1:]:
        if not r or not any(r):break
        if len(r)<len(rows[i]):break
        data.append(r)
    report={'stat':'OK','title':title,'fields':rows[i],'data':data}
    date_and_fields(report,day,field)
    return report
def response_detail(response):
    """Keep a short diagnostic of rejected public responses, not secrets or whole reports."""
    if response is None:return '未收到HTTP回應'
    status=getattr(response,'status_code','unknown')
    ct=getattr(response,'headers',{}).get('Content-Type','unknown')
    raw=getattr(response,'content',b'')
    if not isinstance(raw,bytes):return f'HTTP {status}；Content-Type {ct}'
    prefix=' '.join(raw[:240].decode('utf-8-sig',errors='replace').split())[:150]
    return f'HTTP {status}；Content-Type {ct}；{len(raw)} bytes；前段：{prefix}'

class SharesPending(ValueError):
    '''TWSE explicitly reports that the requested shares date is not available yet.'''

def awaiting_publication(asof, now, cal):
    next_day=next((d for d in cal['sessions'] if d>asof),None)
    return bool(next_day and (now.date().isoformat(),now.time())<(next_day,dt_time(8,0)))

def daily_table(day,kind):
    field='成交股數' if kind=='volume' else '發行股數'
    p=CACHE/f'{day}_{kind}.json'
    if p.exists():
        try:return date_and_fields(read(p),day,field)
        except Exception as exc:
            print(f'{day} {kind}: 快取稽核失敗，重新下載：{str(exc)[:160]}',flush=True)
            p.unlink()
    url='https://www.twse.com.tw/rwd/zh/'+('afterTrading/MI_INDEX' if kind=='volume' else 'fund/MI_QFIIS')
    # Identical report and date in both formats; never substitute a different session.
    params={'date':day.replace('-',''),('type' if kind=='volume' else 'selectType'):'ALLBUT0999'}
    errors=[]
    pending=False
    for i in range(3):
        for fmt in ('json','csv'):
            response=None
            if fmt=="json":pending=False
            try:
                response=requests.get(url,params={'date':params['date'],'response':fmt,**{k:v for k,v in params.items() if k!='date'}},headers={'User-Agent':'Mozilla/5.0'},timeout=25)
                response.raise_for_status()
                x=response.json() if fmt=='json' else parse_report_csv(response.content,day,field)
                if fmt=='json' and kind=='shares':
                    pending=x.get('stat')=='查詢日期大於可查詢最大日期，請重新查詢!' and x.get('total')==0
                out=date_and_fields(x,day,field)
                CACHE.mkdir(exist_ok=True)
                write(p,x)
                print(f'{day} {kind}: 官方 {fmt.upper()} 稽核通過，{len(out)} 筆',flush=True)
                time.sleep(1.3);return out
            except Exception as exc:
                error=f'{fmt}: {type(exc).__name__}: {str(exc)[:180]}；{response_detail(response)}'
                errors.append(error)
                print(f'{day} {kind} attempt {i+1}: {error}',flush=True)
        if pending:
            raise SharesPending(f'{day} 發行股數尚未公布')
        if i<2:time.sleep(3*(i+1))
    raise ValueError(f'{day} {kind}: {"；".join(errors[-2:])}')

def collect_turnover(days,codes):
    if len(days)!=20 or len(set(days))!=20:raise ValueError('20個不同交易日不足')
    totals={c:0. for c in codes};missing=set();errors=[];verified=0
    pending=False
    deadline=time.monotonic()+8*60
    # A missing latest report must not prevent all older dated reports from being saved.
    for day in reversed(days):
        if time.monotonic()>=deadline:
            errors.append('下載時間上限；已驗證報表保留供下次重試')
            break
        values={}
        for kind in ('volume','shares'):
            try:values[kind]=daily_table(day,kind)
            except SharesPending as exc:
                pending=day==days[-1] and kind=='shares'
                errors.append(str(exc))
            except Exception as exc:errors.append(f'{day} {kind}: {str(exc)[:240]}')
        if len(values)!=2:continue
        v,s=values['volume'],values['shares'];verified+=1
        for c in codes:
            if c not in v or s.get(c,0)<=0:missing.add(c)
            else:totals[c]+=100*v[c]/s[c]
    print(f'換手率整日報表稽核：{verified}/20；缺漏報表 {len(errors)} 份',flush=True)
    if pending and verified==19 and len(errors)==1 and not missing:
        raise SharesPending(errors[0])
    if errors:raise ValueError(f'{verified}/20 日完整；缺漏 {len(errors)} 份：'+'；'.join(errors[:4]))
    return {c:None if c in missing else totals[c] for c in codes}
def fetch_prices(now,cal):
    radar.OUT.mkdir(exist_ok=True);CACHE.mkdir(exist_ok=True)
    funds=radar.fund_snapshot(expected_session(now,cal),cache=CACHE);asof=funds['0050']['date']
    if asof!=expected_session(now,cal) or any(f['date']!=asof for f in funds.values()):raise ValueError(f'投信/預期行情日未同步：{asof} / {expected_session(now,cal)}')
    pool={c:(n,f) for f,info in funds.items() for c,n in info['members'].items()}
    if len(pool)!=150:raise ValueError('候選池非150檔')
    market=radar.dated_official_market(asof)
    frames,errors=radar.get_history(sorted(set(pool)|set(CORE)),asof)
    t=pd.Timestamp(asof);bench=frames['0050']
    base12=radar.baseline_date(bench,asof)
    cutoff6=t-pd.DateOffset(months=6);base6=bench.loc[:cutoff6].index[-1]
    if (cutoff6-base6).days>10:raise ValueError('缺少六個月共同交易日')
    # Core uses exact prior month-end, same as the historical D6-M backtest.
    def corebase(n):
        m=t.to_period('M')-n
        dates=bench.index[bench.index.to_period('M')==m]
        if len(dates)==0:raise ValueError('缺少核心月末基準')
        return dates[-1]
    cb12,cb6=corebase(12),corebase(6)
    corrected={};r12={};r6core={};rows=[];issues=[]
    for c in sorted(set(pool)|set(CORE)):
        try:
            if c in errors or c not in frames or c not in market:raise ValueError(errors.get(c,'缺少行情'))
            f=frames[c];event=radar.FACE_VALUE_EVENTS.get(c)
            if event and base12<=pd.Timestamp(event['last_old']) and t>=pd.Timestamp(event['first_new']):
                evidence=read(ROOT/'verified_corporate_actions.json')
                old,new,lookup,_=radar.verified_event_quotes(c,event,evidence,radar.dated_official_market)
                f,_=radar.verify_suspended_rows(f,event,c,lookup)
                f,_=radar.reconcile_face_value(f,event,old,new)
            score=radar.momentum(f,asof,base12,market[c][1])
            corrected[c]=f;r12[c]=score
            if c in CORE:
                for b in (cb6,cb12):
                    if b not in f.index:raise ValueError('缺少核心月末價')
                    if (f.loc[b:t,'Adj Close'].pct_change().abs()>.35).any():raise ValueError('核心還原價異常')
                r6core[c]=100*(f.at[t,'Adj Close']/f.at[cb6,'Adj Close']-1)
            if c in pool:
                if base6 not in f.index or len(f.loc[base6:t])<100:raise ValueError('六個月價格資料不足')
                rows.append({'code':c,'name':pool[c][0],'group':pool[c][1],'r12':score,'r6':100*(f.at[t,'Adj Close']/f.at[base6,'Adj Close']-1),'reason':None})
        except Exception as exc:
            issues.append(f'{c}: {exc}')
            if c in pool:rows.append({'code':c,'name':pool[c][0],'group':pool[c][1],'r12':None,'r6':None,'reason':'價格待核對'})
    # Do not call partial universe a complete rank or emit trade signals.
    if issues or len(corrected)<len(set(pool)|set(CORE)):
        raise ValueError(f'價格稽核未通過 {len(issues)} 檔：'+ '; '.join(issues[:8]))
    days=[str(d.date()) for d in bench.loc[:t].index[-20:]]
    r12core={c:100*(corrected[c].at[t,'Adj Close']/corrected[c].at[cb12,'Adj Close']-1) for c in CORE}
    return asof,rows,r12core,r6core,days

def dated_sessions(cal,asof):
    days=[d for d in cal['sessions'] if d<=asof][-20:]
    if len(days)!=20 or days[-1]!=asof or days!=sorted(set(days)):
        raise ValueError('官方日曆中20個交易日不完整')
    return days

def validate_price_checkpoint(c,asof,cal):
    """A checkpoint is created only after full source-price audit, never from a rounded public snapshot."""
    if c.get('version')!=VERSION or c.get('asof')!=asof or c.get('days')!=dated_sessions(cal,asof):
        raise ValueError('動能查核快取交易日或版本不符')
    rows=c['rows'];r12=c['r12'];r6=c['r6']
    if len(rows)!=150 or len({r['code'] for r in rows})!=150 or any(not math.isfinite(r[k]) for r in rows for k in ('r12','r6')):
        raise ValueError('動能查核快取候選池不完整')
    if set(r12)!=set(CORE) or set(r6)!=set(CORE) or any(not math.isfinite(v) for v in list(r12.values())+list(r6.values())):
        raise ValueError('核心查核快取不完整')
    return rows,r12,r6,c['days']

def fetch_observation(now,cal):
    asof=expected_session(now,cal);path=CACHE/f'{asof}_observation.json'
    if path.exists():
        try:
            rows,r12core,r6core,days=validate_price_checkpoint(read(path),asof,cal)
            print(f'{asof}: 恢復已完整驗證的150檔原始動能及核心指標；只補抓換手率',flush=True)
        except Exception as exc:
            print(f'查核快取無效：{exc}, 重新查核行情',flush=True)
            path.unlink()
    if not path.exists():
        observed,rows,r12core,r6core,days=fetch_prices(now,cal)
        if observed!=asof:raise ValueError('價格查核交易日不符')
        c={'version':VERSION,'asof':asof,'rows':rows,'r12':r12core,'r6':r6core,'days':days}
        validate_price_checkpoint(c,asof,cal)
        CACHE.mkdir(exist_ok=True);write(path,c)
    turnover_complete=True
    codes=[r['code'] for r in rows]
    try:turnover=collect_turnover(days,codes)
    except Exception as exc:
        # None denotes an explicit publication delay, False a failed audit.
        turnover_complete=None if isinstance(exc,SharesPending) else False
        turnover={c:None for c in codes}
        print(f'換手率來源尚未通過稽核：{exc}',flush=True)
    for r in rows:
        r['t20']=turnover[r['code']]
        if r['t20'] is None:r['reason']='20日換手率來源待更新' if not turnover_complete else '20日成交股數或發行股數缺漏；不列入I2'
    return asof,rows,r12core,r6core,turnover_complete
def evaluate(state,asof,rows,r12,r6,now,cal,turnover_complete=True):
    p=pd.Period(asof,'M');prior=state['month_ends'].get(str(p-1))
    top,chosen=rank_i2(rows,prior)
    current=state['model_core'];preview=core_decision(current,r12,r6)
    preview.update({'i2':chosen,'i2_cash_pct':50-5*len(chosen) if prior is not None and turnover_complete else None,'i2_available':turnover_complete and prior is not None,'prior_month':prior['date'] if prior else None,'prior_provenance':prior['provenance'] if prior else None})
    upcoming=[d for d in cal['sessions'] if d>asof]
    nextday=upcoming[0] if upcoming else None
    is_end=nextday is not None and nextday[:7]!=asof[:7]
    existing=next((s for s in state['signals'] if s['signal_date']==asof),None)
    reason='非月底，僅觀察，不換倉' if turnover_complete else '動能已查核；待證交所當日換手率資料，I2預覽暫停（晚間及次晨自動補算）'
    if is_end:
        state['month_ends'].setdefault(str(p),{'date':asof,'top30':top,'eligible_count':sum(r['r6'] is not None for r in rows),'provenance':'observed'})
        before_open=now.date().isoformat()<nextday or (now.date().isoformat()==nextday and now.time()<dt_time(9,0))
        if existing:reason='月底訊號已存檔，不覆寫'
        elif prior is None:reason='缺少上月底快照；本月正式訊號暫停'
        elif not turnover_complete:reason='月底動能已查核；待證交所當日換手率資料，正式訊號暫停（開盤前自動補算）'
        elif not before_open:reason='開盤前未完成；不回填正式訊號'
        else:
            sig={'signal_date':asof,'next_session':nextday,'generated':now.isoformat(timespec='seconds'),**preview,
                 'status':'provisional_seed' if prior['provenance']=='historical_reconstruction' else 'observed_signal'}
            state['signals'].append(sig);state['model_core']=sig['target'];reason='月底模型目標已存檔；非實際成交'
    return state,preview,reason,is_end
def recover_verified_preview(saved,state,asof,cal,now,turnover_fetch=collect_turnover,clock=lambda:datetime.now(radar.TZ)):
    """Narrow migration for older verified, rounded, non-month-end partial snapshots.
    Keep the original momentum ranking and model state; never produce a formal signal here.
    """
    if saved.get('version')!=VERSION or saved.get('asof')!=asof or saved.get('status')!='partial_turnover' or saved.get('coverage')!=150:
        raise ValueError('歷史動能查核來源日期或狀態不合')
    upcoming=[d for d in cal['sessions'] if d>asof]
    if not upcoming or upcoming[0][:7]!=asof[:7] or saved.get('is_month_end'):
        raise ValueError('月底不得使用已四捨五入的相容快照補正式訊號')
    if saved.get('current_core')!=state['model_core'] or saved.get('signal_history')!=state['signals']:
        raise ValueError('既有模型狀態不符')
    rows=saved['rows'];prior=state['month_ends'].get(str(pd.Period(asof,'M')-1))
    if not prior or saved['preview'].get('prior_month')!=prior['date'] or saved['preview'].get('prior_provenance')!=prior['provenance']:
        raise ValueError('上月底查核快照不符')
    if len(rows)!=150 or len({r['code'] for r in rows})!=150 or sorted(r['rank6'] for r in rows)!=list(range(1,151)):
        raise ValueError('歷史動能排名不完整')
    for r in rows:
        if not all(math.isfinite(r[k]) for k in ('r12','r6')) or not r.get('price_eligible',True):
            raise ValueError('歷史動能不完整')
        if r['top30']!=(r['rank6']<=45) or r['persistent']!=(r['top30'] and r['code'] in prior['top30']) or (r['persistent'] and r['r6']==0):
            raise ValueError('動能排名、持續性或零值不明確')
    days=dated_sessions(cal,asof)
    try:turnover=turnover_fetch(days,[r['code'] for r in rows])
    except Exception as exc:
        print(f'換手率來源尚未通過稽核：{exc}',flush=True)
        saved['last_attempt']=clock().isoformat(timespec='seconds')
        return saved
    if asof!=expected_session(clock(),cal):
        raise ValueError('補抓期間已跨行情日')
    for r in rows:
        r['extreme_momentum']=is_extreme(r['r12'])
        r.pop('i2_rank',None);r['selected']=False
        r['t20']=turnover[r['code']]
        r['reason']=None if r['t20'] is not None else '20日成交股數或發行股數缺漏；不列入I2'
    candidates=sorted((r for r in rows if r['persistent'] and r['r6']>0 and r['t20'] is not None),key=lambda r:(-r['t20'],r['code']))
    chosen=[r['code'] for r in candidates[:10]]
    for i,r in enumerate(candidates):r['i2_rank']=i+1;r['selected']=r['code'] in chosen
    for r in rows:
        if r['t20'] is not None:r['t20']=round(r['t20'],4)
    timestamp=clock().isoformat(timespec='seconds')
    saved['preview'].update(i2=chosen,i2_available=True,i2_cash_pct=50-5*len(chosen))
    saved.update(status='complete',generated=timestamp,last_attempt=timestamp,message='非月底，僅觀察，不換倉；同一交易日已驗證動能，20日官方成交及發行股數補齊。')
    return saved

def main():
    now=datetime.now(radar.TZ);state=read(STATE);old=read(DATA)
    try:
        cal=calendar();expected=expected_session(now,cal)
        if old.get('asof')==expected and old.get('status')=='complete':
            print('同一交易日完整快照已備妥，不需重抓')
            return 0
        legacy=ROOT/'verified_recovery'/f'{expected}.json'
        if legacy.exists():
            # This immutable source is an exact earlier Git snapshot whose price audit succeeded.
            data=recover_verified_preview(read(legacy),state,expected,cal,now)
            write(DATA,data)
            print(f'D6-M {expected}: {data["message"]}; I2候選 {len(data["preview"]["i2"])}')
            return 0 if data['status']=='complete' else 1
        asof,rows,r12,r6,turnover_complete=fetch_observation(now,cal)
        # Completion, not start time, controls the before-open formal-signal cutoff.
        now=datetime.now(radar.TZ)
        if asof!=expected_session(now,cal):raise ValueError('擷取期間已跨行情日，拒絕發布過期快照')
        waiting=turnover_complete is None and awaiting_publication(asof,now,cal)
        state,preview,reason,is_end=evaluate(state,asof,rows,r12,r6,now,cal,bool(turnover_complete))
        if waiting:
            reason='150 檔動能已更新，證交所尚未公布當日發行股數。排程將自動補算，暫停 I2 與新訊號。'
            print(f'::notice::{reason}')
        elif not turnover_complete:
            reason='換手率資料未通過查核，暫停 I2 與新訊號。'

        past={r['code']:r for r in old.get('rows',[])}
        for r in rows:
            r['extreme_momentum']=is_extreme(r['r12'])
            prev=past.get(r['code'],{})
            r['rank_delta']=(prev['rank6']-r['rank6']) if old.get('asof')!=asof and prev.get('rank6') is not None and r['rank6'] is not None else prev.get('rank_delta') if old.get('asof')==asof else None
            for key in ('r6','r12','t20'):
                if r[key] is not None:r[key]=round(r[key],4)
        formal=state['signals'][-1] if state['signals'] else None
        data={'version':VERSION,'asof':asof,'generated':now.isoformat(timespec='seconds'),'status':'complete' if turnover_complete else 'partial_turnover','message':reason,'coverage':len(rows),'expected':150,
          'current_core':state['model_core'],'preview':preview,'formal':formal,'signal_history':state['signals'],'rows':sorted(rows,key=lambda r:(r['rank6'] or 9999,r['code'])),
          'last_attempt':now.isoformat(timespec='seconds'),'is_month_end':is_end,'sources':['元大0050及0051持股代理池（非官方歷史成分名單）','Yahoo Finance 含息還原價格衍生指標','TWSE 日期查核成交股數及發行股數']}
        write(STATE,state);write(DATA,data)
        print(f'D6-M {asof}: {reason}; I2候選 {len(preview["i2"])}; 模型核心 {state["model_core"]}')
        return 0 if turnover_complete or waiting else 1
    except Exception as exc:
        message='本次資料未通過稽核，保留前次快照，不產生新訊號。'
        if 'ETF持股未同步' in str(exc):message='ETF持股報表未同步，保留前次快照；已驗證報表將供重試，不產生新訊號。'
        old.update(status='stale',message=message,last_attempt=datetime.now(radar.TZ).isoformat(timespec='seconds'))
        write(DATA,old);print(f"資料稽核失敗：{exc}");return 1
if __name__=='__main__':raise SystemExit(main())
