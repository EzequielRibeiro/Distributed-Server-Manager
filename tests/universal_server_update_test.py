#!/usr/bin/env python3
from __future__ import annotations
import hashlib,os,stat,subprocess,sys,tempfile,unittest,itertools
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
for p in (ROOT/'core',ROOT/'database',ROOT/'dashboard',ROOT/'agents/linux/runtime'):
 if str(p) not in sys.path:sys.path.insert(0,str(p))
from server_update_platform import effective_content_update_mode,normalize_content_update_mode,normalize_policy,maintenance_window_open,should_apply,should_apply_content,ServerUpdateValidationError
from server_update_provider import parse_manifest_buildid,parse_app_info_buildid,detect_update
from server_update_schema import content_update_ddl,ensure_server_update_schema,server_update_ddl
from server_update_transaction import activate,prepare_staging,restore_files,rollback,snapshot_files

def _verified_backup_fixture(target):
 artifact=target.parent/'verified-pre-update-backup.tar.gz'
 artifact.write_bytes(b'verified pre-update test fixture')
 return {'backup_id':'backup-test','sha256':hashlib.sha256(artifact.read_bytes()).hexdigest(),'size_bytes':artifact.stat().st_size,'artifact_path':str(artifact)}

class UniversalServerUpdateTest(unittest.TestCase):
 def setUp(self):
  # Transaction tests exercise mocked update flows; dedicated ACL tests cover setfacl.
  temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
  state_patcher=patch("server_update_agent.instance_runtime.STATE_DIR",Path(temp.name));state_patcher.start();self.addCleanup(state_patcher.stop)
  patcher=patch('server_update_agent._ensure_dayz_staging_root_access')
  patcher.start()
  self.addCleanup(patcher.stop)
  lock_patcher=patch('server_update_agent.preflight_create_lock')
  lock_patcher.start()
  self.addCleanup(lock_patcher.stop)
  storage_patcher=patch('server_update_agent.preflight_create_storage')
  storage_patcher.start()
  self.addCleanup(storage_patcher.stop)
 def test_permission_denial_blocks_before_staging_or_stop(self):
  from server_update_agent import perform_update
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'server';target.mkdir()
   record={'game_id':'dayz','agent_id':'agent-local'}
   selection={'_server_update':{'instance_id':'dayz-001'}}
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',return_value={'detector_supported':True,'state':'update_available'}),patch('server_update_agent.preflight_create_lock',side_effect=PermissionError('backup_lock_access_denied')),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.prepare_staging') as stage:
    with self.assertRaisesRegex(PermissionError,'backup_lock_access_denied'):
     perform_update(selection,target,lambda _:self.fail('installer must not run'))
    lifecycle.assert_not_called()
    stage.assert_not_called()
 def test_policy_modes_and_window(self):
  p=normalize_policy({'mode':'maintenance','timezone':'UTC','weekdays':[3],'start_time':'18:00','duration_minutes':90,'check_interval_seconds':900})
  self.assertTrue(maintenance_window_open(p,datetime(2026,9,3,18,30,tzinfo=timezone.utc)))
  self.assertTrue(should_apply(p,'update_available',now=datetime(2026,9,3,18,30,tzinfo=timezone.utc)))
  self.assertFalse(should_apply({'mode':'manual'},'update_available'));self.assertTrue(should_apply({'mode':'manual'},'update_available',manual=True))
  with self.assertRaises(ServerUpdateValidationError):normalize_policy({'mode':'automatic','timezone':'../bad'})
 def test_content_policy_inheritance_and_manual_override(self):
  base={'mode':'automatic','timezone':'UTC','weekdays':list(range(7)),'start_time':'04:00','duration_minutes':60,'check_interval_seconds':900}
  self.assertEqual(effective_content_update_mode(base,'inherit'),'automatic');self.assertEqual(effective_content_update_mode(base,'maintenance'),'maintenance')
  self.assertTrue(should_apply_content(base,'update_available',override='inherit'));self.assertFalse(should_apply_content(base,'update_available',override='manual'));self.assertFalse(should_apply_content(base,'update_available',override='disabled'))
  self.assertTrue(should_apply_content(base,'update_available',override='disabled',manual=True));self.assertFalse(should_apply_content(base,'up_to_date',override='automatic'))
  for mode in ('inherit','manual','automatic','maintenance','disabled'):self.assertEqual(normalize_content_update_mode(mode),mode)
  with self.assertRaises(ServerUpdateValidationError):normalize_content_update_mode('../../automatic')
 def test_content_maintenance_uses_instance_window(self):
  base={'mode':'manual','timezone':'UTC','weekdays':[3],'start_time':'18:00','duration_minutes':90,'check_interval_seconds':900}
  self.assertTrue(should_apply_content(base,'update_available',override='maintenance',now=datetime(2026,9,3,18,30,tzinfo=timezone.utc)))
  self.assertFalse(should_apply_content(base,'update_available',override='maintenance',now=datetime(2026,9,3,20,0,tzinfo=timezone.utc)))
 def test_steam_build_parsers(self):
  self.assertEqual(parse_manifest_buildid('"AppState" { "buildid" "12345" }'),'12345')
  text='''"branches"\n{\n "public"\n {\n  "buildid" "100"\n }\n "beta"\n {\n  "buildid" "200"\n }\n}'''
  self.assertEqual(parse_app_info_buildid(text,'public'),'100');self.assertEqual(parse_app_info_buildid(text,'beta'),'200')
 def test_steam_metadata_probe_never_shares_authenticated_home(self):
  from server_update_provider import upstream_steam_build
  with tempfile.TemporaryDirectory() as td:
   state=Path(td)/'agent-state';state.mkdir()
   login=Path(td)/'authenticated-steam-home';login.mkdir()
   marker=login/'keep.txt';marker.write_text('untouched')
   observed=[]
   def fake_runner(argv,**kwargs):
    observed.append((argv,kwargs))
    return subprocess.CompletedProcess(argv,0,'"branches"\n{\n "public"\n {\n "buildid" "123456"\n }\n}')
   with patch.dict(os.environ,{'CAPIVARA_AGENT_STATE_DIR':str(state),'HOME':str(login),'CAPIVARA_STEAM_HOME':str(login),'XDG_DATA_HOME':str(login/'xdg')}):
    result=upstream_steam_build('223350','public','steamcmd',runner=fake_runner,force_refresh=True)
   self.assertEqual(result,'123456')
   self.assertEqual(len(observed),1)
   argv,options=observed[0]
   self.assertEqual(argv[1:3],['+login','anonymous'])
   private_home=state/'steam-anonymous-metadata-home'
   self.assertEqual(options['env']['HOME'],str(private_home))
   self.assertEqual(options['env']['XDG_DATA_HOME'],str(private_home/'.local/share'))
   self.assertEqual(options['env']['CAPIVARA_STEAM_HOME'],str(private_home))
   self.assertEqual(stat.S_IMODE(private_home.stat().st_mode),0o700)
   self.assertEqual(marker.read_text(),'untouched')
 def test_steam_metadata_probe_rejects_symlinked_home(self):
  from server_update_provider import upstream_steam_build
  with tempfile.TemporaryDirectory() as td:
   state=Path(td)/'state';state.mkdir()
   bad=Path(td)/'sensitive';bad.mkdir()
   (state/'steam-anonymous-metadata-home').symlink_to(bad,target_is_directory=True)
   with patch.dict(os.environ,{'CAPIVARA_AGENT_STATE_DIR':str(state)}):
    with self.assertRaises(RuntimeError):
     upstream_steam_build('223350','public','steamcmd',runner=lambda *a,**kw:None,force_refresh=True)
 def test_steam_metadata_probe_rejects_unsafe_mode(self):
  from server_update_provider import upstream_steam_build
  with tempfile.TemporaryDirectory() as td:
   state=Path(td)/'state';state.mkdir()
   private=state/'steam-anonymous-metadata-home';private.mkdir(mode=0o755);private.chmod(0o755)
   with patch.dict(os.environ,{'CAPIVARA_AGENT_STATE_DIR':str(state)}):
    with self.assertRaises(RuntimeError):
     upstream_steam_build('223350','public','steamcmd',runner=lambda *a,**kw:None,force_refresh=True)
 def test_steam_build_parser_ignores_depot_public_manifest(self):
  text='''"223350"
{
 "depots"
 {
  "223351"
  {
   "manifests"
   {
    "public"
    {
     "gid" "3976983986945841576"
    }
   }
  }
  "branches"
  {
   "public"
   {
    "buildid" "25460313"
   }
  }
 }
}'''
  self.assertEqual(parse_app_info_buildid(text,'public'),'25460313')
  self.assertIsNone(parse_app_info_buildid(text,'beta'))
 def test_detector_is_generic_across_steam_games(self):
  selections=[{'provider':'steam','install':{'package_id':'380870'},'game':'projectzomboid'},{'provider':'steam','install':{'package_id':'294420'},'game':'7daystodie'}]
  with patch('server_update_provider.installed_steam_build',return_value='100'),patch('server_update_provider.upstream_steam_build',return_value='101'):
   for selection in selections:
    detail=detect_update(selection,Path('/tmp/game'),'steamcmd');self.assertEqual(detail['state'],'update_available');self.assertTrue(detail['rollback_supported'])
 def test_scoped_steam_detector_never_reads_external_manifest(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);target=root/'instance'/'serverfiles';target.mkdir(parents=True)
   external=root/'instance'/'steamapps';external.mkdir()
   (external/'appmanifest_223350.acf').write_text('"buildid" "25963285"')
   selection={'provider':'steam','game':'dayz','install':{'package_id':'223350'},'_server_update':{'instance_id':'dayz-001','operation':'check'}}
   with patch('server_update_provider.upstream_steam_build',return_value='25963285'):
    detail=detect_update(selection,target,'steamcmd')
    self.assertIsNone(detail['installed_version'])
    self.assertEqual(detail['state'],'unknown')
    (target/'steamapps').mkdir()
    (target/'steamapps'/'appmanifest_223350.acf').write_text('"buildid" "24570360"')
    detail=detect_update(selection,target,'steamcmd')
    self.assertEqual(detail['installed_version'],'24570360')
    self.assertEqual(detail['state'],'update_available')
   generic={'provider':'steam','game':'dayz','install':{'package_id':'223350'}}
   with patch('server_update_provider.upstream_steam_build',return_value='25963285'):
    self.assertEqual(detect_update(generic,target,'steamcmd')['installed_version'],'24570360')
 def test_scoped_steam_staging_uses_only_staged_manifest(self):
  from server_update_transaction import prepare_staging
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);target=root/'serverfiles';target.mkdir()
   (target/'steamapps').mkdir()
   (target/'steamapps'/'appmanifest_223350.acf').write_text('"buildid" "24570360"')
   selection={'provider':'steam','game':'dayz','install':{'package_id':'223350'},'_server_update':{'instance_id':'dayz-001','operation':'update'}}
   staging=prepare_staging(target)
   (staging/'steamapps'/'appmanifest_223350.acf').unlink()
   with patch('server_update_provider.upstream_steam_build',return_value='25963285'):
    staged=detect_update(selection,staging,'steamcmd',force_refresh=True)
    self.assertIsNone(staged['installed_version'])
    self.assertEqual(staged['state'],'unknown')
    (staging/'steamapps'/'appmanifest_223350.acf').write_text('"buildid" "25963285"')
    staged=detect_update(selection,staging,'steamcmd',force_refresh=True)
    self.assertEqual(staged['installed_version'],'25963285')
    self.assertEqual(staged['state'],'up_to_date')
    self.assertEqual(detect_update(selection,target,'steamcmd')['installed_version'],'24570360')
 def test_non_steam_detector_fails_closed(self):
  detail=detect_update({'provider':'http'},Path('/tmp/game'));self.assertEqual(detail['state'],'unsupported');self.assertFalse(detail['detector_supported'])
 def test_transaction_restores_game_data_and_provider_metadata(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);target=root/'serverfiles';target.mkdir();(target/'server.bin').write_text('old',encoding='utf-8')
   manifest=root/'steamapps'/'appmanifest_123.acf';manifest.parent.mkdir();manifest.write_text('old-manifest',encoding='utf-8')
   created=root/'steamapps'/'new-created.acf';snapshot=snapshot_files([manifest,created]);staging=prepare_staging(target);(staging/'server.bin').write_text('new',encoding='utf-8')
   previous=activate(target,staging);self.assertEqual((target/'server.bin').read_text(),'new');manifest.write_text('new-manifest',encoding='utf-8');created.write_text('new',encoding='utf-8')
   self.assertTrue(rollback(target,previous));restore_files(snapshot);self.assertEqual((target/'server.bin').read_text(),'old');self.assertEqual(manifest.read_text(),'old-manifest');self.assertFalse(created.exists())
 def test_scoped_dayz_target_uses_registered_instance_not_generic_install_dir(self):
  from game_data_executor import _target_for
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);actual=root/'hybrid-instance'/'serverfiles';actual.mkdir(parents=True)
   executable=actual/'DayZServer';executable.write_text('binary')
   generic=root/'generic'/'serverfiles';generic.mkdir(parents=True)
   record={'instance_id':'dayz-001','game_id':'dayz','working_directory':str(actual),'executable':str(executable)}
   selection={'game':'dayz','install_dir':str(generic),'_server_update':{'operation':'check','instance_id':'dayz-001'}}
   with patch('instance_runtime.get_instance',return_value=record):
    self.assertEqual(_target_for(selection),actual.resolve())
    selection['_server_update']['operation']='update'
    self.assertEqual(_target_for(selection),actual.resolve())
   executable.unlink()
   with patch('instance_runtime.get_instance',return_value=record):
    with self.assertRaisesRegex(RuntimeError,'executable is outside instance directory or missing'):
     _target_for(selection)
 def test_transaction_refuses_swap_when_instance_is_not_stopped(self):
  from server_update_agent import perform_update,ServerUpdateError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':False}}
   statuses=iter(['running','running'])
   detector=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_: {'observed_state':next(statuses)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.activate') as activate_swap,patch('server_update_agent.create_backup',side_effect=lambda *_: _verified_backup_fixture(target)):
    with self.assertRaises(ServerUpdateError):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
    activate_swap.assert_not_called()
    self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
    self.assertEqual((target/'server.bin').read_text(),'old')
 def test_rollback_refuses_swap_while_instance_remains_running(self):
  from server_update_agent import perform_update,RollbackError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':False}}
   states=iter(['running','stopped','stopped','running','running','running'])
   detector_calls=iter([
    {'state':'update_available','detector_supported':True},
    {'state':'up_to_date','detector_supported':True},
    {'state':'update_available','detector_supported':True},
   ])
   def detector(*args,**kwargs):
    return next(detector_calls)
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=detector),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle'),patch('server_update_agent._stop_running'),patch('server_update_agent.create_backup',side_effect=lambda *_: _verified_backup_fixture(target)):
    with self.assertRaisesRegex(RollbackError,'instance not stopped before rollback'):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
    self.assertEqual((target/'server.bin').read_text(),'new')
    self.assertTrue(list(target.parent.glob('.serverfiles.capivara-update-previous-*')))
 def test_scoped_rollback_snapshot_excludes_other_steam_installations(self):
  from server_update_agent import _provider_metadata_snapshot
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);target=root/'instance'/'serverfiles';target.mkdir(parents=True)
   external=root/'instance'/'steamapps';external.mkdir()
   external_manifest=external/'appmanifest_223350.acf'
   external_manifest.write_text('"buildid" "25963285"')
   selection={'provider':'steam','install':{'package_id':'223350'},'_server_update':{'instance_id':'dayz-001','operation':'update'}}
   snapshot=_provider_metadata_snapshot(selection,target)
   self.assertEqual(set(snapshot),{str(target/'steamapps'/'appmanifest_223350.acf')})
   self.assertNotIn(str(external_manifest),snapshot)
   self.assertEqual(snapshot[str(target/'steamapps'/'appmanifest_223350.acf')][0],False)
 def test_unsupported_or_unknown_detector_never_stops_dayz(self):
  from server_update_agent import perform_update,VersionValidationError
  for detail in ({'state':'unsupported','detector_supported':False},{'state':'unknown','detector_supported':True}):
   with self.subTest(detail=detail),tempfile.TemporaryDirectory() as td:
    target=Path(td)/'serverfiles';target.mkdir()
    record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
    selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':False}}
    with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',return_value=detail),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.create_backup',side_effect=lambda *_: _verified_backup_fixture(target)):
     with self.assertRaises(VersionValidationError):
      perform_update(selection,target,lambda stage:self.fail('installer should not run'))
     lifecycle.assert_not_called()
    self.assertFalse(list(target.parent.glob('.serverfiles.capivara-update-staging-*')))
 def test_valid_backup_checksum_allows_transactional_activation(self):
  import hashlib
  from server_update_agent import perform_update
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   artifact=Path(td)/'backup.tar.gz';artifact.write_bytes(b'valid backup content')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':False}}
   detector_calls=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   states=iter(['running','stopped','stopped']+['running']*50)
   backup={'backup_id':'backup-1','sha256':hashlib.sha256(artifact.read_bytes()).hexdigest(),'size_bytes':artifact.stat().st_size,'artifact_path':str(artifact)}
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.create_backup',return_value=backup) as create_backup:
    detail=perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   create_backup.assert_called_once()
   self.assertEqual(detail['readiness'],'healthy')
   self.assertEqual(detail['activation'],'atomic-swap')
   self.assertEqual(detail['backups'][0]['sha256'],backup['sha256'])
   self.assertEqual((target/'server.bin').read_text(),'new')
   self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
 def test_corrupted_backup_checksum_aborts_before_activation(self):
  from server_update_agent import perform_update,ServerUpdateError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   artifact=Path(td)/'backup.tar.gz';artifact.write_bytes(b'corrupted backup')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':True}}
   detector_calls=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   states=iter(['running','stopped'])
   backup={'backup_id':'backup-1','sha256':'a'*64,'size_bytes':artifact.stat().st_size,'artifact_path':str(artifact)}
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.create_backup',return_value=backup),patch('server_update_agent.activate') as activation:
    with self.assertRaisesRegex(ServerUpdateError,'checksum mismatch'):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   activation.assert_not_called()
   self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
   self.assertEqual((target/'server.bin').read_text(),'old')
 def test_missing_backup_artifact_aborts_before_activation(self):
  from server_update_agent import perform_update,ServerUpdateError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':True}}
   detector_calls=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   states=iter(['running','stopped'])
   backup={'backup_id':'backup-1','sha256':'a'*64,'size_bytes':100,'artifact_path':str(Path(td)/'missing.tar.gz')}
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.create_backup',return_value=backup),patch('server_update_agent.activate') as activation:
    with self.assertRaisesRegex(ServerUpdateError,'artifact is missing'):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   activation.assert_not_called()
   self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
   self.assertEqual((target/'server.bin').read_text(),'old')
 def test_incomplete_backup_evidence_aborts_before_activation(self):
  from server_update_agent import perform_update,ServerUpdateError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':True}}
   detector_calls=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   states=iter(['running','stopped'])
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.create_backup',return_value={'backup_id':'backup-1','size_bytes':100}),patch('server_update_agent.activate') as activation:
    with self.assertRaisesRegex(ServerUpdateError,'incomplete integrity evidence'):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   activation.assert_not_called()
   self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
   self.assertEqual((target/'server.bin').read_text(),'old')
 def test_backup_failure_restores_running_instance_without_activation(self):
  from server_update_agent import perform_update,ServerUpdateError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':True}}
   detector_calls=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   states=iter(['running','stopped']+['running']*50)
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.create_backup',side_effect=RuntimeError('backup unavailable')),patch('server_update_agent.activate') as activation:
    with self.assertRaisesRegex(ServerUpdateError,'backup unavailable'):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   activation.assert_not_called()
   self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
   self.assertEqual((target/'server.bin').read_text(),'old')
   self.assertFalse(list(target.parent.glob('.serverfiles.capivara-update-staging-*')))
 def test_dayz_bind_targets_survive_directory_swap_and_rollback(self):
  # systemd BindPaths mounts are private to the service; this exercises
  # the host-side directory targets and keeps the bind sources untouched.
  from server_update_transaction import commit
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)
   target=root/'game-data'/'serverfiles'
   target.mkdir(parents=True)
   (target/'DayZServer').write_text('old')
   storage=root/'instance-storage'
   mission_source=storage/'mpmissions'/'hardcore.namalsk'
   keys_source=storage/'.dsm'/'dayz-keys'
   mission_source.mkdir(parents=True)
   keys_source.mkdir(parents=True)
   (mission_source/'mission.sqm').write_text('private mission')
   (keys_source/'server.bikey').write_text('private key')
   mission_target=target/'mpmissions'/'hardcore.namalsk'
   keys_target=target/'keys'
   mission_target.mkdir(parents=True)
   keys_target.mkdir()
   (mission_target/'mission.sqm').write_text('old placeholder')
   (keys_target/'server.bikey').write_text('old placeholder')
   stage=prepare_staging(target)
   (stage/'DayZServer').write_text('new')
   previous=activate(target,stage)
   self.assertTrue(mission_target.is_dir())
   self.assertTrue(keys_target.is_dir())
   self.assertEqual((target/'DayZServer').read_text(),'new')
   self.assertEqual((mission_source/'mission.sqm').read_text(),'private mission')
   self.assertEqual((keys_source/'server.bikey').read_text(),'private key')
   self.assertTrue(rollback(target,previous))
   self.assertTrue(mission_target.is_dir())
   self.assertTrue(keys_target.is_dir())
   self.assertEqual((target/'DayZServer').read_text(),'old')
   self.assertEqual((mission_source/'mission.sqm').read_text(),'private mission')
   self.assertEqual((keys_source/'server.bikey').read_text(),'private key')
 def test_restart_waits_for_running_state_before_accepting_readiness(self):
  from server_update_agent import _restart_and_validate
  states=iter(['starting','starting']+['running']*40)
  with patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}) as doctor,patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}) as status,patch('server_update_agent.time.sleep') as sleep:
   restarted,failures=_restart_and_validate({'agent_id':'agent-local'},['dayz-001'])
  self.assertEqual(restarted,['dayz-001'])
  self.assertEqual(failures,[])
  self.assertEqual(status.call_count,18)
  self.assertEqual(doctor.call_count,18)
  self.assertEqual(sleep.call_count,17)
  lifecycle.assert_called_once_with({'agent_id':'agent-local'},'dayz-001','start')
 def test_restart_rejects_doctor_ready_when_process_never_runs(self):
  from server_update_agent import _restart_and_validate
  with patch('server_update_agent.instance_runtime.lifecycle'),patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.instance_runtime.status',return_value={'observed_state':'stopped'}) as status,patch('server_update_agent.time.sleep') as sleep:
   restarted,failures=_restart_and_validate({'agent_id':'agent-local'},['dayz-001'])
  self.assertEqual(restarted,['dayz-001'])
  self.assertEqual(failures,['dayz-001'])
  self.assertEqual(status.call_count,31)
  self.assertEqual(sleep.call_count,30)
 def test_successful_recovery_removes_staging_after_failed_stop(self):
  from server_update_agent import perform_update,ServerUpdateError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':False}}
   detector_calls=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   states=iter(['running']*60)
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.activate') as activation,patch('server_update_agent.create_backup',side_effect=lambda *_: _verified_backup_fixture(target)):
    with self.assertRaisesRegex(ServerUpdateError,'rollback completed'):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   activation.assert_not_called()
   self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
   self.assertEqual((target/'server.bin').read_text(),'old')
   self.assertFalse(list(target.parent.glob('.serverfiles.capivara-update-staging-*')))
 def test_failed_recovery_preserves_staging_for_manual_inspection(self):
  from server_update_agent import perform_update,RollbackError
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':False}}
   detector_calls=iter([{'state':'update_available','detector_supported':True},{'state':'up_to_date','detector_supported':True}])
   states=iter(['running','running'])
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle'),patch('server_update_agent.instance_runtime.doctor',return_value={'ready':False}),patch('server_update_agent.time.sleep'),patch('server_update_agent.activate') as activation,patch('server_update_agent.create_backup',side_effect=lambda *_: _verified_backup_fixture(target)):
    with self.assertRaisesRegex(RollbackError,'runtime recovery failed'):
     perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   activation.assert_not_called()
   staged=list(target.parent.glob('.serverfiles.capivara-update-staging-*'))
   self.assertEqual(len(staged),1)
   self.assertEqual((staged[0]/'server.bin').read_text(),'new')
   self.assertEqual((target/'server.bin').read_text(),'old')
 def test_transaction_success_restarts_and_commits_previous_tree(self):
  from server_update_agent import perform_update
  with tempfile.TemporaryDirectory() as td:
   target=Path(td)/'serverfiles';target.mkdir();(target/'server.bin').write_text('old')
   record={'instance_id':'dayz-001','agent_id':'agent-local','game_id':'dayz','working_directory':str(target)}
   selection={'game':'dayz','provider':'steam','_server_update':{'instance_id':'dayz-001','backup_before_update':False}}
   detector_calls=iter([
    {'state':'update_available','detector_supported':True},
    {'state':'up_to_date','detector_supported':True},
    {'state':'up_to_date','detector_supported':True},
   ])
   states=iter(['running','stopped','stopped']+['running']*50)
   with patch('server_update_agent._context',return_value=('dayz-001',record)),patch('server_update_agent._local_agent_config',return_value={'agent_id':'agent-local'}),patch('server_update_agent._affected',return_value=['dayz-001']),patch('server_update_agent.detect_update',side_effect=lambda *a,**k:next(detector_calls)),patch('server_update_agent.instance_runtime.status',side_effect=lambda *_:{'observed_state':next(states)}),patch('server_update_agent.instance_runtime.lifecycle') as lifecycle,patch('server_update_agent.instance_runtime.doctor',return_value={'ready':True}),patch('server_update_agent.create_backup',side_effect=lambda *_: _verified_backup_fixture(target)):
    detail=perform_update(selection,target,lambda stage:(stage/'server.bin').write_text('new'))
   self.assertEqual(detail['readiness'],'healthy')
   self.assertEqual(detail['activation'],'atomic-swap')
   self.assertEqual(detail['restarted_instances'],['dayz-001'])
   self.assertEqual((target/'server.bin').read_text(),'new')
   self.assertFalse(list(target.parent.glob('.serverfiles.capivara-update-previous-*')))
   self.assertEqual([call.args[-1] for call in lifecycle.call_args_list],['stop','start'])
 def test_stale_failed_result_cannot_clear_newer_active_job(self):
  from contextlib import contextmanager
  from types import SimpleNamespace
  from server_update_repository import ServerUpdateRepository
  repo=ServerUpdateRepository.__new__(ServerUpdateRepository)
  repo.dialect=SimpleNamespace(placeholder='?')
  statements=[]
  class Session:
   def execute(self,sql,params):
    statements.append((sql,params))
    return SimpleNamespace(rowcount=0)
  @contextmanager
  def fake_session(transaction=False):
   yield Session()
  repo.session=fake_session
  job={'job_id':'old-job','selection':{'_server_update':{'instance_id':'dayz-001','operation':'update'}}}
  repo.apply_game_data_result(job,{'status':'failed'})
  state_updates=[(sql,params) for sql,params in statements if 'UPDATE instance_update_state SET' in sql]
  self.assertEqual(len(state_updates),1)
  sql,params=state_updates[0]
  self.assertIn('AND active_job_id=?',sql)
  self.assertEqual(params[-1],'old-job')
  self.assertFalse(any('UPDATE instance_update_runs SET' in statement for statement,_ in statements))
 def test_missing_update_status_fails_closed_without_exception(self):
  from contextlib import contextmanager
  from types import SimpleNamespace
  from server_update_repository import ServerUpdateRepository
  repo=ServerUpdateRepository.__new__(ServerUpdateRepository)
  repo.dialect=SimpleNamespace(placeholder='?')
  statements=[]
  class Session:
   def execute(self,sql,params):
    statements.append((sql,params))
    return SimpleNamespace(rowcount=1)
  @contextmanager
  def fake_session(transaction=False):
   yield Session()
  repo.session=fake_session
  job={'job_id':'job-no-detail','selection':{'_server_update':{'instance_id':'dayz-001','operation':'update'}}}
  repo.apply_game_data_result(job,{'status':'completed','readiness':'unchanged'})
  self.assertTrue(any('UPDATE instance_update_state SET' in sql and params[1]=='invalid_update_result' for sql,params in statements))
  self.assertTrue(any('UPDATE instance_update_runs SET' in sql and params[1]=='invalid_update_result' for sql,params in statements))
 def test_active_failed_result_updates_its_own_run(self):
  from contextlib import contextmanager
  from types import SimpleNamespace
  from server_update_repository import ServerUpdateRepository
  repo=ServerUpdateRepository.__new__(ServerUpdateRepository)
  repo.dialect=SimpleNamespace(placeholder='?')
  statements=[]
  class Session:
   def execute(self,sql,params):
    statements.append((sql,params))
    return SimpleNamespace(rowcount=1)
  @contextmanager
  def fake_session(transaction=False):
   yield Session()
  repo.session=fake_session
  job={'job_id':'current-job','selection':{'_server_update':{'instance_id':'dayz-001','operation':'update'}}}
  repo.apply_game_data_result(job,{'status':'failed'})
  history=[(sql,params) for sql,params in statements if 'UPDATE instance_update_runs SET' in sql]
  self.assertEqual(len(history),1)
  self.assertIn('WHERE game_data_job_id=?',history[0][0])
  self.assertEqual(history[0][1][-1],'current-job')
 def test_agent_job_rejects_unproven_scoped_update_completion(self):
  from contextlib import contextmanager
  from types import SimpleNamespace
  from agent_game_data_repository import AgentGameDataRepository
  repo=AgentGameDataRepository.__new__(AgentGameDataRepository)
  repo.dialect=SimpleNamespace(placeholder='?')
  current={'job_id':'job-1','agent_id':'agent-1','action':'update','status':'running','progress':10,
           'selection':{'_server_update':{'instance_id':'dayz-001','operation':'update'}}}
  writes=[]
  class Session:
   def execute(self,sql,params):
    writes.append((sql,params))
    return SimpleNamespace(rowcount=1)
  @contextmanager
  def session(transaction=False):
   yield Session()
  repo.session=session
  repo.snapshot=lambda job_id: current
  repo.apply_result('agent-1',{'job_id':'job-1','status':'completed','progress':100,'readiness':'unchanged'})
  final=[params for sql,params in writes if 'UPDATE agent_game_data_jobs SET' in sql]
  self.assertEqual(len(final),1)
  self.assertEqual(final[0][0],'failed')
  self.assertEqual(final[0][4],'invalid_update_result')
 def test_schema_parity(self):
  for backend in ('sqlite','postgresql','mysql','mariadb'):
   ddl=server_update_ddl(backend).lower();content=content_update_ddl(backend).lower()
   for table in ('instance_update_policy','instance_update_state','instance_update_runs'):self.assertIn('create table '+table,ddl)
   for table in ('content_update_policy','content_update_state'):self.assertIn('create table '+table,content)
   legacy='CREATE TABLE instance_update_policy (instance_id TEXT PRIMARY KEY);';compiled=ensure_server_update_schema(legacy,backend);self.assertIn('CREATE TABLE content_update_policy',compiled);self.assertEqual(compiled.count('CREATE TABLE content_update_policy'),1);self.assertEqual(ensure_server_update_schema(compiled,backend).count('CREATE TABLE content_update_policy'),1)
 def test_content_update_inventory_is_nonblocking_heartbeat_contract(self):
  linux=(ROOT/'agents/linux/runtime/agent.py').read_text();windows=(ROOT/'agents/windows/runtime/agent.py').read_text();heartbeat=(ROOT/'dashboard/agent_heartbeat_api.py').read_text();linux_inventory=(ROOT/'agents/linux/runtime/content_update_inventory.py').read_text();windows_inventory=(ROOT/'agents/windows/runtime/content_update_inventory.py').read_text()
  for agent in (linux,windows):
   self.assertIn('content_update_inventory()',agent);self.assertIn('start_content_update_inventory',agent)
   self.assertNotIn('refresh(config,force=True)',agent.replace(' ',''))
  for inventory in (linux_inventory,windows_inventory):
   self.assertIn('threading.Thread',inventory);self.assertIn('daemon=True',inventory);self.assertIn('def start_background',inventory)
  self.assertIn('record_content_update_inventory',heartbeat);self.assertIn('content_updates_accepted',heartbeat);self.assertIn('content_updates_rejected',heartbeat)
 def test_security_and_composition_contracts(self):
  api=(ROOT/'dashboard/server_update_api.py').read_text();http=(ROOT/'dashboard/server_update_http.py').read_text();repo=(ROOT/'database/server_update_repository.py').read_text();ui=(ROOT/'dashboard/web/server-updates.js').read_text();agent=(ROOT/'agents/linux/runtime/server_update_agent.py').read_text();provider=(ROOT/'agents/linux/runtime/server_update_provider.py').read_text();executor=(ROOT/'agents/linux/runtime/game_data_executor.py').read_text();transaction=(ROOT/'agents/linux/runtime/server_update_transaction.py').read_text();service=(ROOT/'systemd/dsm-dashboard.service').read_text()
  self.assertIn("str(user.get('role') or '').lower()!='admin'",api);self.assertIn('SELECT id,agent_id,runtime_id,game_id,status FROM instances',api);self.assertIn('prepare_runtime_selection',api);self.assertIn('configure_content_update_policy',api);self.assertIn('/api/server-updates/content-policy',http)
  self.assertIn('JOIN instances i ON i.id=a.instance_id',repo);self.assertIn("provider=_short(row['provider']",repo);self.assertIn("package=_short(artifact.get('package_id'))",repo)
  self.assertIn('textContent',ui);self.assertNotIn('innerHTML',ui)
  for text in (agent,provider,executor,transaction):self.assertNotIn('shell=True',text);self.assertNotIn('os.system(',text)
  self.assertIn('instance_runtime.lifecycle(config, current, "stop")',agent);self.assertIn('instance_runtime.doctor',agent);self.assertIn('create_backup',agent);self.assertIn('prepare_staging',agent);self.assertIn('rollback(target, previous)',agent)
  self.assertIn('os.replace(staging, target)',transaction);self.assertIn('os.replace(previous, target)',transaction);self.assertIn('argv.extend(["-beta",branch])',executor.replace(' ',''));self.assertIn('_server_update',executor);self.assertIn('server_part18.py',service)
 def test_baseline_compiler_includes_update_schema(self):
  text=(ROOT/'database/schema_baseline.py').read_text();self.assertIn('ensure_server_update_schema',text)
 def test_scheduler_hooks_existing_authenticated_game_data_transport(self):
  text=(ROOT/'database/agent_game_data_repository.py').read_text();self.assertIn('schedule_due_for_agent',text);self.assertIn('apply_game_data_result',text)

if __name__=='__main__':unittest.main()
