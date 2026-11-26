#!/usr/bin/env python3
"""独立 React 发布：build/pack/inspect/status/apply/rollback/recover。默认只读，写入需 root --execute。"""
from __future__ import annotations
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('ui_verifier', HERE / 'verify-ui-release.py')
verify_ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify_ui)
FRONT = Path('venv/lib/python3.12/site-packages/commerce_ops/web/static/frontend')
STATE = '.frontend-deploy'
SHA = re.compile(r'[a-f0-9]{64}\Z')
COMMIT = re.compile(r'[a-f0-9]{40}\Z')
ID = re.compile(r'[0-9]+-[a-f0-9]{12}\Z')
MAX_TOTAL = 128 * 1024**2

class ReleaseError(ValueError):
    pass

def digest(data):
    return hashlib.sha256(data).hexdigest()

def encoded(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=False) + '\n').encode()

def checked(path, *, exists=True):
    path = Path(path).absolute()
    if '..' in path.parts:
        raise ReleaseError('parent traversal rejected')
    for p in [*reversed(path.parents), path]:
        if p.is_symlink():
            raise ReleaseError('symlink rejected')
    if exists and not path.exists():
        raise ReleaseError('required path missing')
    return path

def regular(path, limit=MAX_TOTAL):
    path = checked(path)
    st = path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
        raise ReleaseError('bounded regular file required')
    return path.read_bytes()

def obj(path):
    value = json.loads(regular(path, 4*1024**2))
    if not isinstance(value, dict):
        raise ReleaseError('JSON object required')
    return value

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def atomic(path, data, mode=0o644):
    path = checked(path, exists=False)
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ReleaseError('unsafe replacement target')
    checked(path.parent)
    fd, name = tempfile.mkstemp(prefix='.frontend-write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
        fsync_dir(path.parent)
    finally:
        if os.path.exists(name): os.unlink(name)

def relpath(name):
    if not isinstance(name, str) or not re.fullmatch(r'assets/[A-Za-z0-9._/-]+', name):
        raise ReleaseError('invalid asset path')
    if any(p in ('', '.', '..') for p in name.split('/')):
        raise ReleaseError('invalid asset path')
    return name

def frontend_files(root, *, artifact=False):
    root = checked(root)
    out = {}
    total = 0
    for p in root.rglob('*'):
        checked(p)
        if p.is_dir(): continue
        name = p.relative_to(root).as_posix()
        if artifact and name == 'frontend-source.json': continue
        if name != 'manifest.json': relpath(name)
        total += p.stat().st_size
        if total > MAX_TOTAL: raise ReleaseError('artifact too large')
        out[name] = regular(p)
    if 'manifest.json' not in out or sum(map(len, out.values())) > MAX_TOTAL:
        raise ReleaseError('missing manifest or artifact too large')
    verify_ui.verify_manifest(root)
    return out

def git(repo, *args):
    return subprocess.check_output(['git','-C',str(repo),*args], text=True).strip()

def scope(repo, source, backend):
    repo = checked(repo)
    for commit in (source, backend):
        if not isinstance(commit,str) or not COMMIT.fullmatch(commit): raise ReleaseError('full commit required')
        if git(repo,'rev-parse',commit+'^{commit}') != commit: raise ReleaseError('commit mismatch')
    subprocess.run(['git','-C',str(repo),'merge-base','--is-ancestor',backend,source], check=True)
    paths = git(repo,'diff','--name-only',backend,source,'--').splitlines()
    tool_paths = {'AGENTS.md','deploy/commerce-ops/README.md','deploy/commerce-ops/frontend-release.py',
                  'deploy/commerce-ops/tests/test_frontend_release.py','deploy/commerce-ops/release-evidence.py',
                  'commerce-ops/tests/test_release_evidence_tool.py'}
    def allowed(p):
        return (p.startswith('commerce-ops/frontend/') or p.startswith('docs/') or p.startswith('plans/') or p in tool_paths)
    if any(not allowed(p) for p in paths): raise ReleaseError('non-frontend runtime change requires full release')
    lock = subprocess.check_output(['git','-C',str(repo),'show',source+':commerce-ops/frontend/package-lock.json'])
    return {'frontend_lock_sha256':digest(lock), 'frontend_tree':git(repo,'rev-parse',source+':commerce-ops/frontend'), 'changed_paths':paths}

def publish_artifact(files, provenance, source, backend, output):
    output = checked(output, exists=False)
    if output.exists(): raise ReleaseError('artifact output already exists')
    checked(output.parent)
    stage = Path(tempfile.mkdtemp(prefix='.frontend-pack-', dir=output.parent))
    record = {'format':1,'source_commit':source,'backend_base_commit':backend,**provenance,
              'files':{n:digest(v) for n,v in sorted(files.items())}, 'manifest_sha256':digest(files['manifest.json'])}
    try:
        for n, value in files.items():
            p=stage/n; p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(value)
        (stage/'frontend-source.json').write_bytes(encoded(record))
        validate_artifact(stage)
        os.rename(stage, output)
    except BaseException:
        shutil.rmtree(stage,ignore_errors=True);raise
    return {'artifact_sha256':digest(encoded(record)), 'frontend_commit':source,'backend_commit':backend,'manifest_sha256':record['manifest_sha256']}

def pack(candidate, repo, backend, output):
    candidate=checked(candidate)
    meta=verify_ui.verify(candidate,'react')
    source=meta['source_commit']
    provenance=scope(repo,source,backend)
    return publish_artifact(frontend_files(candidate/FRONT),provenance,source,backend,output)

def build(repo, source, backend, output):
    provenance=scope(repo,source,backend)
    # Only tracked frontend files at the exact commit enter this isolated build.
    with tempfile.TemporaryDirectory(prefix='frontend-build-') as tmp:
        temp=Path(tmp).resolve()
        blob=subprocess.check_output(['git','-C',str(repo),'archive',source,'commerce-ops/frontend'])
        with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
            for member in archive.getmembers():
                if not (member.isdir() or member.isfile()) or member.name.startswith('/') or '..' in Path(member.name).parts:
                    raise ReleaseError('unsafe tracked frontend entry')
            archive.extractall(temp,filter='data')
        front=temp/'commerce-ops/frontend'
        env=dict(os.environ, COMMERCE_OPS_DATA_ROOT=str(temp/'test-data'), COMMERCE_OPS_SECRETS_ROOT=str(temp/'test-secrets'))
        for cmd in (['npm','ci','--no-audit','--no-fund'],['npm','run','typecheck'],['npm','run','build']):
            subprocess.run(cmd,cwd=front,env=env,check=True)
        normalized=temp/'artifact';normalized.mkdir()
        shutil.copytree(front/'dist/assets',normalized/'assets')
        shutil.copyfile(front/'dist/.vite/manifest.json',normalized/'manifest.json')
        return publish_artifact(frontend_files(normalized),provenance,source,backend,output)

def validate_artifact(artifact, expected=None):
    artifact=checked(artifact)
    raw=regular(artifact/'frontend-source.json',4*1024**2)
    if expected is not None and (not SHA.fullmatch(expected) or digest(raw)!=expected): raise ReleaseError('artifact SHA mismatch')
    meta=json.loads(raw)
    if not isinstance(meta,dict) or set(meta)!={'format','source_commit','backend_base_commit','frontend_lock_sha256','frontend_tree','changed_paths','files','manifest_sha256'}:
        raise ReleaseError('invalid artifact metadata')
    if meta['format']!=1 or not all(COMMIT.fullmatch(str(meta[k])) for k in ('source_commit','backend_base_commit','frontend_tree')):
        raise ReleaseError('invalid source identity')
    if not SHA.fullmatch(str(meta['frontend_lock_sha256'])) or not isinstance(meta['changed_paths'],list): raise ReleaseError('invalid provenance')
    files=frontend_files(artifact,artifact=True)
    if meta['files']!={n:digest(v) for n,v in sorted(files.items())} or meta['manifest_sha256']!=digest(files['manifest.json']):
        raise ReleaseError('artifact content mismatch')
    return meta,files,digest(raw)

def status(root):
    root=checked(root)
    verified=verify_ui.verify(root,'react');meta=obj(root/'ui-release.json')
    return {'backend_commit':verified['source_commit'],'frontend_commit':meta.get('frontend_source_commit',verified['source_commit']),
            'manifest_sha256':meta['frontend_manifest_sha256'],'pending':(root/STATE/'pending.json').exists()}

@contextlib.contextmanager
def lock(root):
    state=checked(root/STATE,exists=False)
    state.mkdir(mode=0o755,exist_ok=True)
    path=checked(root.parent/('.'+root.name+'-release.lock'),exists=False)
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink!=1: raise ReleaseError('unsafe lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield state
    finally:
        os.close(fd)

def no_pending(root):
    p=checked(root/STATE/'pending.json',exists=False)
    if p.exists():raise ReleaseError('pending deployment: recover before another write')

def current(root,expected):
    result=status(root)
    if not SHA.fullmatch(expected) or result['manifest_sha256']!=expected:raise ReleaseError('manifest CAS mismatch')
    return result

def ensure_assets(root,files,execute):
    for name,value in files.items():
        if name=='manifest.json':continue
        p=checked(root/FRONT/name,exists=False)
        if p.exists():
            if regular(p)!=value:raise ReleaseError('same-name asset collision')
        elif execute:
            p.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
            atomic(p,value)

def validate_pair(root,manifest,metadata):
    meta=json.loads(metadata)
    head=regular(root/'.git/HEAD').decode().strip()
    marker=regular(root/'venv/lib/python3.12/site-packages/commerce_ops/web/ui_release.py')
    if not isinstance(meta,dict) or meta.get('source_commit')!=head or meta.get('ui_type')!='react' or meta.get('marker_sha256')!=digest(marker) or meta.get('frontend_manifest_sha256')!=digest(manifest):
        raise ReleaseError('journal metadata identity mismatch')
    # Validate manifest references against installed assets without touching live manifest.
    with tempfile.TemporaryDirectory(prefix='frontend-validate-') as tmp:
        t=Path(tmp).resolve();(t/'manifest.json').write_bytes(manifest)
        parsed=json.loads(manifest)
        if not isinstance(parsed,dict):raise ReleaseError('invalid journal manifest')
        names=set()
        for v in parsed.values():
            if not isinstance(v,dict):raise ReleaseError('invalid journal chunk')
            names.add(relpath(v.get('file')))
            for field in ('css','assets'):
                values=v.get(field,[])
                if not isinstance(values,list):raise ReleaseError('invalid journal assets')
                names.update(relpath(n) for n in values)
        for name in names:
            p=t/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(regular(root/FRONT/name))
        verify_ui.verify_manifest(t)

def transaction(root,new_manifest,new_metadata,kind,*, failpoint=None):
    state=root/STATE
    old_manifest=regular(root/FRONT/'manifest.json');old_metadata=regular(root/'ui-release.json')
    validate_pair(root,new_manifest,new_metadata)
    deploy_id=str(time.time_ns())+'-'+uuid.uuid4().hex[:12]
    record={'id':deploy_id,'kind':kind,'state':'pending','actor_uid':os.geteuid(),'created_ns':time.time_ns(),
            'old_manifest':old_manifest.decode(),'old_metadata':old_metadata.decode(),
            'new_manifest':new_manifest.decode(),'new_metadata':new_metadata.decode(),
            'old_manifest_mode':stat.S_IMODE((root/FRONT/'manifest.json').stat().st_mode),
            'old_metadata_mode':stat.S_IMODE((root/'ui-release.json').stat().st_mode)}
    pending=state/'pending.json';atomic(pending,encoded(record),0o600)
    if failpoint:failpoint('journal')
    atomic(root/FRONT/'manifest.json',new_manifest,record['old_manifest_mode'])
    if failpoint:failpoint('manifest')
    atomic(root/'ui-release.json',new_metadata,record['old_metadata_mode'])
    if failpoint:failpoint('metadata')
    verify_ui.verify(root,'react')
    history=checked(state/'history',exists=False);history.mkdir(mode=0o755,exist_ok=True)
    record['state']='applied';atomic(history/(deploy_id+'.json'),encoded(record),0o600)
    pending.unlink();fsync_dir(state)
    return {'deployment_id':deploy_id,**status(root)}

def apply(root,artifact,expected,artifact_sha,execute=False,*,failpoint=None):
    root=checked(root)
    def perform():
        no_pending(root);cur=current(root,expected)
        art,files,actual=validate_artifact(artifact,artifact_sha)
        if art['backend_base_commit']!=cur['backend_commit']:raise ReleaseError('backend base mismatch')
        ensure_assets(root,files,False)
        if not execute:return {'dry_run':True,'artifact_sha256':actual,'target_manifest_sha256':art['manifest_sha256']}
        if expected==art['manifest_sha256']:return {'unchanged':True,**cur}
        ensure_assets(root,files,True)
        meta=obj(root/'ui-release.json');meta.update(frontend_manifest_sha256=art['manifest_sha256'],frontend_source_commit=art['source_commit'],frontend_artifact_sha256=actual)
        return transaction(root,files['manifest.json'],encoded(meta),'apply',failpoint=failpoint)
    if not execute:return perform()
    with lock(root):return perform()

def rollback(root,expected,deployment_id,execute=False,*,failpoint=None):
    root=checked(root)
    if not ID.fullmatch(deployment_id):raise ReleaseError('invalid deployment id')
    def perform():
        no_pending(root);current(root,expected)
        record=obj(root/STATE/'history'/(deployment_id+'.json'))
        if record.get('state')!='applied' or regular(root/'ui-release.json').decode()!=record['new_metadata'] or digest(record['new_manifest'].encode())!=expected:
            raise ReleaseError('rollback is not current deployment')
        manifest=record['old_manifest'].encode();metadata=record['old_metadata'].encode();validate_pair(root,manifest,metadata)
        if not execute:return {'dry_run':True,'rollback_of':deployment_id}
        return transaction(root,manifest,metadata,'rollback:'+deployment_id,failpoint=failpoint)
    if not execute:return perform()
    with lock(root):return perform()

def recover(root,execute=False):
    root=checked(root)
    def perform():
        pending=checked(root/STATE/'pending.json',exists=False)
        if not pending.exists():return {'pending':False}
        r=obj(pending)
        if not ID.fullmatch(str(r.get('id',''))) or r.get('state')!='pending':raise ReleaseError('invalid pending journal')
        for field,path in [('manifest',root/FRONT/'manifest.json'),('metadata',root/'ui-release.json')]:
            if regular(path).decode() not in (r['old_'+field],r['new_'+field]):raise ReleaseError('pending files changed externally')
        validate_pair(root,r['old_manifest'].encode(),r['old_metadata'].encode())
        if not execute:return {'pending':True,'deployment_id':r['id'],'recovery':'rollback'}
        for field,path in [('manifest',root/FRONT/'manifest.json'),('metadata',root/'ui-release.json')]:
            mode=r['old_'+field+'_mode']
            if not isinstance(mode,int) or mode<0 or mode>0o777:raise ReleaseError('invalid saved file mode')
            atomic(path,r['old_'+field].encode(),mode)
        verify_ui.verify(root,'react')
        history=checked(root/STATE/'history',exists=False);history.mkdir(mode=0o755,exist_ok=True)
        r['state']='recovered';atomic(history/(r['id']+'.json'),encoded(r),0o600)
        pending.unlink();fsync_dir(root/STATE)
        return {'recovered':r['id'],**status(root)}
    if not execute:return perform()
    with lock(root):return perform()

def privileged_tree(path):
    root=checked(path)
    for item in [root,*root.rglob('*')]:
        checked(item)
        st=item.stat()
        if st.st_uid!=0 or stat.S_IMODE(st.st_mode)&0o022:
            raise ReleaseError('execute requires root-owned non-writable artifact paths')

def main():
    p=argparse.ArgumentParser(description=__doc__);subs=p.add_subparsers(dest='command',required=True)
    for name in ('build','pack'):
        q=subs.add_parser(name);q.add_argument('--repo',type=Path,required=True);q.add_argument('--backend-base',required=True);q.add_argument('--output',type=Path,required=True)
        q.add_argument('--source',required=True) if name=='build' else q.add_argument('--candidate',type=Path,required=True)
    q=subs.add_parser('inspect');q.add_argument('--artifact',type=Path,required=True)
    for name in ('status','apply','rollback','recover'):
        q=subs.add_parser(name);q.add_argument('--root',type=Path,required=True)
        if name!='status':q.add_argument('--execute',action='store_true')
        if name in ('apply','rollback'):q.add_argument('--expected-manifest-sha',required=True)
        if name=='apply':q.add_argument('--artifact',type=Path,required=True);q.add_argument('--artifact-sha',required=True)
        if name=='rollback':q.add_argument('--deployment-id',required=True)
    a=p.parse_args()
    try:
        if getattr(a,'execute',False):
            if os.geteuid()!=0: raise ReleaseError('execute requires root')
            root=checked(a.root)
            for item in (root,root/FRONT,root/'ui-release.json'):
                st=checked(item).stat()
                if st.st_uid!=0 or stat.S_IMODE(st.st_mode)&0o022: raise ReleaseError('unsafe installed ownership')
            if a.command=='apply': privileged_tree(a.artifact)
        if a.command=='build':r=build(a.repo,a.source,a.backend_base,a.output)
        elif a.command=='pack':r=pack(a.candidate,a.repo,a.backend_base,a.output)
        elif a.command=='inspect':
            m,_,h=validate_artifact(a.artifact);r={'artifact_sha256':h,'frontend_commit':m['source_commit'],'backend_commit':m['backend_base_commit'],'manifest_sha256':m['manifest_sha256']}
        elif a.command=='status':r=status(a.root)
        elif a.command=='apply':r=apply(a.root,a.artifact,a.expected_manifest_sha,a.artifact_sha,a.execute)
        elif a.command=='rollback':r=rollback(a.root,a.expected_manifest_sha,a.deployment_id,a.execute)
        else:r=recover(a.root,a.execute)
        print(json.dumps(r,sort_keys=True));return 0
    except (ValueError,OSError,subprocess.CalledProcessError,verify_ui.InvalidRelease) as e:
        print(json.dumps({'status':'rejected','reason':str(e)}));return 2
if __name__=='__main__':raise SystemExit(main())
