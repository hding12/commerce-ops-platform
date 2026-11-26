import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

TOOL=Path(__file__).resolve().parents[1]/'frontend-release.py'
spec=importlib.util.spec_from_file_location('front_release',TOOL)
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
BACK='a'*40; NEW='b'*40

class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.base=Path(self.tmp.name).resolve()
        self.root=self.base/'installed';self.root.mkdir()
        (self.root/'.git').mkdir();(self.root/'.git/HEAD').write_text(BACK)
        web=self.root/m.FRONT.parent.parent
        web.mkdir(parents=True);(web/'ui_release.py').write_text('UI_RELEASE_TYPE = "react"\n')
        self.front=self.root/m.FRONT;(self.front/'assets').mkdir(parents=True)
        self.old=self.files('old');self.new=self.files('new')
        for n,v in self.old.items():p=self.front/n;p.write_bytes(v)
        self.oldsha=m.digest(self.old['manifest.json'])
        self.meta={'ui_type':'react','source_commit':BACK,'marker_sha256':m.digest((web/'ui_release.py').read_bytes()),'frontend_manifest_sha256':self.oldsha}
        (self.root/'ui-release.json').write_bytes(m.encoded(self.meta))
        self.art=self.base/'artifact'
        result=m.publish_artifact(self.new,{'frontend_lock_sha256':'c'*64,'frontend_tree':'d'*40,'changed_paths':['commerce-ops/frontend/src/a.tsx']},NEW,BACK,self.art)
        self.artsha=result['artifact_sha256']
    def tearDown(self):self.tmp.cleanup()
    def files(self,name):
        asset=f'assets/{name}-12345678.js'
        return {'manifest.json':m.encoded({'index.html':{'isEntry':True,'file':asset}}),asset:(name+' source').encode()}
    def apply(self,**kw):return m.apply(self.root,self.art,self.oldsha,self.artsha,**kw)
    def test_dry_run_does_not_write_and_apply_rollback(self):
        before={p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertTrue(self.apply()['dry_run']);self.assertFalse((self.root/m.STATE).exists())
        self.assertEqual(before,{p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
        result=self.apply(execute=True)
        self.assertEqual(m.status(self.root)['backend_commit'],BACK)
        self.assertEqual(m.status(self.root)['frontend_commit'],NEW)
        self.assertTrue((self.front/'assets/old-12345678.js').exists())
        self.assertEqual((self.root/'.git/HEAD').read_text(),BACK)
        m.rollback(self.root,result['manifest_sha256'],result['deployment_id'],True)
        self.assertEqual(m.status(self.root)['manifest_sha256'],self.oldsha)
        self.assertTrue((self.front/'assets/new-12345678.js').exists())
    def test_faults_leave_recoverable_pending(self):
        for stage in ('journal','manifest','metadata'):
            with self.subTest(stage=stage):
                def fail(actual):
                    if stage==actual:raise OSError('test interruption')
                with self.assertRaises(OSError):self.apply(execute=True,failpoint=fail)
                with self.assertRaises(m.ReleaseError):self.apply(execute=True)
                self.assertTrue(m.recover(self.root)['pending'])
                m.recover(self.root,True)
                self.assertEqual(m.status(self.root)['manifest_sha256'],self.oldsha)
    def test_recovery_refuses_external_change(self):
        def fail(stage):
            if stage=='manifest':raise OSError('test')
        with self.assertRaises(OSError):self.apply(execute=True,failpoint=fail)
        (self.root/'ui-release.json').write_text('{}')
        with self.assertRaises(m.ReleaseError):m.recover(self.root,True)
    def test_cas_backend_hash_and_asset_collision(self):
        with self.assertRaises(m.ReleaseError):m.apply(self.root,self.art,'0'*64,self.artsha,True)
        with self.assertRaises(m.ReleaseError):m.apply(self.root,self.art,self.oldsha,'0'*64,True)
        (self.front/'assets/new-12345678.js').write_bytes(b'collision')
        with self.assertRaises(m.ReleaseError):self.apply(execute=True)
        (self.front/'assets/new-12345678.js').unlink()
        p=self.art/'frontend-source.json';record=json.loads(p.read_bytes());record['backend_base_commit']='f'*40;p.write_bytes(m.encoded(record))
        with self.assertRaises(m.ReleaseError):m.apply(self.root,self.art,self.oldsha,m.digest(p.read_bytes()),True)
    def test_artifact_tampering_and_extra_files(self):
        p=self.art/'assets/new-12345678.js';p.write_bytes(b'changed')
        with self.assertRaises(m.ReleaseError):self.apply()
        p.write_bytes(self.new['assets/new-12345678.js'])
        (self.art/'unknown.txt').write_text('no')
        with self.assertRaises(m.ReleaseError):self.apply()
    def test_symlink_root_asset_lock_and_parent_rejected(self):
        link=self.base/'root-link';link.symlink_to(self.root,target_is_directory=True)
        with self.assertRaises(m.ReleaseError):m.status(link)
        p=self.front/'assets/new-12345678.js';p.symlink_to(self.art/'assets/new-12345678.js')
        with self.assertRaises(m.ReleaseError):self.apply(execute=True)
        p.unlink()
        lock=self.root.parent/('.'+self.root.name+'-release.lock');lock.unlink();lock.symlink_to(self.base/'missing')
        with self.assertRaises(m.ReleaseError):self.apply(execute=True)
    def test_bad_manifest_traversal_rejected(self):
        for value in ('../outside','/absolute','assets/../x','assets//x','assets/./x'):
            with self.subTest(value=value),self.assertRaises((m.ReleaseError,m.verify_ui.InvalidRelease)):
                m.publish_artifact({'manifest.json':m.encoded({'index.html':{'isEntry':True,'file':value}})}, {'frontend_lock_sha256':'c'*64,'frontend_tree':'d'*40,'changed_paths':[]},NEW,BACK,self.base/'bad')
    def test_rollback_cannot_overwrite_later_metadata(self):
        result=self.apply(execute=True)
        meta=json.loads((self.root/'ui-release.json').read_bytes());meta['frontend_source_commit']='e'*40;(self.root/'ui-release.json').write_bytes(m.encoded(meta))
        with self.assertRaises(m.ReleaseError):m.rollback(self.root,result['manifest_sha256'],result['deployment_id'],True)
    def test_execute_cli_requires_root(self):
        with patch.object(m.os,'geteuid',return_value=1000),patch('sys.argv',['tool','recover','--root',str(self.root),'--execute']):
            self.assertEqual(m.main(),2)
    def test_shared_lock_blocks_second_publish(self):
        with m.lock(self.root):
            with self.assertRaises(BlockingIOError): self.apply(execute=True)
        self.assertEqual(m.status(self.root)['manifest_sha256'],self.oldsha)
    def test_rollback_interruption_recovers_pre_rollback_version(self):
        result=self.apply(execute=True)
        def fail(stage):
            if stage=='manifest': raise OSError('test rollback interruption')
        with self.assertRaises(OSError):
            m.rollback(self.root,result['manifest_sha256'],result['deployment_id'],True,failpoint=fail)
        m.recover(self.root,True)
        self.assertEqual(m.status(self.root)['manifest_sha256'],result['manifest_sha256'])
    def test_repeat_current_artifact_is_noop(self):
        result=self.apply(execute=True)
        again=m.apply(self.root,self.art,result['manifest_sha256'],self.artsha,True)
        self.assertTrue(again['unchanged'])
        self.assertEqual(len(list((self.root/m.STATE/'history').glob('*.json'))),1)

    def test_git_scope_rejects_backend_change_and_pack_valid_candidate(self):
        repo=self.base/'repo';repo.mkdir()
        def run(*args):return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()
        run('init','-q');run('config','user.email','test@example.invalid');run('config','user.name','Test')
        f=repo/'commerce-ops/frontend';f.mkdir(parents=True);(f/'package-lock.json').write_text('{}');(f/'entry.tsx').write_text('old')
        run('add','.');run('commit','-qm','base');base=run('rev-parse','HEAD')
        (f/'entry.tsx').write_text('new');run('add','.');run('commit','-qm','front');source=run('rev-parse','HEAD')
        self.assertEqual(m.scope(repo,source,base)['changed_paths'],['commerce-ops/frontend/entry.tsx'])
        meta=dict(self.meta,source_commit=source);(self.root/'.git/HEAD').write_text(source);(self.root/'ui-release.json').write_bytes(m.encoded(meta))
        result=m.pack(self.root,repo,base,self.base/'packed');self.assertEqual(result['backend_commit'],base)
        (repo/'backend.py').write_text('bad');run('add','.');run('commit','-qm','backend')
        with self.assertRaises(m.ReleaseError):m.scope(repo,run('rev-parse','HEAD'),base)
    def test_build_normalizes_vite_output_in_isolation(self):
        repo=self.base/'repo';repo.mkdir();front=repo/'commerce-ops/frontend';front.mkdir(parents=True)
        (front/'package-lock.json').write_text('{}')
        for args in (['init','-q'],['config','user.email','test@example.invalid'],['config','user.name','Test'],['add','.'],['commit','-qm','base']):subprocess.run(['git','-C',str(repo),*args],check=True)
        commit=m.git(repo,'rev-parse','HEAD');actual_run=m.subprocess.run;calls=[]
        def run(cmd,**kwargs):
            if cmd[0]!='npm':return actual_run(cmd,**kwargs)
            calls.append(cmd)
            cwd=Path(kwargs['cwd']);self.assertNotEqual(cwd,front)
            if cmd==['npm','run','build']:
                d=cwd/'dist';(d/'assets').mkdir(parents=True);(d/'.vite').mkdir()
                (d/'assets/new-12345678.js').write_bytes(self.new['assets/new-12345678.js'])
                (d/'.vite/manifest.json').write_bytes(self.new['manifest.json']);(d/'index.html').write_text('ignored shell')
        with patch.object(m.subprocess,'run',side_effect=run):
            m.build(repo,commit,commit,self.base/'built')
        self.assertEqual(len(calls),3);self.assertFalse((front/'dist').exists());m.validate_artifact(self.base/'built')

if __name__=='__main__':unittest.main()
