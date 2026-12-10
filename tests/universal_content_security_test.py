#!/usr/bin/env python3
from __future__ import annotations
import importlib.util,json,os,stat,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]

def load(path:Path,name:str):
 spec=importlib.util.spec_from_file_location(name,path);module=importlib.util.module_from_spec(spec);assert spec.loader;spec.loader.exec_module(module);return module

class UniversalContentSecurityTest(unittest.TestCase):
 def fake_scanner(self,root:Path)->tuple[Path,Path]:
  rules=root/'rules';rules.mkdir();(rules/'baseline.yar').write_text('rule baseline { condition: false }\n')
  binary=root/'yr';binary.write_text('''#!/usr/bin/env python3\nimport json,sys\ntarget=sys.argv[-1]\nif "scan-fail" in target:\n print("scanner failed",file=sys.stderr);raise SystemExit(2)\nif "blocked" in target:\n print(json.dumps({"path":target,"rules":[{"identifier":"known_malware","meta":[["description","Known malware test"],["threat_name","Known Malware"],["category","malware-test"]],"tags":["malware"]}]}))\nelif "suspicious" in target:\n print(json.dumps({"path":target,"rules":[{"identifier":"review_me","tags":["review"]}]}))\n''');binary.chmod(binary.stat().st_mode|stat.S_IXUSR)
  return binary,rules
 def test_yarax_verdicts_are_platform_neutral_and_fail_closed(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);binary,rules=self.fake_scanner(root)
   env={"CAPIVARA_AGENT_STATE_DIR":str(root/'state'),"CAPIVARA_YARAX_BIN":str(binary),"CAPIVARA_YARAX_RULES_PATH":str(rules)}
   with patch.dict(os.environ,env,clear=False):
    for platform in ('linux','windows'):
     module=load(ROOT/f'agents/{platform}/runtime/content_security.py',f'u7_security_{platform}_{id(self)}')
     self.assertTrue(module.scanner_status()['ready'])
     for name,state in (("clean.jar","clean"),("suspicious.jar","suspicious"),("blocked.jar","blocked"),("scan-fail.jar","scan_failed")):
      target=root/name;target.write_bytes(b'x');self.assertEqual(module.scan_content(target)['security_state'],state)
 def test_yarax_ndjson_meta_is_exposed_on_linux_and_windows(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);binary,rules=self.fake_scanner(root);target=root/'blocked.jar';target.write_bytes(b'x')
   env={"CAPIVARA_AGENT_STATE_DIR":str(root/'state'),"CAPIVARA_YARAX_BIN":str(binary),"CAPIVARA_YARAX_RULES_PATH":str(rules)}
   with patch.dict(os.environ,env,clear=False):
    for platform in ('linux','windows'):
     module=load(ROOT/f'agents/{platform}/runtime/content_security.py',f'u7_meta_{platform}_{id(self)}')
     result=module.scan_content(target)
     self.assertEqual(result['security_state'],'blocked')
     match=result['matches'][0]
     self.assertEqual(match['threat_name'],'Known Malware')
     self.assertEqual(match['category'],'malware-test')
     self.assertEqual(match['description'],'Known malware test')
     self.assertEqual(match['detection_name'],'Known Malware')

 def test_missing_engine_or_rules_is_scan_failed(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);target=root/'content.jar';target.write_bytes(b'x')
   with patch.dict(os.environ,{"CAPIVARA_AGENT_STATE_DIR":str(root/'state'),"CAPIVARA_YARAX_BIN":str(root/'missing'),"CAPIVARA_YARAX_RULES_PATH":str(root/'rules')},clear=False):
    module=load(ROOT/'agents/linux/runtime/content_security.py',f'u7_missing_{id(self)}');self.assertFalse(module.scanner_status()['ready']);self.assertEqual(module.scan_content(target)['security_state'],'scan_failed')
 def test_directory_scan_is_recursive_and_symlink_tree_is_blocked(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);binary,rules=self.fake_scanner(root);tree=root/'payload';(tree/'nested').mkdir(parents=True);(tree/'nested'/'clean.jar').write_bytes(b'x')
   seen=[]
   env={"CAPIVARA_AGENT_STATE_DIR":str(root/'state'),"CAPIVARA_YARAX_BIN":str(binary),"CAPIVARA_YARAX_RULES_PATH":str(rules)}
   with patch.dict(os.environ,env,clear=False):
    module=load(ROOT/'agents/linux/runtime/content_security.py',f'u7_recursive_{id(self)}')
    original=module.subprocess.run
    def capture(args,**kwargs):seen.extend(args);return original(args,**kwargs)
    with patch.object(module.subprocess,'run',side_effect=capture):self.assertEqual(module.scan_content(tree)['security_state'],'clean')
    self.assertIn('--recursive',seen);self.assertIn('--timeout',seen)
    outside=root/'outside';outside.mkdir();link=tree/'escape'
    try:link.symlink_to(outside,target_is_directory=True)
    except (OSError,NotImplementedError):return
    with patch.object(module.subprocess,'run') as runner:
     result=module.scan_content(tree)
    self.assertEqual(result['security_state'],'blocked');runner.assert_not_called()
 def test_activation_requires_clean_under_u7_but_grandfathers_legacy_state(self):
  module=load(ROOT/'agents/linux/runtime/content_activation_projection.py',f'u7_projection_{id(self)}')
  base={"status":"applied","desired_state":"installed","activation_state":"enabled","installed_version":"1","content_id":"mod","managed_path":"/tmp/mod"}
  self.assertIsNotNone(module._entry(dict(base)))
  self.assertIsNotNone(module._entry({**base,"security_policy_version":1,"security_state":"clean"}))
  for state in ("unscanned","suspicious","blocked","scan_failed"):
   with self.subTest(state=state):self.assertIsNone(module._entry({**base,"security_policy_version":1,"security_state":state}))
 def test_rejected_candidate_preserves_prior_clean_applied_projection(self):
  for platform in ("linux","windows"):
   with self.subTest(platform=platform):
    module=load(ROOT/f'agents/{platform}/runtime/content_activation_projection.py',f'u10_projection_{platform}_{id(self)}')
    base={"desired_state":"installed","activation_state":"enabled","installed_version":"1","content_id":"mod","managed_path":"/tmp/mod","security_policy_version":1,"applied_revision":4,"applied_checksum":"a"*64,"applied_security_state":"clean"}
    for status,desired_security in (("security_blocked","blocked"),("security_scan_failed","scan_failed")):
     entry=module._entry({**base,"status":status,"security_state":desired_security})
     self.assertIsNotNone(entry);self.assertEqual(entry["content_id"],"mod")
    self.assertIsNone(module._entry({**base,"status":"security_blocked","security_state":"blocked","applied_security_state":"unscanned"}))
    self.assertIsNone(module._entry({**base,"status":"security_blocked","security_state":"blocked","applied_revision":None,"applied_checksum":None}))


 def test_managed_dayz_alias_revalidates_every_physical_file(self):
  import sys
  from types import SimpleNamespace
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);binary,rules=self.fake_scanner(root);instance=root/"instance";cid="steam-workshop:2289456201";target=instance/"content"/"workshop"/cid
   (target/"Addons").mkdir(parents=True);pbo=target/"Addons"/"payload.pbo";pbo.write_bytes(b"payload");meta=target/"meta.cpp";meta.write_text("metadata");alias=target/"addons";alias.symlink_to("Addons",target_is_directory=True)
   record={"instance_id":"instance","content_id":cid,"game_id":"dayz","provider":"steam-workshop","content_type":"workshop","target":"workshop/"+cid,"managed_path":str(target),"applied_revision":1,"applied_checksum":"a"*64,"installed_version":"1","applied_security_state":"clean"}
   ctx={"instance_id":"instance","content_id":cid,"game_id":"dayz","provider":"steam-workshop","agent_id":"agent"}
   local={"instance_id":"instance","agent_id":"agent","game_id":"dayz","instance_state_root":str(instance)}
   env={"CAPIVARA_AGENT_STATE_DIR":str(root/"state"),"CAPIVARA_YARAX_BIN":str(binary),"CAPIVARA_YARAX_RULES_PATH":str(rules)}
   with patch.dict(os.environ,env,clear=False),patch.dict(sys.modules,{"instance_runtime":SimpleNamespace(get_instance=lambda iid:local)}):
    module=load(ROOT/"agents/linux/runtime/content_security.py",f"u7_managed_{id(self)}")
    original_lstat=Path.lstat
    def lstat(path,*args,**kwargs):
     info=original_lstat(path,*args,**kwargs)
     # Simulate only the privileged materializer's root-owned alias.
     if path==alias:
      from types import SimpleNamespace
      fields={k:getattr(info,k) for k in ("st_dev","st_ino","st_mode","st_uid","st_gid","st_nlink","st_size","st_mtime_ns","st_ctime_ns")}
      fields["st_uid"]=0
      return SimpleNamespace(**fields)
     return info
    observed=[]
    def scan(args,**kwargs):
     self.assertIn("--scan-list",args)
     files=Path(args[-1]).read_text().splitlines()
     self.assertEqual(set(files),{str(pbo),str(meta)})
     observed.extend(files)
     return SimpleNamespace(returncode=0,stderr="",stdout="\n".join(json.dumps({"path":f,"rules":[]}) for f in files))
    with patch.object(Path,"lstat",lstat),patch.object(module.subprocess,"run",side_effect=scan):
     self.assertEqual(module.scan_content(target,context=ctx,managed_record=record)["security_state"],"clean")
     self.assertEqual(set(observed),{str(pbo),str(meta)})
    with patch.object(module.subprocess,"run") as runner:
     self.assertEqual(module.scan_content(target,context=ctx)["security_state"],"blocked")
     runner.assert_not_called()
    # Provenance and ownership cannot be supplied by a fresh Workshop source.
    with patch.object(module.subprocess,"run") as runner:
     for foreign in ({**record,"applied_revision":0},{**record,"provider":"local"},{**record,"applied_security_state":"blocked"},{**record,"content_id":"steam-workshop:99"}):
      self.assertEqual(module.scan_content(target,context=ctx,managed_record=foreign)["security_state"],"blocked")
     runner.assert_not_called()
    def foreign_lstat(path,*args,**kwargs):
     info=lstat(path,*args,**kwargs)
     if path==alias:info.st_uid=12345
     return info
    with patch.object(Path,"lstat",foreign_lstat),patch.object(module.subprocess,"run") as runner:
     self.assertEqual(module.scan_content(target,context=ctx,managed_record=record)["security_state"],"blocked")
     runner.assert_not_called()
    # A changed tree is never admitted with a stale clean verdict.
    def changed_scan(args,**kwargs):
     result=scan(args,**kwargs)
     pbo.write_bytes(b"changed during scan")
     return result
    with patch.object(Path,"lstat",lstat),patch.object(module.subprocess,"run",side_effect=changed_scan):
     self.assertEqual(module.scan_content(target,context=ctx,managed_record=record)["security_state"],"scan_failed")
    # Missing output for a physical file may not be treated as clean.
    with patch.object(Path,"lstat",lstat),patch.object(module.subprocess,"run",return_value=SimpleNamespace(returncode=0,stderr="",stdout=json.dumps({"path":str(meta),"rules":[]}))):
     self.assertEqual(module.scan_content(target,context=ctx,managed_record=record)["security_state"],"scan_failed")
    # A real rule match on Addons must still block.
    output="\n".join([json.dumps({"path":str(meta),"rules":[]}),json.dumps({"path":str(pbo),"rules":[{"identifier":"test","tags":["malware"]}]})])
    with patch.object(Path,"lstat",lstat),patch.object(module.subprocess,"run",return_value=SimpleNamespace(returncode=0,stderr="",stdout=output)):
     verdict=module.scan_content(target,context=ctx,managed_record=record)
     self.assertEqual(verdict["security_state"],"blocked");self.assertEqual(verdict["matches"][0]["relative_path"],"Addons/payload.pbo")
    # Additional links and links to outside the approved sibling remain blocked.
    outside=root/"outside";outside.mkdir()
    extra=target/"escape";extra.symlink_to(outside,target_is_directory=True)
    with patch.object(Path,"lstat",lstat),patch.object(module.subprocess,"run") as runner:
     self.assertEqual(module.scan_content(target,context=ctx,managed_record=record)["security_state"],"blocked")
     runner.assert_not_called()
    extra.unlink();alias.unlink();alias.symlink_to(outside,target_is_directory=True)
    with patch.object(Path,"lstat",lstat),patch.object(module.subprocess,"run") as runner:
     self.assertEqual(module.scan_content(target,context=ctx,managed_record=record)["security_state"],"blocked")
     runner.assert_not_called()
    alias.unlink();alias.symlink_to("Addons",target_is_directory=True)
    (target/"Addons").rename(target/"real")
    (target/"Addons").symlink_to("real",target_is_directory=True)
    with patch.object(Path,"lstat",lstat),patch.object(module.subprocess,"run") as runner:
     self.assertEqual(module.scan_content(target,context=ctx,managed_record=record)["security_state"],"blocked")
     runner.assert_not_called()

 @unittest.skipUnless(os.environ.get("CAPIVARA_REAL_YARAX_TEST")=="1","real engine integration is enabled explicitly in CI")
 def test_real_managed_dayz_alias_yarax(self):
  import sys
  from types import SimpleNamespace
  self.assertEqual(os.geteuid(),0,"real root-owned alias fixture requires isolated root CI")
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);rules=root/"rules";rules.mkdir()
   (rules/"test.yar").write_text('rule capivara_test_marker : malware { strings: $marker = "CAPIVARA_SAFE_TEST_MARKER_1181" condition: $marker }\n')
   instance=root/"instance";cid="steam-workshop:2289456201";target=instance/"content"/"workshop"/cid
   (target/"Addons").mkdir(parents=True);pbo=target/"Addons"/"payload.pbo";pbo.write_bytes(b"benign fixture");meta=target/"meta.cpp";meta.write_text("benign metadata")
   alias=target/"addons";alias.symlink_to("Addons",target_is_directory=True)
   self.assertEqual(alias.lstat().st_uid,0)
   record={"instance_id":"instance","content_id":cid,"game_id":"dayz","provider":"steam-workshop","content_type":"workshop","target":"workshop/"+cid,"managed_path":str(target),"applied_revision":1,"applied_checksum":"a"*64,"installed_version":"1","applied_security_state":"clean"}
   ctx={"instance_id":"instance","content_id":cid,"game_id":"dayz","provider":"steam-workshop","agent_id":"agent"}
   local={"instance_id":"instance","agent_id":"agent","game_id":"dayz","instance_state_root":str(instance)}
   env={"CAPIVARA_AGENT_STATE_DIR":str(root/"state"),"CAPIVARA_YARAX_BIN":"","CAPIVARA_YARAX_RULES_PATH":str(rules)}
   with patch.dict(os.environ,env,clear=False):
    engine=load(ROOT/"agents/linux/runtime/security_yarax.py","real_managed_engine_1181")
    self.assertEqual(engine.VERSION,"1.20.0")
    installed=engine.install()
    self.assertTrue(installed["functional"],installed)
    with patch.dict(sys.modules,{"security_yarax":engine,"instance_runtime":SimpleNamespace(get_instance=lambda iid:local)}):
     module=load(ROOT/"agents/linux/runtime/content_security.py","real_content_security_1181")
     self.assertTrue(module.scanner_status()["engine_managed"])
     clean=module.scan_content(target,context=ctx,managed_record=record)
     self.assertEqual(clean["security_state"],"clean",clean)
     self.assertEqual(clean["engine_version"],"1.20.0")
     strict=module.scan_content(target,context=ctx)
     self.assertEqual(strict["security_state"],"blocked",strict)
     self.assertEqual(strict["matches"],[])
     for physical,relative in ((pbo,"Addons/payload.pbo"),(meta,"meta.cpp")):
      original=physical.read_bytes();physical.write_bytes(b"CAPIVARA_SAFE_TEST_MARKER_1181")
      detected=module.scan_content(target,context=ctx,managed_record=record)
      self.assertEqual(detected["security_state"],"blocked",detected)
      self.assertEqual(detected["reason"],"YARA-X matched content")
      self.assertIn(relative,[m["relative_path"] for m in detected["matches"]])
      physical.write_bytes(original)
     extra=target/"extra";extra.symlink_to("Addons",target_is_directory=True)
     structural=module.scan_content(target,context=ctx,managed_record=record)
     self.assertEqual(structural["security_state"],"blocked",structural)
     self.assertEqual(structural["matches"],[])
     self.assertNotEqual(structural["reason"],"YARA-X matched content")

if __name__=='__main__':unittest.main()
