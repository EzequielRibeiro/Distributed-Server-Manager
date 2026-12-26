import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parents[1] / "agents/linux/runtime"
sys.path.insert(0, str(RUNTIME))
from game_update_admission import operation_gate, update_admission, require_delegated_update, admission_token, UpdateAdmissionBusy


class GameUpdateAdmissionTest(unittest.TestCase):
    def child(self, root, instance, mode, token=''):
        script = """
import sys
from game_update_admission import operation_gate, require_delegated_update, UpdateAdmissionBusy
try:
    if sys.argv[3] == 'delegated':
        require_delegated_update(sys.argv[1],sys.argv[2],sys.argv[4])
    else:
        with operation_gate(sys.argv[1],sys.argv[2],exclusive=sys.argv[3]=='exclusive',timeout=0):
            pass
except UpdateAdmissionBusy:
    raise SystemExit(9)
"""
        return subprocess.run([sys.executable,"-c",script,str(root),instance,mode,token],
                              env={**os.environ,"PYTHONPATH":str(RUNTIME)},capture_output=True).returncode

    def test_exclusive_blocks_other_process_but_allows_delegation(self):
        with tempfile.TemporaryDirectory() as root:
            with update_admission(root, ["b","a","a"]):
                with operation_gate(root,"a"):
                    self.assertEqual(self.child(root,"a","shared"),9)
                    self.assertEqual(self.child(root,"a","exclusive"),9)
                    witness=admission_token(root,"a")
                    self.assertEqual(self.child(root,"a","delegated",witness),0)
                    self.assertEqual(self.child(root,"a","delegated","0"*32),9)
                    self.assertEqual(self.child(root,"unrelated","exclusive"),0)
                self.assertEqual(self.child(root,"b","shared"),9)
            self.assertEqual(self.child(root,"a","shared"),0)
            self.assertEqual(self.child(root,"a","delegated",witness),9)
            with update_admission(root,["a"]):
                self.assertNotEqual(admission_token(root,"a"),witness)
                self.assertEqual(self.child(root,"a","delegated",witness),9)

    def test_shared_gate_refuses_upgrade_and_releases_on_error(self):
        with tempfile.TemporaryDirectory() as root:
            with operation_gate(root,"a"):
                self.assertEqual(self.child(root,"a","shared"),0)
                self.assertEqual(self.child(root,"a","exclusive"),9)
                with self.assertRaises(UpdateAdmissionBusy):
                    with operation_gate(root,"a",exclusive=True):
                        pass
            with self.assertRaisesRegex(RuntimeError,"fixture"):
                with update_admission(root,["a","b"]):
                    raise RuntimeError("fixture")
            self.assertEqual(self.child(root,"a","exclusive"),0)

    def test_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"instance-locks";path.mkdir()
            target=Path(root)/"untouched";target.write_text("sentinel")
            (path/"a.update-gate").symlink_to(target)
            with self.assertRaises(OSError):
                with operation_gate(root,"a"):
                    pass
            self.assertEqual(target.read_text(),"sentinel")


if __name__ == "__main__":
    unittest.main()
