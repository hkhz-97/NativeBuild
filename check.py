"""Run after cargo build --release --locked. Uses Python 3 standard library."""
from pathlib import Path
import tempfile, hashlib, subprocess, json, statistics, time, io, tarfile
exe=Path(__file__).resolve().parent/'target/release/nativebuild'
with tempfile.TemporaryDirectory() as root:
    root=Path(root)
    ctx=root/'context'
    ctx.mkdir()
    recipe=ctx/'Dockerfile'
    data=ctx/'asset'
    data.write_bytes(b'Hello macOS')
    base='FROM scratch\nCOPY asset /asset\nENV TEST=yes\nUSER 1000\nLABEL foo=bar\nENTRYPOINT ["/asset"]\nCMD ["arg"]\n'
    recipe.write_text(base)
    def build(name,arch='arm64',fail=False):
        dest=root/str(name)
        start=time.perf_counter()
        r=subprocess.run([exe,'build',ctx,'linux/'+arch,dest],capture_output=True)
        elapsed=1000*(time.perf_counter()-start)
        if fail:
            assert r.returncode==1 and not dest.exists(),r
            return
        assert r.returncode==0,r.stderr
        return dest,elapsed
    def verify(path,arch):
        def read(d):
            b=(path/'blobs/sha256'/d['digest'].split(':')[1]).read_bytes()
            assert d['size']==len(b) and 'sha256:'+hashlib.sha256(b).hexdigest()==d['digest']
            return b
        assert json.loads((path/'oci-layout').read_bytes())['imageLayoutVersion']=='1.0.0'
        desc=json.loads((path/'index.json').read_bytes())['manifests'][0]
        m=json.loads(read(desc))
        cfg=json.loads(read(m['config']))
        assert cfg['os']=='linux' and cfg['architecture']==arch
        assert cfg['config']==dict(User='1000',WorkingDir='/',Env=['PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','TEST=yes'],Labels={'foo':'bar'},Entrypoint=['/asset'],Cmd=['arg'])
        assert cfg['rootfs']['diff_ids']==[m['layers'][0]['digest']]
        with tarfile.open(fileobj=io.BytesIO(read(m['layers'][0]))) as t:
            assert t.getnames()==['asset'] and t.extractfile('asset').read()==data.read_bytes()
        return desc['digest']
    first=verify(build('a')[0],'arm64')
    assert first==verify(build('b')[0],'arm64')
    assert first!=verify(build('c','amd64')[0],'amd64')
    data.write_bytes(b'changed')
    assert first!=verify(build('d')[0],'arm64')
    (ctx/'link').symlink_to(data)
    for i,op in enumerate(['RUN echo unsafe','COPY ../asset /a','COPY link /x','COPY asset /../x','COPY asset /asset','COPY asset /.wh.hidden','FROM alpine','ARG MODE','ADD asset /foo']):
        recipe.write_text(base+op+'\n')
        build('bad'+str(i),fail=True)
    (ctx/'link').unlink()
    recipe.write_text(base)
    (ctx/'.dockerignore').touch()
    build('ignored',fail=True)
    (ctx/'.dockerignore').unlink()
    print('OK: 4 verified builds, 10 rejections')
    for size,n in [(1024,30),(16*1024*1024,10)]:
        data.write_bytes(b'x'*size)
        times=[]
        for i in range(n):
            p,ms=build(f'{size}-{i}')
            verify(p,'arm64')
            times.append(ms)
        print(size,n,'median ms',round(statistics.median(times),2),'range',round(min(times),2),round(max(times),2))
