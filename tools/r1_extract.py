#!/usr/bin/env python3
"""
tools/r1_extract.py — R-1 回放取数:在副本上导出去掉正文和桶名的元数据
========================================
只读。各家数据目录以只读方式挂在 /ro/<家>,脚本拷到容器自己的 /tmp 再用真引擎读,
结果 JSON 打到 stdout(只有 id、日期、档位、标记、长度和 token 数)。同时用真引擎跑
40 个固定随机种子的默认浮现,供 r1_decay_replay.py verify 对账。
用法(断网、只读挂载、用完即弃的容器):
  docker run --rm -i --network none -v <数据>/<家>:/ro/<家>:ro ... <镜像> - < tools/r1_extract.py > data.json
========================================
"""
import os,sys,json,shutil,asyncio,random,re,glob,collections,logging
from datetime import datetime,timedelta
logging.disable(logging.CRITICAL)
sys.path.insert(0,'/app/src')
from utils import parse_iso_datetime,count_tokens_approx,parse_bool
import yaml
from bucket_manager import BucketManager
from decay_engine import DecayEngine
from tools import _runtime as rt
from tools.breath import surface as sf
from tools.breath._verbatim import *
from ombrebrain.policy.surfacing import SurfacePolicyVM
V=SurfacePolicyVM.default()
def iso(x):
    try: return parse_iso_datetime(x).isoformat() if x else None
    except Exception: return None
out={}
for h in sorted(os.listdir('/ro')):
    src='/ro/'+h; b='/tmp/w/'+h; os.makedirs(b)
    for d in os.listdir(src):
        p=src+'/'+d
        if d in ('files','.logs','_ledger','album','_app'): continue
        if os.path.isdir(p): shutil.copytree(p,b+'/'+d)
        elif d=='config.yaml': shutil.copy(p,b)
    cfg=yaml.safe_load(open(b+'/config.yaml',encoding='utf-8')); cfg['buckets_dir']=b; cfg['ledger_path']=b+'/_ledger/events.jsonl'
    cfg['github_sync']={}
    bm=BucketManager(cfg); de=DecayEngine(cfg,bm)
    rt.config=cfg; rt.bucket_mgr=bm; rt.decay_engine=de; rt.logger=logging.getLogger('x')
    al=asyncio.run(bm.list_all())
    rows=[]
    now=datetime.now()
    for i,x in enumerate(al):
        m=x['metadata']; c=x.get('content') or ''
        hd=f"[权重:1234.56] [bucket_id:{x['id']}]"
        full=render_stored_bucket(x,hd)[1]; short=full if len(c)<=LONG_ENTRY_CHARS else render_meaning_plus_first_paragraph(x,hd)[1]
        rows.append(dict(id=x['id'],ord=i,type=m.get('type') or 'dynamic',importance=m.get('importance'),arousal=m.get('arousal'),valence=m.get('valence'),
          activation_count=m.get('activation_count'),created=iso(m.get('created')),last_active=iso(m.get('last_active')),last_meaningful_at=iso(m.get('last_meaningful_at')),
          semantic_unused_streak=m.get('semantic_unused_streak') or 0,resolved=bool(m.get('resolved',False)),digested=bool(m.get('digested',False)),
          pinned=bool(m.get('pinned')),protected=bool(m.get('protected')),anchor=bool(parse_bool(m.get('anchor'),default=False)),seed=bool(parse_bool(m.get('seed'),default=False)),
          dont_surface=bool(m.get('dont_surface',False)),superseded_by=m.get('superseded_by'),effective_at=iso(m.get('supersede_effective_at')),
          can=V.evaluate_bucket(x,mode='spontaneous').allowed,n=len(c),tok_full=full,tok_short=short,tok_cat=count_tokens_approx(catalog_line(x,prefix='📌 '))))
    # 真引擎跑 40 个种子,记录各段 id 作对照
    MT=min(int(cfg['surfacing'].get('breath_max_tokens') or 20000),20000); MR=int(cfg['surfacing'].get('breath_max_results') or 10)
    ref=[]
    for s in range(40):
        random.seed(s); t=asyncio.run(sf.surface_default(MR,MT,[]))
        sec={}
        for part in re.split(r'(?==== (?:核心准则|浮现记忆|久未浮现|偶然想起) ===)',t):
            k=re.match(r'=== (\S+) ===',part)
            if k: sec[k[1]]=re.findall(r'^\S?.*?\[(?:权重:[\d.]+|久未浮现|偶遇)\] \[bucket_id:([0-9a-zA-Z_-]+)\]',part,re.M)
        ref.append(sec)
    # 写入日
    ev=collections.defaultdict(lambda:collections.Counter())
    day=lambda t:(t-timedelta(hours=7)).date().isoformat()
    first=None
    for l in open(src+'/_ledger/events.jsonl',encoding='utf-8'):
        try:e=json.loads(l)
        except Exception: continue
        t=iso(e.get('recorded_at')); first=min(first or t,t) if t else first
        if t: ev[day(parse_iso_datetime(t))][e.get('event_type','')+'/'+str((e.get('payload')or{}).get('source_tool'))]+=1
    ck=collections.defaultdict(lambda:collections.Counter())
    p=src+'/_ledger/citations.jsonl'
    if os.path.exists(p):
        for l in open(p,encoding='utf-8'):
            try:e=json.loads(l)
            except Exception: continue
            t=iso(e.get('recorded_at') or (e.get('payload')or{}).get('at'))
            if t: ck[day(parse_iso_datetime(t))][e.get('event_type','')+'/'+str((e.get('payload')or{}).get('kind'))]+=1
    arch=[iso(b2['metadata'].get('created')) for b2 in asyncio.run(bm.list_all(include_archive=True)) if b2['metadata'].get('type')=='archived' or '/archive/' in str(b2.get('path',''))]
    logs=collections.defaultdict(lambda:collections.Counter())
    for f in glob.glob(src+'/.logs/server.log*'):
        for l in open(f,encoding='utf-8',errors='replace'):
            d=l[1:20]
            if 'Breath surfacing:' in l: k='surface'
            elif 'op=breath_search phase=entry' in l: k='search'
            else: continue
            try: logs[day(datetime.fromisoformat(d.replace(' ','T')))][k]+=1
            except Exception: pass
    out[h]=dict(now=now.isoformat(),MT=MT,MR=MR,min_weight=cfg['surfacing'].get('min_weight',2.5),windows=(cfg.get('retention')or{}).get('import_cohort_windows'),rows=rows,ref=ref,ledger_first=first,events=ev,cites=ck,arch=arch,logs=logs)
print(json.dumps(out))
