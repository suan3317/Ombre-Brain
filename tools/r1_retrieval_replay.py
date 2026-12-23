#!/usr/bin/env python3
"""
tools/r1_retrieval_replay.py — R-1 第 3b 步 + 第 6 步:检索的时间分换钟、触碰分去掉、漂流开关
========================================
只读。在容器自己的 /tmp 副本上算;直接调向量服务拿查询向量,不走 breath_search
(那个会刷新 last_active、记次数)。只输出 bucket_id 和名次变化,不输出检索词和正文。
用法:各家目录只读挂到 /ro/<家>,聊天库目录只读挂到 /ro/ev,
  (echo "DAYS_JSON='''$(cat days.json)'''"; cat tools/r1_retrieval_replay.py) | docker run --rm -i ... <镜像> -
DAYS_JSON 的格式见 r1_decay_replay.py。
========================================
"""
import os,sys,json,shutil,asyncio,glob,re,sqlite3,logging,math,statistics,collections
from datetime import datetime,date,timedelta
logging.disable(logging.CRITICAL)
sys.path.insert(0,'/app/src')
import yaml
from utils import parse_iso_datetime
from bucket_manager import BucketManager
from embedding_engine import EmbeddingEngine
from tools.breath.search import _enforce_band_order,_can_surface_search,_can_drift
from decay_engine import DecayEngine
from tools.breath._verbatim import render_stored_bucket
import random
DAYS=json.loads(DAYS_JSON); now=datetime.now()
sd=lambda t:(t-timedelta(hours=7)).date()
def vis(h,k,x):
    d0,d1=sd(x),sd(now);A=DAYS[h]
    ds=[date.fromisoformat(d) for d in A[k]]
    if k=='B': return sum(d0<d<=d1 for d in ds)
    f=date.fromisoformat(A['A_from']) if A['A_from'] else d1+timedelta(1)
    return sum(d0<d<=d1 and d>=f for d in ds)+max(0,(min(f-timedelta(1),d1)-d0).days)
def queries(h):
    q=[]
    for f in glob.glob('/ro/%s/.logs/server.log*'%h):
        for l in open(f,encoding='utf-8',errors='replace'):
            m=re.match(r'\[(.{19})\].*op=breath_search phase=entry query=(.*) domain=(\S*)',l)
            if m and m[2].strip(): q.append((m[1],m[2].strip().strip('\'"'),'log'))
    c=sqlite3.connect('file:/ro/ev/conversations.db?mode=ro&immutable=1',uri=True)
    for t,p in c.execute("select m.timestamp,m.traces_json from messages m join conversations c on c.conv_id=m.conv_id where c.persona_id=? and m.traces_json like '%breath_search%'",(h,)):
        for x in json.loads(p):
            if str(x.get('name','')).endswith('__breath_search'):
                s=str((x.get('input') or {}).get('query') or '').strip()
                if s: q.append((str(t).replace('T',' ')[:19],s,'room'))
    seen,out=set(),[]
    for t,s,w in sorted(q,reverse=True):
        if s.lower() not in seen: seen.add(s.lower());out.append((s,w))
    return out
Q={h:queries(h) for h in('flint','kieran','rio')}
res={}
async def go(h,qs,label):
    src='/ro/'+h;b='/tmp/w/'+label;os.makedirs(b)
    for d in os.listdir(src):
        p=src+'/'+d
        if d in('files','.logs','_ledger','album','_app','archive'):continue
        if os.path.isdir(p):shutil.copytree(p,b+'/'+d)
        elif d in('config.yaml','embeddings.db','embeddings.db-wal'):shutil.copy(p,b)
    cfg=yaml.safe_load(open(b+'/config.yaml',encoding='utf-8'));cfg['buckets_dir']=b;cfg['ledger_path']=b+'/_ledger/e.jsonl';cfg['github_sync']={}
    ee=EmbeddingEngine(cfg);bm=BucketManager(cfg,embedding_engine=ee)
    al=await bm.list_all();bm._bm25=bm._build_bm25_index(al);bm._bm25_dirty=False
    T0,W0=bm._calc_time_score,bm.w_touch
    def tclk(k):
        def f(m):
            try:x=parse_iso_datetime(m.get('last_active',m.get('created','')))
            except Exception:return math.exp(-.02*30)
            return math.exp(-.02*vis(h,k,x))
        return f
    V={'base':(T0,W0),'clockA':(tclk('A'),W0),'clockB':(tclk('B'),W0),'notouch':(T0,0.0),'bothA':(tclk('A'),0.0),'bothB':(tclk('B'),0.0)}
    sem=0;R=[]
    for q,w in qs:
        try:vs=dict(await ee.search_similar_strict(q,top_k=50));sem+=1
        except Exception as e:vs={};R.append(('ERR',type(e).__name__))
        o={}
        for k,(tf,wt) in V.items():
            bm._calc_time_score=tf;bm.w_touch=wt
            m=[x for x in await bm.search(q,limit=9999,vector_scores=vs) if _can_surface_search(x) and x['metadata'].get('type') not in('feel','plan','letter')]
            o[k]=dict(rel=[x['id'] for x in m[:10]],shown=[x['id'] for x in _enforce_band_order(m[:20])[:10]],all={x['id'] for x in m})
        rk={i:n+1 for n,i in enumerate(sorted(vs,key=lambda i:-vs[i]))}
        o['rk']=rk
        R.append((w,o))
    ok=[r for r in R if r[0]!='ERR'];errs=[r for r in R if r[0]=='ERR'];S={}
    for k in V:
        if k=='base':continue
        f=lambda key:[len(set(o['base'][key])-set(o[k][key])) for _,o in ok]
        g=lambda key:sum(o['base'][key]!=o[k][key] for _,o in ok)
        lost=[(i,x,o['base']['rel'].index(x)+1 if x in o['base']['rel'] else None,o['rk'].get(x)) for i,(_,o) in enumerate(ok) for x in o['base']['all']-o[k]['all']]
        gain=sum(len(o[k]['all']-o['base']['all']) for _,o in ok)
        S[k]={'rel':dict(changed=sum(f('rel')),slots=sum(len(o['base']['rel']) for _,o in ok),q_changed=sum(x>0 for x in f('rel')),q_order=g('rel'),max=max(f('rel') or [0]),top1=sum(o['base']['rel'][:1]!=o[k]['rel'][:1] for _,o in ok)),
              'shown':dict(changed=sum(f('shown')),slots=sum(len(o['base']['shown']) for _,o in ok),q_changed=sum(x>0 for x in f('shown'))),
              'lost':len(lost),'lost_in_top10':sum(x[2] is not None for x in lost),'lost_q':len({x[0] for x in lost}),'lost_list':lost[:40],'gain':gain,'gain_rk':sorted(o['rk'].get(x,99) for _,o in ok for x in o[k]['all']-o['base']['all']),'hits0':sum(not o[k]['all'] for _,o in ok),'lt3':sum(len(o[k]['all'])<3 for _,o in ok)}
    hits=[len(o['base']['all']) for _,o in ok]
    de=DecayEngine(cfg,bm);pool=[x for x in al if _can_drift(x,None,[]) and de.calculate_score(x['metadata'])<2.0]
    info={x['id']:(vis(h,'A',parse_iso_datetime(x['metadata']['created'])),vis(h,'B',parse_iso_datetime(x['metadata']['created'])),render_stored_bucket(x,'[surface_type: random] [bucket_id:%s]'%x['id'])[1],bool(x['metadata'].get('superseded_by')),bool(x['metadata'].get('resolved'))) for x in pool}
    dr=[]
    for sd_ in range(200):
        rn=random.Random(sd_);c=[];n=0
        for _,o in ok:
            if len(o['base']['all'])<3 and rn.random()<.4:
                n+=1;c+=[x['id'] for x in rn.sample([x for x in pool if x['id'] not in o['base']['all']],rn.randint(1,3))]
        dr.append((n,len(c),len(c)-len(set(c)),sum(info[i][2] for i in c),sum(info[i][0]>30 for i in c),sum(info[i][1]>30 for i in c),sum(info[i][3] for i in c),sum(info[i][4] for i in c)))
    drift=dict(pool=len(pool),med=[(statistics.median(z),min(z),max(z)) for z in zip(*dr)],ids=[[i for i in info]] and None)
    # 排名里 time/touch 的实际高低
    ac=[min(float(x['metadata'].get('activation_count') or 0)/10,1) for x in al if x['metadata'].get('type')=='dynamic']
    res[label]=dict(n=len(ok),src=dict(collections.Counter(w for w,_ in ok)),avail=len(Q[h]),semantic_ok=sem,errs=errs[:3],bm25=bm._bm25 is not None,hits_median=statistics.median(hits) if hits else None,hits_lt3=sum(x<3 for x in hits),hits0=sum(x==0 for x in hits),hits_total=sum(hits),drift=drift,touch_full=sum(x>=1 for x in ac),touch_zero=sum(x==0 for x in ac),dyn=len(ac),cmp=S)
async def main():
    await go('flint',Q['flint'][:30],'flint');await go('rio',Q['rio'][:30],'rio')
    await go('kieran',Q['kieran'][:30],'kieran');await go('kieran',Q['flint'][:30],'kieran_borrowed')
asyncio.run(main());print(json.dumps(res))
