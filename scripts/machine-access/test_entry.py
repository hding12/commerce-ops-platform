import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
s=importlib.util.spec_from_file_location('entry',Path(__file__).with_name('entry.py'))
e=importlib.util.module_from_spec(s);s.loader.exec_module(e)
class EntryTests(unittest.TestCase):
    def test_existing_tunnel_reused(self):
        with tempfile.TemporaryDirectory() as t:
            calls=[]
            def run(args,**kw): calls.append(args);return subprocess.CompletedProcess(args,0)
            e.ensure_connection(Path(t),{'host':'example.invalid'},run)
            self.assertEqual(len(calls),1)
    def test_connection_failure_no_retry_and_host_check(self):
        with tempfile.TemporaryDirectory() as t:
            b=Path(t);p=b/'catalog_ed25519';p.write_text('invalid');p.chmod(0o600);calls=[]
            def run(args,**kw): calls.append(args);return subprocess.CompletedProcess(args,1)
            with self.assertRaises(RuntimeError):e.ensure_connection(b,{'host':'example.invalid','host_key_alias':'example.invalid'},run)
            self.assertEqual(len(calls),2);self.assertIn('StrictHostKeyChecking=yes',calls[1]);self.assertIn('127.0.0.1:18081:127.0.0.1:8081',calls[1])
    def test_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            b=Path(t);(b/'fake').write_text('invalid');(b/'token').symlink_to(b/'fake')
            with self.assertRaises(RuntimeError):e.checked_file(b/'token')
    def test_business_request_once(self):
        with tempfile.TemporaryDirectory() as t:
            b=Path(t);(b/'connection.json').write_text('{}');(b/'ops.token').write_text('invalid-test-token')
            for p in b.iterdir():p.chmod(0o600)
            with patch.object(e,'ensure_connection') as connect,patch.object(e.subprocess,'run') as run:
                run.return_value=subprocess.CompletedProcess([],7)
                self.assertEqual(e.main(['ops','invoke','inventory.actions'],b),7)
                connect.assert_called_once();run.assert_called_once();self.assertNotIn('invalid-test-token',str(run.call_args))
if __name__=='__main__':unittest.main()
