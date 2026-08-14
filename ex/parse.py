import re,html,json,sys,glob
def bodies(fn):
    h=open(fn,encoding='utf-8',errors='replace').read()
    best=None
    for b in re.findall(r'<script type="application/json"[^>]*>(.*?)</script>',h,re.S):
        if len(b)>5000 and '"body"' in b:
            try: d=json.loads(html.unescape(b))
            except Exception: continue
            if best is None or len(b)>best[0]: best=(len(b),d)
    if not best: return []
    out=[]
    def walk(o):
        if isinstance(o,dict):
            b=o.get('body')
            if isinstance(b,str) and b.strip():
                a=o.get('author') or {}
                out.append(((a.get('login') if isinstance(a,dict) else a), o.get('createdAt'), b))
            for v in o.values(): walk(v)
        elif isinstance(o,list):
            for v in o: walk(v)
    walk(best[1]); return out
for fn in sys.argv[1:]:
    n=re.search(r'(\d+)',fn).group(1)
    print('#'*100); print('ISSUE #%s  https://github.com/jim-easterbrook/python-gphoto2/issues/%s'%(n,n))
    seen=set()
    for login,ts,b in bodies(fn):
        k=b[:100]
        if k in seen: continue
        seen.add(k)
        print('-'*100); print('[%s] %s'%(login,ts)); print(b)
